# 34 从 WebUI 的一行读数追到 Rust 客户端和集群节点

[返回导读](README.md)

同一块盘在 Disks 页报 `CRITICAL`，链页却在显示 `SYNCING`，而路由版本一直没动。刷新一次后，同步进度从 25% 变成 50%。这几项完全可能同时正确。理解每个字段来自哪次采集、按哪种单位聚合、失败时是否保留旧值，才知道页面能回答什么。

这一章跟踪三个常用操作，判断副本恢复进度、解释容量和坏盘告警、从一个文件偏移查到各副本。最后再把 GC 页面接回[第 24 章](24-kvcache-gc.md)的一轮扫描。示例使用手算数据和本地测试夹具。

## 1. 页面、管理 HTTP 和文件读写各走哪条路

`hf3fs-webui` 是 Rust 服务，`hf3fs-client` 是它使用的 HTTP RPC 客户端。[入口路由](../../src/client/hf3fs-webui/src/main.rs#L217)把 HTML 页面、只读 JSON API 和专用交互分开。普通列表页面由 Rust 在服务端拼出内容，再由[表格脚本](../../src/client/hf3fs-webui/src/table.js#L106)做本地排序和筛选。API 提供结构化的同类结果。打开 HTML 列表并不意味着浏览器会逐项请求下面的 JSON API。

```text
浏览器 ── HTML ──→ handlers.rs ──→ views/ ──────────┐
脚本 ── JSON ───→ api/ ───────────────────────────┤
                                                 ↓
                                        CachedClusterData
                                                 ↑
定时任务 ──→ AppState ──→ MgmtdClient ──→ Mgmtd/getRoutingInfo
                      └─→ NodeClient ───→ StorageSerde/spaceInfo
                                        StorageSerde/chunkEngineUsage
                                        GcWorkerSerde/getDiskStatus

按需查询 chunk ──→ 路由快照 + Meta 实时查询 + 各 Storage 的实时查询
```

[MgmtdClient::call](../../src/client/hf3fs-client/src/client.rs#L97) 从当前实例上次成功的端点开始，循环尝试一遍候选列表，成功后更新 `last_good`，全部失败则保留最后一个错误。[请求实现](../../src/client/hf3fs-client/src/client.rs#L136)用 JSON POST，按 [RpcResult](../../src/client/hf3fs-client/src/types.rs#L766) 解出成功值或服务端错误。注意 [refresh_cluster_inner](../../src/client/hf3fs-webui/src/state.rs#L1462) 每轮都会创建新的 MgmtdClient，不能把该字段理解为跨轮持久保存的首选节点。

[NodeClient](../../src/client/hf3fs-client/src/storage.rs#L58) 针对指定端点执行一次调用。后台从路由的 [service_groups](../../src/client/hf3fs-webui/src/state.rs#L1599) 里找 StorageSerde 或 GcWorkerSerde，取该组第一个端点，将 [rdma 地址形式转成 HTTP](../../src/client/hf3fs-webui/src/state.rs#L19)。这一步只是选择管理 RPC 使用的地址。页面能读出磁盘容量可以证明这条 HTTP 查询链路有响应，不能证明[第 09 章](09-rdma.md)的内存注册、RDMA 数据传输或业务读写已经验证成功。

## 2. 一个刷新周期里有多少个时刻

[main.rs](../../src/client/hf3fs-webui/src/main.rs#L190) 启动时先等待一轮全量刷新，然后才启动循环。循环每次先睡眠，再等待本轮刷新全部完成。默认间隔是 [3 秒](../../src/client/hf3fs-webui/src/state.rs#L705)。若一轮工作实际花 4 秒，连续两轮的起点约隔 7 秒，不能把 3 秒当作观测延迟上界。

[全量刷新](../../src/client/hf3fs-webui/src/state.rs#L1903)和[单集群刷新](../../src/client/hf3fs-webui/src/state.rs#L1452)共享 `refresh_lock`。同一轮中的各集群用 `join_all` 并发，手动刷新可能排在整轮后面。读取页面主要用另一把缓存读写锁。进入某个集群后，顺序如下。

| 阶段 | 并行和等待关系 | 可以看见的新内容 |
| --- | --- | --- |
| 向 mgmtd 发请求 | `join(get_routing_info(0), list_client_sessions())`，两个都返回才继续 | 取本轮时间，发布路由及成功或失败状态 |
| 刷新配置与历史 | [释放缓存写锁后](../../src/client/hf3fs-webui/src/state.rs#L1673)按需获取 META、Storage 配置，再持久化链历史 | 两种配置各有 [60 秒](../../src/client/hf3fs-webui/src/meta_config.rs#L24)的[缓存周期](../../src/client/hf3fs-webui/src/qos_config.rs#L17) |
| 采集空间 | [spaceInfo](../../src/client/hf3fs-webui/src/state.rs#L1722) 按节点并发，整批完成后更新，再写入前面收到的会话结果 | 新的盘容量与会话 |
| 采集引擎 | [chunkEngineUsage](../../src/client/hf3fs-webui/src/state.rs#L1791) 按节点并发，整批更新后才计算告警 | 新的尺寸分布、出错标志与采样状态 |
| 采集 GC | [getDiskStatus](../../src/client/hf3fs-webui/src/state.rs#L1831) 按 worker 并发，再重建链索引 | GC worker 的磁盘和链摘要 |

假设有 50 个可轮询存储节点、4 个 GC worker，配置仍然有效，暂不计失败重试。一次循环约有 `2 + 50 + 50 + 4 = 106` 次 RPC。两组 Storage 请求先后执行，各组中慢节点都会拖延整批发布。节点轮询使用[共享 HTTP 客户端的 5 秒超时](../../src/client/hf3fs-webui/src/state.rs#L1053)，这不能当作整轮刷新超时，也不能套到单独构造的 MgmtdClient 上。

这里会产生真实可见的时间差。假设路由于 t0 发布，空间结果于 t1 写入，引擎结果于 t2 写入。t1 到 t2 之间打开 Disks 页，可能看到新容量配旧引擎数据。几个节点采集阶段还复用早先的 `now_str`，相同的 `fetched_at` 并不能证明 RPC 同时完成。[cluster_scope](../../src/client/hf3fs-webui/src/api/mod.rs#L349)保证单次同步读取缓存时不跨网络等待，无法把已经分阶段发布的数据变成同一时刻的集群快照。

## 3. 为什么版本没变，恢复百分比仍然会变

[路由请求](../../src/client/hf3fs-client/src/client.rs#L161)传入版本 0，要求获取最新快照。对应 mgmtd 的[主节点处理](../../src/mgmtd/ops/GetRoutingInfoOperation.cc#L20)在锁内查找路由缓存，取得不可变对象后释放锁。WebUI 收到快照会先[应用过滤条件](../../src/client/hf3fs-webui/src/state.rs#L58)。隐藏节点要求节点 ID 和主机名同时匹配，还可按十进制 ID 前缀隐藏 target 或链。被隐藏的 target 从链成员和优先序中移除，原本有成员却被滤空的链会被移除。因此先核对页面覆盖的对象，再拿页面合计数和集群原始统计比较。

三个时间概念由[不同的代码分支](../../src/client/hf3fs-webui/src/state.rs#L1550)维护。

- `version_since` 只在路由版本改变或首次得到路由时更新。它记录 WebUI 首次观察到当前版本的本地时间。
- `chain_versions` 按链比较 `chain_version`，新见到或版本变化的链才追加目标列表及公开状态。历史写入的是 [SQLite 批事务](../../src/client/hf3fs-webui/src/state.rs#L1321)。两次采样间从版本 7 变成 8 又变成 9，只观察到 7 和 9 就无法还原 8。历史[启动时及每小时清理](../../src/client/hf3fs-webui/src/state.rs#L1270)，[保留 14 天、每批 1000 条](../../src/client/hf3fs-webui/src/state.rs#L15)。
- `health` 每存入一份新路由快照就重置。第一次需要派生状态的页面通过 [OnceLock](../../src/client/hf3fs-webui/src/state.rs#L825)计算，后续页面复用。因为心跳携带的 `used_size` 可以变化而路由版本保持不变，若只按版本失效，进度条就会停住。

[刷新测试](../../src/client/hf3fs-webui/src/state/refresh_tests.rs#L81)提供一个可直接复核的例子。本地模拟 mgmtd 始终返回版本 42，服务中副本的已用字节为 1000，同步中副本由 250 增到 500。两次刷新后 `version_since` 相同，target 和磁盘进度却都由 25% 增为 50%。这是缓存失效粒度是否正确的检验。

实际[计算参考副本](../../src/client/hf3fs-webui/src/chain_health.rs#L219)时，优先取该链 SERVING 副本中的最大已用量，找不到时再取非 SYNCING 副本的最大值。同步 target 自身或参考值为零时不显示该 target 的百分比。有效比例[限制在 0 到 100%](../../src/client/hf3fs-webui/src/chain_health.rs#L582)。它估算字节追赶程度，不能据此判断副本已经通过最终校验、追上版本并重新提供服务。

[整盘进度](../../src/client/hf3fs-webui/src/chain_health.rs#L281)按字节求和。假设一块盘上有两个同步 target，分别完成 10/100 GiB 和 80/100 GiB，另有一个正常 target 已用 800 GiB。整盘显示 `(10+80+800) / (100+100+800) = 89%`，只计算两个同步任务则是 45%。把正常 target 也同时放进分子和分母，可以让完成同步的 target 继续贡献相同的总量。代价是整盘进度看起来很高时，单条链仍可能落后很多。

<a name="fig-34"></a>

**图 34　同一块盘的 45% 与 89% 分别算进了什么** · [图索引](README.md#按图阅读)

```text
   # = 10 GiB counted as done        . = 10 GiB remaining

   syncing T1   [#.........]                       10 / 100
   syncing T2   [########..]                       80 / 100
                +--------------------+
   sync only    |#.........########..|             90 / 200  = 45%
                +--------------------+
   serving T3   |####################|  x 4       800 / 800
                +--------------------+
   whole disk   (90 + 800) / (200 + 800)   =     890 / 1000 = 89%
```

每格是 10 GiB，T3 的一排要数四次。两种口径都还差 11 格，也就是 110 GiB。整盘分母里多了 800 GiB 正常数据，所以百分比看起来高得多。这里的 45% 用作手算对照，页面上的整盘值取 89%。

## 4. 为什么 SYNCING 的链会点亮 CRITICAL 的盘

[Chains API](../../src/client/hf3fs-webui/src/api/chains.rs#L562)、[节点模型](../../src/client/hf3fs-webui/src/api/dto.rs#L136)与 [Disks 页面](../../src/client/hf3fs-webui/src/handlers.rs#L759)共享 `ChainHealth`。判断一条链和判断失去哪块盘后果最严重，使用的规则有差别。

对于两副本链 `[SERVING, SYNCING]`，[链分类](../../src/client/hf3fs-webui/src/chain_health.rs#L511)看到仍有服务副本且另一份正在追赶，就返回 SYNCING。[风险传播](../../src/client/hf3fs-webui/src/chain_health.rs#L167)则找到仅剩的 SERVING 副本，将它所在的磁盘和节点标为 CRITICAL。同步中的盘不会仅因这次传播被判为 CRITICAL。若两个副本都不再服务，非空链直接进入 UNAVAILABLE。页面上判断操作风险时，应点开当前还在服务的那份副本。

对于 [4+2 EC 组](05-erasure-coding.md)，先按[映射分组](../../src/client/hf3fs-webui/src/chain_health.rs#L633)，再统计[每组完整服务的链数](../../src/client/hf3fs-webui/src/chain_health.rs#L109)。假设每条 EC 链只有一个 target，且其余链均为 OFFLINE。

| 完整服务的链数 | 仍能服务的那些链显示什么 | 解释 |
| ---: | --- | --- |
| 5 | SERVING | 从路由状态看还有一片冗余 |
| 4 | CRITICAL | 恰好达到重建所需片数 |
| 3 | UNSERVICEABLE | 整组低于重建门槛，尚在服务的三片也无法单独还原对象 |

表中已下线的单目标链仍优先显示 UNAVAILABLE。页面没有逐对象读取分片去验证其内容、版本与 ETag。一组路由可用的链只说明具备尝试重建的拓扑条件，实际可解码性还要经过[第 25 章](25-ec-codec.md)的检查。

[磁盘最终状态](../../src/client/hf3fs-webui/src/chain_health.rs#L427)的优先级为 DAMAGED、OFFLINE、CRITICAL、SYNCING、OK。一个被引擎报错、同时承载关键副本的盘，最终只显示 DAMAGED。统计异常盘时不能再把各类原始标志的数量直接相加。

## 5. 从两个 Storage RPC 解释三种容量

[spaceInfo](../../src/storage/service/StorageOperator.cc#L2871)从 StorageTargets 取空间信息，并附加该盘匹配的 QoS 规则下标。[chunkEngineUsage](../../src/storage/service/StorageOperator.cc#L2885)先扫描 target 快照，同一 diskIndex 上任意一个 target 设置 `diskError` 就把该盘记为出错。随后向每个引擎调用 `raw_count_chunk_sizes`，按尺寸返回位置数、分配量、预留量以及 full、active、empty 组数。用[第 07 章](07-chunk-engine.md)的分配模型看这些计数比单看磁盘百分比更有用。

| 页面或 JSON 字段 | 数据口径 | 示例 |
| --- | --- | --- |
| `total_used_bytes` | [Storage 空间总量减空闲量](../../src/client/hf3fs-webui/src/api/storages.rs#L113) | 1000 GiB 减 200 GiB 得 800 GiB |
| `chunk_space_by_size[].used_bytes` | [按尺寸汇总分配量减预留量，结果最低为 0](../../src/client/hf3fs-webui/src/api/storages.rs#L1175) | 某尺寸分配 500 GiB，预留 80 GiB，计入 420 GiB |
| `chain.total_size_bytes` | [GC 对一条链扫描的对象逻辑长度](../../src/client/hf3fs-webui/src/api/gc.rs#L459) | 例如该链 240 GiB，不能直接从 800 GiB 中扣除它来计算泄漏 |

先用 `(node_id,disk_index)` 对齐设备。空间结果中的盘序号来自向量位置，引擎结果有显式盘序号。[Storage 列表](../../src/client/hf3fs-webui/src/api/storages.rs#L409)只对 `items` 和 `total` 应用查询过滤，`summary` 和 `disk_models` 仍覆盖路由中全部可见存储节点。筛选出一个节点后若想拿单节点分配量，使用[节点详情](../../src/client/hf3fs-webui/src/api/storages.rs#L463)的 `chunk_space_total`，不要拿列表总量除以筛选后的节点数。

失败处理决定了这些数能不能相互比较。

- [路由请求失败](../../src/client/hf3fs-webui/src/state.rs#L1647)时保留旧路由，更新 `last_attempt` 和 `last_error`。依赖路由的 API 在[从未取得路由时](../../src/client/hf3fs-webui/src/api/mod.rs#L367)才因缺快照返回 503。一次成功的页面读取可能基于旧路由。
- 已发出 [spaceInfo 请求失败](../../src/client/hf3fs-webui/src/state.rs#L1751)时会写入空盘列表及错误。若节点被跳过，没有新响应覆盖旧项。空间表变成零时先查该节点的错误和采样时间。
- 引擎[轮询失败](../../src/client/hf3fs-webui/src/state.rs#L177)时只更新错误并保留最后一次有效数据，跳过节点也会给已有样本打上错误标志。从未成功为 UNAVAILABLE，有旧值且本轮出错为 STALE，正常为 CURRENT。前者的 `failed_disks` 可为 null，不能按零块坏盘理解。
- [会话查询失败](../../src/client/hf3fs-webui/src/state.rs#L1769)时优先沿用旧会话，没有旧值才初始化为空列表。页面突然没有客户端时，还须排除首次采集失败。

## 6. 坏盘从 1 到 2，为什么没有弹过两次告警

[汇总函数](../../src/client/hf3fs-webui/src/state.rs#L214)只统计可见 Storage 节点，CURRENT 和 STALE 样本中的坏盘都计入，UNAVAILABLE 只贡献未覆盖节点数。每组引擎轮询发布完成后，[后台记录](../../src/client/hf3fs-webui/src/state.rs#L1935)才把完整的当前视图交给[内存事件队列](../../src/client/hf3fs-webui/src/disk_alerts.rs#L67)。它只观察标记为生产的集群，按集群维护基线。下面是一组连续采样。

| 轮次 | 坏盘数 | CURRENT / STALE / UNAVAILABLE 节点数 | 事件与基线 |
| --- | ---: | --- | --- |
| 1 | 1 | 3 / 0 / 0 | 首个有效样本建立基线 1，无事件 |
| 2 | 2 | 2 / 1 / 0 | 增加到 2，记录事件并更新基线 |
| 3 | 1 | 2 / 0 / 1 | 覆盖不完整，不能确认恢复，基线仍为 2 |
| 4 | 2 | 3 / 0 / 0 | 与基线持平，不重复报 |
| 5 | 1 | 3 / 0 / 0 | 完整新采样确认恢复，基线回到 1 |
| 6 | 2 | 3 / 0 / 0 | 再次增加，形成新事件 |

没有任何 CURRENT 节点的样本连初始基线都不能建立。队列最多保留 [256 个事件](../../src/client/hf3fs-webui/src/disk_alerts.rs#L5)，由各集群共用。首次轮询、进程实例变化、游标超前或过旧时，[服务端要求重置游标](../../src/client/hf3fs-webui/src/disk_alerts.rs#L101)，不重放整个事件历史。因此新开页面没弹窗不代表现在没有坏盘。

[页面框架](../../src/client/hf3fs-webui/src/components/layout.rs#L444)嵌入监控脚本，[poll](../../src/client/hf3fs-webui/src/disk_alerts.js#L213)调用 `/api/disk-alerts`，用 `inFlight` 防止重入，单次请求设 10 秒超时，完成后等待 5 秒继续。这个时钟独立于服务端刷新。页面端重连、后台采集等待和实际故障发生各有时间差，事件中的 `detected_at` 只能定位 WebUI 观察到增长的时刻。

## 7. 从文件偏移追到一次实时校验

Chunk 页面提供了和缓存列表不同的验证路径。按[页面入口](../../src/client/hf3fs-webui/src/handlers.rs#L1369)和 [JSON API](../../src/client/hf3fs-webui/src/api/chunks.rs#L306)并排阅读，后者把解析与副本查询拆成两步。

**第一步，解析地址。** `chunks/resolve` 通过 Meta 的 stat 拿普通文件布局。取 inode ID 为 42、track 为 3、块长 1 MiB、偏移 `5 MiB + 123`，则块号为 5。按[编码](../../src/client/hf3fs-webui/src/views/chunks.rs#L85)把两个前缀字节、8 字节 inode、2 字节 track 和 4 字节块号拼起来，得到 `00000000-00000000-002A0003-00000005`。这一步只计算地址，不证明对应块已经分配。

**第二步，选链和副本。** 查询这个 chunk 时，服务可用 batchStat 补充 inode。迁移中按[块自身的 track 选择 layout 或 secondaryLayout](../../src/client/hf3fs-webui/src/handlers.rs#L3020)。若是普通 4 路固定条带，块号 5 去槽位 1。若渐进布局为 `W=4, Q=2, G=2`，[Rust 的 chain_slot](../../src/client/hf3fs-client/src/layout.rs#L11)把块号 4 至 7 轮转到槽位 2、3，块号 5 就去槽位 3。假设 ChainList 为 `[4,2,1,3]`，槽位 3 对应从 1 起算的索引 3，即链表第三项。ChainRange 则要先按种子[展开顺序](../../src/client/hf3fs-client/src/shuffle.rs#L113)。[WebUI 查表](../../src/client/hf3fs-webui/src/api/chunks.rs#L922)优先使用精确表版本，找不到时退到最新表。核对迁移现场应保留表版本和 track，避免把回退后的推算当成原始布局证据。

[查询计划](../../src/client/hf3fs-webui/src/api/chunks.rs#L593)按链中原始顺序遍历 target，跳过无法解析出节点或端点的项，对其余项并发调用 `queryChunk`。如果一条三副本链缺一份节点信息，另一份 RPC 超时，返回数组可能只有两项，其中一项携带 `error`。必须同时比较链上目标数、返回的 target ID 和每项错误。自动选链失败还可能收到 HTTP 200、`chain_resolution_error` 和空副本数组，已确定的链 ID 却不在快照里则返回 404。

页面上的 [Check 按钮](../../src/client/hf3fs-webui/src/views/chunks.rs#L987)和 API 的 [include_check](../../src/client/hf3fs-webui/src/api/chunks.rs#L634) 都可进一步验证。后者只给查到正长度的副本生成第二批并发请求，另建 30 秒超时客户端。[NodeClient::check_chunk](../../src/client/hf3fs-client/src/storage.rs#L188)用 `BYPASS_RDMAXMIT | FORCE_VERIFY_CHECKSUM` 调用 `batchRead`。[Storage 端](../../src/storage/service/StorageOperator.cc#L597)要求重算校验并跳过 RDMA 发送，没有设置跳过磁盘 IO 的标志。它可能消耗真实读取与校验资源，返回长度和 CRC，不能覆盖普通客户端接收数据的全路径。与原始 RPC 对读时注意[页面显示值](../../src/client/hf3fs-webui/src/api/chunks.rs#L1023)对 32 位值按位取反后再格式化为十六进制。

## 8. GC 详情里哪一份链摘要可信

[GC worker 的 getDiskStatus](../../src/gc_worker/service/GcWorkerOperator.cc#L63)先复制盘摘要，再合入运行中的链状态，保留原摘要里的链 ID、`isLocalHead` 和容量上限。这里的标志用于定位承担 GC 处理的节点，具体选择见[第 24 章](24-kvcache-gc.md)。从页面读取状态不会触发新一轮 GC。

同一条链可能出现在多个盘的摘要里。[WebUI 构造全局索引](../../src/client/hf3fs-webui/src/state.rs#L1878)保留 `total_size` 最大的一份，目的是越过尚无实际扫描数据的零值条目。它没有按最新采集时间选取。[按链查详情](../../src/client/hf3fs-webui/src/api/gc.rs#L962)先接受带本地负责标记的索引项，索引项缺少标记时再找磁盘上的负责项，仍找不到才回退。按盘查详情则优先用盘上自己的负责项。查看 [resolved_from 和 head_location](../../src/client/hf3fs-webui/src/api/gc.rs#L830)可以分辨结果来自全局索引还是某个 worker 的磁盘快照。

例如索引里有一条非负责项报 100 GiB，磁盘里另有一条负责项报 80 GiB，链详情可以选择后者。将所有盘的 `total_size` 相加会重复计算。排查积压时应联合核对 `scan_start_time`、`last_list_duration_ms`、`last_merge_duration_ms`、`last_gc_duration_ms`、`skipped_blobs` 和 `last_error`。同一轮在列举、合并和淘汰三个阶段的瓶颈不同，页面最近一次轮询成功也不能代替最近一次 GC 成功。

## 9. 本地验证

在仓库根目录、已准备好 Node.js 和 Rust 工作区依赖的环境中执行。前端测试使用模拟浏览器对象，刷新回归测试在本机临时端口启动模拟 mgmtd，不需要连接真实集群。

```bash
node src/client/hf3fs-webui/tests/disk_alerts.test.js
cargo test --locked -p hf3fs-client layout::tests
cargo test --locked -p hf3fs-webui syncing_progress_follows_used_size_within_one_routing_info_version
cargo test --locked -p hf3fs-webui chain_health::tests
cargo test --locked -p hf3fs-webui disk_alerts::tests
cargo test --locked -p hf3fs-webui api::storages::tests
cargo test --locked -p hf3fs-webui api::gc::tests
cargo test --locked -p hf3fs-webui api::chunks::tests
```

优先核对[浏览器请求失败后的游标](../../src/client/hf3fs-webui/tests/disk_alerts.test.js#L219)、[不完整样本不能模拟恢复](../../src/client/hf3fs-webui/src/disk_alerts.rs#L174)、[EC 刚好达到重建门槛](../../src/client/hf3fs-webui/src/chain_health.rs#L958)、[缺失采样的存储详情](../../src/client/hf3fs-webui/src/api/storages.rs#L1698)、[GC 详情回退](../../src/client/hf3fs-webui/src/api/gc.rs#L2357)和[链表版本回退](../../src/client/hf3fs-webui/src/api/chunks.rs#L1141)。这几组断言分别对应采样、缓存、派生和实时查询。遇到一个反常数值时，先归到具体层次，再决定是否需要查数据路径。
