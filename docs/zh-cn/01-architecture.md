# 01 从一次检查点发布看 3FS 的架构

[返回导读](README.md) · [官方论文](../3fs_paper.pdf) · [上游 README](../../README.md) · [综合案例](35-casebook.md)

假设训练任务的 64 个进程各写一个 8 GiB 分片，协调者要在 30 秒内让评测任务看到同一轮的 512 GiB 数据。最低业务写带宽约为 17.07 GiB/s。若只用双副本，忽略重试、填充和后台作业，存储侧合计约要写 34.13 GiB/s。最后一个分片若失败，协调者还得保证别人不会把半份检查点当成可用版本。

这两个要求分别把我们引向两条路径。大块数据需要并行写入多台存储节点，目录名的切换需要一个可以判定成功或失败的提交点。3FS 将两条路径分开，再通过客户端保存的布局、元数据事务和应用发布顺序把它们接起来。

## 1. 一张图看清谁访问谁

```mermaid
flowchart TB
    A["训练或数据处理进程"] -->|文件系统调用| F["内核 FUSE 与挂载进程"]
    A -->|USRBIO 共享环| F
    A -->|原生文件 API| C["应用内 fs::Client"]
    F --> M["Meta 服务"]
    C --> M
    M -->|目录、inode、会话、回收记录| D[("FoundationDB")]
    G["mgmtd 主节点"] -->|租约、配置、路由持久状态| D
    G -. 路由与配置 .-> F
    G -. 路由与配置 .-> C
    G -. 路由与配置 .-> K["推理 KVCache 客户端"]
    M -. 查长度或回收 .-> S["Storage 服务集群"]
    F -->|直接访问 chunk| S
    C -->|直接访问 chunk| S
    K -->|按键访问 chunk| S
    S -->|心跳与 target 状态| G
    S --> E["每台机器的 Chunk Engine"]
    E --> R[("本地 RocksDB 索引")]
    E --> P[("本地数据文件与盘")]
    W["EC 与 GC 后台任务"] --> S
```

