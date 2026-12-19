# 04 链复制的可见性、重试与故障恢复

[返回导读](README.md) · [副本同步](22-resync.md) · [路由分发](30-routing.md)

设链上三个存储目标依次为 A、B、C，客户端向 A 覆盖写一个已有的 chunk。C 已经提交，B 正等 C 的回包，此时 A 上的读会返回什么？如果 C 的回包丢了，B 能否重发？如果换成一块新盘加入，补发这次覆盖的字节够不够？追踪这三个问题，比单独记住 CRAQ 的全称更有用。

本章只跟踪 `vnext` 的普通链复制请求。例子假定三个目标正常服务，关闭旁路测试标志，写入前已有已提交版本 41。文件跨 chunk 的拆分、文件长度与目录更新、EC 条带状态发布各自还有上层协议。

## 1. 跟踪请求时，先把三个编号分开

| 例子 | 解决的问题 | 检查位置 |
|---|---|---|
| `chainId=7, chainVer=12` | 链 7 的成员和顺序属于哪次路由发布？同一条链承载许多 chunk。 | [TargetMap 查路由](../../src/storage/service/TargetMap.cc#L174)、[计算头尾及后继](../../src/storage/service/TargetMap.cc#L328) |
| `updateVer=42, commitVer=41` | 当前更新准备生成哪个版本？本地已提交到哪里？前驱指定 42 后，后继也要检查 42。 | [Rust 版本检查](../../src/storage/chunk_engine/src/core/engine.rs#L712)、[C++ 结果转换](../../src/storage/store/ChunkEngine.cc#L471) |
| `clientId, chainId, channel.id, seqnum, requestId` | 当前尝试是不是同一通道上的重复调用？能否复用上次结果？ | [ReliableUpdate](../../src/storage/service/ReliableUpdate.cc#L47) |

Rust 的 `out_commit_ver` 容易读反。更新刚开始时它取自旧元数据，成功构造待写对象时被[改成新版本号](../../src/storage/chunk_engine/src/core/engine.rs#L870)。C++ 处理这一阶段的成功返回时把它填进 `updateVer`，把减一后的值填进 `commitVer`。直到[本地 Commit](../../src/storage/store/ChunkEngine.cc#L580)才会把两者都填写成新值。同步、删除不存在的对象和已提交重试各有特例，不能拿减一公式反推这些路径的历史。

## 2. 一次写何时完成

```mermaid
sequenceDiagram
    participant U as 客户端
    participant A as 链头 A
    participant B as 中间 B
    participant C as 链尾 C
    U->>A: write X，updateVer=0
    A->>A: 取锁，写数据，Persist 42
    A->>B: update X，updateVer=42
    B->>B: 取锁，写数据，Persist 42
    B->>C: update X，updateVer=42
    C->>C: Persist 42，无后继，Commit 42
    C-->>B: 返回版本和校验值
    B->>B: 核对后 Commit 42
    B-->>A: 返回版本和校验值
    A->>A: 核对后 Commit 42
    A-->>U: 成功
```

1. **把请求送到能写的头。** [StorageOperator::write](../../src/storage/service/StorageOperator.cc#L1119) 检查整个链式 payload 使用相同的 `VersionedChainId`，定位目标。配置了磁盘限速时先做用户准入，再尝试写信号量。拿不到信号量时返回 `kRequestRefused`。前驱发给后继的入口是 [update](../../src/storage/service/StorageOperator.cc#L1214)，两条路径最终进入 `handleUpdate`。
2. **固定这一批的并发次序。** [收集 chunk](../../src/storage/service/StorageOperator.cc#L1320) 时拒绝重复 ID。[lockChunks](../../src/storage/store/StorageTarget.h#L98) 按 `std::map` 中的 ID 顺序逐一拿锁，即使两个请求分别列出 X、Y 和 Y、X，也保持同一取锁次序。修改用独占锁，`READ_LOCK` 条目用共享锁。等待锁期间路由可能改变，因此[持锁后再次核对目标](../../src/storage/service/StorageOperator.cc#L1394)。这些锁跨越持久化、转发、重试和提交，协程挂起不会释放它们。
3. **检查前提，再写数据。** 非内联写可以由服务端 RDMA Read 拉取数据。启用 [CHECK_RDMA_BUFFER](../../src/storage/service/StorageOperator.cc#L1588) 时，拉取完毕且仍持有锁，服务端通过原 RPC 的 UUID 反查发送方是否仍在等待。随后[检查全部读条件](../../src/storage/service/StorageOperator.cc#L1637)，再并发执行本批更新。比如，要求索引 I 的 ETag 仍为 t 才改 X、Y，可以把 I 作为共享读条件。条件失败不会先改 X，也不为 I 生成新版本。这个机制和普通数据读取走不同的入口。
4. **先记录待提交状态，再转发。** [doPersist](../../src/storage/service/StorageOperator.cc#L1866) 等待引擎记下待提交元数据。磁盘公平调度许可随即释放，同一 chunk 的锁仍保留。后继只需知道自己的下一个目标。[forward](../../src/storage/service/ReliableForwarding.cc#L221) 在无后继时记录当前链版本并返回内部状态 `kNoSuccessorTarget`，[调用方将它视为正常链尾](../../src/storage/service/StorageOperator.cc#L1953)。链尾同样必须执行本地 Commit。
5. **确认逐跳往回走。** 对普通写，[每个前驱](../../src/storage/service/StorageOperator.cc#L1900)核对后继交回的提交版本和校验值，成功后才调用自己的 [doCommit](../../src/storage/service/StorageOperator.cc#L1980)。若后继报告了更高的链版本，前驱还要重新核对路由。图中的三个 Commit 有先后次序。客户端收到 A 的成功回复时，这次稳定链上的三个目标都已完成本地提交。

每个目标的更新线程执行数据写，另一组线程收集合并元数据工作，见 [UpdateWorker](../../src/storage/update/UpdateWorker.cc#L32)。RPC 协程分别在 [Persist](../../src/storage/service/StorageOperator.cc#L2157) 和 [Commit](../../src/storage/service/StorageOperator.cc#L2186) 入队后等待完成。后端可以合并不同请求的元数据写入，同一请求依然有两个等待点。慢尾盘会让 A 持有 X 的锁更久，即使 A 的磁盘始终空闲。

## 3. 读任意副本时，区分论文描述和这版代码

<a name="fig-04"></a>

**图 04　链尾已提交时，另两个副本处在哪一步** · [图索引](README.md#按图阅读)

```text
 event       start     P(A)     P(B)     P(C)     C(C)     C(B)     C(A)
               |        |        |        |        |        |        |
 A           41/41    42/41    42/41    42/41    42/41    42/41    42/42
 B           41/41    41/41    42/41    42/41    42/41    42/42    42/42
 C           41/41    41/41    41/41    42/41    42/42    42/42    42/42
                                                   ^                 |
                                             tail commits            v
                                                               client reply
```

从左到右读，`P` 和 `C` 分别表示对应节点完成 Persist 和 Commit，每格是 `updateVer/commitVer`。在链尾刚提交的 `C(C)` 这一列，C 的已提交版本是 42，而 A、B 的仍是 41。这里画的是各节点的本地状态，能否从某个副本读到它还要看下面的读路径。

[随仓论文第 7 页](../3fs_paper.pdf#page=7)解释了读带宽如何受益于每个副本都能服务读。它还描述了有 pending 时请客户端短暂重试，以及允许放宽一致性的应用显式读 pending。沿 `1ef19c8` 的普通 `batchRead` 路径检查，可以看到以下细节。

- [StorageOperator::batchRead](../../src/storage/service/StorageOperator.cc#L605) 取一份路由快照，默认校验链版本和目标的 `upToDate()`，再按目标分组准备元数据。代码将 `readUncommitted` 设成 `bypassDiskIO && bypassRdmaXmit`。客户端虽然能[设置 ALLOW_READ_UNCOMMITTED](../../src/client/storage/StorageClientImpl.cc#L1671)，这里计算布尔值时没有使用它。双旁路还会[跳过实际磁盘读取](../../src/storage/service/StorageOperator.cc#L841)，不适合验证用户能否读出 pending 字节。
- [C++ 读准备](../../src/storage/store/ChunkEngine.cc#L303)把这个布尔值交给引擎。[Engine::batch_get](../../src/storage/chunk_engine/src/core/engine.rs#L428) 先取已提交对象，只有 `allow_uncommitted` 为真才会[叠加 writing_list](../../src/storage/chunk_engine/src/core/engine.rs#L496)。普通覆盖写处于 Persist 与 Commit 之间时，已有的本地已提交对象仍可供读取。首次创建尚未发布时，[找不到已提交对象](../../src/storage/store/ChunkEngine.cc#L324)也可能发生。
- 这条普通读路径中没有看到因存在 pending 一律向尾部问版本或直接要求重试的分支。[引擎测试](../../src/storage/chunk_engine/tests/inline_conversion.rs#L77)也明确区分了 Persist 后的旧对象和 Commit 后的新对象。这个测试覆盖单引擎，无法单独证明跨副本的并发读语义。

回到开头。按上述代码推演，在 C 已发布 42、B 和 A 尚未提交的短暂窗口，三个目标的本地已提交值可以分别是 42、41、41。要检验这段窗口的外部可见性，可在隔离测试中让 B 等在收到 C 的成功响应后、自己 Commit 前，先向 C 发普通读，成功后再向 A 发普通读，然后放行 B 并在写成功后重读三处。固定同一链版本，记录目的端、两次读起止时间、返回码、版本和实际字节，禁用客户端自动换副本对照一次。**先读到新值再读到旧值**与**写成功后仍读到旧值**是两个不同的断言。这里给出的是验证方案，尚无这组跨节点实测结果。

## 4. 超时后如何判断该不该重做

[ReliableUpdate](../../src/storage/service/ReliableUpdate.cc#L18) 的结果表在内存中。启用去重时，先按客户端找到每条链、每个通道的最近记录，目标上的通道锁用 `tryLock`，冲突立即返回 `kChannelIsLocked`。序号更小会被拒绝。序号相同、目标 generation 相同、请求 ID 匹配且已缓存成功结果时可以直接返回。走[跳过去重策略](../../src/storage/service/StorageOperator.cc#L1207)或目标重载后，应重新分析其余防重机制。不能把这张表当成跨进程重启的永久请求日志。

还有一层检查在数据本身。若 B 向 C 转发 42，C 已提交但回包丢失，即使没命中通道结果表，普通转发再次携带 42 时，C 看到 `42 <= 本地提交版本` 会报告 `ChunkCommittedUpdate`。若 C 只有 40，收到 42 则命中 `ChunkMissingUpdate`，中间缺的 41 可能包含另一次局部写入。服务端[处理整批重入](../../src/storage/service/StorageOperator.cc#L1729)时还会核对其他条目，不能凭一个已提交的成员让整批通过。首个错误有时被同批其他条目的 `kAbortedByBatch` 掩盖，排查时要找实际失败成员。

| 转发结果 | 已 Persist 的前驱如何处理 |
|---|---|
| 链版本变化或短暂 RPC 故障 | [forwardWithRetry](../../src/storage/service/ReliableForwarding.cc#L88) 重新查后继，要求本地 `StorageTarget` 对象仍相同。等待可由链版本发布提前唤醒。配置的初始等待 100 ms、最大等待 1 s、总重试预算 60 s 属于[转发层](../../src/storage/service/ReliableForwarding.h#L20)，客户端另有截止时间。 |
| 尾端发现访问时间已超过条件，或没有可分配空间 | [shouldDiscardWrites](../../src/storage/service/ReliableForwarding.h#L40) 仅列出这两类返回码。前驱[等待 Discard 完成](../../src/storage/service/StorageOperator.cc#L1959)，删除本批待提交记录，保留旧值。 |
| 转发被中断，远端是否执行不确定 | 失败响应本身不能证明更新已撤销。[中断测试](../../tests/storage/service/TestUpdateReadLock.cc#L475)断言新建对象尚未在已提交查询中出现，但仍在 pending 列表里。 |
| 最后服务目标从 LASTSRV 恢复 | [TargetMap](../../src/storage/service/TargetMap.cc#L655) 在特定状态转换下调用 `resetUncommitted`。[Rust 实现](../../src/storage/chunk_engine/src/core/engine.rs#L1403) 会按传入链版本提交该前缀的待处理项，包括原有删除意图。仅凭 reset 这个名字很容易误判。 |

### 客户端和前驱各自计时

[客户端普通批写](../../src/client/storage/StorageClientImpl.cc#L1921)会把调用方选项与配置合并，进入 [sendOpsWithRetry](../../src/client/storage/StorageClientImpl.h#L1021)。按 [RetryConfig 构造值](../../src/client/storage/StorageClient.h#L858)，首轮预算 10 s、单轮上限 30 s、总预算 60 s。[退避器](../../src/common/utils/ExponentialBackoffRetry.h#L23)按已经消耗的时间裁剪下一轮预算。前驱转发的 60 s 从各自进入转发循环开始，两者可以重叠，不能相加预测调用耗时。

例如客户端第一轮用掉 2 s，剩下的基础等待为 8 s。[重试分类](../../src/client/storage/StorageClientImpl.h#L1159)发现 `kRoutingVersionMismatch` 这类快速重试错误时，把等待上限缩到首轮的一半即 5 s，再[随机选择约 2.5 至 5 s](../../src/client/storage/StorageClientImpl.h#L1289)。若同轮另有 `abortedByBatch()`，等待还会变为零。这里只重试保留下来的失败项，已成功或取消的操作不再发送。实际值需核对入口配置和调用覆盖。

发现路由版本不匹配或目标离线，客户端会请求异步刷新。即使代码写着 `co_await`，也要看等待到哪一步。[路由刷新测试](../../tests/storage/client/TestStorageClientRoutingRefresh.cc#L37) 故意卡住刷新完成信号，确认第二次尝试仍能成功返回。日志里出现刷新请求，并不能证明下一轮已经看见新路由。

## 5. 切链与补数据如何同时进行

**旧路由请求。** [getHeadForWrite](../../src/storage/service/StorageOperator.cc#L364) 允许旧版本的客户端写跟随当前仍为头的同一目标，拿锁后还会[更新整批的链版本](../../src/storage/service/StorageOperator.cc#L1401)。客户端版本超前、本地已失去头角色、等待后目标已经替换都需要单独处理。读默认用严格版本检查。[路由测试](../../tests/storage/service/TestIncorrectRoutingInfo.cc#L106)覆盖旧客户端写入现任链头和请求版本超前两种情况。

**在线增量写。** 假设 B 的后继 C 进入 SYNCING，X 原长 512 KiB，此时前台在文件块中部改 4 KiB。C 可能没有旧数据。如果只传这 4 KiB，余下的 508 KiB 不可推导。[needsSyncRead](../../src/storage/service/ReliableForwarding.cc#L277) 会识别局部写、截断、扩展等情况，B 在持锁期间[读取更新后的完整版本](../../src/storage/service/ReliableForwarding.cc#L325)，核对实际长度，携带版本、校验值、访问时间和 ETag，从偏移 0 发送。例中这一跳的数据载荷扩大到 128 倍，另有 B 的读取成本。此倍数仅适用于该例的同步转发，不能直接乘到整个集群吞吐上。

**后台存量修复。** [ResyncWorker](../../src/storage/sync/ResyncWorker.cc#L257) 依据配置选路径。[随仓配置](../../configs/storage_main.toml#L1036)默认关闭分页，走 `syncStart` 交换元数据的路径。启用分页后，[按覆盖范围推进游标](../../src/storage/sync/ResyncWorker.cc#L344)，以远端页的边界限制本地子页。仅本地有的补写，仅远端有的安排删除，双方都有的[结合版本、提交状态和校验值判断](../../src/storage/sync/ResyncWorker.cc#L83)。实际执行时 [forwardOnce](../../src/storage/sync/ResyncWorker.cc#L828) 再拿同一把 chunk 锁检查最新状态。扫描时计划删除、执行时源端已经重建的对象要跳过删除。最后[再校验目标并发送 syncDone](../../src/storage/sync/ResyncWorker.cc#L449)。

## 6. 用测试和指标定位最慢的一跳

在已启用测试、具备所需 RDMA 与 io_uring 环境的构建目录中，可从仓库根目录选择运行以下用例。先查看 [批次重入](../../tests/storage/service/TestBatchUpdateReentry.cc#L234)、[访问时间条件拒绝](../../tests/storage/service/TestUpdateReadLock.cc#L377) 和 [同步时短覆盖保留后缀](../../tests/storage/sync/TestPagedResync.cc#L385) 的断言，再看实际结果。

```bash
cmake --build build/dev --target test_storage_service test_storage_sync test_storage_client -j 4
./build/dev/tests/test_storage_client --gtest_filter='TestStorageClientRoutingRefresh.RetryContinuesAfterAsyncRefreshAdmission'
./build/dev/tests/test_storage_service --gtest_filter='TestBatchUpdateReentry.SameBatchTwice:*TestUpdateReadLock.TailTimestampRejectionDiscardsPendingBatchWrites/*:TestIncorrectRoutingInfo.ChainVersionChangeWakesForwardRetry'
./build/dev/tests/test_storage_sync --gtest_filter='TestFragmentedPagedResync.SyncingShortOverwritePreservesTheExistingSuffix:TestPagedResync.StaleChainVersionDoesNotCompleteDestination'
```

一次排查可以从 A 的 [storage.wait_chunk_lock、storage.do_persist、storage.do_commit](../../src/storage/service/StorageOperator.cc#L110) 和 [storage.reliable_forward、storage.update_remote、storage.syncing_read](../../src/storage/service/ReliableForwarding.cc#L17) 开始。若锁等待和转发耗时一起增长，沿同一链、请求标签和时间窗口再看 B、C 的本地写耗时及同步读。A 等 B 的时间已经包括 B 等 C 的时间，直接相加三个节点的转发分位数会重复计入下游等待。对照一组同等字节量的单热点和多 chunk 写，可以进一步分辨同键串行与整盘排队。
