# 21 热块缓存如何识别旧读、控制回填和释放内存

[返回导读](README.md) · [链复制](04-chain-replication.md) · [块引擎](07-chunk-engine.md) · [RDMA 路径](09-rdma.md) · [服务端限速](20-storage-qos.md)

先看一种容易漏测的交错。读请求 R 选中了旧版块 A，准备把它放进缓存。写请求 W 更新了同一个键，主动删除缓存项并成功提交新版 B。R 比 W 更晚完成，重新把 A 放进了缓存。此时一个新读请求会不会把 A 当成 B 返回？如果只看写路径的 `invalidate`，很难解释这次读的正确性。

3FS 让引擎先选出这次读应看到的块，再检查缓存副本能否替代磁盘读。理解这个顺序，就能解释为什么命中仍需读元数据、为什么没有改文件内容也可能使缓存失效，以及为什么淘汰缓存项后进程内存不一定马上下降。

## 1. 一次查找涉及三种对象和两个键

从 [batchRead](../../src/storage/service/StorageOperator.cc#L605) 开始沿调用向下读。服务端获取目标映射快照，解析链、检查目标可读状态，按目标收集读任务。[准备元数据](../../src/storage/service/StorageOperator.cc#L656)可以分成多个任务，最后一个任务唤醒等待者。所有准备工作汇合后才进入缓存查找。普通读使用已提交数据。允许读取未提交数据的调试分支同时要求绕过磁盘和 RDMA，此时缓存也被绕过。

| 对象 | 从哪里来 | 保证什么 |
|---|---|---|
| 当前读的 `ChunkHolder` | [引擎查询](../../src/storage/store/ChunkEngine.cc#L289)以目标前缀和 chunk ID 定位对象，[Rust 返回原始 Arc 指针](../../src/storage/chunk_engine/src/cxx.rs#L315) | 本次读拥有真实块的强引用，版本、ETag、长度、校验值也从这份元数据获取 |
| 缓存条目的 `data` | [HotChunkCacheEntry](../../src/storage/service/HotChunkCache.h#L26) 保存独立字符串，缓存表和读者通过 `shared_ptr<const ...>` 共享 | 读者取走条目后，即使该项被淘汰，仍可安全使用字节 |
| 缓存条目的 `identity` | 从拥有强引用的读句柄[降级得到 WeakChunk](../../src/storage/chunk_engine/src/cxx.rs#L343) | 识别当初复制字节的那次 Arc 分配，不靠缓存长期占住旧磁盘空间 |

[缓存键](../../src/storage/service/HotChunkCache.h#L74)由链 ID 原始字节加 chunk ID 构成，不含链版本、目标前缀、UID 和偏移。因此同一块的不同切片能复用整个值。不过同一个逻辑键也能跨越多次改写，单凭键无法确定内容。服务端拿着本次强引用，在[分片锁内查表](../../src/storage/service/HotChunkCache.cc#L46)，调用 [WeakChunk::matches](../../src/storage/chunk_engine/src/cxx.rs#L109) 比较地址，随后调用方还会[核对缓存字节数与当前块长](../../src/storage/service/StorageOperator.cc#L714)。

为什么不直接保存一个裸地址？旧对象释放后分配器可以重用地址。Rust 的 Weak 在旧 Chunk 值被销毁后仍保留 Arc 的分配身份，比较时只看地址，不解引用已销毁的对象。反过来，长期保存强引用会让旧块的物理资源跟着缓存在内存中的驻留时间走。[ChunkHolder](../../src/storage/store/ChunkHolder.h#L48)只允许拥有真正读引用的句柄执行降级。转发时借来的指针和 `WritingChunk` 的内部地址没有这样的所有权，不能交给 `Arc::from_raw`。

## 2. 把旧读回填的竞态拆成五步

| 时刻 | 正在发生的事 | 此刻能依赖什么 |
|---|---|---|
| t0 | R 拿到 A 的强引用，缓存未命中，取得回填资格 | R 保存的读句柄决定它的读取对象 |
| t1 | W 覆盖同一范围，更新任务结束时[主动失效](../../src/storage/service/StorageOperator.cc#L2147) | 失效只会删除当时已经在表里的条目 |
| t2 | W 完成提交，引擎对后来的新读返回 B | A 的旧读取仍可能在进行，[覆盖写分支](../../src/storage/chunk_engine/src/core/engine.rs#L835)对旧读者保留原有数据 |
| t3 | R 完成传输，拿着 A 的强引用将完整字节和 Weak(A) 插回 | 表里可以短暂存在已过时条目 |
| t4 | 新读 S 已从引擎得到 B，查表遇到 Weak(A) | 地址不匹配，在锁内摘除旧条目，记录 stale，S 继续按 B 读 |

<a name="fig-21"></a>

**图 21　旧值可以插回缓存，新读为何仍能识别它** · [图索引](README.md#按图阅读)

```text
      R (old read)            W (write)             S (new read)
t0    hold Arc(A), miss
      |
t1    |                       invalidate(key)
t2    |                       commit B
      v
t3    insert bytes(A) + Weak(A)
                        |
t4                      |                           hold Arc(B)
                        |                           |
                        +------> matches? <---------+
                                    |
                                    v
                              false (stale)
                              remove under lock
                              read B
```

从 t3 和 t4 的两条线向中间看，`matches` 左侧是缓存中保留的弱引用，右侧是 S 从引擎拿到的当前读句柄。两次访问使用同一个缓存键，但指向不同的 Arc 分配。S 会在查表时摘掉旧条目，随后继续读取 B。

[InsertLookupAndPointerCheck](../../tests/storage/service/TestHotChunkCacheCleanup.cc#L104)把这个顺序固定下来。测试先获取旧条目，再更新、失效、手动插回旧值，最后用当前读句柄查找，断言返回空、过期计数为 1、表中条目数为 0。它验证了最关键的交错，无需靠两个线程的睡眠时间碰运气。

还有两种容易混淆的情况。一种是 R 在 t0 已经命中，W 随后删表。R 仍持有那份不可变的字节，可以完成先前选定的读。另一种是内容和版本都没有变化，但读取时要求更新访问时间或次数。[Rust 的 batch_get](../../src/storage/chunk_engine/src/core/engine.rs#L448)在时间戳或计数实际变化时克隆 Chunk，建立新的 Arc，并更新元数据缓存。下次比较身份可能失败。此时丢失一次缓存命中是保守选择，单看 stale 增长无法断定发生了数据覆盖。

## 3. 读多少次才值得额外读完整块

[默认配置](../../configs/storage_main.toml#L581)关闭热块缓存。开启后，进程未停止且容量大于零才满足 [enabled](../../src/storage/service/HotChunkCache.h#L72)。下面沿[准入循环](../../src/storage/service/StorageOperator.cc#L690)逐项排除。

- 保存在块元数据里的内联内容直接跳过，既不查表也不参与这里的 TopK。磁盘块即使通过 RPC 内联返回，依然可能命中缓存。两处“内联”描述的是不同环节。
- 成功准备且有独立读句柄的任务才会查缓存。命中后直接继续，不给热度统计加一次。其他非内联任务还有一条 `topChunks.add` 分支，包含缓存关闭或准备未成功的情况。因此这个计数和真实成功的磁盘读次数存在偏差。
- UID 小于 10 可以消费已经命中的结果，也可以走热度统计，但不能发起回填。有效返回长度要大于 0，当前块长不能超过 `min(max_chunk_size, 64_MB)`，默认配置上限为 4 MiB。这个大小条件用于新回填，查已有条目发生得更早。
- `admission_read_ratio` 为正时，只比较本次 `dataLength / chunkLen` 与阈值。默认值为 0 时，使用当前统计周期的估计读次数，默认要求至少 100。两者只选一个。比方说 1 MiB 块从偏移 896 KiB 起请求 512 KiB，实际可返回 128 KiB，覆盖率只有 12.5%，设 0.5 就不会因这次读回填。

### 一次计数为什么可能增加 4

[TopK::add](../../src/storage/service/TopK.h#L60)先采样，再按多个哈希种子在 Count-Min Sketch 的各行各加一。[count](../../src/storage/service/TopK.h#L91)取各行计数中的最小值，除以采样概率还原。按[默认值](../../configs/storage_main.toml#L1085)，4 行、每行 65536 个 32 位计数器，计数表本身约 1 MiB。采样率 0.25，忽略碰撞时，观察到 24 个样本等价于估计 96 次读，下一次采中就到 100。真实第 100 次请求没有特殊意义，采样会带来上下波动，碰撞可能抬高计数。

准入检查在当前请求执行 `add` 后进行，无须等热点日志打印。周期性的 [TopK::log](../../src/storage/service/TopK.h#L106)另有候选、排序和打印阈值，结束时清零计数表并应用新的采样参数。统计窗口默认一分钟，[CheckWorker](../../src/storage/worker/CheckWorker.cc#L346)负责触发。将 `k` 设为 0 后，计数方法返回 0，正数计数门槛就过不去。覆盖率模式仍可独立使用。窗口边界的清零与并发增加不构成全局快照，不能据此做精确用量结算。

### 同一个热点是否只会触发一次磁盘读

[tryBeginPopulate](../../src/storage/service/HotChunkCache.cc#L89)先判断完整条目能否装进对应分片，再在全局集合中登记键。默认最多同时登记 64 个。已有相同键时不重复回填，其他读者仍可走普通磁盘读，它们没有等待第一个读者完成的共享 Future。一个热键突然并发 500 次，回填只扩张一个请求，不能据此推断只会有一次磁盘访问。

[退出守卫](../../src/storage/service/StorageOperator.cc#L695)遍历成功登记的键，确保后续限速失败、缓冲分配失败或传输提前返回时也能注销。容量检查失败以及集合未满时的重复键不会增加 `populate_drops`，达到并发上限才走该指标。用它判断“为什么没缓存”时，必须另外检查大小、覆盖率、UID 和读句柄条件。

## 4. 回填直接改变这一次前台读的成本

[updateReadLength](../../src/storage/aio/BatchReadJob.cc#L78)先算用户实际可见的 `dataLength`，再算对齐所需的头尾填充。获得回填资格后，[expandForCachePopulate](../../src/storage/aio/BatchReadJob.cc#L159)把头长度改成请求偏移，尾长度补到整块对齐后的末端。于是 `alignedOffset` 降到 0，`alignedLength` 覆盖整块，`dataLength` 不变。

设块长 4 MiB、偏移 64 KiB、实际返回 4 KiB，假设未启用分片校验且普通读按 4 KiB 对齐。普通读取 4 KiB，触发回填的那一笔要读 4 MiB，前台磁盘字节放大到 1024 倍。若只按磁盘字节比较，且之后每笔都能命中且原本也只读 4 KiB，则还需要 1023 次命中才能抵消第一次额外读取的字节。机械盘减少寻道可能更早获得延迟收益，快速设备上的内存拷贝和校验也可能推迟收益。计数策略适合拿访问历史下注，比例策略能直接约束单次额外读取量。

扩张发生在[磁盘 QoS 拆段](../../src/storage/service/StorageOperator.cc#L420)和[申请缓冲](../../src/storage/service/StorageOperator.cc#L785)之前，磁盘预算看到扩张后的长度，网卡预算仍按发送的有效长度计算。回填可能让本来能通过的短读遇到磁盘限速。命中请求跳过磁盘计费，但 RDMA 发送仍可能受[网卡限速](../../src/storage/service/StorageOperator.cc#L739)影响。

[AioReadJob::setResult](../../src/storage/aio/BatchReadJob.cc#L168)对回填任务用未填充的 `chunkLen` 个字节重算整块校验值，与当前块元数据比较。不匹配就清除回填标志，返回 `kChecksumMismatch`，并[进入读错误下线处理](../../src/storage/service/StorageOperator.cc#L916)。所以发起一个小范围读也可能发现该范围以外的数据损坏。通过校验后，返回给用户的长度与校验仍对应原请求。

真正的[插入](../../src/storage/service/StorageOperator.cc#L1083)在批读传输处理之后，再次检查回填标志、结果、缓冲区和当前容量，降级得到身份并复制完整字符串。传输失败也能使一次原本成功的磁盘读放弃回填。例如本版 [RDMA post 失败处理](../../src/storage/service/StorageOperator.cc#L1068)逐项复制错误，所有相关任务的 `lengthInfo` 都进入失败状态。

## 5. 命中后还要做哪些工作

[分流条件](../../src/storage/service/StorageOperator.cc#L737)累加整批命中项的对齐长度，和[固定的 1 MiB 阈值](../../src/storage/service/StorageOperator.cc#L49)比较。小于等于阈值时，先把未命中任务投递到 AIO 工作线程，然后在[当前读处理路径](../../src/storage/service/StorageOperator.cc#L852)处理命中项，最后等待整批完成。超过阈值时一起入队，由 [AioStatus](../../src/storage/aio/AioStatus.cc#L129) 识别缓存项并跳过物理读。看到命中任务经过 AIO 线程，不代表它真的提交了设备 I/O。

[setCachedResult](../../src/storage/aio/BatchReadJob.cc#L371)取原偏移开始的有效切片。需要 RDMA 时把有效字节复制到本地注册缓冲区起点，[rdmaBuffer](../../src/storage/aio/BatchReadJob.cc#L155) 对命中项使用偏移 0。需要对齐数据做分片校验时可以直接访问缓存中的完整字节。RPC 内联返回则通过 [copyToAllocatedBuffers](../../src/storage/aio/BatchReadJob.cc#L393) 直接复制到响应。准备好 [Pull 数据源](../../src/storage/service/StorageOperator.cc#L958)或[常规发送批次](../../src/storage/service/StorageOperator.cc#L1018)后，就能提前释放读任务对缓存条目的引用。

[混合批读测试](../../tests/storage/service/TestHotChunkCache.cc#L275)设计了一个精确的边界。热块长度为 64 KiB 加 987 字节，从 64 KiB 前 37 字节请求 2 KiB。实际只有 1024 字节，目标缓冲的后半段必须保持 `0xA5`。同批还有冷块、内联返回和从 EOF 开始的读。测试[检查实际字节、未写区域和校验值](../../tests/storage/service/TestHotChunkCache.cc#L338)，再通过额外 8 个跨校验分片的命中项跨过读池阈值。只断言请求成功，发现不了重复加偏移或向用户多复制了对齐尾部的问题。

## 6. 内存从哪里扣，又在何时真正释放

[分片定义](../../src/storage/service/HotChunkCache.h#L116)把容量平均分给固定数量的 LRU，每个分片有自己的互斥锁。按 `key.size() + chunkSize + 128` 估算一项成本。默认总容量 4 GiB、64 个分片，平均每片 64 MiB。一个分片放不下 16 个完整的 4 MiB 条目，因为还要给键和估计开销留空间。即使其他分片空闲，这一片仍可能淘汰。分片数量是构造选项，不能当作热更新旋钮。

[插入逻辑](../../src/storage/service/HotChunkCache.cc#L105)在锁内复查容量，先移除同键旧值，再从 LRU 尾部逐项摘除，直到新项能放下。旧条目先移到局部容器，锁外释放引用。每次删除立即扣减缓存表的估计字节数。仍被读者持有的字符串、正在回填的缓冲、哈希表和分配器开销都可能使进程实际用量高于 `memory_bytes`。按默认并发和满尺寸，64 个 4 MiB 回填同时在途，仅逻辑块数据就对应 256 MiB，缓冲池的物理占用还取决于分配方式。

[配置回调](../../src/storage/service/HotChunkCache.cc#L26)看到 `enable=false` 会清表。单独降低容量不会马上遍历所有分片执行裁剪，后续适合插入的新值会在对应分片触发淘汰。把 `capacity` 调到 0 会使 `enabled()` 为假，也会跳过后台扫描，不能拿它代替清表动作。

[CheckWorker](../../src/storage/worker/CheckWorker.cc#L141)按间隔调用 [evictUnreferenced](../../src/storage/service/HotChunkCache.cc#L156)，每片每轮最多检查 `min(256, floor(16384 / 分片数))` 项，按最近使用到最久未用的顺序推进游标。默认间隔一秒，一片静止的 1000 项至少需要 4 轮扫完，间隔也受工作线程其他任务影响。命中会提升条目顺序，删除会使迭代器失效，查找和[移除](../../src/storage/service/HotChunkCache.cc#L211)都对正好指向该项的游标做了处理。只有弱引用对应的强引用数降为零，后台扫描才清理该项。间隔为零关闭定期扫描，容量和条目数仍会上报。

## 7. 分开验证正确性、回收与收益

以下用例可在已完成依赖配置的隔离测试环境中按层运行。第二条测试命令涉及服务和网络路径。

```bash
cmake --build build/dev --target test_storage_service -j 4
./build/dev/tests/test_storage_service --gtest_filter='TestTopKCms.*:TestHotChunkCacheLru.*:TestHotChunkCacheCleanup.*'
./build/dev/tests/test_storage_service --gtest_filter='TestHotChunkCache.*:TestUserQos.HotChunkCacheHitsBypassExhaustedReadBudgets'
```

- [区分物理块和缓存字节的寿命](../../tests/storage/service/TestHotChunkCacheCleanup.cc#L231)。持有旧读句柄执行覆盖，确认新旧位置不同。释放旧读后物理位置数减少，Weak 过期。即使接着清理缓存使表内字节数归零，先前保存的缓存指针仍能读出旧字符串。
- [区分自动清理和读时失效](../../tests/storage/service/TestHotChunkCache.cc#L498)。测试关闭后台验证读，控制旧强引用的释放时刻，仅更新元数据建立新 Arc，随后观察不再发起业务读时的清理结果。[游标测试](../../tests/storage/service/TestHotChunkCacheCleanup.cc#L314)则在两次扫描之间提升、删除、替换三个相邻条目，检验下一轮仍能找到更旧的过期项。
- [区分回填权与命中权](../../tests/storage/service/TestHotChunkCache.cc#L417)。UID 9 先读，表保持为空。换普通用户读后产生条目，再由 UID 9 读取，命中计数上升。这个实验同时覆盖次数和比例两种准入模式。

分析收益时对照[计数器](../../src/storage/service/HotChunkCache.cc#L14)的增量。一次有效查找会进入 `hits`、`misses`、`stales` 三类之一，计算身份匹配比例时分母应包含三者。命中数可能包含零长度读，`served_bytes` 在结果校验和网络完成前累加，也不能直接当作成功送达的字节。建议在同一访问轨迹下依次比较关闭缓存、按次数准入、按覆盖率准入，分别记录用户完成字节、磁盘实际读字节、回填次数、过期率、内存峰值和高分位延迟。命中率上升而物理读字节也上升时，优先检查回填扩张与热点的复用间隔。
