# 05 纠删码如何从副本切换到分片，又如何修复坏盘

[返回导读](README.md) · [ISA-L 与片布局](25-ec-codec.md) · [Blob 目录](23-blobdir.md)

假设有一块 8 MiB 的训练数据已经以双副本存储。把它转成 4+2 纠删码（EC）后，理想数据占用从 16 MiB 降到 12 MiB。转换期间，读者究竟应该信哪一份？如果只写完五片就掉电，谁知道还有垃圾要收？如果写完六片之前，用户改动了其中 4 KiB，后台任务能否覆盖新写入？这三个问题分别决定了读入口、清理记录和提交条件。

本章跟踪通用 Blob 客户端。它把入口信息保留在链式复制（CR）一侧，按需把大块数据移到 EC 链。普通 `StorageClient` 的默认实现是 `RPC`，要进入这里的逻辑需走 `Blob` 实现和对应的 Blob ID。KVCache 有独立的元数据、写协议和读修复逻辑，见[第 06 章](06-kvcache.md)。从[客户端工厂](../../src/client/storage/StorageClient.cc#L28)、[默认实现](../../src/client/storage/StorageClient.h#L945)和 [Blob ID 前缀](../../src/client/storage/blob/Blob.h#L27)可以核实适用范围。

## 1. 先找组，再找分片

[CrEcMappingInfo](../../src/fbs/mgmtd/CrEcMappingInfo.h#L8) 绑定两张带版本的链表、CR 分组大小和编码参数。令每组有 `c` 条 CR 链，编码有 `k` 个数据片、`m` 个校验片。对 CR 链在表中的零基下标 `i`，组号为 `floor(i / c)`，对应的 EC 连续区间从 `floor(i / c) × (k + m)` 开始。链 ID 可以不连续，不能拿 ID 直接作除法。

例如 CR 表为 `[11, 23, 31, 47, 59, 61, 73, 83]`，EC 表为 `[101, 103, 105, 107, 109, 111]`，取 `c=4`、`k=2`、`m=1`。链 61 在下标 5，属于组 1，候选 EC 链是 107、109、111。这里的 4 决定哪些 CR 链共享同一组 EC 链，与每条 CR 链有几个副本是两个独立维度。

<a name="fig-05"></a>

**图 05　从 CR 链 61 找到三条候选 EC 链** · [图索引](README.md#按图阅读)

```text
                      group 0                    group 1
              +---------------------+    +---------------------+
CR index      |  0    1    2    3   |    |  4    5    6    7   |
CR chain ID   | 11   23   31   47   |    | 59  [61]  73   83   |
              +----------+----------+    +----------+----------+
                         |                          |
                     start = 0                  start = 3
                         |                          |
                         v                          v
              +---------------------+    +---------------------+
EC index      |   0      1      2   |    |   3      4      5   |
EC chain ID   |  101    103    105  |    |  107    109    111  |
              +---------------------+    +---------------------+
```

沿右侧往下看，链 59 与链 61 的[组号及起点](../../src/client/storage/blob/StorageClientBlobImpl.h#L1531)相同。图中按表序列出候选链，要确定哪条链存校验片，还得用该对象的 [`shuffleSeed` 还原片序](../../src/client/storage/blob/Blob.h#L97)。

[新增映射检查](../../src/mgmtd/ops/AddCrEcMappingOperation.cc#L60)要求两表均可整分、组数相等，并检查 EC 链的 target 数为 1、与既有映射的冲突等。[更新映射](../../src/mgmtd/ops/UpdateCrEcMappingOperation.cc#L71)要求两边扩容，旧表的顺序作为前缀保留。只要换掉一项链顺序，同样的组号就可能指向另一组物理数据。再看 [BlobMeta 和 getECChains](../../src/client/storage/blob/Blob.h#L69)，编码后还会留下表 ID、版本、起点和 `shuffleSeed`，实际片序要按该种子还原。默认启用的[轮转优化](../../src/client/storage/StorageClient.h#L987)为支持的组大小选取能用循环移位复现的排列，各链分摊校验流量，排列组合的丰富度则低于全随机打散。

## 2. 数据占用怎么算

对 [ISA-L 编码路径](../../src/erasure_coding/IsalErasureCodeHelper.h#L88)，片长 `F = ceil(L / k)`。在[编码函数](../../src/client/storage/blob/ECEncode.cc#L11)中，前 `k × F` 字节分成数据片，尾巴补零，校验片由编码器写入另外的 `m × F` 字节，每片独立计算校验值。通用 Blob 也支持[交给 liberasurecode 编码](../../src/client/storage/blob/Encode.cc#L135)，具体对齐按对应实现核对。

| 场景 | 逻辑长度 | 数据片与校验片 | 分片净字节 | 解读 |
| --- | ---: | --- | ---: | --- |
| 4+2 | 8 MiB | 6 × 2 MiB | 12 MiB | 相对双副本节约 25%，相对三副本节约 50% |
| 2+1 | 128 KiB | 3 × 64 KiB | 192 KiB | 适合沿着单机示例核算 |
| 2+1 | 65,537 B | 3 × 32,769 B | 98,307 B | 用整数截断 `L × 3 / 2` 会少算 2 B |

该表只计净分片，未含 CR 入口、清理记录、磁盘分配粒度、重试与备盘预留。双副本 8 MiB 转 4+2，在旧数据尚未删除时两份表示可同时占 28 MiB。容量紧张时先算转换峰值与并发，避免用稳态节省量决定还能发多少任务。容错方面，能拿到元数据且有足够同版本有效片是恢复前提。把同组所有 target 都建在一台机器上，单机故障就能同时带走整组。

## 3. 两条写入口，共用一个发布协议

[仓库论文第 7 页](../3fs_paper.pdf#page=7)用 512 KiB、8+2、30 分钟未覆盖举例，说明把较冷的整块数据转成 EC 的思路。这组数字用于介绍部署策略。阅读当前代码时，先分别检查客户端直写条件、worker 的映射白名单与扫描阈值，不能据论文推断所有满块都会自动转码。

**前台直接编码。** [writeImpl](../../src/client/storage/blob/BatchWrite.cc#L122)只给非 `FailIfExists`、偏移为 0 且长度等于 `chunkSize` 的整块写机会。还要开启 `direct_write_ec` 并达到阈值。注意[源码原拼写](../../src/client/storage/StorageClient.h#L979)为 `direct_wirte_ec_threshould`，默认 8 MiB，开关默认关闭。进入后再检查映射、片长条件和各链可用性，任一不合适即可走 CR。创建操作需要同时确认旧 CR 数据与 EC 元数据均不存在，故保留 CR 创建路径。

**后台转换。** [EcScan](../../src/ec_worker/service/EcWorkerOperatorImpl.cc#L502)扫描符合条件的 CR 数据，经过 [EcTask::run](../../src/ec_worker/background/EcTask.cc#L23) 从池中拿 RDMA 缓冲区，调用 `batchEncode`。[encodeImpl](../../src/client/storage/blob/Encode.cc#L535)读取 CR 数据和清理记录，校验是否读全，若已无数据则无事可做。两条路径随后都能进入 `encodeWrite`。直接整块写允许替换旧内容，后台转换只能发布自己读到的那个版本。

理解提交的最小状态机如下。D、M、G 都在同一条 CR 链上，分别代表 DataChunk、MetaChunk 和 GcChunk，F 是其他链上的 ECFragmentChunk。图以后台转换成功为例。

```text
CR 链                 EC 链                     读入口
D(v1)                 空                        D(v1)
D(v1) + G(t)          空                        D(v1)
D(v1) + G(t)          F(t) 部分写完             D(v1)
D(v1) + G(t)          F(t) 全部写完             D(v1)
M(t)                  F(t) 全部写完             按 M(t) 定位并校验 F(t)
```

1. [encodeStart](../../src/client/storage/blob/Encode.cc#L197) 先处理遗留 G，随后在 CR 上用同一批更新检查 M 不存在并写入 G。G 保存未来需要清理的片位置和标签，表中 `t` 简写本轮编码身份，实际代码还为 G 维护独立的 `gcEtag`。
2. [prepareFragments](../../src/client/storage/blob/Encode.cc#L235) 优先借用缓冲区尾部放校验片，空间不足时从 DMA 池取。数据片校验值按顺序组合，与补零后的原数据校验值比对，可发现计算过程中缓冲区被改写。检验失败时不能改走 CR 掩盖损坏。
3. [写分片与发布](../../src/client/storage/blob/Encode.cc#L481)之间有明确界线。开始写片后，失败进入中断或重试流程。所有片完成后，同一条 CR 链的一次 `multiUpdate` 删除 D、以仅新增方式写 M、按标签删除 G。对后台任务，删除 D 要求标签仍匹配读出的版本。对没有先读 D 的直接整块覆盖，这个条件不同。
4. 若后台读出 D(v1) 后有人写入 D(v2)，删除旧版本的条件失效，发布批次失败，M 不能取代 v2。若只落了五片，读者仍走 D，G 给下一轮编码或后台 GC 留下清理依据。分片写入与 CR 批次之间没有跨链原子事务，协议把可见性收敛在 CR 侧。

<a name="flow-05"></a>

### 六片都写好了，为什么还可能读到双副本

在另一套 **4+2** 映射里再看 CR 链 61。假设后台选中了一个 8 MiB 的双副本 Blob，前台每次都从 2 MiB 边界前 4 KiB 开始读 8 KiB。把读者放在最左边，顺着中间两列的消息往下走，观察它在哪一行才需要向右侧的 EC 链发请求。A、B 是分别从主线岔出的两种失败情形。

**全景图 05　后台改写存储布局时，前台读写怎样决定去向** · [放大查看](figures/05.svg) · [全景索引](README.md#跨组件图解)

```text
┌ 前台 Blob 客户端 ─┐     ┌── CR 链 61，双副本 ───┐    ┌─── ec_worker + Blob ────┐    ┌─── EC 链组 ────┐
│ 1 跨界读 8 KiB    │     │ D(d1) = 8 MiB         │    │ EcScan 选中转换对象     │    │ 按片序列出     │
│   MultiReadIO     │────►│ 读 D 与 M 的同一快照  │    │      │                  │    │ 六条不同的链   │
│   直接取 D 的数据 │◄────│ 有 D，无 M            │    │      ▼                  │    │                │
└───────────────────┘     │                       │    │ EcTask 先借 RDMA 缓冲区 │    │ 每条链存一片   │
                          │ 读 D 全文和旧 G       │◄───│ 2 batchEncode           │    │ 片长 2 MiB     │
                          │ D(d1)，无旧 G         │───►│   encodeImpl 检查读全   │    └────────────────┘
                          ├────── 准备批次 ───────┤    │      │                  │
                          │ 检查 M 不存在         │◄───│   encodeStart           │
┌──── 此时再读 ─────┐     │ 记 G(g,e)，保留 D     │───►│      │ 成功后才编码     │
│   MultiReadIO     │────►│ 只看 D 和 M           │    │      ▼                  │
│   仍从 D 取数据   │◄────│ G 不参与选择          │    │ 3 prepareFragments      │    ┌─── 写入分片 ───┐
└───────────────────┘     │                       │    │   切数据、算校验片      │    │ FailIfExists   │
                          │ ┌─ 当前可见 ────┐     │    │   检查组合校验值        │    │ 标签均为 e     │
                          │ │ D(d1)         │     │    │      │                  │    │                │
                          │ └───────────────┘     │    │      ▼  batchUpdate     │    │                │
                          │    G(g,e) 追踪残片    │    │   ┌─ 数据片 F0 至 F3    │───►│ F0 F1 F2 F3    │
┌─ 可能的插入点 A ──┐     │                       │    │   └─ 校验片 F4 和 F5    │───►│ F4 F5          │
│   若写者抢先提交  │     │                       │    │   逐片检查状态和校验值  │◄───│ 各片分别应答   │
│   4 KiB 覆盖      │────►│ M 仍缺失则写 D(d2)    │    │      │ 全部成功         │    │ 仅落五片见 B   │
└───────────────────┘     │                       │    │      ▼                  │    └────────────────┘
                          ├────── 发布批次 ───────┤    │ 4 multiUpdate           │
                          │ 按 d1 删 D            │◄───│   一次请求，三个条件    │
                          │ 仅当 M 不存在建 M(e)  │    │      │                  │
                          │ 按 g 删 G             │    │      │                  │
┌─── 若发布成功 ────┐     │ 任一冲突则整批失败    │───►│   若 D 已变，见 A       │    ┌──── 发布后 ────┐
│ 5 再读同一区间    │────►│ 无 D，只有 M(e)       │    └─────────────────────────┘    │ F0 至 F5       │
│   由 M 还原片序   │◄────│ 表版本、起点、种子    │                                   │ 均可按 e 核对  │
└───────────────────┘     └───────────────────────┘                                   └────────────────┘
          │                                                                                    │
          └───────────────────── 直接请求 F0 末尾 4 KiB 与 F1 开头 4 KiB ─────────────────────►┤
          ◄──────────────────────── 两段回到客户端，核对 e 后交给应用 ─────────────────────────┘

┌────────────────────────────────── 两种未发布的终局，同一条清理路径 ──────────────────────────────────┐
│ A  前台先提交，发布失败   D(d2) + G(g,e) + 六片   ──┐                                                │
│ B  只写了五片就停机       D(d1) + G(g,e) + 五片   ──┴─► GcScan 达到清理条件                          │
│                                                       │                                              │
│    保留当前 D  ◄── 按新标签删 G  ◄── 按 e 清理分片◄───┘ startGC 将 g 改为新标签                      │
└──────────────────────────────────────────────────────────────────────────────────────────────────────┘
```

**1 和 5 读的是同一段字节。** 两次都从原 CR 链开始。[快速读](../../src/client/storage/blob/FastRead.cc#L355)把 D 的用户区间和内联 M 放进一个 `MultiReadIO`。在步骤 3 和 4 之间暂停后台任务，即使直接查看 EC 链已能找齐六片，这次读仍能在 CR 上结束。跨过发布点才需要从 M 还原片序，向两条链[分别取片内区间](../../src/client/storage/blob/FastRead.cc#L397)。因此读流量切到 EC 的时刻，可以比最后一片写成功更晚。

**2 和 3 之间为什么先多做一次 CR 请求。** [EcTask](../../src/ec_worker/background/EcTask.cc#L32)已经借到缓冲并交给 Blob 客户端。若有人先发布了 M，准备批次就能拒绝本轮转换，省下[借校验区、计算和校验](../../src/client/storage/blob/Encode.cc#L460)的开销。通过后才向六条链[分别做只允许新建的写](../../src/client/storage/blob/write.cc#L41)。图中将数据片和校验片分列，两类操作在同一次 `batchUpdate` 中提交，每片都要核对返回状态和校验值。

**4 的三个条件各拦一种竞争。** 删除 D 要求读出的标签仍是 `d1`，保护前台已确认的覆盖。创建 M 要求没有别的发布者占据入口。删除 G 则检查本轮是否仍有发布资格。这里 `G(g,e)` 的 `g` 是清理记录自身的标签，`e` 是待清分片的标签。两个字段[创建时可取同一个值](../../src/client/storage/blob/Blob.h#L281)。若清理者先[把 G 标为已开始并换掉 g](../../src/client/storage/blob/write.cc#L193)，暂停后恢复的编码者拿着旧 g 就无法发布，清理者仍能用 e 找到对应的片。

**区分 A 和 B。** A 中[前台覆盖](../../src/client/storage/blob/BatchWrite.cc#L299)先写出 d2，后台的[发布条件冲突](../../src/client/storage/blob/Encode.cc#L520)会增加 `blob_client.encode_interrput`（[源码拼写](../../src/client/storage/blob/Metrics.cc#L77)），本次后台调用[不要求自动重试这个冲突](../../src/client/storage/blob/Encode.cc#L582)。B 中进程在第五片落下后停止，根本没执行发布检查。两者都可能留下 G，仅凭这个计数无法发现 B。沿[后台清理](../../src/client/storage/blob/GC.cc#L47)继续核对，片标签不匹配时还要[回查当前 M 和 G](../../src/client/storage/blob/write.cc#L137)，避免删掉后来的分片。

## 4. 范围读、降级读和覆盖写

[batchRead](../../src/client/storage/blob/BatchRead.cc#L110) 默认先走[批量快速路径](../../src/client/storage/blob/FastRead.cc#L340)，用同一个 MultiReadIO 获得 D 与 M 的一致快照。存在 D 时可直接返回数据，存在 M 时先按逻辑长度裁剪，再按元数据定位 EC 链。若需要重建等复杂处理，可将已经读取的 M 传给[事务读路径](../../src/client/storage/blob/BatchRead.cc#L29)，避免重复探测。若元数据过时，片的 ETag 与预期不一致，[读路径](../../src/client/storage/blob/ECRead.cc#L559)会阻止将不同代的数据拼起来。

以 8 MiB、4+2 为例，读取 `[2 MiB - 4 KiB, 2 MiB + 4 KiB)`，[getECRanges](../../src/client/storage/blob/ECReadInternal.h#L125) 把它拆成数据片 0 的末尾和数据片 1 的开头。健康时只需这两段。如果片 0 对应链不可用，[降级规划](../../src/client/storage/blob/ECRead.cc#L55)会对待恢复范围按算法要求对齐，将已需要的健康片和不可用片集合交给 `fragmentsNeeded`，再合并各片区间。以常规 4+2 RS 为例，需要从四个可用片读出相应位置来补片 0 的尾部。片 1 开头仍要交给用户，单个参与重建的片可能要读两个不相邻的区间。若丢的是未用到的校验片，这次普通读无需解码。

片无法凑齐时这里返回 `kNotAvailable`。路由上可用、真正发出 IO 后才发现片缺失或过期，又是另一条错误路径。观察[重建开销埋点](../../src/client/storage/blob/ECRead.cc#L428)和 [指标名](../../src/client/storage/blob/Metrics.cc#L49)，区分 `blob_client.num_ec_reconstruct`、`blob_client.num_ec_cannot_reconstruct`、`blob_client.ec_reconstruct_read_overhead_bytes`。前两项是事件计数，第三项是分布，不能直接相减。

一个常被低估的成本是修改已有 EC Blob 的 4 KiB。[writeCRImpl](../../src/client/storage/blob/BatchWrite.cc#L369) 需要恢复其余内容，挖掉将覆盖的范围再合并新字节，随后 [writeCRAndRemoveEC](../../src/client/storage/blob/write.cc#L222) 整块写回 D、按原标签删 M、记录 G，再清理旧片。旧对象为 8 MiB 且覆盖位于其内部时，健康情况下保留的逻辑字节是 8 MiB 减 4 KiB，写回 D 却仍有 8 MiB。这里的 `write_ec_read_bytes` 直接记了旧 Blob 长度，不等同于实际网络字节。完整替换或 `PutChunk` 可以跳过旧值读取。频繁随机小改应同时测回迁 CR 的次数和重复转码量。

## 5. 后台转换与坏盘修复是两套调度

[EcWorkerOperatorImpl 构造函数](../../src/ec_worker/service/EcWorkerOperatorImpl.cc#L197)注册了 EcScan、ResyncScan、GcScan 和 ValidateBlob。下面的默认值来自 [EcWorkerConfig](../../src/ec_worker/service/EcWorkerConfig.h#L28)，实际部署还要核对运行配置。

| 现象 | 首先核对 | 继续跟踪 |
| --- | --- | --- |
| 创建映射后一直未转换 | `enable_scan=true` 之外，`convert_mapping_ids` 默认空，空列表不转任何映射 | [归属计算](../../src/ec_worker/service/EcWorkerOperatorImpl.cc#L349)按链和节点哈希选 owner，再匹配 worker 对应的 storage 节点 |
| 一部分链无任务 | 源链需要可用副本，目的组要通过整组可用性检查 | 默认扫描间隔 300 秒，有随机等待，`convert_older_than=1d`，最小 8 MiB，每链默认最多排 50 个任务 |
| 重启后重复扫描 | [转换进度](../../src/ec_worker/utils/EcScanTracker.h#L6)仅在内存中 | 与恢复协调器持久化剩余链的机制分开看 |
| 残留 G 暂未清理 | [GcScan](../../src/ec_worker/service/EcWorkerOperatorImpl.cc#L718) 区分已开始与未开始的清理 | 已开始的默认门槛为 10 分钟，未开始的为 3 小时，另有扫描周期和链可用性影响 |
| 某链很久没有完成全量检查 | 查 [ec_worker.validate.last_full_check_time](../../src/ec_worker/service/EcWorkerOperatorImpl.cc#L37) | 配合未验证数和失败数判断某页失败是否持续阻断完整覆盖 |

前台降级读拿到了正确数据，坏盘仍然缺片。[ResyncCoordinator::handle](../../src/ec_worker/background/ResyncCoordinator.cc#L138) 按链驱动另一套状态机。

- **NORMAL → NEED_RESYNC**　[检查函数](../../src/ec_worker/background/ResyncCoordinator.cc#L248)区分节点心跳失败与链无服务 target，还检查节点服务情况、上次服务时间、匹配链版本的人工标记与同时恢复的盘数。默认离线门槛为一天，按这段逻辑无法推导“断网一天必然重建”。
- **NEED_RESYNC → TARGET_CREATED**　[创建恢复目标](../../src/ec_worker/background/ResyncCoordinator.cc#L327)在备盘建立临时目标和链。恢复状态与活动索引在[同一事务](../../src/ec_worker/service/EcWorkerOperatorImpl.cc#L239)中维护。
- **TARGET_CREATED → RECONSTRUCTED**　[重建循环](../../src/ec_worker/background/ResyncCoordinator.cc#L519)逐条处理关联的 CR 链，先分页计数，再扫描并批量重建。每完成一条 CR 链才持久化缩短的剩余列表。每个 worker 的 `reconstruct_bytes_per_sec` 按 Blob 逻辑长度计费，默认 0 表示不限速。[重建缓冲区检查](../../src/client/storage/blob/Reconstruct.cc#L71)要求能容纳全部片，8 MiB 的 4+2 至少要 12 MiB，虽然最终只补一片。
- **RECONSTRUCTED → NORMAL**　[启用恢复目标](../../src/ec_worker/background/ResyncCoordinator.cc#L702)将 target 从临时链移至原链，更新路由并验证新链版本，再完成收尾。统计进度时应区分完成数据复制与恢复对外服务。

## 6. 怎么验证

在具备测试依赖的环境，从仓库根目录执行。下列是验证方法和预期，未在本文环境运行。使用启用测试的 `dev` 构建，系统依赖见[上游说明](../../README.md#development-commands)。

```bash
cmake --build build/dev --target test_erasure_coding -j 4
./build/dev/tests/test_erasure_coding --gtest_filter='TestIsalHelper.*:TestEcWorkerEncodeRouting.*'
```

先读[多种丢片组合](../../tests/erasure_coding/TestErasureCoding.cc#L535)与[目的链、源链不同可用条件](../../tests/erasure_coding/TestEcWorkerEncodeRouting.cc#L90)。再在隔离的集成测试环境跟踪 [EncodeFail](../../tests/storage/blob/TestBlobClientInterface.cc#L992) 和 [ResyncWithBrokenSSD](../../tests/erasure_coding/TestConvert.cc#L306)。前者检查失败后重试及再次编码，后者观察备盘路径。记录每次故障前后的 D、M、G、片标签和路由版本，比单看一次读是否成功更容易发现状态转换问题。