图中实线表示主要调用或数据依赖，虚线表示路由分发和辅助访问，省略了备用管理节点、各进程自己的管理客户端与监控。客户端实际会主动刷新路由。对照 [官方架构图](../images/3fs_architecture.png) 和 [论文第 3 节](../3fs_paper.pdf#page=4) 时，重点找两种不同的元数据。

| 要解决的问题 | 谁掌握可恢复的依据 | 热路径如何避免反复查它 |
| --- | --- | --- |
| `/checkpoints/step-42/rank-07` 是哪个文件 | Meta 把目录项、inode 等放进事务 KV，普通部署使用 FDB | [文件客户端](../../src/client/fs/Client.cc#L617) 打开后保存布局与属性，部分查询可缓存 |
| 某个文件偏移属于哪条链 | inode 的数据布局及其引用的有序链表版本 | [Layout](../../src/fbs/meta/Schema.cc#L165) 本地展开索引并计算槽位 |
| 链上现在哪些节点可用 | mgmtd 根据心跳和当前状态维护、发布带版本的路由 | [管理客户端](../../src/client/mgmtd/MgmtdClient.cc#L1014) 复用快照，变化时刷新 |
| 该副本的哪段数据已经发布 | 本机 chunk 记录、版本、校验和位置索引 | [引擎读句柄](../../src/storage/chunk_engine/README.md) 保持已选物理位置存活 |
| 本轮检查点的 64 个分片是否齐全 | 应用协调者的完成记录和校验清单 | 所有分片完成后一次发布目录，读取方按同一轮清单校验 |

FDB 负责跨进程共享的事务状态，RocksDB 在存储节点维护本地索引，普通非内联大块的内容在本地数据文件中。两种 KV 的失效范围、排队指标和恢复来源不同。“Meta 无状态”指可恢复的权威状态在外部，单个 Meta 仍有本地缓存、会话扫描快照和工作队列。[MetaOperator 的构造](../../src/meta/service/MetaOperator.cc#L196) 可以直接看到这些对象。用 [HybridKvEngine](../../src/fdb/HybridKvEngine.h#L24) 的 MemKV 跑出功能结果，也不能推导生产 FDB 冲突、持久化和尾延迟。

## 2. 沿写入、发布、读取三个阶段走一遍

**写入临时目录。** 协调者为第 42 轮分配新的临时名字，每个进程独占自己的分片文件。Meta 创建目录项、inode 并建立适用的写会话。文件布局确定以后，8 GiB 文件若按 4 MiB 切分，恰有 2048 个逻辑 chunk，全轮 131072 个。这个数不能直接当作 RPC 次数或物理 I/O 次数。一次应用请求可跨 chunk，多个操作也能发到同一服务合批。

**客户端拆分并发送。** [PioV::chunkIo](../../src/fuse/PioV.cc#L164) 计算块内偏移，通过 inode 取得链 ID 和 chunk ID，还可把一次块内访问进一步切小。普通链式复制写先到链头，经各副本向后传播，提交确认逐跳返回。读操作可以在满足状态要求的副本间分摊。涉及 EC 的文件还需检查具体客户端实现、映射与对象当前表示，见下节。

<a name="fig-01"></a>

**图 01　客户端如何把一个偏移变成一笔可发送的请求** · [图索引](README.md#按图阅读)

```text
  Meta: inode + layout                     application: byte offset
           |                                           |
           +-------------------+-----------------------+
                               v
                 index = floor(offset / chunkSize)
                               |
             +-----------------+-----------------+
             v                                   v
    inode ID + layout.version          layout.getChainOfChunk(...)
             + index                             |
             |                              chain reference
             v                                   v
          ChunkId                     local routing snapshot <--- mgmtd
             |                                   |
             |                            ChainId -> target
             |                                   |
             +-----------------+-----------------+
                               v
                  Storage I/O at offset % chunkSize
```

左边算访问哪个块，右边算这次把请求发到哪里。可以把同一次写放在切链前后各走一遍。若文件布局没变，左边的 `ChunkId` 保持不变，右边的目标可能已经换了。对照 [getChunkId 和 getChainId](../../src/fbs/meta/Schema.cc#L62) 看两边分别读取了哪些字段。

**检查每个写者的完成状态。** 挂载进程可能缓存小写，USRBIO 的提交与完成分开，原生接口也区分写入和同步属性。每个写者应检查实际字节数、异步完成项以及最终同步和关闭结果。把分片长度、校验值和轮次交给协调者，重试时避免不同轮次共享临时名。这里的完成清单是应用协议示例，不是 3FS 自动提供的多文件事务。

**发布名字。** 所有写者成功后，先把清单写入同一临时目录并确认成功，再把目录原子重命名到尚不存在的版本目录 `step-42`。需要固定入口时，可另用新建的临时符号链接原子替换旧的 `latest`。这两次命名空间操作有两个提交点。若进程在二者之间崩溃，完整的 `step-42` 可以已存在，而 `latest` 仍指向旧轮次，恢复程序可依据清单决定是否继续。不要假设重命名可以直接覆盖一个非空旧目录。

**评测读取。** 读者先把 `latest` 解析到一个固定版本，再按这个版本的清单读取所有分片。若每个文件都重新经过 `latest`，两个 open 之间恰好切换版本时，单次 rename 仍然原子，整个读取作业却可能混入两轮。保留旧目录到读者退出也是协议的一部分，当前实现不能仅靠只读 fd 保证 unlink 后无限期保留数据。参见 [Meta 事务与回收](02-metadata.md) 和 [文件完成语义](03-file-io.md)。

## 3. 从同一个接口名找到真正执行的代码

最容易跟错的调用是 `storageClient_.batchRead`。[工厂](../../src/client/storage/StorageClient.cc#L18) 由 `implementation_type` 选择实现，读代码前先确认调用进程和配置。

| 实现或上层入口 | 可以从哪里跟进去 | 学习重点 |
| --- | --- | --- |
| RPC | [StorageClientImpl](../../src/client/storage/StorageClientImpl.cc#L1836) | 选 target、合批、并发控制、重试和传输 |
| Txn | [StorageClientTxn](../../src/client/storage/StorageClientTxn.cc#L226) | 组合多个 IO 阶段，收集可一起发送的工作，见 [16](16-coroutines.md) |
| Blob | [StorageClientBlobImpl](../../src/client/storage/blob/StorageClientBlobImpl.cc#L23) 与 [读分支](../../src/client/storage/blob/BatchRead.cc#L110) | 管理 CR 与 EC 表示、快速读及事务路径 |
| InMem | [StorageClientInMem](../../src/client/storage/StorageClientInMem.cc) | 隔离上层逻辑，无法覆盖真实网络、盘和故障域 |
| KVCache SDK | [库接口](../../src/client/kvcache/lib/README.md) | 前缀和键决定位置，直接访问 storage，独立处理缓存未命中、修复与回收 |
| BlobKV | [KeyStore 与 ChunkStore](../../src/client/blob_kv/README.md) | 多值装入一个大块，按键发布索引，延迟清理和整理 |

[FUSE 生成配置](../../configs/hf3fs_fuse_main.toml#L492) 选择 RPC，文件系统 demo 却给 [FUSE](../../deploy/demo/fs/hf3fs_fuse_main.toml#L26)、[Meta](../../deploy/demo/fs/meta_main.toml#L30) 和 [admin_cli](../../deploy/demo/fs/admin_cli.toml#L12) 选了 Blob。demo 只上传 CR 表，启用 Blob 实现本身没有创建 EC 组。对比 [KVCache demo 的显式映射](../../deploy/demo/kvcache/README.md#L154) 就能理解，一份发行代码支持某功能、一个进程具备该路径、一个对象实际采用该表示，是三个需要分别核验的事实。

### 同名 Blob 容易混淆

可以从 [chunk ID 首字节注册表](../../src/fbs/storage/ChunkIdPrefix.h#L45) 反向定位使用者。普通数据与通用 Blob 的 Data 共享 0x00，Meta、GC 和 EC 使用 0x01 至 0x03。Blob 目录索引 0x04 由 [blobdir](../../src/client/blobdir/Write.cc#L639) 的发布协议处理。KVCache 的四种对象占 0x10 至 0x13，BlobKV 的 KeyStore 记录占 0x20 至 0x23。这个前缀只说明领域和类型，解读完整键还要结合子类型、表、链和引擎命名空间。

## 4. 三种负载为什么选择不同的数据路径

| 负载 | 优先目标 | 合适的切入点 | 需要主动付出的代价 |
| --- | --- | --- | --- |
| 数据准备与训练样本 | 复用目录、链接和既有工具，随机读取大量样本 | 用 FUSE 维护名字，把小样本装入可索引的大文件，必要时用 USRBIO 合批 | 需维护样本索引，避免小对象独立 open、close、GC 的频繁开销 |
| 检查点 | 多写者并发，最后一位写者尽快完成 | 文件分片、整块顺序写、清单与版本目录发布 | 平均带宽很低也要预留突发能力，最慢的一个进程决定完成时间 |
| 推理前缀缓存 | 在延迟预算内复用最长前缀 | KVCache 按键批读，尽量避免每个小块都走路径查找 | 缺片、淘汰和并发覆盖可能造成 miss，需要应用重算策略 |
| 长期存储的变长对象 | 兼顾介质成本、小对象密度和按键访问 | BlobKV 打包，索引与数据可以分开部署 | 读路径多一次定位，旧块可能只有一小部分有效，后台需回收与压缩 |

[论文第 7 节](../3fs_paper.pdf#page=11) 还说明介质会改变取舍，HDD 场景增大 chunk 以避免顺序 I/O 被切得过碎。大块在小范围覆盖时又可能放大读改写。优化前先回答数据会被追加、整块替换还是随机小改，随后才有选择大小和冗余策略的依据。

## 5. 一张提交边界检查表

| 看到的事件 | 已经知道什么 | 还不知道什么 |
| --- | --- | --- |
| USRBIO 请求已提交 | 应用已交出请求 | 每一项的结果和可复用缓冲区的时点 |
| 某条稳定副本链写成功 | 该请求已走完正常提交确认路径 | 同一文件的其他块、可见文件长度和整轮检查点是否完整 |
| EC 分片写齐 | 新数据已到达候选位置 | 读者使用的入口是否已切换，失败者的残片是否已清理 |
| inode 的新长度已发布 | 元数据有了新的文件视图 | 所有旧客户端是否已刷新，稀疏区和每个字节是否符合应用预期 |
| rename 已提交 | 名字切换完成 | 已打开的句柄是否仍指旧对象，旧块何时物理释放 |
| 故障后读写重新成功 | 当前有可用路径 | 冗余是否恢复、重试放大和尾延迟是否已消退 |

如果只记住一条读源码的方法，就在每个 `co_await` 附近问清三件事。谁在执行工作，谁仍持有数据或锁，发生故障后下一个执行者能从哪里判断这一步是否已经完成。后面的每一章都可以用这三个问题复查。
