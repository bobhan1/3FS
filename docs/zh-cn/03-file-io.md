# 03 从文件偏移到 chunk，理解三种客户端的完成语义

[返回导读](README.md) · [Python 与共享环](33-usrbio.md) · [RPC 生命周期](26-rpc.md)

假设一个训练进程写完 768 KiB，读进程却发现文件还是短的。先问四件事。写者用哪个接口？数据还在谁的缓冲区？Meta 收到了哪一版文件长度？读者沿用旧句柄，还是重新打开？[论文第 3.3、3.4 节](../3fs_paper.pdf) 解释了拆分数据和元数据路径的动机，本章按 vnext 的实现检查每一个返回点。

## 选入口时先画出进程边界

| 入口 | 谁持有网络客户端 | 应用交付的数据 | 完成信号与后续动作 |
| --- | --- | --- | --- |
| 普通 FUSE | 挂载进程 | read/write 经内核 FUSE 请求到守护进程，可能命中页缓存或缓存在挂载进程 | 系统调用返回字节数。检查显式 fsync 和 close 的错误 |
| USRBIO | 同一个挂载进程 | 应用把共享内存位置和文件偏移放入提交环，守护进程拆分 IO | 按完成项核对字节数，写端收齐后再同步文件属性 |
| [原生 fs::Client](../../src/client/fs/README.md) | 应用进程 | C++ 协程使用进程内的 mgmtd、Meta、Storage 客户端和注册缓冲池 | 等待 write，再显式等待 sync 或 close 并检查结果 |

普通 FUSE 和 USRBIO 共用挂载进程的 inode 状态与 Storage 客户端。USRBIO 省去的是大块数据逐次走内核 FUSE read/write 请求的路径，文件本身仍要在挂载点上打开。原生 FS 可以脱离挂载运行，应用则要管理网络运行时、身份与并发。三者讨论的是普通文件。面向 Blob 目录、KVCache 的接口还各有发布协议。

## 手算一次拆分

