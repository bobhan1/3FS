# 09 一次批量读经过多少队列

[返回导读](README.md) · [文件 I/O](03-file-io.md) · [Chunk Engine](07-chunk-engine.md) · [性能实验](10-performance.md) · [异步 RPC](26-rpc.md) · [共享限速](27-rdma-admission.md)

先把一次应用读取拆成四种计量单位。一次用户调用可以生成多个逻辑操作，一个 RPC 可以装多个操作，服务端可以把一次 RPC 拆成多个 AIO job，一个 job 又可能对应多个物理段。若只看 RPC QPS，合批后 QPS 下降既可能意味着负载减少，也可能意味着每次传输更大。以下跟踪普通 `batchRead`，EC 和 KVCache 还会在上层组织额外请求。

```mermaid
sequenceDiagram
    participant C as StorageClient
    participant Q as 批次与许可
    participant S as StorageService
    participant A as AioRead 线程
    participant N as RDMA 传输
    C->>C: 读路由快照，按节点组织请求
    C->>Q: 投递原始批次
    Q->>Q: 可选合并，等单节点和全局许可
    Q->>S: BatchReadReq
    S->>S: target、元数据、缓存、限流与缓冲区
    S->>A: 未命中任务入有界队列
    A->>A: 收集段、提交 SQE、回收 CQE
    A-->>S: 批内 job 完成
    alt 传统 RDMA 写回
        S->>N: 等设备许可后写入客户端缓冲区
        N-->>S: post 完成
    else RDMA Pull
        S->>C: 提供源段及目标布局信息
        C->>N: 接收端发起 RDMA Read
        N-->>C: 分段完成
        C-->>S: 确认传输
    else 内联
        S->>S: 构造随响应返回的数据
    end
    S-->>Q: 返回逐项结果
    Q-->>C: 通知等待该批的调用方
```

## 1. 并发的单位从哪里变化

