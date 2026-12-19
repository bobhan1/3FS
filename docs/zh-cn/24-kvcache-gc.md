# 24 KVCache 的淘汰决策怎样落到一次有条件的删除

[返回导读](README.md)

假设监控上出现三个现象。某表累计淘汰了 80 GiB，磁盘只多出少量空间。另一张表已经从配置里删掉，磁盘上却还在。第三张表刚被读过的对象又成了删除候选。要解释它们，需要把扫描时看到的逻辑对象、规则选中的候选、条件删除成功的元数据以及最终释放的分片分别计量。

[第 06 章](06-kvcache.md)介绍 KVCache 的读写协议。本章沿 `GcWorkerOperator → GcScanner → GcChainProcessor → KvCacheClient → ChunkEngine` 追踪一轮任务。这里处理的是 KVCache 的键和 EC 遗留记录。普通文件、[BlobDir 墓碑](23-blobdir.md)和 [BlobKV 共享包](13-blobkv.md)各有自己的生命周期。

## 1. 谁负责一条链

[后台入口](../../src/gc_worker/service/GcWorkerOperator.cc#L26)启动扫描、状态报告、同步盘信息刷新三个任务。后两项每秒触发，扫描读取 `gc_scan_interval`，代码默认 300 秒。[runScanCycle](../../src/gc_worker/service/GcWorkerOperator.cc#L126) 先检查 `enable_gc`，再取 KVCache 客户端已接受的配置快照，将物理表归到链表。这里的“表”有两种含义，KVCache 表给键加业务命名空间，mgmtd 链表决定对象放置。多个业务表可以共享一张链表。

容易误读的函数名是 [getLocalHeadChains](../../src/gc_worker/service/GcChainLocator.cc#L89)。它实际挑选本机负责 GC 的链。[选择算法](../../src/gc_worker/service/GcChainLocator.cc#L16)从路由中的所有链剔除 CR/EC 映射指向的 EC 链，保留历史 CR 链。对每条候选链，找出有节点信息且本地状态为 `UPTODATE` 的 target，计算 `hash_combine(targetId, nodeId)`，最高者所在的节点负责 GC。最后按主机名判断是否属于本机。链头提供第一份清单，负责计算的 worker 可以在另一台机器。路由变化可能改变负责节点，这种选择本身不能取代存储端的并发检查。

[调度器](../../src/gc_worker/service/GcScanner.cc#L92)从磁盘摘要构建任务，按 chainId 去重后按盘轮转。假设盘 A 列出链 1、2、3，盘 B 列出 2、4、5，顺序处理盘 A 后，盘 B 只剩 4、5，提交顺序为 1、4、2、5、3。并发池可能改变完成顺序。局部的 `tryMarkInProgress` 可防止同一 worker 重复处理一条链。调大协程数会同时增加驻留在内存里的链清单和在途列举压力。

## 2. 从一块盘推出一条链的预算

[computeCapacityLimits](../../src/gc_worker/service/GcChainLocator.cc#L149) 查询本机 Storage 的空间信息。先按盘找出参与 GC 的 CR target，分出配置过 `chain_table_capacity_ratio` 和没有配置比例的两组。[实际除法](../../src/gc_worker/service/GcChainLocator.cc#L317)有三个值得手算的细节。

1. 配置比例的链表按 `盘容量 × 比例 ÷ 该表在本盘的 target 数` 分配。余量取 `max(0, 1 - 所有配置比例之和)`，由未列出的 target 平分。即使某个配置过比例的表在本盘没有 target，它的比例也参与求和。
2. 存在 EC 映射时，先在对应 CR 链表中统计每条链的 target 数，取[出现频率最高的值 r](../../src/gc_worker/service/GcChainLocator.cc#L187)。对基础份额 B，按 [B × k × r ÷ (k + m)](../../src/gc_worker/service/GcChainLocator.cc#L237) 估算逻辑容量。它依赖布局假设，混合 CR/EC、填充、元数据和残留分片都可能让实际物理占用偏离估算。
3. [生成链摘要](../../src/gc_worker/service/GcChainLocator.cc#L367)时取第一个匹配到份额的 target，扫描器又按链去重。不能把同一条链在多个本地磁盘上的份额相加，也不能把这个数当作所有远端副本中可用空间最小值。

例如盘容量 1000 GiB，给表 T 分配 60%，T 在盘上有 3 个 CR target，每份 200 GiB。若 `r=2, k=4, m=2`，估算每份逻辑容量约 266.67 GiB。默认水位 90% 下，隐式规则的保留预算约 240 GiB。此处没有读取“本盘当前剩余 10%”作为触发条件，真正和预算比较的是 [Meta 中 length 的累积值](../../src/gc_worker/service/GcChainProcessor.cc#L513)。若总量都由小对象和 CR 副本贡献，按 EC 算出的逻辑预算就可能偏乐观。

## 3. 一轮扫描有两种清理动作

| 顺序 | 操作 | 何时提前结束 |
| --- | --- | --- |
| [列举](../../src/gc_worker/service/GcChainProcessor.cc#L246) | 从 head 分页读出各表的可见对象，保留 ETag、组信息、长度、时间等 | 第一阶段失败就结束该链，本轮也不会处理其残留记录 |
| [残片清理](../../src/gc_worker/service/GcChainProcessor.cc#L1259) | 按表调用 `scanAndGC`，再独立扫描未知表的 GcChunk | 某个已知表调用失败会跳到下一张表 |
| [合并副本](../../src/gc_worker/service/GcChainProcessor.cc#L283) | 读取其他提供服务的 target，合并访问记录 | 默认 `abort_on_merge_failure=true`，合并失败则放弃本次容量淘汰 |
| [统计与淘汰](../../src/gc_worker/service/GcChainProcessor.cc#L311) | 生成表级统计，开启 `enable_evict` 后才排序、套规则、条件删除 | 关闭淘汰仍会生成访问统计 |

因此 `enable_gc=true, enable_evict=false` 仍然可能向存储发送删除请求。这个组合适合观察保留策略所需的输入分布，不能用来确保全程只读，也不会生成一套完整的模拟淘汰结果。未知表要扫描两次的原因也在这里。一次中断的 EC 删除可能已删掉最后一个可见 Meta，仍留下 [GcChunk](../../src/gc_worker/service/GcChainProcessor.cc#L1305)。只枚举活对象就永远找不到它。

`skip_list_on_syncing_disk` 的效果取决于受影响 target 的位置。[head 所在盘](../../src/gc_worker/service/GcChainProcessor.cc#L406)有同步任务时直接放弃第一步，[其他副本所在盘](../../src/gc_worker/service/GcChainProcessor.cc#L1178)有同步任务时跳过该副本，分支不会把 `mergeSuccess` 设成 false。开启后能降低同步盘的竞争，也可能减少本轮访问统计的覆盖面。仅监控合并失败数无法发现这些主动跳过的副本。

## 4. 访问时间有四种口径

[读请求](../../src/client/kvcache/KvCacheRead.cc#L239)区分完整读取和仅检查元数据，前者更新 primary，后者更新 secondary，调用者还可以选择跳过更新。[合并代码](../../src/gc_worker/service/GcChainProcessor.cc#L1142)用物理表和键在 head 清单中查找对象。只在其他副本出现的对象不会补进清单，匹配也没有要求两个 ETag 相等。对命中的项，分别取 primary、secondary 和 accessCount 的[逐项最大值](../../src/gc_worker/service/GcWorkerTypes.h#L92)，访问次数不会跨副本求和。

取扫描时刻 10000 秒，创建时刻 8000 秒，两个副本分别报告 `(primary, secondary, count) = (8800, 9800, 3)` 和 `(9100, 9300, 5)`。合并得到 `(9100, 9800, 5)`。若 secondary 有效期为默认 600 秒，可以算出四个不同的数。

| 指标 | 本例 | 适用范围 |
| --- | --- | --- |
| [有效访问时间](../../src/gc_worker/service/GcWorkerTypes.h#L190) | 9800 秒 | secondary 非零且仍在有效期内，取两者较新者，否则只用 primary |
| 原始淘汰年龄 | 200 秒 | 扫描时刻减有效访问时间，供优先级判断和后续排序 |
| [复用时长](../../src/gc_worker/service/GcAccessStats.cc#L97) | 1800 秒 | 有访问计数的对象，按有效访问时间减创建时间 |
| STATE 专用复用时长 | 1100 秒 | 若对象是 STATE 且有访问计数，只用 primary 减创建时间 |

在 10400 秒整，9800 的 secondary 仍有效，刚超过这个边界就回退到 9100。若下次扫描在 10401 秒，淘汰年龄已变成 1301 秒。近期频繁做存在性检查能改变排序，却无法把 STATE 专用复用时间推到 1800 秒。零访问对象进入访问次数分布和零访问占比，不进入复用时长分布。创建时间缺失或晚于访问时间时，[复用时长取零](../../src/gc_worker/service/GcAccessStats.cc#L14)。分析命中效果应把这些样本分母一起看。

## 5. 同一条记录怎样进入多个预算

先看[属性映射](../../src/gc_worker/service/GcChainProcessor.cc#L464)。`user` 可做前缀匹配，`uid` 做分桶，`utype` 匹配原始用户类型。配置的多个条件须同时满足，若多条映射命中，后命中的虚拟表名覆盖前一个。规则过滤 WEB/API 使用的却是另一个字段 `usertype`。元数据显式带 `type` 时，只有 `block` 被当作 BLOCK，其他值视作 STATE。缺失时用深度为零且长度大于 `3_MB` 的启发式条件判断 STATE。排查策略误伤需要保留这组原始属性。

[规则构造](../../src/gc_worker/service/GcChainProcessor.cc#L683)把已知表和虚拟表的全局水位放在最前，再添加显式表规则和热点根规则。未知表只经过显式表规则，可用名字或 `match_undefined_tables` 选中。某个表从客户端配置中移除后，默认水位不会自动清空它。另一方面，一条同时匹配已知表名和未知表的显式规则共用一份预算，两类对象仍可能互相挤占。

[排序](../../src/gc_worker/service/GcWorkerTypes.h#L99)依次用优先级降序、淘汰年龄升序、键深度升序。[PriorityCalculator](../../src/gc_worker/service/GcRules.h#L163) 默认返回 `UINT32_MAX`，命中低复用规则才返回访问次数。访问次数使用相等比较，年龄和深度使用下限比较。大对象年龄优惠在[算完优先级以后](../../src/gc_worker/service/GcChainProcessor.cc#L747)才扣减。它可令对象排序年龄为负，但不改变 [STATE 的空闲过期判断](../../src/gc_worker/service/GcRules.h#L55)。空闲超过限制的 STATE 在容量充足时也会被拒绝。

手算一次[保留算法](../../src/gc_worker/service/GcChainProcessor.cc#L772)。假设全局预算 90 GiB，表 A 限 50 GiB，根 R 限 35 GiB，下面的对象已经按优先级和年龄排好。为便于展示按 GiB 计量，数值仅用于演算。

| 依次遇到的对象 | 大小 | 结果 | 剩余全局 / A / R |
| --- | ---: | --- | --- |
| A，根 R | 30 | 保留 | 60 / 20 / 5 |
| A，根 R | 10 | R 不够，标为候选 | 60 / 20 / 5 |
| A，根 S | 20 | 保留 | 40 / 0 / 5 |
| B，根 R | 5 | 保留 | 35 / 0 / 0 |
| B，根 T | 38 | 全局不够，标为候选 | 35 / 0 / 0 |
| B，根 U | 30 | 保留 | 5 / 0 / 0 |

每项先通过所有适用规则的 `canRetain` 才调用 `applyRetain`。第二项未通过，不会提前扣掉全局或 A 的预算。第五项放不下，第六项仍然有机会。这是一遍贪心选择，不保证达到理论最大命中收益。还有一个执行顺序上的细节，删除阶段沿同一排序结果向前遍历候选。若本轮删除预算很小，较晚出现的更老对象未必先被删。

[根规则](../../src/gc_worker/service/GcChainProcessor.cc#L719)还有近似性。只有入选热点 Top-K 的已知表对象参与跨表根大小估算。未进榜的贡献会漏算，可能使阈值没有被触发。一旦规则建成，[RootRule](../../src/gc_worker/service/GcRules.h#L112)按根名称判断，适用范围内同根对象都要扣预算。把 `hotspot_topk` 调成 0 也会影响根规则的生成，不能把它当作仅影响看板的开关。

## 6. 从候选到条件删除，手动交错三个并发请求

[扫描开始](../../src/gc_worker/service/GcChainProcessor.cc#L210)时把当前秒数 S 同时写进 64 位字段的高低两半。[flushEvictBatch](../../src/gc_worker/service/GcChainProcessor.cc#L1033) 按物理表重组操作，带上扫描取得的 ETag、存储类型、具体 EC 组以及 `(S,S)` 访问时间上界。以下三行是独立实验，假设扫描从 10000.2 秒开始，读访问更新时间已写到执行检查的副本。

| 并发事件 | 删除时看到的状态 | 结论 |
| --- | --- | --- |
| 写者把版本 X 替换为 Y | ETag 改变 | 旧扫描不能删除 Y |
| 10001 秒的一次检查更新 secondary | primary 仍旧，secondary 为 10001 | [Rust 引擎](../../src/storage/chunk_engine/src/core/engine.rs#L756)逐项比较，任一项大于上界都拒绝 |
| 10000.8 秒读同一版 X | primary 变成 10000，secondary 也未越界 | 秒级比较允许相等，这次访问本身不足以阻止删除 |

<a name="fig-24"></a>

**图 24　同一份淘汰候选遇到三种并发操作** · [图索引](README.md#按图阅读)

```text
              Scan at 10000.2 s: ETag X, bounds (10000,10000)
                                     |
            +------------------------+------------------------+
            v                        v                        v
    replace X with Y         check at 10001 s         read at 10000.8 s
            |                        |                        |
            v                        v                        v
         ETag Y                   ETag X                   ETag X
            |                secondary = 10001         primary = 10000
            |                        |               secondary <= 10000
            v                        v                        v
         Y != X                10001 > 10000            both <= 10000
            |                        |                        |
            v                        v                        v
      REJECT delete            REJECT delete          PASS these checks
```

对比中间和右边两条路径。执行删除的副本即便在两种情况下都看到了访问更新，也只会拦下跨过秒级边界的那次删除。右边通过了版本与访问时间检查，EC 的原子批次仍可能因已有 `GcChunk` 失败。

所以不能从“扫描开始后读过”推导出严格的读租约。时间戳精度、是否请求更新以及更新是否生效都很重要。访问保护也不依赖排序使用的 secondary 有效期，两处判断读取的是不同条件。

[CR 路径](../../src/client/kvcache/KvCacheRemove.cc#L169)将删 Meta 和删 Data 放进同链原子批次。[EC 路径](../../src/client/kvcache/KvCacheRemove.cc#L208)则原子地删 Meta 和创建带 `FailIfExists` 的 GcChunk。有正在迁移的记录时，这个条件阻止旧清单抢占对方。成功后尽力删除分片，失败仍保留 GcChunk 并向上返回逻辑删除成功。清单必须携带 `ec_groups`，否则会把显式分组误当作按映射推算的隐式组。

下轮经过 [processGcChunk](../../src/client/kvcache/KvCacheGC.cc#L294)，若记录仍可能有写者，年龄小于 `gc_mark_started_after` 就跳过，默认 [300 秒](../../src/client/kvcache/KvCacheClient.h#L1140)。到达边界后尝试按 gcEtag 接管，将待写组转到待删组，原写者再用旧条件提交就会失败。若写者先完成，GC 的 CAS 失败并退出。删除分片发现 ETag 不匹配时，还要[重读当前 Meta 和 GcChunk](../../src/client/kvcache/KvCacheGC.cc#L125)，核实回收权，保护当前已提交组及在途写者的 ETag。两代对象恰好使用重叠的链时，这一步阻止旧清理任务移除新分片。

## 7. 怎样控制后台负载并验证效果

代码默认 [每批 128 个、每链每轮 100_GB](../../src/gc_worker/service/GcWorkerConfig.h#L187)。[时间窗口](../../src/gc_worker/service/GcWorkerConfig.h#L51)默认按主机本地时间从零点到 7 点前放大两倍，残片处理也用这个批大小。[示例配置](../../deploy/demo/kvcache/gc_worker_main.toml#L8)则把每批设成 16，关闭窗口，列举和 GC 页大小均为 65536。复现实验先记录运行配置。

假设显式开启 [delete boost](../../src/gc_worker/service/GcChainProcessor.cc#L105)，候选总字节是基础单轮上限的 1.5 倍。使用默认倍率且落在上述窗口内时，批大小从 128 到 256 再到 384，并发批数可达 4，单轮额度另乘 2。基础额度为零表示无限，此时不会触发 boost。[派发循环](../../src/gc_worker/service/GcChainProcessor.cc#L929)在同一波已有批次时用已删、在途和待发字节做预判，每波首批允许越过额度保证进度。中途关闭淘汰还可能送出已经积累的尾批。因此这个额度不能当作严格限流器。

监控时按以下口径交叉核实。

- [变更日志](../../src/gc_worker/service/GcChainProcessor.cc#L805)在标成候选时就能生成淘汰事件。实际成功需看[逐项删除结果](../../src/gc_worker/service/GcChainProcessor.cc#L1073)和 `GC_DELETE`。跳过数既可能来自并发冲突，也可能来自其他错误。
- [最终表统计](../../src/gc_worker/service/GcChainProcessor.cc#L986)重算保留对象数、大小与访问时间范围，热点和复用分布仍描述淘汰前的样本。扫描进行中还会暂时继承上轮字段，比较时同时记录阶段与扫描开始时间。
- [条目容器](../../src/gc_worker/service/GcWorkerTypes.h#L113)用约 1 MiB 的分块保存整条链的清单。减小分页能降低单次回复大小，却无法消除整链常驻开销。若内存峰值仍高，分开改变单页数量和同时处理的链数，记录 RSS、列举时间、合并时间、淘汰时间及前台读 P99。排序开销随单链条目数按 `O(n log n)` 增长，规则遍历最坏还要检查每个条目与每条适用规则。

在已配置的测试构建目录中，可分别验证规则、时间边界和带存储的并发行为。

```bash
cmake --build build/dev --target test_gc_worker test_kvcache_client -j 4
./build/dev/tests/test_gc_worker --gtest_filter='GcStateExpiry.*:GcAccessStats.*:GcUnknownTableRules.*:DeleteBoostPlan.*:DeleteBatchWindowPlan.*'
./build/dev/tests/test_kvcache_client --gtest_filter='KvCacheClientTest.RemoveConditional*:KvCacheGCTest.ScanAndGC_*'
```

先看[有效期恰好到界](../../tests/gc_worker/TestGcStateExpiry.cc#L157)、[合并后 STATE 复用](../../tests/gc_worker/TestGcAccessStats.cc#L115)、[未知表共享预算](../../tests/gc_worker/TestGcUnknownTableRules.cc#L57)和[积压放大](../../tests/gc_worker/TestGcChainProcessor.cc#L1474)。再对照[读取更新后删除失败](../../tests/kvcache/TestKvCacheClient.cc#L1248)及[写者宽限期两侧](../../tests/kvcache/TestKvCacheClient.cc#L3569)的断言。需要端到端检验时，另看[零水位集成用例](../../tests/gc_worker/TestGcWorkerIntegration.cc#L111)，仅在测试夹具内验证清空行为。