设文件的 chunk 大小 C = 512 KiB，读取半开区间 `[400,1168) KiB`。对字节偏移 x，[File::getChunkId](../../src/fbs/meta/Schema.cc#L62) 取 `floor(x/C)` 作为 32 位 chunk 序号，与 inode 和 layout.version 组成 ChunkId。另一路 [getChainId](../../src/fbs/meta/Schema.cc#L76) 先按序号选槽，取该槽对应的链索引，结合 tableId、tableVersion 构造 ChainRef，再由路由快照解析成 ChainId。layout.version 参与数据标识，tableVersion 参与选链，不能混用。

| chunk 序号 | 块内起点 KiB | 长度 KiB | 应用缓冲区起点 KiB |
| --- | ---: | ---: | ---: |
| 0 | 400 | 112 | 0 |
| 1 | 0 | 512 | 112 |
| 2 | 0 | 144 | 624 |

[FUSE 的 PioV::chunkIo](../../src/fuse/PioV.cc#L164) 先切 chunk，再按非零 `chunk_size_limit` 切小段。假设上限为 128 KiB，得到 `1 + 4 + 2 = 7` 个子 IO。[原生 FS 的 planBatch](../../src/client/fs/Client.cc#L108) 每次取块内剩余、请求剩余、注册缓冲剩余和该方向 `max_batch_bytes` 的最小值。这里计算的是传给 Storage 客户端的子 IO 数，后续合并、转发、重试都会改变线上的消息数。

<a name="fig-03"></a>

**图 03　同一段读在文件和应用缓冲区里的位置** · [图索引](README.md#按图阅读)

```text
                 chunk 0       chunk 1                      chunk 2
 file (KiB)      400           512                          1024          1168
                 |             |                            |             |
                 +-------------+----------------------------+-------------+
 read sizes      |     112     |            512             |     144     |
                 +-------------+----------------------------+-------------+
 sub-I/O         |     112     | 128  | 128  | 128  | 128   |  128   | 16 |
                 +-------------+------+------+------+-------+--------+----+
 buffer (KiB)    0             112                          624           768
```

挑一个边界验算。文件偏移 1024 KiB 是 chunk 2 的起点，对应缓冲区偏移 `1024 − 400 = 624 KiB`。最后的 16 KiB 来自第二次按上限切分。图中各格宽度只为标出边界，七段能否合批还取决于后续分组。

### 小文件为什么可能集中写在少数链上

普通布局取 `slot = chunkIndex % W`。vnext 的 [渐进条带算法](../../src/fbs/meta/Schema.cc#L208) 增加每个槽的初始配额 Q 和宽度增长因子 G。宽度从 1 增长到 W。每个阶段只轮转**新增加的槽**，让它们各获得 Q 个 chunk。达到 Q×W 后才在所有槽上轮转。以 Q=2、G=2、W=3 为例，与 [双挂载回归](../../tests/fuse/test_progressive_layout.py#L1) 的参数一致。

```text
chunk 序号     0 1 | 2 3 | 4 5 | 6 7 8 9 10 11
普通布局槽位    0 1 | 2 0 | 1 2 | 0 1 2 0  1  2
渐进布局槽位    0 0 | 1 1 | 2 2 | 0 1 2 0  1  2
```

这样前两个 chunk 只涉及一个槽。好处是小文件需要访问的链更少，代价是单个小文件早期可用的跨链并行度较低。宽度从 4 增长到 16 时，该阶段会轮转槽 4 到 15，不能把前两个阶段推广成永远连续写 Q 个 chunk 再换链。

[默认配置](../../src/meta/base/Config.h#L303) 是 `[0,0]`，目录没有显式策略时保留原映射，变更默认值只影响符合条件的新文件。另一个概念 `dynStripe` 限定当前授权或需查询的宽度，[按链查长度时](../../src/fbs/meta/FileOperation.cc#L124) 可以据此缩小范围。[Meta 默认关闭 dynamic_stripe](../../configs/meta_main.toml#L537)，只开启渐进映射并不会自动缩小查长请求的范围。关掉动态宽度也不能改变已经写入文件的 chunk 映射，否则旧数据会被读错。可对照 [授权和映射独立性测试](../../tests/meta/TestProgressiveStripe.cc#L128)。

## 普通 FUSE 写入的两次交接

**第一次发生在 libfuse 回调返回之前。** [hf3fs_write](../../src/fuse/FuseOps.cc#L265) 必须先保存请求数据，libfuse 随后会复用接收区。达到阈值的请求尝试复制进已注册的缓冲池，小请求走堆。池满时是否等待取决于策略和等待名额，名额耗尽会回退到堆。持有数据的 `WritePayload` 随异步任务入队，调用进程要等守护进程发出回复。[WritePayload::copy](../../src/fuse/WritePayload.h#L17) 里 `waits` 和 `heap_fallbacks` 能区分等待与额外拷贝。

**第二次发生在 inode 写缓冲和 Storage 之间。** [handleWrite](../../src/fuse/AsyncFuse.cc#L2711) 在共享 IO 门锁下处理写，使用每个 inode 的 `wbMtx` 保护写缓冲。默认生成配置里 [write_buf_size 为 1MB](../../configs/hf3fs_fuse_main.toml#L246)。连续小写可先复制进缓冲就回复。遇到不连续偏移、缓冲满或需要切到 O_DIRECT 写时会刷出旧数据。直接写或关闭缓冲时，这条分支等待 [PioV 执行](../../src/fuse/AsyncFuse.cc#L454) 并汇总各子 IO 的结果。

论文所说的 chunk server 完成 IO 后才应答，描述的是存储端。开启客户端写缓冲时，应用的 write 可能在该请求的尾部到达 Storage 之前成功。做检查点吞吐测试时只计最后一次 write 返回，可能把大量工作留在计时区间之外。

只读打开也有一处节省。已有 inode 的普通文件在 [handleOpen](../../src/fuse/AsyncFuse.cc#L2388) 中只有可写模式才调用 `openV2`。只读 open 仍可能先触发 lookup。后续同一挂载上的 [handleRead](../../src/fuse/AsyncFuse.cc#L2473) 发现缓冲里有待刷数据时，会按 IO 门锁、缓冲锁的顺序复查并先刷出。另一台机器的挂载进程接触不到这个缓冲。

## USRBIO 的环何时能复用

```text
应用线程      注册 fd / iov / ior → prep_io → submit_ios → wait_for_ios → 核对每个 CQE
                                     ↓                         ↑
挂载进程                     领取一批 SQE → 查 inode 和缓冲 → PioV → 发布完成项
                                                        ↓   ↑
Storage 客户端                                      batchRead / batchWrite
```

1. **注册。** `iov` 承载数据，`ior` 承载请求和结果，读写环方向分开。[库的注册协议](../../src/lib/api/FuseIo.cc#L73) 可在守护进程支持时使用 memfd 和管道通知，也可使用共享内存路径和信号量。[hf3fs_reg_fd](../../src/lib/api/hf3fs_fuse_io.h#L224) 默认不复制文件描述符，调用者要保持 fd 打开，用完先注销再关闭。
2. **填提交项。** [prep_io](../../src/lib/api/FuseIo.cc#L1261) 占用槽，保存缓冲 ID、缓冲偏移、inode、文件偏移、长度和 userdata。普通模式下工作线程可在 submit 前发现请求，写数据务必先准备好。严格批模式在 [submit](../../src/lib/api/FuseIo.cc#L1322) 才发布该批，`iorcreate5` 会强制启用，应用应由同一线程准备并提交这一批。严格批控制发布边界，不提供跨 IO 的原子性。
3. **执行。** [IoRing::process](../../src/fuse/IoRing.cc#L78) 解析文件和缓冲，按配置检查访问权限。写路径在存储请求前登记写操作，完成后调用 [finishWrite](../../src/fuse/IoRing.cc#L383)，再发布 CQE。普通文件沿用 PioV 拆分，提交环与 SSD 使用的 Linux io_uring 属于不同层。
4. **消费。** [wait_for_ios](../../src/lib/api/hf3fs_fuse_io.h#L250) 返回收割的结果个数，可能少于预期。用 index 或 userdata 关联原请求，逐个检查 result，直到对应 CQE 返回后才复用其数据区。prep 返回 `-EAGAIN` 表示本次尚未入环，应先提交已有请求、消费完成项再重试。收齐成功写入后，还要按业务需要对打开的文件做 fsync。

**一个会让程序一直等的例子。** 在非严格模式下使用 `io_depth=8`，应用只准备 7 项，调用 submit 后等 7 个完成项。[jobsToProc](../../src/fuse/IoRingQueue.cc#L90) 在正深度要求凑够 8 项且完成环也有空间，唤醒工作线程不能解除这个条件。批量不固定可评估 `0` 或负深度。负值绝对值给出上限，若还设了 timeout，未满批可能再等一段时间。已有在途作业时，零深度另受并发和最小领取量控制。

进程异常退出时，[rememberIovDir](../../src/lib/api/FuseIo.cc#L45) 持有的 `3fs-virt/iovs` 目录句柄提供清理信号。[IovsNode::releasedir](../../src/fuse/virt/IovsNode.cc#L277) 在同一所有者的最后一个目录句柄释放后才清扫，按 PID 加进程启动时间匹配，避免枚举目录结束或 PID 复用误删别人的缓冲。继承的 fd 可能延长寿命，正常退出仍应主动清理。

## 文件长度究竟何时发布

写入若跨多个 chunk，要分别考虑 Storage 里已写的字节、本地确认的末端、Meta inode 记录的长度以及读者缓存中的长度。它们可能在一段时间内不同。以生成的 [FUSE 配置](../../configs/hf3fs_fuse_main.toml#L19) 为起点，实际部署还需确认覆盖项。

| 触发 | 挂载进程实际做什么 | 容易误读的地方 |
| --- | --- | --- |
| [fdatasync](../../src/fuse/AsyncFuse.cc#L2880) | 默认 `fdatasync_update_length=false`，刷写缓冲后走 `flushOnly`，打开该选项才继续 DataSync | 默认不能依靠这次回调强制发布长度 |
| [fsync 或 FLUSH](../../src/fuse/AsyncFuse.cc#L884) | 先处理写缓冲，再按写入代数决定是否发 Meta sync | 同一代已经提交时可以省去 RPC，FLUSH 还有干净文件的快速分支 |
| [RELEASE](../../src/fuse/AsyncFuse.cc#L3018) | 回收句柄，可写文件调用 closeV2 处理写租约和仍未提交的属性 | 与 FLUSH 分开。某些失败会由该挂载点保留 pendingCommits 在后台重试 |
| [周期任务](../../src/fuse/AsyncFuse.cc#L1274) | 处理脏 inode 和待补交属性，默认 [周期 30 秒](../../configs/hf3fs_fuse_main.toml#L457) | 有排队和失败重试，周期不能作为跨客户端可见性的上限 |

[FUSE 的 sync](../../src/fuse/AsyncFuse.cc#L630) 用每个 inode 的 `syncMtx` 合并并发提交。能携带长度提示时，通常可以和其他写共享 IO 门锁。需要从 Storage 重新确定长度、当前又没有独占门锁时，先返回 `needExclusive`，外层释放共享锁后再独占重试。这个门锁只协调本挂载进程。

在 Meta 侧，[sync 与 close](../../src/meta/service/MetaOperator.cc#L461) 通过 [按节点和 inode 计算最高权重](../../src/fbs/meta/Utils.h#L280) 选出处理节点，必要时转发，按 inode [合批并唤醒等待者](../../src/meta/service/MetaOperator.cc#L150)。这既能减少同键 FDB 冲突，也为重试期间复用 Storage 查询结果提供顺序。[BatchedOp](../../src/meta/store/ops/BatchOperation.cc#L183) 核对成员版本，变化时丢弃旧尝试的长度推断，涉及截断版本变化等操作时还会对成员版本键加读冲突。

- **普通提示。** 同一 truncateVer 下，已有 1 MiB 和提示 1.5 MiB 可合并为 1.5 MiB。若之后截断到 64 KiB，旧版本的 1.5 MiB 提示不能把文件重新拉长。[resolveLength](../../src/meta/store/ops/BatchOperation.cc#L490) 单独处理截断，证据不足时回查 Storage。
- **全量查长。** [FileHelper](../../src/meta/components/FileHelper.cc#L180) 先等并发许可，再按相关链查询最后一个 chunk。取各链上 `chunkIndex × C + lastChunkLen` 的最大值，不能把有空洞的文件按实际存储字节求和。若 close 尾延迟突增，先看 `meta_server.query_length_queue_timeout` 及实际访问链数。
- **延迟更新 EOF。** [Meta 默认关闭 lazy_eof](../../src/meta/base/Config.h#L285)。即使 FUSE 配置里 `auto_lazy_eof=true`，仍需要进入 DataSync 分支、请求允许、具备可用提示且服务端满足条件。符合条件的小追加可以只保留定位尾块的锚点，回复已确认的更长长度。需要精确发布时，依据条件用 [零长度读取得 chunkTotalLen](../../src/fbs/meta/FileOperation.cc#L79) 或全量查询。最后写会话关闭时也会尝试发布，纯会话清理允许探测失败，见 [合批规则](../../src/meta/store/ops/BatchOperation.cc#L318)。

## 原生 FS 的反例，写失败但文件长了

[open_at](../../src/client/fs/Client.cc#L617) 接受明确的打开标志，拒绝 O_APPEND、O_SYNC 等无法按接口实现的语义。使用显式偏移，同一 File 上的操作由调用者串行化。[每个运行时的缓冲池](../../src/client/fs/Client.cc#L534) 配置为 64 个 64 MiB 缓冲。一次读写使用一个，超大请求按缓冲容量分批等待。应用与缓冲池之间仍有 memcpy，4 GiB 是池的名义容量，不能据此推断进程启动时的常驻内存。

[取消写测试](../../tests/integration/TestFsClient.cc#L509) 给出一个非常有用的交错。两个 chunk 里第一个成功，第二个指向不存在的链，在重试等待时取消。此时 `file.length()` 仍是 0。恢复真实布局后，在未取消的上下文执行 sync 或 close，得到的长度却是一个 chunk。原因是 [File::write](../../src/client/fs/Client.cc#L488) 在等待前记录写时间，整批成功后才推进本地长度。[publish](../../src/client/fs/Client.cc#L509) 知道自己写过，省略长度提示让 Meta 查询实际结果。没有本地写入时只刷新快照，不代替别的句柄发布长度。

读取同样有边界。[File::read](../../src/client/fs/Client.cc#L384) 受本地长度约束，默认短块提前结束，缺块报错。开启 fillZero 时先对缺块检查布局是否变化，迁移导致旧布局找不到数据就返回 `kInvalidFileLayout`，需要 sync 或重开。另一写者截断后，本地快照尚未刷新时，补零可能延续到旧长度。FUSE 开启 `read_hole_zerofill` 时则另有 [直接读采样](../../src/fuse/DirectRead.h#L43) 和 [撞上本挂载截断后重读](../../src/fuse/AsyncFuse.cc#L2571) 的逻辑，两者不可互推。

实际发布检查点可先写唯一临时文件，检查所有写结果，显式同步和关闭，再用同一文件系统内的 rename 发布。任一步失败都应保留“可能部分写入”的判断，先验证内容和长度再决定重试。多个文件需要应用自己协调，例如最后发布清单，读者仅消费清单指向且校验通过的那一代。

## 复核路径与实验

在仓库根目录、已配置测试的构建树中运行。第一组只验证映射，第二组需要集成测试环境。

```bash
cmake --build build/dev --target test_meta test_integration -j 4
./build/dev/tests/test_meta --gtest_filter='ProgressiveStripe.ExactStageBoundaries:ProgressiveStripe.GrantsCoverSparseOffsetsAndStayIndependentOfMapping'
./build/dev/tests/test_integration --gtest_filter='TestFsClient.CrossChunkReadStopsAtEofAndSyncPublishesLength:TestFsClient.CanceledPartialWriteStillPublishesLengthOnSyncAndClose:TestFsClient.ZeroFillRejectsChangedLayoutUntilSync'
```

还有一个独立的 [同挂载跨进程可见性实验](../../tests/fuse/test_read_write_visibility.py#L1)。使用专用测试挂载，关闭读缓存，分别将守护进程的 write_buf_size 设为 0 和 1MB。每次使用新的目录，脚本会保留数据。下例假定环境变量 MOUNT 已指向该测试挂载。

```bash
run_id=$(date +%s%N)
python3 tests/fuse/test_read_write_visibility.py "${MOUNT:?}/visibility-$run_id" \
  --workers 2 --files-per-worker 4 --output "/tmp/visibility-$run_id.json"
```

对照输出中的 `passed`、`files_checked`、`read_after_write_checks`。这个脚本让一个进程保持读句柄，另一个进程交替使用普通写和 O_DIRECT 覆盖。同挂载测试通过后，要验证跨挂载可见性还需要第二个独立的挂载进程，分别在 write、fdatasync、fsync 和重开后记录读到的字节与长度，保留每端的缓存配置。只测最终重开会漏掉最有价值的中间状态。