[batchReadWithoutRetry](../../src/client/storage/StorageClientImpl.cc#L1879) 获取当前路由，结合 [读策略](../../src/client/storage/TargetSelection.cc#L14) 给操作选择节点。LoadBalance 考虑本次分配的操作数和累计量，这套计数并没有直接测远端 SSD 的实时排队时长。相同操作数也可能对应完全不同的字节量。

[processReadBatches](../../src/client/storage/StorageClientImpl.cc#L1613) 以操作数和字节数为约束组批，再由 [processBatches](../../src/client/storage/StorageClientImpl.cc#L1017) 调度。只有一批时直接等待，多个批次根据有效并发窗口和切片配置选择 `collectAllWindowed`、切片派发或 `collectAllRange`。协程执行到暂停点之前的装包、校验和发起 RPC 都会用 CPU。很多轻量 RPC 同时扇出时，最后一批可能还没开始发送，第一批已经返回。切片可以分摊发起成本，也会增加调度开销。

看 [FUSE 示例默认值](../../configs/hf3fs_fuse_main.toml#L777)，普通读单批上限 128 项、64MB，单客户端读并发请求上限 32，每服务端 8。这些是不同作用域。假设 1024 个独立普通读均为 512 KiB，平均分到 8 个节点，每节点 128 个，那么按容量下界只需 8 个批次。若都去一个节点，批次下界仍是 8，但会用尽这个节点的 8 个许可。实际批数还会受打包策略、到达顺序和原始操作是否可拆分影响。不能用 32 乘 8 估算总许可。

### 复用已经付出的排队时间

打开 `merge_pending_read_batches` 时，[submitReadBatch](../../src/client/storage/StorageClientImpl.cc#L1651) 允许兼容请求合并。默认模板[关闭此项](../../configs/hf3fs_fuse_main.toml#L749)。[PendingReadQueue](../../src/client/storage/PendingReadQueue.h#L48) 只接受参数匹配、整个贡献都放得下的批次。队列里首个贡献者成为 sender，后到者可以加入，所有参与者等待同一个 `done`。

[sendPendingReadBatch](../../src/client/storage/StorageClientImpl.cc#L1708) 先等单节点许可，再等全局许可，两者都拿到后封批。假设第一批有 80 项，等许可期间又来 32 项和 20 项，上限 128 且字节足够。32 可以加入，20 必须另起一批，不会切出 16 项塞满。这里没有为了凑满而主动睡眠。没有竞争时合并窗口很短，开启后未必有收益。全内联或满足字节阈值的 bypass 请求、调试故障注入等另有分支。

实现里值得抄下来的是取消顺序。批次持有各调用方贡献的读描述符，sender 若在等许可时失败，也要在不受原取消令牌打断的环境中完成封批，再 `done.post()`。否则后到请求可能加入一个已经没有发送者的批次，或参与者提前释放缓冲区。对照 [并发入队与封批测试](../../tests/storage/client/TestPendingReadQueue.cc#L37)。

## 2. 服务端先确认要读多少，再占用稀缺资源

[Processor](../../src/common/net/Processor.cc#L166) 根据协程池、按键排队和执行器情况分派请求。启用池时可能在入队阶段因池满被拒绝。进入 [StorageService::batchRead](../../src/storage/service/StorageService.cc#L144) 后才开始业务计时，再等待 [StorageOperator](../../src/storage/service/StorageOperator.cc#L552)。

| 顺序 | 具体工作 | 这样安排的理由 |
| --- | --- | --- |
| 1 | [校验 target](../../src/storage/service/StorageOperator.cc#L605)，按实际 target 分组 | 拒绝错误链版本、状态和过小的远端缓冲区，避免无效磁盘工作 |
| 2 | [批查元数据](../../src/storage/service/StorageOperator.cc#L656)，获取 chunk 持有者和真实长度 | EOF、缺块、对齐范围和缓存版本需要元数据才能判断 |
| 3 | [缓存查询与网卡限流](../../src/storage/service/StorageOperator.cc#L702) | NIC 按实际 RDMA 数据长度计费，内联返回不走这一额度。命中也要用网卡 |
| 4 | [检查用户 QoS，预分配缓冲区，再申请磁盘调度许可](../../src/storage/service/StorageOperator.cc#L778) | 区分速率准入和排队调度，避免持有磁盘槽位等待缓冲区 |
| 5 | [切分入队、等待整个批次完成](../../src/storage/service/StorageOperator.cc#L852) | 小额缓存命中可和磁盘任务重叠，磁盘许可在等待完成后释放，传输另行受控 |
| 6 | [检查错误并处理返回数据](../../src/storage/service/StorageOperator.cc#L878) | 读失败或校验不符可触发按路径下线 target，不能把异常只当成一次网络重试 |

三个批量参数分别控制客户端 RPC、服务端按 target 准备、向 AIO 队列切分工作。[storage 模板](../../configs/storage_main.toml#L975) 中 `batch_read_prepare_batch_size=4096`、`batch_read_job_split_size=1024`。若调用方一次只有 128 个普通操作，调大这两个阈值通常不会减少拆分，先统计请求实际大小。

### 缓存优化可以增加读放大

[HotChunkCache 模板](../../configs/storage_main.toml#L581) 默认关闭，示例容量 4GB，单块上限 4MB。启用后，命中必须匹配持有的 chunk 与长度。填充还要求 uid 至少为 10、实际有数据、大小合适、能取得填充资格。配置正的 `admission_read_ratio` 时看读取比例，否则看热点计数。两条准入条件是二选一。命中不再计入同一段 TopK 统计。

假设 4 MiB 的热块每次只读 4 KiB。触发整块填充的那一次，按有效字节算最多会从 4 KiB 扩至 4 MiB，即 1024 倍，实际盘读还取决于对齐、分段与缓存状态。后续重用次数足够时才可能赚回来。测量时要分别看冷启动、稳态和淘汰阶段，监控额外读量与尾延迟。用 [混合批和非对齐尾部测试](../../tests/storage/service/TestHotChunkCache.cc#L275) 检查正确性，再看 [失效与独立读者存活](../../tests/storage/service/TestHotChunkCacheCleanup.cc#L203)。

## 3. 协程等待和磁盘线程阻塞是两件事

[有界队列与线程池](../../src/storage/aio/AioReadWorker.h#L24) 使用 `co_enqueue`。业务协程可以因队列满暂停，之后还会在 `batch.complete()` 等整批。真正的 [AioRead 工作线程](../../src/storage/aio/AioReadWorker.cc#L51) 在 `dequeue` 等任务，每线程维护一个 `IoUringStatus`，循环 collect、submit、reap。一个逻辑读可由 [多个物理段](../../src/storage/aio/BatchReadJob.cc#L91) 完成，最后一段完成才汇总该 job。

这里适合练习从配置追实际调用。[模板](../../configs/storage_main.toml#L92) 留有 `ioengine='libaio'` 和 `enable_io_uring=false`，但 [声明](../../src/storage/aio/AioReadWorker.h#L30) 标为 deprecated，[启动代码](../../src/storage/aio/AioReadWorker.cc#L18) 直接初始化 io_uring。改变旧字段不能让这个 worker 回退到 libaio。`num_threads=32`、`max_events=512`、`min_complete=128` 分别管线程、每个 ring 的容量和一次回收期望。仅最后一个在这三个声明中标记为可热更新。不要从乘积推导实际盘队深。

[reap](../../src/storage/aio/AioStatus.cc#L232) 只把实际提交的段计入可等待数，等待量取它与 `min_complete` 的较小值。设 12 个 SQE 中成功提交 5 个，剩余 7 个还在队列里，即使 min_complete 是 128，也不能等待 12 个完成事件。终止性错误还要先耗尽已提交工作并关闭 ring，再处理残留项，否则内核可能还持有地址。对应 [分段提交失败测试](../../tests/storage/store/TestChunkEngineExtents.cc#L376)。

## 4. 发起 RDMA 的一端决定了谁要保证缓冲区存活

| 上层动作 | 数据方向 | 谁主动操作及其约束 |
| --- | --- | --- |
| 普通读，传统回写 | storage → client | 客户端提供目标描述符，storage [组装 RDMA Write 并等待完成](../../src/storage/service/StorageOperator.cc#L1040) |
| 普通读，Pull | storage → client | 客户端持有目标，按源段 [发起 RDMA Read](../../src/common/net/RDMAPull.cc#L420)，服务端在协议中提供源缓冲区 |
| 普通写，非内联 | client → storage | 客户端 [暴露源描述符](../../src/client/storage/StorageClientImpl.cc#L2062)，服务端可 [批量 RDMA Read](../../src/storage/service/StorageOperator.cc#L1530) |
| 内联读写 | 随 RPC 方向 | 走序列化载荷或响应分配区，省掉独立数据传输，增加消息字节和复制开销 |

<a name="fig-09"></a>

**图 09　同一方向的数据可以由不同端发起传输** · [图索引](README.md#按图阅读)

```text
 file read / classic                   file read / Pull
 Client                Storage         Client                Storage
   |--- target desc ------>|             |<--- source segments --|
   |                       |             |                       |
   |<------ RDMA Write ----|             |------ RDMA Read ----->|
   |<======== bytes =======|             |<======== bytes =======|
   |                       |             |                       |

 file write / non-inline               inline
 Client                Storage         Client                Storage
   |--- source desc ------>|             |--- write RPC + data ->|
   |                       |             |                       |
   |<------ RDMA Read -----|             |<-- read reply + data -|
   |========= bytes ======>|             |                       |
```

标着 `RDMA Read` 或 `RDMA Write` 的细箭头从发起端指向对端，粗箭头标出同一次操作的数据方向。看上排两图，字节都流向客户端，发起端却正好对调。右下角分别画出两种内联载荷，读和写是独立请求。

[默认 FUSE 模板](../../configs/hf3fs_fuse_main.toml#L488) 的 `enable_batch_read_rdma_pull=false`。启用时 [sendReadBatch](../../src/client/storage/StorageClientImpl.cc#L1764) 为非内联且长度非零的读申请 ticket，清空旧式远端描述符，防止同一目标同时经两种方式写入。响应完成时校验摘要，未完成的 ticket 在离开前被取消和回收。

超时可能发生在两处。若还没发出 RDMA 操作，取到许可后再次检查取消状态可阻止迟到的写入。若已经发出，[cancelAndTakeOwned](../../src/common/net/RDMAPull.cc#L564) 等待该状态清除，超过回收期限时可使连接失效并迫使 QP 进入错误状态，仍须等在途操作完成后交还缓冲区。业务 timeout 因而不等同于调用实际返回时间。测试分别覆盖 [已完成后应用超时](../../tests/common/net/TestRDMAPull.cc#L329) 和 [提交前超时](../../tests/common/net/TestRDMAPull.cc#L361)。

## 5. 如何定位一次多出来的 2 ms

先对齐发送节点、方法、请求大小、重试与同一时间窗。[客户端指标](../../src/client/storage/StorageClientMetrics.cc#L22) 中 `batch_queue_latency` 从分批完到该批开始执行，`semaphore_latency` 包含拿单节点与全局许可的总等待，`semaphore_latency_per_server` 已经在前者之内。[RPC 计时](../../src/client/storage/StorageClientImpl.cc#L732) 又在后面，部分细分时间只在成功收到响应时采样。

服务端先看 `storage.read.queue_latency`，再比 [准备、入队、等待 AIO、等设备信号量和 post](../../src/storage/service/StorageOperator.cc#L51)。`storage.batch_read_in_queue.latency` 由工作线程取出时记录，和协程等待整批的 `storage.wait_aio` 有重叠。`storage.wait_aio_and_post` 又包住多段。分位数属于不同样本，不能把各段 P99 相加或相减来还原慢请求。定位时用同一请求的时间线，分布用来决定先追哪一段。

<a name="flow-09"></a>

### 同一个请求为什么有三种字节数

把客户端和存储端放到一张图上。沿用[混合批测试](../../tests/storage/service/TestHotChunkCache.cc#L275)的第一组输入，打开热块缓存，预热其中一块，关闭 Pull。四项各读 2 KiB。为什么申请了 8 KiB，读操作合计成功 4 KiB，而 RDMA Write 只搬了 3 KiB？先沿细箭头找请求和回包，再沿粗箭头找数据。图中限流和反向申请是可选分支。

**全景图 09　四项读如何经过两台机器、两个执行池和两条返回路径** · [放大查看](figures/09.svg) · [全景索引](README.md#跨组件图解)

```text
┌──── 客户端进程  StorageClient ────┐                 ┌─────────── 存储进程  StorageService ───────────┐
│ ① batchMultiRead                  │                 │                                                │
│    ▼ 选点、组批、展开四个 ReadIO  │                 │    H、I、E 的热块，长度 64 KiB + 987 B         │
│    每项请求 2 KiB，同一 requestId │                 │    C 的冷块，长度 16 KiB                       │
│    ▼ 单节点许可 → 全局许可        │                 │                                                │
│    buildReadRequest               ├─ BatchReadReq ─►┤ ② Processor 分派 → batchRead                   │
│    H、C、E 附注册区描述符         │                 │    ▼ 校验链版本、target 状态和缓冲区大小       │
│    I 不附描述符，走内联响应       │                 │    按 target 查元数据，截到块尾                │
│                                   │                 │    ▼ HotChunkCache 逐项查找                    │
│    注册区共 6 KiB，初值 0xA5      │                 │    ┌─────────┬─────────┬──────────┬────────┐   │
│    ┌────────┬────────┬────────┐   │                 │    │ H 热尾  │ C 冷块  │ I 热尾   │ E 块尾 │   │
│    │ H 2 KiB│ C 2 KiB│ E 2 KiB│   │                 │    │ 1 KiB   │ 2 KiB   │ 1 KiB    │ 0 B    │   │
│    └────────┴────────┴────────┘   │                 │    └─────────┴─────────┴──────────┴────────┘   │
│                                   │                 │    ▼ 若限流，网卡看 H+C，磁盘只看 C            │
│    等待 RPC 时保持目的区有效      │                 │    先分配缓冲区，再取可选的磁盘调度许可        │
│                                   │                 │    ▼                                           │
│    ┌─ 若改走 Pull ─────────────┐  │                 │ ③ 有界队列收下 C，AioRead 工作线程取走         │
│    │ 准备 ticket，清空旧描述符 │  │                 │    ┌──────────────────┬────────────────────┐   │
│    │ 由客户端发起 RDMA Read    │  │                 │    │ 读池处理命中     │ C 的物理段交给     │   │
│    │ 退出前回收未完成的票据    │  │                 │    │ H、I、E          │ io_uring           │   │
│    └───────────────────────────┘  │                 │    │ setCachedResult  │ 提交、回收、校验   │   │
│                                   │                 │    └─────────┬────────┴─────────┬──────────┘   │
│                                   │                 │              └─────────┬────────┘              │
│                                   │                 │                        ▼                       │
│                                   │                 │    batch.complete() 等齐四项，释放调度许可     │
│                                   │                 │    检查读错误，组装内联结果和 RDMA 源段        │
│                                   │                 │                                                │
│    按原调用 UUID 查等待项         ├◄─── 可选申请 ───┤ ④ applyTransmission，反向请求接收许可          │
│                                   │                 │    等网卡设备信号量 → 检查请求是否过期         │
│    成功时写入 H 前半和 C 全部     ├◄════ 3 KiB ═════┤    writeBatch.post() 发起 RDMA Write           │
│    E、H 后半仍为 0xA5             │                 │    ├─ 失败 → 四项 lengthInfo 均置错            │
│                                   │                 │    └─ 成功 → 保留各自的长度                    │
│ ⑤ 成功时收到结果与 I 的 1 KiB     ├◄─ BatchReadRsp ─┤    返回结果数组，成功时 I 在 allocatedBuf      │
│    逐项检查长度与校验值           │                 │                                                │
│    done.post() 唤醒参与者         │                 │                                                │
└───────────────────────────────────┘                 └────────────────────────────────────────────────┘
```

**① 同一批里的去向可以不同。** 测试把四项放入一个 `MultiReadIO`。[选点组批](../../src/client/storage/StorageClientImpl.cc#L3611)后，[展开操作](../../src/client/storage/StorageClientImpl.cc#L1664)，发送者先等单节点许可，再等全局许可。[装包时](../../src/client/storage/StorageClientImpl.cc#L516)给每项填同一请求号。这里小包内联阈值为零，但 I 没有注册缓冲区，仍然走内联。左侧三个格子是客户端在同一个注册区中留出的目的范围。

**② 先算有效长度，再看谁要用盘。** H 和 I 从 `64 KiB − 37 B` 开始，热块还剩 `37 + 987 = 1024 B`。E 恰从块尾开始，[有效长度](../../src/storage/aio/BatchReadJob.cc#L78)为零。C 从冷块偏移 83 开始，可以读满。于是[网卡限流](../../src/storage/service/StorageOperator.cc#L744)只需考虑 H 和 C 的 3072 B。磁盘只需要处理 C，但[计费](../../src/storage/service/StorageOperator.cc#L427)取对齐后各物理段的长度和段数，不能拿 2048 B 直接代入。

**③ 命中和未命中在何处汇合？** 本例命中项的对齐字节之和未超过[读池上限](../../src/storage/service/StorageOperator.cc#L49)。[读协程](../../src/storage/service/StorageOperator.cc#L852)先把 C 入队，再处理命中项。H 的有效字节[复制进服务端 RDMA 缓冲](../../src/storage/aio/BatchReadJob.cc#L371)，即使先完成，仍要等 C 取完最后一段，[整批计数到齐](../../src/storage/aio/BatchReadJob.cc#L441)才唤醒等待者。因而 H 的慢响应也可能源于 C 的盘排队。

**④ 和 ⑤ 分开验证回写与回包。** [组装传输](../../src/storage/aio/BatchReadJob.cc#L411)时，I 的 1024 B 已放入响应。若启用了[反向申请](../../src/common/serde/CallContext.cc#L17)，申请失败只记指标，后面还会等设备许可并检查期限。成功回写后，对照[测试断言](../../tests/storage/service/TestHotChunkCache.cc#L341)检查 H 后半和 E 是否保持初值，再核对 I 与 H 的内容和校验值。反过来，若在这组输入上注入 [post 失败](../../src/storage/service/StorageOperator.cc#L1064)，循环会改写**全部四项**的结果，连 I 和 E 也受影响。仅凭 I 的响应缓冲里已有数据就交给上层，会漏掉整批的传输错误。

## 6. 为什么一次 RDMA 失败会产生不同的错误码

假设同批三个读任务都完成了磁盘读取，服务端把结果写回客户端时，`writeBatch.post()` 失败。服务端先用这一次失败给两项延迟指标标记错误码，再把错误逐个填回 [每个任务的 lengthInfo](../../src/storage/service/StorageOperator.cc#L1068)。[PR #490](https://github.com/deepseek-ai/3FS/pull/490) 只改了循环里的一行。

```diff
-        it->result().lengthInfo = makeError(std::move(postResult.error()));
+        it->result().lengthInfo = makeError(postResult.error());
```

[makeError](../../src/common/utils/Result.h#L138) 把参数转发给 `Status` 构造函数。旧代码第一次迭代选中 [默认移动构造](../../src/common/utils/Status.h#L24)，转移了 `data_` 的所有权。这里连错误码都会丢失，因为 [高 16 位错误码与低 48 位指针](../../src/common/utils/Status.h#L120) 共用一个 `unique_ptr`。源指针被置空后，再从原对象取 [code() 和 message()](../../src/common/utils/Status.h#L60)，在这个实现上会得到 0 和空消息。

因此第一个任务保留原始错误，第二、三个任务仍得到 `Unexpected`，里面的状态码却可能是 0。只看批次指标，或者只断言每个任务的 `hasError()`，都可能漏掉这个问题。修复后每轮都从同一个左值 [复制错误码和可选的消息、载荷](../../src/common/utils/Status.h#L52)，成功路径没有增加这次复制。

可以这样设计回归测试。让三个任务确实进入同一个 RDMA Write 批次，在 [post 故障注入点](../../src/storage/service/StorageOperator.cc#L1064) 触发 `kRDMAPostFailed`，逐个检查结果类型和原始错误码。再构造一个带消息的失败结果，验证每个任务都能拿到相同的非空消息。只放一个任务无法覆盖重复移动。
