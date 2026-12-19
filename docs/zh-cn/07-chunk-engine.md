# 07 Rust Chunk Engine 如何写盘、保护旧读者和回收空间

[返回导读](README.md) · [热块身份校验](21-hot-chunk-cache.md) · [Rust 对象与内存](32-memory.md)

从一个小写入开始。已有 512 KiB 数据，客户端要改中间的 4 KiB。引擎要分配多大空间、读多少旧数据、校验哪些字节？写到一半进程退出，谁知道旧位置还能不能用？理解这些问题需要同时跟踪**逻辑内容、物理位置和引用的生命周期**。

本章关注一个存储目标内的实现。仓库升级到 `vnext` 还有一个实际限制。[StorageTarget::load](../../src/storage/store/StorageTarget.cc#L241) 拒绝加载未显式启用 `only_chunk_engine` 的旧目标。旧文件布局需要迁移。仅修改 `target.toml` 的布尔值不会搬迁任何数据。

## 1. 从 C++ 请求找到文件偏移

[ChunkEngine::update](../../src/storage/store/ChunkEngine.cc#L393) 先拼接 `prefixId` 和应用的 chunk ID。根据 [PhysicalConfig::prefix](../../src/storage/store/PhysicalConfig.h#L24)，`engine_id` 非零时用它，否则取 `chain_id`。两条链上相同的应用 ID 不足以唯一定位一条本地数据库记录。随后 C++ 把普通写的长度和偏移、版本、ETag、操作标志、校验值传给 Rust。截断则把目标长度放进 `offset`，把请求长度置零。

```text
应用 chunk ID 加本地前缀
  └─ MetaCache / RocksDB 的 ChunkMeta
       ├─ inline_data                         小对象直接存入元数据
       └─ pos + additional_positions          一个或多个物理位置
            └─ slot 大小 → cluster 文件 → group 编号 → slot 下标
```

这里的 cluster 是本机文件。一个 [Position](../../src/storage/chunk_engine/src/types/position.rs#L9) 用 64 位保存大小编码、文件号、组号和槽位下标。文件中偏移等于 `slot_size × (group × 256 + index)`。例如一组 256 个 512 KiB 槽共 128 MiB，组号 3、下标 5 对应文件内 386.5 MiB。若 chunk 持有多个位置，请求跨过第一个位置末尾，还要在[后续位置](../../src/storage/chunk_engine/src/alloc/chunk.rs#L810)继续读。

[GroupState](../../src/storage/chunk_engine/src/types/group_state.rs#L55) 用四个 u64 表示 256 个槽。分配时对位图取反，通过 `trailing_zeros` 找空位。[ChunkAllocator](../../src/storage/chunk_engine/src/alloc/chunk_allocator.rs#L224) 从可用组分配，填满一组就将其移出活跃集合。没有活跃组时，[GroupAllocator](../../src/storage/chunk_engine/src/alloc/group_allocator.rs#L29) 先取已经分配空间的空组，用完后才可能同步扩展文件。禁止新分配且空组耗尽会返回 `NoSpace`。因此看见分配延迟突刺时，要把对应尺寸的空组供给和全盘剩余空间分开查。

### 选择大小的四条路径

| 路径 | 新建对象如何占空间 | 代价 |
|---|---|---|
| 标准单槽 | 按结果长度向上取 2 的幂，最小 64 KiB，最大 64 MiB。[共 11 档](../../src/storage/chunk_engine/src/types/constants.rs#L4)。 | 分类少，但 257 KiB 新对象通常要占 512 KiB。禁止新分配时部分小请求还有一次[尝试 512 KiB 档](../../src/storage/chunk_engine/src/alloc/allocators.rs#L145)的机会。 |
| ExactChunkSize | [至少 32 KiB，向上对齐到 4 KiB](../../src/storage/chunk_engine/src/alloc/allocators.rs#L162)。257 KiB 对应 260 KiB。 | 减少槽内空闲。更多不同尺寸会按需建立更多分配器和文件。 |
| 固定 64 KiB extent | 257 KiB 需要五个槽，即 320 KiB。已有完整槽有机会在局部修改时继续共享。 | 多个位置要分别管理，跨槽读取可能拆出更多 I/O。 |
| InlineChunk | [显式指定](../../src/storage/chunk_engine/src/core/engine.rs#L917)的非空整块替换可把最多 8 KiB 内容放进元数据。 | 无需为内容分配磁盘槽，RocksDB 批次和后续压实需要处理这些字节。 |

以上是可容纳请求的正常布局算例，不含预分配空组、元数据和其他副本。[配置模板](../../configs/storage_main.toml#L1069)里 `exact_chunk_size`、`enable_append_optimization`、`use_64kib_extents` 均为 false。Exact 可由配置或请求标志启用。[Rust 选路](../../src/storage/chunk_engine/src/cxx.rs#L11)规定 Exact 优先于固定 64 KiB。另一个容易混淆的细节是，RPC 内联传输只决定字节怎么到服务端，是否存进 RocksDB 由 [InlineChunk 标志](../../src/storage/store/ChunkEngine.cc#L433)决定。

## 2. 4 KiB 的改动为什么会读写 512 KiB

沿 [Engine::update_chunk 的分支](../../src/storage/chunk_engine/src/core/engine.rs#L775)逐步看。假设旧数据恰好 512 KiB，普通覆盖从偏移 128 KiB 开始写 4 KiB，旧版分片校验齐全，没有未决追加。以下只算**一个副本上数据文件的读写请求字节数**，排除网络、元数据、文件系统和 SSD 内部写放大。

| 本地布局和操作 | 旧数据读取 | 新数据写入 | 推导 |
|---|---:|---:|---|
| 标准单槽，局部改 4 KiB | 512 KiB | 512 KiB | 保留前缀和后缀，构造新的完整槽。数据文件写入量是用户请求的 128 倍。 |
| 已经是八个 64 KiB 槽，同样改 4 KiB | 64 KiB | 64 KiB | 只有第三个槽需要合并旧数据，其他七个原样引用，写入量为请求的 16 倍。 |
| 相同八槽布局，从偏移 62 KiB 写 4 KiB | 128 KiB | 128 KiB | 跨越 64 KiB 边界，两段各保留部分旧字节。 |
| 相同八槽布局，恰好覆盖整个第三槽 | 0 | 64 KiB | 该槽所有逻辑字节由新数据提供，其他位置可复用。 |
| 标准单槽，从头写满 512 KiB | 0 | 512 KiB | 完整覆盖可跳过旧数据读取。 |

[单槽 COW](../../src/storage/chunk_engine/src/alloc/chunk.rs#L251) 先确定结果长度。普通覆盖取旧长度与写入终点的较大者，缩短取目标长度，Put 或同步替换取本次写入终点。需要保留旧内容时，先校验传入数据，再按对齐长度读旧数据，按旧逻辑长度验证 CRC32C，最后合并、清零容量尾部、写新槽。这里的校验顺序防止把旧盘损坏的字节带到新版本并为它们生成一份看似正确的新校验值。

[固定 64 KiB 路径](../../src/storage/chunk_engine/src/alloc/chunk.rs#L459)对每片分别判断。只有原位置与片起点匹配、大小为 64 KiB、内容未改、片长不变且无需隔离未决尾部时才可直接共享。部分覆盖要验证被读回的旧片，整片替换则可直接构造。最后[组合各片 CRC](../../src/storage/chunk_engine/src/alloc/chunk.rs#L594)得到完整内容的校验值。旧数据缺分片校验且需要保留旧字节时，可能退回整块读取。旧对象原来只有一个大槽时，第一次改写也可能承担布局转换成本。表中的 16 倍适用于已经满足前提的对象。

这条路径还有一个容易忽略的内存成本。[Chunk::BUFFER](../../src/storage/chunk_engine/src/alloc/chunk.rs#L49) 是线程局部的 64 MiB 对齐缓冲区，同一文件另有按需初始化的共享零缓冲区。假如 32 条线程都初始化了自己的 BUFFER，仅这些缓冲区就申请了 2 GiB 容量。它们按访问线程复用，不能按协程数相乘。[分配实现](../../src/storage/chunk_engine/src/utils/aligned.rs#L9)未在申请时填满所有页，实际驻留量还要结合触及范围和进程内存指标检查。

### 追加和截断有不同的并发风险

- **追加。** 若旧版逻辑长度小于容量，追加可写到旧读者看不见的尾部。超过容量后，在启用相应优化且符合条件时，[append_growing](../../src/storage/chunk_engine/src/alloc/chunk.rs#L408) 保留原位置并补位置。普通增长路径按已有容量增加一段，固定模式每次加 64 KiB。旧数据长、偏移及缓冲区满足对齐时，[safe_write_impl](../../src/storage/chunk_engine/src/alloc/chunk.rs#L704) 用 `pwritev` 组合补零区、用户数据和容量尾部。旧长度没有对齐时可能先读回最后一个 [4 KiB 对齐单元](../../src/storage/chunk_engine/src/utils/aligned.rs#L4)。
- **缩短后再追加。** 读者 R 已持有原 128 KiB 对象。若写者只把同一位置的长度改成 64 KiB，接下来追加的 4 KiB 会覆盖 R 仍有权读取的字节。普通缩短走 [COW](../../src/storage/chunk_engine/src/core/engine.rs#L835)，固定分段路径则可以共享完整前缀，隔离新的不完整尾段。[truncate_cow 测试](../../src/storage/chunk_engine/tests/truncate_cow.rs#L32)一直持有旧读者，验证截断、追加后的旧内容。
- **上次追加处于 pending。** 旧提交版本看起来空闲的尾部可能已经写入可恢复的数据。即使关闭追加优化，[append_needs_pending_isolation](../../src/storage/chunk_engine/src/core/engine.rs#L885) 也要检查这部分空间。替换请求若在自己的日志落盘前失败，重启仍须能恢复上一次追加。

## 3. 谁负责保持物理位置有效

读路径 [get_raw_chunks](../../src/storage/chunk_engine/src/cxx.rs#L289) 通过 `Arc::into_raw` 把已持有强引用的指针交给 C++。[ChunkHolder](../../src/storage/store/ChunkHolder.h#L46) 不能复制，可以移动，析构时释放对应引用。转发同步读取也可能只是借用写对象的指针。把借用指针当作拥有独立 Arc 的指针释放，会破坏所有权。这个区别一直延伸到缓存，[HotChunkCache::lookup](../../src/storage/service/HotChunkCache.cc#L62) 需要确认弱引用仍匹配本次取得的对象。相同 ID 的新对象即使长度相同，也不能仅凭键和长度复用旧字节。

需要再看一层。两个不同的 Chunk 对象可以共享一段物理位置，所以单个 Arc 的强引用数不足以决定能否回收槽位。[ChunkAllocator 的生命周期管理](../../src/storage/chunk_engine/src/alloc/chunk_allocator.rs#L360)另行跟踪位置所属的 owner、引用数，以及该位置是否仍属于已提交映射。

| 位置状态 | 最后一个内存引用消失后 |
|---|---|
| 新分配、尚未成为已提交位置 | 若也没有待写对象继续持有，槽位可以释放。 |
| 已经提交，当前只是在淘汰元数据缓存 | 删除引用计数记录，保留分配位图中的占用。下次可从 RocksDB 重新取得。 |
| 已从已提交映射移除，仍有旧读者持有 | 等最后一个引用释放再归还槽位。逻辑删除和可复用有时间差。 |

<a name="fig-07"></a>

**图 07　单槽覆盖时，旧读者仍持有原来的物理位置** · [图索引](README.md#按图阅读)

```text
                 before              copy on write           after commit

reader R ------> S1 -------------------- S1 -------------------- S1
                  ^                       |                       |
                  |                       | read 512 KiB          | last drop
committed map ----+                       v                       v
                             4 KiB ---> merge                    free
                                          |
                                          | write 512 KiB
                                          v
                                         S2 -------------------- S2
                                                                  ^
                                                                  |
                                                  committed map --+
```

沿上排跟踪读者 R，沿下排跟踪新槽 S2。元数据批次成功后，[`publish_positions`](../../src/storage/chunk_engine/src/core/engine.rs#L1113) 将 S2 标成已提交，把 S1 标成已删除。如果此时仅剩 R 持有 S1，R 释放引用后，分配器才能复用 S1。

这也解释了为什么大量长时间在途的读会影响回收。观察到删除成功后可用空间没有马上上升，还应区分读者引用、尚未释放的空组和文件系统实际归还的块。

## 4. 跨语言提交与崩溃窗口

[batchPersistAndCommit](../../src/storage/store/ChunkEngine.cc#L555) 把一次收集的工作分成两组。Persist 借用 `WritingChunk`，Commit 通过 `releaseWritingChunk` 移交所有权。Rust 的 [CXX 桥](../../src/storage/chunk_engine/src/cxx.rs#L452) 对后者用 `Box::from_raw` 接管。一次 [persist_and_commit_chunks](../../src/storage/chunk_engine/src/core/engine.rs#L1288) 能合并不同请求的两种阶段，先准备 Commit 的元数据，再追加 Persist 的记录，提交一个 RocksDB WriteBatch，成功后更新内存。用于同一条链写的 Persist 和 Commit 之间还隔着网络转发。

| 中断点 | 引擎中有什么 | 恢复时应关注什么 |
|---|---|---|
| 数据文件写完，Persist 之前 | 已产生新字节，尚无本次写的持久待处理记录。 | 对已提交对象的寻址仍依赖旧元数据。新写出来的字节本身不构成一次提交。 |
| Persist 成功，Commit 之前 | [writing_chunk_key](../../src/storage/chunk_engine/src/meta/meta_store.rs#L1022) 保存 `(ChunkMeta, is_remove)`。旧已提交记录仍在。 | 需同时恢复待写位置和删除标志。一次删除若丢失标志，恢复含义就变了。 |
| Commit 元数据批次成功 | [提交准备](../../src/storage/chunk_engine/src/core/engine.rs#L1179)将内容映射、位置占用变化、相关索引和清理待写记录放到同一批次。 | 重启按数据库中的已提交映射重建。本地提交与其他副本收到响应仍有时差。 |

两类日志要分清。引擎的 writing 记录用于恢复待处理操作，常规非内联数据主体位于数据文件中。另有 RocksDB 自己的 WAL 保护数据库更新。[sync_when_write](../../src/storage/store/StorageTarget.cc#L406) 传给引擎的元数据批写。单个 WriteBatch 的原子性不能直接推出独立数据文件、底层设备缓存和其他节点在断电时具有同一个原子边界。

[WritingChunk::drop](../../src/storage/chunk_engine/src/alloc/writing_chunk.rs#L47) 在提交成功后移除对应内存项，失败时已有的 holder 可以保留并标记 `abort`。[Engine::open](../../src/storage/chunk_engine/src/core/engine.rs#L105) 先暂时占住仅 pending 引用的位置，再加载分配器、重建提交与待处理引用，最后撤销临时预留。已与提交版本共享的位置不应重复分配。后续处理可以根据上层决定提交或丢弃待处理操作，单纯重新打开数据库不会替整条链作出决定。

## 5. 后台整理和恢复为什么会碰到同一个对象

**整理数据文件。** [get_compact_task](../../src/storage/chunk_engine/src/alloc/chunk_allocator.rs#L436) 在保留空间超过阈值时，从活跃组取最大组号并冻结它，避免前台继续往里面分配。[compact_groups](../../src/storage/chunk_engine/src/core/engine.rs#L298) 经位置反向索引找到 chunk，迁移前检查选中的位置仍在，复制后再用 [Arc::ptr_eq](../../src/storage/chunk_engine/src/core/engine.rs#L549) 确认前台没有替换旧对象。若此时前台已有一次 Persist，搬迁调用 [move_chunk_mut](../../src/storage/chunk_engine/src/meta/meta_store.rs#L856) 时传 `commit=false`，只变更位置差集和索引，保留前台待写记录。RocksDB 的 LSM 压实则整理元数据文件，排查后台写带宽时要分项统计两者。

**校验落盘状态。** 启用 `use_direct_io_for_wal` 时，非内联、非删除的 [Persist](../../src/storage/chunk_engine/src/core/engine.rs#L985) 以及[物理搬迁](../../src/storage/chunk_engine/src/core/engine.rs#L552)会记 dirty。dirty 表示需要检查数据文件的持久状态，与链复制的 pending 属于两个独立维度。[后台清理](../../src/storage/chunk_engine/src/meta/meta_store.rs#L1614)先切换 epoch 再同步文件系统，只清理旧代标记。于是同一对象在同步期间发生第二次写入，也有新代记录可追踪。同步失败时旧标记仍保留。

[服务启动](../../src/storage/store/StorageTargets.cc#L135)传入 `force_verify=false`。[恢复逻辑](../../src/storage/chunk_engine/src/core/engine.rs#L1966)同时检查有 dirty 标记的已提交和 pending 两个版本。两者若共享物理位置，长度和校验值仍可能不同，需要强制校验，以免第一个版本的恢复动作让第二个版本看起来已经写好。[verify_data](../../src/storage/chunk_engine/src/alloc/chunk.rs#L1003) 在无未写入区间且不强制验证时可跳过完整校验，需恢复时读取底层数据、核对 CRC32C，符合条件再回写。这项检查不等同于每次启动遍历所有用户数据。

## 6. 如何验证写放大

在已具备 Rust 构建依赖的环境中，从仓库根目录可单独选取以下测试。每个引擎会打开大量文件，先按 [引擎测试说明](../../src/storage/chunk_engine/README.md#testing)检查文件描述符限制。

```bash
ulimit -Sn
ulimit -Hn
cargo test -p chunk_engine --test truncate_cow --test fixed_64kib_extents -- --test-threads=1
cargo test -p chunk_engine --test compaction_recovery --test dirty_recovery --test dirty_cleanup -- --test-threads=1
```

先读[局部覆盖的槽位断言](../../src/storage/chunk_engine/tests/fixed_64kib_extents.rs#L65)、[搬迁跨重启](../../src/storage/chunk_engine/tests/compaction_recovery.rs#L143)和[同步失败保留标记](../../src/storage/chunk_engine/tests/dirty_cleanup.rs#L224)。这些测试帮助验证正确性。要评估性能，可固定数据集、并发和副本数，用两组独立新建的相同内容对象分别生成单槽和固定分段布局。分别测试片内覆盖、跨片覆盖、完整覆盖与顺序追加，单列首次布局转换和稳定阶段。

用成功更新数归一化 [storage.chunk_engine.copy_on_write_read_bytes、pwrite_times 和 safe_write_read_tail_bytes](../../src/storage/store/ChunkEngine.cc#L44)，再对照块设备读写量、延迟分位数、`storage.engine_batch_commit.rocksdb_update` 与 `storage.compact_groups.write_bytes`。注意 [storage.pwrite.bytes 的采样](../../src/storage/store/ChunkEngine.cc#L535) 在这条前台路径中取的是请求长度，4 KiB 请求即使重写了整个 512 KiB 槽，也不能从这一项直接读出 512 KiB。评估写放大时保留设备层计数，单独标注复制、后台整理和 RocksDB 写入，才能解释理论计算与实际结果的差距。
