# 13 BlobKV 如何打包小对象、发布大对象并回收旧空间

[返回导读](README.md) · [BlobDir](23-blobdir.md) · [KVCache 回收](24-kvcache-gc.md)

把 1000 个小对象合写到一个大块，很容易减少写请求。困难出现在第 17 个对象被覆盖时。大块里还有 999 个有效对象，读者可能刚拿到旧地址，旧写者也可能在网络超时后重试。BlobKV 把这三个问题分别交给按键发布的索引、延迟回收和带条件的版本更新。本章用一次批量写解释它们怎样配合。

## 1. 一份逻辑值，两种查找方向

[BlobKV](../../src/client/blob_kv/README.md) 的 KeyStore 存键索引和维护记录，ChunkStore 存打包数据。可以把前者放在 SSD，后者放在 HDD，也可以共用一个集群。[客户端启动](../../src/client/blob_kv/BlobKVClient.cc#L44)仍要求二者使用不同的 ClientId。同一 executor 启动两端，底层客户端各有自己的 IO 线程。

```text
KeyStore                        ChunkStore
key A → KeyRecord → U,0,400     U = [A 的 400 B][B 的 800 B][补零][Footer]
key B → KeyRecord → U,400,800                                      │
                                                                   └→ A、B 的键、位置、校验值等
key C → KeyRecord → V,0,n      V = [C 的第 0 部分][补零][Footer]
                  → W,0,m      W = [C 的第 1 部分][补零][Footer]
```

- 正向查找使用[表 UUID 与长度编码的键](../../src/client/blob_kv/BlobKVTypes.h#L182)。[KeyRecord](../../src/client/blob_kv/BlobKVTypes.h#L311) 保存有序的 `Location(chunkUuid, offset, size)`、整值 CRC32C、标签、业务时间戳及落盘时的链表 ID 和版本。ETag 由存储层返回，表示当前记录的修订版本。
- 反向枚举使用 [ChunkFooter](../../src/client/blob_kv/ChunkFooter.h#L13)。末尾固定的版本与 magic 让维护程序能向前找到正文和校验信息。物理块上的目录只能说明“曾经写进来什么”，还要核对当前索引才能判断哪些值活着。Footer 内的写入时间也不能代替前台版本号。
- [数据块 ID](../../src/client/blob_kv/BlobKVTypes.h#L135)使用 `0x00 + 0x02 + 表 UUID + 块 UUID`，让底层复用[通用 Blob 的 CR 与 EC 生命周期](05-erasure-coding.md)。这与[推理 KVCache](06-kvcache.md)按前缀树定位、单独维护访问时间和读修复的路径不同。BlobKV 删除后留下 tombstone，旧值何时释放取决于共享块的引用。

## 2. 把 1200 个小值和一个 33 MiB 大值装进块

[表配置](../../src/client/blob_kv/BlobKVConfig.h#L53)默认 `chunk_size=16 MiB`，`footer_reserved=128 KiB`，单块数据预算为 15.875 MiB，`max_value_size=256 MiB`。[planPack](../../src/client/blob_kv/PackEngine.cc#L177)先做纯 CPU 规划，随后才申请 IO 缓冲。批内重名键只规划最后一项，早先项[共享最后一项的结果](../../src/client/blob_kv/BlobKVClient.cc#L645)。

| 输入 | 计划与限制 |
| --- | --- |
| 长度为 0 | 只写索引，不分配数据块。读者用 tombstone 位区分空值与已删除 |
| 很小的非空值 | 若启用 `max_inline_meta_chunk_size` 且索引估算长度加上值能放下，可随 KeyRecord 存放。该参数默认 0。与 [KeyStore 自身 4096 B 的 inline 边界](../../src/client/blob_kv/BlobKVTypes.h#L49)是两层判断 |
| 一般小值 | 依次追加到当前块，数据容量、Footer 预算、Allocation 记录大小任一超限就封块 |
| 超过单块数据预算 | 独立 multipart 组，每个部分单独占一块，所有部分写完后由一条 KeyRecord 一起发布 |

**小值可能先耗尽目录。** 沿用[封块测试](../../tests/blob_kv/TestBlobKvPackEngine.cc#L451)，每个键 100 B，值 16 B，无标签，测试把 `key_max_meta_chunk_size` 设为 256 KiB。按当前[序列化公式](../../src/client/blob_kv/ChunkFooter.h#L104)，固定正文占 30 B，尾部占 26 B，每个单段条目占 `2 + 100 + 8 + 8 + 4 + 1 + 2 = 125 B`，其中 1 B 是 flags。由此最多容纳 `floor((131072 - 56) / 125) = 1048` 项。测试注释中的 124 B 漏了 flags，按函数计算才能准确判断边界。第一块只装了 16,768 B 的值，仍得为余下 152 项另开一块。

**封块长度可以缩小。** 上述测试关闭了自适应。改用[默认开启的自适应策略](../../src/client/blob_kv/BlobKVConfig.h#L179)，[封块函数](../../src/client/blob_kv/PackEngine.cc#L159)把数据加实际目录大小向上取到 2 的幂，通常至少 64 KiB，最多为配置块长。第一块为 `16,768 + 131,056 = 147,824 B`，封成 256 KiB，第二块为 `2,432 + 19,056 = 21,488 B`，封成 64 KiB。总计 320 KiB，远低于两块固定长度的 32 MiB，但相对 19,200 B 的应用值仍有约 17.1 倍的封块字节量。这里尚未计入索引、冗余和底层实际磁盘分配。

**大值只发布一次。** [拆分循环](../../src/client/blob_kv/PackEngine.cc#L261)把 33 MiB 分成 15.875、15.875、1.25 MiB 三段。普通短键、无额外大标签时，自适应长度分别为 16、16、2 MiB。[构造 KeyRecord](../../src/client/blob_kv/PackEngine.cc#L94)时按逻辑顺序组合三段 CRC，不必把整个值再扫一遍。打包小值的组排在 multipart 组之前，可在缓冲不足时优先调度小块，但整个 batch 仍要等待后续发布阶段。

## 3. 数据落盘与键可见之间的故障窗口

[executeWriteGroups](../../src/client/blob_kv/BlobKVClient.cc#L659) 先写每组的 Allocation，再写不可变数据块，接着按键发布索引，最后尽力补全 Allocation 的结果。这个顺序决定了出错后可以安全做什么。

| 停在哪里 | 读者能看到什么 | 维护程序可以依据什么行动 |
| --- | --- | --- |
| Allocation 已保存，数据还没写 | 新值不可见 | Pending 记录列出预定块 UUID、长度与路由。后续检查可能发现该块不存在 |
| 大值只写完两段 | 该组不会发布，原有值仍由原索引决定 | 已写段可成为回收对象。不能据一段 Footer 重放 PUT |
| 共享块已写完，A 发布成功、B 因冲突被拒 | A 可指向新块，B 仍由既有记录决定 | [结果位图](../../src/client/blob_kv/PackEngine.cc#L121)标出未发布条目，不能删除整块 |
| 发布 RPC 返回错误，是否提交未知 | 有可能已经提交 | 组内一项不确定就[不关闭该组 Allocation](../../src/client/blob_kv/BlobKVClient.cc#L342)，后续按实际引用核对 |
| 发布成功，关闭 Allocation 或发旧引用提示失败 | 已发布的索引仍有效 | 补做检查，监控未关闭组与提示丢失，不能把维护失败当作已回滚 |

对单个 multipart 值，一条 KeyRecord 让全部段同时可达。对多个键，批量提交的结果可以一部分成功、一部分失败。实验性的[顺序 BlobWriter](../../src/client/blob_kv/BlobWriter.h#L20)沿用先写数据后发布的协议，要求事先知道总长度，默认积累 4 个满块再刷一批，从第一次写出数据到 `commit()` 有 10 分钟窗口。

## 4. LWW 的“最后”按什么排序

[batchPut](../../src/client/blob_kv/BlobKVClient.cc#L610) 和 [batchDelete](../../src/client/blob_kv/BlobKVClient.cc#L1303) 分别从客户端 UTC 时钟取批次时间，精度为微秒。LWW 比较的是这个时间，ETag 保证按刚才读到的修订版做条件更新。客户端时钟偏差会影响竞争结果，RPC 到达顺序无法表达这种排序。

[仲裁循环](../../src/client/blob_kv/LWW.cc#L230)对 PUT 先试仅新增，冲突才读旧记录。DELETE 从读开始，即使从未有过该键，也要用条件创建 tombstone。条件更新与其他写入冲突时，只让相关键带着原始时间戳和同一个截止时间继续重试。

| 当前记录 | 到达的请求 | [仲裁结果](../../src/client/blob_kv/LWW.cc#L316) |
| --- | --- | --- |
| 值，时间 120 | upsert，时间 120 或 110 | 保留已有值，跳过写入，API 返回成功 |
| 值，时间 120 | 仅新增，时间 130 | 拒绝，`kChunkAlreadyExists` |
| 值，时间 120 | DELETE，时间 110 | 拒绝，`kStaleVersion` |
| tombstone，时间 130 | PUT，时间 125 | 拒绝，`kStaleVersion`，避免慢写复活旧值 |
| tombstone，时间 130 | 仅新增，时间 140 | 可以按旧 ETag 替换，允许重新创建 |

[状态映射](../../src/client/blob_kv/LWW.cc#L212)把同类旧版本的跳过也记作成功。因此“请求成功”“写入数据块”“新索引确实发布”需要分开计数。成功替换索引后，客户端收集旧位置并在请求尾部[尽力写 RemoveRef](../../src/client/blob_kv/LWW.cc#L175)，让后台知道哪些条目已失去引用。

## 5. GET 为何要重读索引

[prepareBatchGet 与 finishBatchGet](../../src/client/blob_kv/BlobKVClient.cc#L965)先在 KeyStore 查索引，元数据查询、空值和内联值可以避免访问 ChunkStore。普通值按[写入时的链表 ID 与版本](../../src/client/blob_kv/BlobKVClient.cc#L817)分组解析 UUID。扩容后若直接拿最新链数重算旧映射，可能去错链。

[物理排序](../../src/client/blob_kv/ReadPlanner.cc#L313)按链 ID、块 ID、块内偏移重排，逻辑偏移单独保留。[分箱](../../src/client/blob_kv/ReadBinPacker.h#L22)让多个小范围共享一个 RDMA 暂存区。[ReadRound](../../src/client/blob_kv/ReadRound.cc#L56)仍为各范围创建独立的读操作，因此读 400 B 的 A 不要求客户端把整块 U 取回，两个相邻范围共享暂存区也不保证只有一次磁盘 IO。读放大分析应分别统计 KeyStore 查询、下层分片请求、磁盘实际读取和返回字节。

当读者取到旧索引后，旧块可能已经被回收。只有[已有位置且返回 kChunkNotFound](../../src/client/blob_kv/ReadPlanner.cc#L302) 的项会进入[一次额外索引查询](../../src/client/blob_kv/BlobKVClient.cc#L1203)。索引已换值则读新值，已删除则返回缺失，ETag 未变却仍指向消失的块则报 `kDataCorruption`。重读也共用原截止时间和剩余批次字节额度。监控 `blobkv.get_reread` 的 `changed`、`tombstone`、`unchanged` 三种结果，能把正常竞争与悬空引用分开。

## 6. 后台何时能删，何时值得搬

<a name="fig-13"></a>

**图 13　覆盖 A 之后，谁还在引用旧块 U** · [图索引](README.md#按图阅读)

```text
   KeyStore (current)                      ChunkStore

   KeyRecord(A) -------------------------> +-------------------+
                                           | X: new A          |
                                           | Footer: A         |
                                           +-------------------+

   KeyRecord(B) -------------------------> +-------------------+
                                           | U: old A, B       |
                                           | Footer: A, B      |
                                           +---------+---------+
                                                     |
   check A -> X  (moved)  <------- enumerate --------+
                                                     |
   check B -> U  (live)   <--------------------------+
```

以两个单段值为例。先顺着上面的实线看当前读会去哪里，再从 U 的 Footer 反查。A 已换位置，B 仍指向 U。此时只能把 A 的旧区间算作可整理空间，整块删除会一起丢掉 B。

[维护服务](../../src/client/blob_kv/maintenance/ServiceConfig.h#L93)单独运行。Pending 用来记录写入意图或旧引用线索，Candidate 按物理块跟踪条目退出情况和零引用观察时间。以下时间均为源码默认值，不是每块按时完成回收的保证。

1. **等待写入结果。** [未关闭的 Allocation](../../src/client/blob_kv/CandidateMaintenance.cc#L530)默认要同时满足 10 分钟的 Pending 年龄门槛及 30 分钟的未关闭等待时间，取两者最大值。还要检查存储侧时间，避免客户端时钟过慢误判。已关闭且整块确定从未发布时，允许回收的服务可在收集阶段[直接处理](../../src/client/blob_kv/CandidateMaintenance.h#L137)，无需为不存在的读者保留旧版本。
2. **保护旧读者。** [Candidate 路径](../../src/client/blob_kv/CandidateMaintenance.cc#L702)记录零引用后至少等待 10 分钟。退休位图已满可跳过再次查 Footer 和所有键，允许按引用检查回收的路径还要重新确认无引用并以 CAS 保存观察结果。[启用统计日志的表](../../src/client/blob_kv/maintenance/KeyChainMaintainers.h#L208)只按满位图回收 Candidate，另有[库存扫描](../../src/client/blob_kv/maintenance/LeakSweeper.h#L18)补查遗漏。旧参数 `gc_grace_period_s` 已经[不生效](../../src/client/blob_kv/BlobKVConfig.h#L206)。
3. **选出值得重打包的源块。** [判断式](../../src/client/blob_kv/CandidateMaintenance.h#L107)要求有效数据量除以数据预算、有效 Footer 除以目录预算两个比值都严格低于阈值，服务默认 50%。上文第一块的小值只用掉极少数据预算，却用满了目录，再搬一次也装不下更多键。[multipart 部分只做核对](../../src/client/blob_kv/Compaction.cc#L596)，不参与这种重排。
4. **搬迁不能复活旧值。** [Compaction 发布](../../src/client/blob_kv/Compaction.cc#L925)先为新块写 Allocation 和数据，保留原记录的业务时间、CRC 和标签，只换位置和路由。每个键凭扫描时读到的 ETag 做 CAS。若前台刚删除 A，后台即使已经复制完 A 也不能换一个新 ETag 再试。成功搬走的条目优先直接标记在源 Candidate，失败时可回退到 RemoveRef 提示。

流式读者也要配合这一协议。[BlobReader](../../src/client/blob_kv/BlobReader.h#L21) 默认在读操作中每隔 5 分钟需要重新验证，读宽限为 9 分 30 秒，短于回收等待期。[刷新逻辑](../../src/client/blob_kv/BlobReader.cc#L61)在时间戳、长度、CRC 和标签一致时可识别搬迁并跟随新位置，业务版本变化则把旧快照标为过时。

## 7. 怎样验证这几条边界

使用已配置、启用测试的构建，先跑纯规划和缓冲区用例。以下是可复查的测试入口，本文未执行端到端集群实验。

```bash
cmake --build build/dev --target test_blob_kv -j 4
./build/dev/tests/test_blob_kv --gtest_filter='BlobKvPackEngineTest.*:BlobKvReadBinPacker.*'
```

具备隔离集成测试环境后，按[相等时间戳](../../tests/blob_kv_e2e/TestBlobKvLWW.cc#L265)、[旧块消失但索引未变](../../tests/blob_kv_e2e/TestBlobKvGetReread.cc#L184)、[满位图延迟删除](../../tests/blob_kv_e2e/TestBlobKvCandidate.cc#L166)、[搬迁与删除并发](../../tests/blob_kv_e2e/TestBlobKvCompaction.cc#L736)逐个检查断言。调优时固定逻辑总量，分别改变键长度、标签大小和每批对象数。对照[指标](../../src/client/blob_kv/Metrics.cc#L26)中的 `blobkv.num_chunks_per_batch`、`blobkv.batch_buf_rounds`、`blobkv.allocation_unclosed` 和 `blobkv.remove_ref.failed`，区分目录先满、缓冲池不足、发布结果不确定和维护提示失败。
