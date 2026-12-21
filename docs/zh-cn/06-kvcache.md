# 06 推理 KVCache 如何直接读写 Chunk

[返回导读](README.md) · [GC 与淘汰](24-kvcache-gc.md) · [编解码](25-ec-codec.md)

一次推理可能复用很长的前缀。假设应用需要顺序连续的 A、B、C 三块缓存，只有 A 和 C 存在。存储按块算命中率为 2/3，应用若只能使用最长连续前缀，这次就只能复用 A。一块缓存丢失的影响可以超过它自身的容量，这解释了为什么可以重新计算的 KVCache 仍值得做冗余，也解释了为何单看存储命中率不足以评估推理收益。

[仓库论文第 10–11 页](../3fs_paper.pdf#page=10)举例说明如何按 token 前缀和缓存类型切块，集群使用 10+2、4+2 等编码。图 7 的读延迟口径是获取一次 LLM 请求所需的全部 KVCache。[上游公布的 14.7 ms 中位数](../../README.md#2-kvcache)来自 300 节点专用集群，既不能当单个分片的 RPC 耗时，也不能当本机测试基线。下面区分论文的部署经验、仓库的默认值和单机示例的配置。

## 1. 谁负责什么

```text
应用定义前缀、缓存类型、父子关系及缺失后的重算策略
    ↓ 阻塞的批量 check / read / write / remove
KvCacheLibTable ── 持有客户端与表名
    ↓ 调度到 executor，调用线程等待结果
KvCacheClient ──── 解析表与路由，定位 CR 链，选择 CR 或 EC，处理版本与重试
    ↓ StorageClientTxn
storage ────────── 保存 Meta、Data、GC 记录以及分片

mgmtd ──────────── 配置、会话与路由
gc_worker ──────── 清理残留记录，按策略淘汰
```

[启动入口](../../src/client/kvcache/KvCacheClient.cc#L119)直接构造 `StorageClientTxn`。每个缓存块无需经过 FUSE、路径解析和 inode 操作，仍然需要管理服务的配置与路由。这里的 MetaChunk 是存储链上的一个 chunk。下文的“元数据缺失”要先查对应 CR 链上的对象，不能直接推断文件元数据服务异常。

[SDK 生命周期](../../src/client/kvcache/lib/KvCacheLib.h#L213)中，进程先调用 `init()`，再由 `createFromMgmtd` 读取 launcher。临时客户端取标签和配置后停止，长期客户端据此启动，后续配置搭会话续约下发。顶层 `client` 管理 mgmtd 通信，数据 IO 的网络参数在 `storage.net_client`。旧的单文件 `create` 接口用于调试。

[表句柄](../../src/client/kvcache/lib/KvCacheLib.h#L273)持有客户端和表名，每次 IO 解析当时生效的表配置。配置版本得到确认时，若路由尚未包含新 EC 表，[重建表快照](../../src/client/kvcache/KvCacheClient.cc#L134)仍可能失败并保留旧快照。因此先建链与映射，等客户端看到路由，再发布表配置。验收同时检查会话版本、`open_table` 和抽样读写。表快照失败要修复依赖并触发新的有效配置更新，具体见[配置发布说明](../../src/client/kvcache/lib/README.md#L227)。关闭前先停止提交并等所有表的 IO 返回，再调用 `shutdown()`。

## 2. 从一棵前缀树算到一条链

[键校验与物理键编码](../../src/client/kvcache/KvCacheKey.h#L51)规定 `key` 与 `root` 均非空，根节点 `depth=0` 且 `key=root`。表名为 1 到 16 字节，不能含冒号。用户侧可以提供变长二进制键。物理键由表名、冒号、逻辑键组成，前置[类型字节](../../src/client/kvcache/KvCacheBlobMeta.h#L40)区分 Data、Meta、GC、EC 分片（`0x10` 至 `0x13`）。例如 `bench_demo` 表的逻辑键 `A` 的 Meta ID 是一个 `0x11` 字节接上 `bench_demo:A`。这里说的是客户端构造的 ChunkId，底层磁盘索引还有自己的编码。

应用必须把影响复用正确性的模型版本、缓存类型等纳入表或键设计，不能假设 `root`、`depth` 自然构成额外的物理键后缀。它们参与哪些定位步骤取决于 [mapper](../../src/client/kvcache/KvCacheClient.cc#L89)。例如 `file_layout_v1` 按根选分区，再按深度轮转。示例采用的 `hash_v3` 则按根选分区、按键选区内位置。表级默认是 [hash_v1](../../src/client/kvcache/KvCacheClient.h#L933)。

[HashV3ChainMapper](../../src/client/kvcache/KvCacheChainMapping.h#L241) 值得单独推一遍。设链表有 `T` 条链，`P = chains_per_tree`，要求 T 能被 P 整除。加上表名前缀后，root 负责选择分区，key 负责选择分区内的位置。

```text
partition = hash(physicalRoot, seed=0) % (T / P)
offset    = hash(physicalKey,  seed=1) % P
chainId   = chains[partition × P + offset]
```

为什么需要两个 seed？[分布测试](../../tests/kvcache/TestKvCacheChainMapping.cc#L640)给出 T=750、P=75。对根节点，V2 两次哈希用了相同输入和 seed。若分区号是 3，则哈希值模 10 为 3，其模 75 的结果必定模 5 也为 3。该分区的 75 个位置只有 15 个可能接到根节点。V3 用两个 seed 解除了这个约束。这个结论只针对这里的根节点落点，不能推出其他深度的键也只用 20% 的容量。已写入数据的表要保留原布局，直接改 mapper、链表或 P 可能使原键不可达。

## 3. SDK 调用的四个容易漏掉的条件

| 条件 | 实现和使用建议 |
| --- | --- |
| 同步边界 | [read 与 write 的封装](../../src/client/kvcache/lib/KvCacheLib.cc#L852)使用 `scheduleOn(...).start().get()`，调用线程等整批返回。每个键有独立结果，应逐项检查。一次 batch 不提供跨键原子提交 |
| 缓冲区 | 启动时注册大块内存，用 `sub_slice` 划分互不重叠的并发区域并保持底层存储有效。EC 读写都按 `ceil(L / k) × (k + m)` 预留，逻辑长度仍填 L。2+1、128 KiB 需要 192 KiB，可写尾部会被编码器用作校验片。见[写编码](../../src/client/kvcache/KvCacheWrite.cc#L1027)和[读检查](../../src/client/kvcache/KvCacheRead.cc#L727) |
| NUMA | 启用 NUMA 执行器时，[批次校验](../../src/client/kvcache/lib/KvCacheLib.cc#L211)要求同一批有缓冲区的请求属于同一个有效、活跃的节点。`-1` 在这种模式下也会被拒绝。无缓冲区项免检。应用可以按 NUMA 节点组批 |
| 长度和超时 | [真实读请求转换](../../src/client/kvcache/lib/Conv.h#L36)从元数据取长度，`ReadRequest.dataLength` 不提供截断保护。内存实现把它当复制上限。超时单位为微秒，0 用默认策略，正数会[限制多层重试预算](../../src/client/kvcache/KvCacheClient.cc#L50)，不能据此保证包括线程排队在内的调用墙钟耗时 |

## 4. 写入期间，为什么同一个键会短暂消失

[write](../../src/client/kvcache/KvCacheWrite.cc#L100)为每个 Blob 生成独立的写上下文。同一次调用的事务重试复用 ETag、偏移种子和已选 EC 组。响应丢失后，若读回相同 ETag，还需长度和校验值一致才认作成功。应用重新调用一次 `write` 会分配新身份，不能把这一层也当成相同事务。

[writeImpl](../../src/client/kvcache/KvCacheWrite.cc#L154)先读 Meta 和 GC 做判断。默认阈值为 [64 KiB](../../src/client/kvcache/KvCacheClient.h#L1105)。零长度永远走 CR，小于阈值的正长度也走 CR，恰好达到阈值即进 EC 分支。这里的 `direct_write_ec_threshold` 与通用 Blob 的开关、阈值各自独立。

- **CR 写入**　[writeCR](../../src/client/kvcache/KvCacheWrite.cc#L299) 把数据写入和 Meta 条件更新放在同一批。若长度为零则移除旧 Data，只留 Meta。因此读成功且长度为 0 是有效命中。键不存在时，底层返回空可选值，由[公共 SDK](../../src/client/kvcache/lib/KvCacheLib.cc#L869)转换成每项的 `kChunkNotFound`。若旧值为 EC，还要记录待清理的旧片。
- **EC 覆盖**　[写入准备](../../src/client/kvcache/KvCacheWrite.cc#L542)先解析组和检查链。不可用片数超过 `max_tolerated_failures`（默认 0）会报错。接下来[第一批更新](../../src/client/kvcache/KvCacheWrite.cc#L588)删除旧 Meta、必要时删除旧 Data，同时创建或按标签更新 GC 记录。此时读者找不到 Meta，可以读到 miss。然后客户端编码并逐链按期望标签写片，最后[提交批次](../../src/client/kvcache/KvCacheWrite.cc#L680)新建 Meta 并按 `gcEtag` 删除或改写 GC 记录。有旧片待清理时，已提交的 Meta 可以和清理记录共存。

<a name="fig-06"></a>

**图 06　覆盖期间的两次提交与读者可见性** · [图索引](README.md#按图阅读)

```text
                 t1                               t2        time -->
                 remove Meta                      create Meta
                 |                                |
                 v                                v
Meta     v1 -----+----------- absent -------------+------ v2
                 |                                |
writer           |  encode --> fragments written  |
                 |                                |
GC               +--------- in progress ----------+-- remove or retain
                 |                                |
check    hit v1  |  miss                 miss     |  hit v2
```

假设单个写者顺利完成覆盖，读者按图中时刻查询 Meta。即使所有分片都已写完，只要第二次 `multiUpdate` 还没发布新 Meta，普通读也会在[检查 Meta](../../src/client/kvcache/KvCacheRead.cc#L334)时返回缺失。若仍需清理旧片，提交时会[保留剩余清理记录](../../src/client/kvcache/KvCacheWrite.cc#L705)。

对照[第 05 章](05-erasure-coding.md)的通用 Blob 后台转换，那里直到发布才删除旧 D。这里缓存覆盖允许有一段不可见时间。若应用把缓存当作唯一数据源，单次 `check` 成功无法保证下次读取也命中。

**两个写者竞争。** 已经提交的键默认有 30 秒覆盖保护，过早覆盖返回 `kBlobAlreadyExists`。另一个写者仍在写片时，若新写完全覆盖原来的分片链，可使用 30 秒的 `overwrite_in_progress_after`。若无法完全覆盖，或用 CR 接管 EC，默认要等 `preempt_inprogress_write_after=300s`，过早接管会遇到 `kWriteConflict`。原写者可能在清理之后才写完其他链，留下失去 GC 引用的孤片。由此能理解[逐链覆盖判断](../../src/client/kvcache/KvCacheWrite.cc#L566)和[两套保护窗口](../../src/client/kvcache/KvCacheClient.h#L1113)存在的原因。

**如何改变 EC 落点。** [隐式组与显式组](../../src/client/kvcache/KvCacheClient.cc#L246)分别从全局映射推导或由 Meta 的 `ec_groups` 记录。[按 root 和 key 两级筛选](../../src/client/kvcache/KvCacheChainMapping.h#L60)允许对一部分新写使用显式组。配置 `ec_spread_factor > 1` 时，可在一组相邻分区内对键重新分散，同时保留分区内组偏移。[现有数据兼容测试](../../tests/kvcache/TestKvCacheClient.cc#L4329)检查调整新写后旧对象能否读取。回滚开关有特殊语义，`per_blob_ec_rollback` 会将显式组对象[视为缺失](../../src/client/kvcache/KvCacheRead.cc#L344)，需预估重算负载。

## 5. 读路径如何选择少读一轮还是多读一片

`check` 是读取 Meta 的操作，默认可走[批量快速路径](../../src/client/kvcache/KvCacheCheck.cc#L197)。普通 `read` 从 Meta 判断长度、存储类型和校验值。[访问时间标记](../../src/client/kvcache/KvCacheRead.cc#L239)区分完整读取的主时间戳与仅检查的次时间戳。离线回放若不希望改变访问热度，可用 `ReadOptions::withoutTouch`，但它的语义仅限于访问统计，不能保证关闭全部修复写入。

**CR 小值。** 默认 `read_cr_buffer_size=0`，先取 Meta 再读 Data。[单机示例](../../deploy/demo/kvcache/kvcache.toml#L16)设置为 4 KiB，并关闭 `read_update_all_replicas_access_ts`。满足[探测条件](../../src/client/kvcache/KvCacheRead.cc#L307)后，客户端可同时探测 Meta 和 Data。若实际长度 3 KiB，一轮可能取齐。若实际长度 12 KiB，仍需重读完整值。只调大探测长度而保留全副本时间戳更新路径，可能完全没有触发探测。若分两次读取，第二轮通常只取 Data。发现数据缺失或标签不符时才[再读一次 Meta](../../src/client/kvcache/KvCacheRead.cc#L460)，用它来区分并发更新与数据异常。

**EC 大值。** [readEC](../../src/client/kvcache/KvCacheRead.cc#L746)默认倾向 k 个数据片，`ec_read_extra_fragments` 默认为 0。读 128 KiB 的 2+1 时，额外读一片会把正常分片请求量从 128 KiB 提至 192 KiB，换取一片异常时少走一次补读的机会。`ReadQuorum` 达到 k 个标签匹配的成功结果后可停止对剩余项重试，不能据此推断所有在途 IO 都被取消。

| 2+1 的读取结果 | 客户端动作 |
| --- | --- |
| 两个数据片可用且标签一致 | 直接复原数据并按配置校验 |
| 数据片 0 缺失，数据片 1 和校验片有效 | 解码恢复数据，有条件地尝试写回缺失片 |
| 一片缺失，另一片超时，仅一片匹配 | 补读后若仍是这种状态，返回可重试错误。超时只能说明结果未知 |
| 两片确定缺失或标签不匹配 | 确定坏片数超过 m，尝试清理并返回 `kECBlobUnrecoverable` |

表中假设已进入分片 IO。路由阶段若可用链少于 k 条，选片就可能失败。[补读流程](../../src/client/kvcache/KvCacheRead.cc#L878)保留已明确的结果，仅补读未读或临时失败的片。[读修复](../../src/client/kvcache/KvCacheRead.cc#L1009)在本次读协程内等待，受概率、写带宽和剩余时间限制。默认跳过门槛为 500 ms，显式传入 100,000 微秒的短超时时，即使数据恢复成功也会跳过这次写回。真正[执行修复](../../src/client/kvcache/KvCacheReconstruct.cc#L65)前会再读 Meta 检查版本，缺片只允许新建，旧片按实际标签条件更新。

<a name="flow-06"></a>

### 同一个 B 块，先来的读者能解出旧值，后来的却报告缺失

沿用开头的 A、B、C。设两个读者 R1、R2 分别发起一次批量读，写者 W 在这期间对同一模型、同一键做覆盖，已经满足覆盖保护期要求。B 的新旧两代都用 2+1，假设它们选到相同的三条 EC 链和相同的片序。只给出一种可能的交错，图中的 `e1`、`e2` 分别代表旧、新两代标签。

**全景图 06　读取遇上覆盖，如何补回旧值又避免旧片覆盖新片** · [放大查看](figures/06.svg) · [全景索引](README.md#跨组件图解)

```text
┌─────────────────────────────── 推理进程，应用只复用连续前缀 A → B → C ───────────────────────────────┐
│ 读者 R1 等待整批 read 返回，A 和 C 已取齐。下面放大仍在途的 B，长度 128 KiB，编码 2+1。              │
└─────────────────┬────────────────────────────────────────────────────────────────────────────────────┘
                  ▼
┌────────── R1 的 KvCacheClient ───────────┐                  ┌────────── Storage 上的 CR 链 ──────────┐
│ 1 hash_v3 先按 root 选分区               │                  │ Meta 和 GC 记录同链，键的类型字节不同  │
│   再按 key 选链，定位 bench_demo:B       │──── 读 Meta ────►│ 0x11  Meta(B) → EC，128 KiB，标签 e1   │
│   readImpl 取得长度、组和期望标签 e1     │◄───── 快照 ──────│ 0x12  初始无 GC 记录                   │
│         │                                │                  ├───────────── 写者 W 介入 ──────────────┤
│         │  存下 e1，继续按旧组读         │                  │ 2 第一批 multiUpdate 提交              │
│         │                                │                  │   删除 Meta(e1)，登记在写的 e2         │
│         │                                │                  │   ┌─ R2 现在查 Meta                    │
│         │                                │                  │   └─► 缺失，直接结束 B 的读取          │
│         ▼                                │                  └────────────────────────────────────────┘
│ 3 readEC  按组内片号切缓冲区             │                   W 把 e2 写到原 D0 所在链，另两片尚未换代
│   ┌──────────┬──────────┬──────────┐     │                  ┌──────── Storage 上的三条 EC 链 ────────┐
│   │ D0 64 KiB│ D1 64 KiB│ P0 64 KiB│     │                  │ 相同的分片键 0x13 + bench_demo:B       │
│   └──────────┴──────────┴──────────┘     │                  │                                        │
│   首轮按数据片优先，未额外取校验片       │─ 并行读 D0、D1 ─►│ D0(e2)        D1(e1)        P0(e1)     │
│   D0 已换代，D1 保留，只有一片有效       │◄─── 两片结果 ────│   │             │             │        │
│         │                                │                  │   └─ 已变化     └─ 仍匹配     │        │
│         ▼                                │                  │                               │        │
│ 4 readECWithFullScan 仍需一片            │──── 只补 P0 ────►│                               ▼        │
│   D1(e1) + P0(e1) ──► 解出 D0(e1)        │◄──── P0(e1) ─────│ 返回旧代校验片                         │
│         │                                │                  └────────────────────────────────────────┘
│         ▼                                │
│   数据校验通过，R1 已有完整的旧 B        │                  ┌───────────── 回到原 CR 链 ─────────────┐
│         │                                │                  │ 5 此刻可能是以下两种状态               │
│         ▼                                │                  │   ├─ W 还在写，Meta 缺失               │
│ 5 允许读修复，写回之前重查 Meta          │──── 核对 e1 ────►│   └─ W 已发布，Meta 为 e2              │
│   放弃修复，不回写 D0                    │◄─── 均不匹配 ────│                                        │
│         │                                │                  └────────────────────────────────────────┘
│         ▼                                │                             单独看第二位读者 R2
│   返回 B(e1) 的 128 KiB，整批结束        │                            B 返回 kChunkNotFound
└──────────────────────────────────────────┘                       A 与 C 都命中，连续前缀仍只到 A
```

**1、2 从哪一步开始分流。** 物理键由表名和逻辑键构成，`hash_v3` 决定先去哪个 CR 链查 Meta。R1 看见 e1，已取得[解析 EC 组](../../src/client/kvcache/KvCacheRead.cc#L722)所需的信息。W [第一批提交](../../src/client/kvcache/KvCacheWrite.cc#L625)后，R2 看不见 Meta，即使当时三个旧片都在，仍按[缺失](../../src/client/kvcache/KvCacheRead.cc#L334)返回。图中省略可选的 CR 小值探测。右列的 GC 记录与 Meta 存在同一条 CR 链上，读路径无需查它来猜测写者进度。

**3、4 只让一个位置先换代。** W 向各链[批量发写](../../src/client/kvcache/KvCacheWrite.cc#L793)，这里按落地先后画，没要求写者串行发送。R1 收到 D0 的 RPC 成功，标签却是 e2。[分类器](../../src/client/kvcache/KvCacheRead.cc#L30)把它判为明确不匹配。此时 R1 有两片字节，却只凑到一个可用输入。[补读](../../src/client/kvcache/KvCacheRead.cc#L906)保留这个判断，只向尚未读过的 P0 发请求。P0 若仍是 e1，解码器把恢复结果[写回本地缓冲区的 D0 槽](../../src/client/kvcache/KvCacheRead.cc#L135)。三次各请求 64 KiB，应用只收到 128 KiB。若 P0 也变成 e2，两个确定不匹配已超出容错能力，清理旧版本时仍要[按 e1 条件删除 Meta 并登记 GC](../../src/client/kvcache/KvCacheRead.cc#L1090)，不能删掉 W 新发布的入口。

**5 本地恢复后为什么再去一次 CR。** 假设概率、带宽和剩余时间都允许修复。若只按“刚读到的 D0 标签为 e2”发条件写，反而可能把新片改回旧代。[重查 Meta](../../src/client/kvcache/KvCacheReconstruct.cc#L64)先拦下这类请求。即便复查通过，还得[逐片检查写入条件](../../src/client/kvcache/KvCacheReconstruct.cc#L135)。一般情况下应分别追踪 Meta 的标签和 EC 组的标签，本例取二者相同。

**看首个 token 前究竟等了什么。** R1 的[调用线程](../../src/client/kvcache/lib/KvCacheLib.cc#L858)等到了补读、解码和修复前的复查，R2 反而可能先结束存储调用，却因前缀断在 B 而需要更多计算。图中 R1 已在[复查前增加修复计数](../../src/client/kvcache/KvCacheRead.cc#L1042)，最终没有写出任何片。排查时按请求分别记录存储返回时间、可复用的连续 token 数和重算耗时，仅看命中率或修复计数无法判断谁更早生成首个 token。

## 6. GC 清理残片和淘汰活数据有什么区别

[GcChainProcessor](../../src/gc_worker/service/GcChainProcessor.cc#L246) 从 head 列出 Blob，扫描残余 GC 记录，再合并其他服务中副本的访问时间，最后决定是否按规则淘汰。[示例配置](../../deploy/demo/kvcache/gc_worker_main.toml#L8)是 `enable_gc=true`、`enable_evict=false`，仍会清理残片，容量淘汰则关闭。

1. [处理残留写入](../../src/client/kvcache/KvCacheGC.cc#L287)时，疑似活跃的写者先享有默认 300 秒保护期。过期后按标签把写入记录改为可清理状态，原写者无法凭旧标签提交。若删片时发现标签不符，[二次检查](../../src/client/kvcache/KvCacheGC.cc#L125)会核对 GC 所有权，以及当前 Meta 和在途写者仍引用的标签，避免误删新片。
2. [容量淘汰](../../src/gc_worker/service/GcChainProcessor.cc#L683)可组合水位、表级预算、空闲条件和热点规则。删除时附带 Meta 的 ETag 和[本轮扫描开始时的访问时间上界](../../src/gc_worker/service/GcChainProcessor.cc#L1043)。若记录的访问时间已经超过上界，旧扫描结果无法删除刚被访问的对象。论文展示的是生产环境观测到的保留时长下界，不宜据此承诺固定 TTL。

## 7. 三层验证

先从仓库根目录使用已启用测试的构建。第一组检查 SDK 参数和返回值，第二组检查路由分布，均不能替代真实 RDMA 路径。

```bash
cmake --build build/dev --target test_kvcache_lib_inmemory test_kvcache_client -j 4
./build/dev/tests/test_kvcache_lib_inmemory --gtest_filter='KvCacheLibInMemoryTest.*'
./build/dev/tests/test_kvcache_client --gtest_filter='HashV3ChainMapperPinTest.*'
```

第三层按[上游单机示例](../../deploy/demo/kvcache/README.md#L152)准备隔离环境，在示例临时目录中执行。为每轮生成新前缀，避免命中旧值覆盖保护。以下给出实验设计和预期，本文未运行集群测试。

```bash
run_id=$(date +%s)
for size in 4KB 64KB 128KB; do
    args=(--table bench_demo --prefix "study-$run_id-$size" --bs "$size" --trees 32)
    admin_cli --cfg admin_cli.toml -- kvcache-bench "${args[@]}" --rw write
    admin_cli --cfg admin_cli.toml -- kvcache-bench "${args[@]}" --rw read --verify
done
```

预期每组 32 项，验证读的 `not_found` 和 `errors` 均为 0。4 KiB 走 CR，64 KiB 和 128 KiB 走 EC。注意 [kvcache-bench 用的是 CLI 本地配置](../../src/client/cli/admin/KvCacheBench.cc#L426)，并未经过 SDK 的远端配置加载。还要单独对 SDK 做相同的表名、键和长度验证。

对比时按同一表、操作和时间窗口汇总[客户端指标](../../src/client/kvcache/Metrics.cc#L11)。`num_ops` 计批次，`num_blobs` 计键，`num_txn_retries` 计重试。比较 `num_read_ec_full_scan / num_read_ec` 可观察 EC 读进入补读的比例，再结合 `num_ec_decoded` 与 `num_reconstruct_skipped_deadline` 判断数据恢复和修复写回之间的差异。故障测试可继续看[缺片读修复](../../tests/kvcache/TestKvCacheClient.cc#L2378)和[并发访问使条件删除失败](../../tests/kvcache/TestKvCacheClient.cc#L1248)。
