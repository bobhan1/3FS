# 23 BlobDir 怎样让一个文件名原子地指向一整代数据

[返回导读](README.md)

考虑一个按名字发布模型切片的目录。旧版 `part-0` 有 3 个 chunk，新版要写 7 个。写到第 6 个时进程退出，目录中应该还能读到旧版。再把故障后移一点，7 个都写完，最后一次 RPC 的响应丢了。此时按失败处理、删掉刚写的 7 个 chunk，反而可能毁掉已经发布的新版。BlobDir 的实现围绕一个判断展开，**现有证据是否足以证明这代数据绝不会再被名字引用**。

## 1. 哪一层拥有名字

| 问题 | 普通文件 | BlobDir | BlobKV |
| --- | --- | --- | --- |
| 从哪里找下一层 | Meta 目录项和文件 inode | Meta 找到目录，Storage 用目录 inode 加名字找内联索引 | KeyStore 按键找 KeyRecord |
| 数据定位依据 | 文件 inode、布局、偏移 | 索引里的长度、布局和 ETag 中的代号 | 记录中的大对象位置或打包对象范围 |
| 更新的基本单位 | 可以对已存在文件分段写 | 提交前可任意偏移写，提交时整体换代 | 对键发布带版本的记录 |
| 清理旧数据时要确认什么 | 文件链接及会话等状态 | 哪一代被替换或删除，哪些目录已经失效 | 共享包里还有哪些键引用旧位置 |

沿着[普通文件路径](03-file-io.md)和 [BlobKV 的 KeyStore](13-blobkv.md)对照看，BlobDir 省掉了逐个对象向 Meta 建文件的工作，保留了目录级的路径、ACL 和布局。它也不把小对象打包，写一万个非空小对象，逻辑上至少有一万个索引和一万个数据 chunk，实际磁盘占用还取决于存储后端与副本策略。

[创建目录](../../src/meta/store/ops/Mkdirs.cc#L63)时检查开关和布局。递归建路径只给[最后一级](../../src/meta/store/ops/Mkdirs.cc#L113)设置 `BlobDirInfo`，显式渐进条带布局被拒绝，继承来的条带增长参数清零。在它下面用普通 [Mknod](../../src/meta/store/ops/Mknod.cc#L58)、[硬链接](../../src/meta/store/ops/HardLink.cc#L66)或再建子目录都会遇到限制。普通 Meta 的 `list` 看不到其中的文件名。排查“目录丢了几百万个文件”先确认列举请求走到了哪一层。

## 2. 索引地址稳定，数据地址随写入改变

看 [ID 定义](../../src/client/blobdir/BlobDirectory.h#L77)和[实际编码](../../src/client/blobdir/BlobDirectory.cc#L204)。下表中的数值字段采用大端序，UUID 直接占 16 字节。

| 对象 | ID 按字节排列 | 内容 |
| --- | --- | --- |
| 用户索引 | `04 01 · dirId(8) · nameLen(1) · name` | 内联 BlobIndex 记录，ETag 标识版本 |
| 可选的提交回执 | `04 01 · dirId(8) · 00 · putUuid(16)` | 一个占位字节，用存在性确认先前已提交 |
| 第 i 个数据块 | `00 01 · dirId(8) · putUuid(16) · i(2)` | 本代的第 i 段数据 |

`a` 和 `ab` 的名字有前缀关系，索引 ID 在长度字节已经不同。这样用 `[id, id+1)` 表示单点范围时不会带走更长的名字。[名称检查](../../src/client/blobdir/BlobDirectory.cc#L176)还排除了全 `ff` 的字节串，避免上界加一时进位改写长度字段。普通名字长度 1 至 255 字节，不要求 UTF-8，排除斜线、NUL、点、双点及 `.hf3fs_` 前缀。[列举和判空的下界](../../src/client/blobdir/BlobDirectory.cc#L252)跳过名字长度为 0 的区间，所以遗留回执不会使空目录看起来非空。

[路由](../../src/client/blobdir/BlobDirectory.cc#L225)可以手算。假设布局有 4 个位置，名字哈希模 4 等于 2，UUID 低 64 位按小端读出模 4 等于 3。默认布局下索引和数据 0 都去位置 2，数据 1、2、3 分别去 `(3+i) mod 4` 即 0、1、2。若索引另外记录一份也有 4 个位置的数据布局，数据 0 也按 UUID 走，去新布局位置 3。位置还需通过布局指定的链表版本解析成链 ID。

这样设计兼顾了两个目标。小对象有机会把数据 0 和索引送进同链原子批次，大对象后续各块可分散到多条链。换代后同名对象的索引仍落在原位置，故同名写竞争集中于单链。增加条带宽度能分散大量不同名字，无法把一个热门名字的条件更新拆到多条链上。

[格式定义](../../src/client/blobdir/BlobDirectory.h#L113)区分了目录寻址格式和单个索引的格式。写者发布格式 0 或 1，后者携带独立的数据布局。新 put 取目录 `dataLayouts` 的最后一项，读旧对象始终依据旧记录。格式 2 的 ETag 为 UUID 加 8 字节序号，允许同一 UUID 下有不同修订。本版能读，替换和单名删除会拒绝这种记录。把 ETag 截到 16 字节比较会漏掉修订变化。

## 3. 一次稀疏写怎样提交

`fs::Client` 和 FUSE 共用 `BlobDirectory`。协议层不负责 Meta 授权。[fs 检查](../../src/client/fs/Client.cc#L207)会确认目录仍有链接、类型和布局未变、身份与 ACL 允许操作，并从发出 stat 起计算响应年龄。删除时要传 `removing=true`，它会补写和执行权限检查。带 sticky 位的目录只允许 root 或目录所有者删除，因为没有独立的对象所有者。

使用 [begin_blob_put](../../src/client/fs/Client.cc#L319) 时保留返回的上传对象，串行使用它的 session。每次写前、提交入口都执行同一个 `upload.check()`，再把它交给 `commit` 作为发布前的最后一次检查。考虑进程在写完数据、等待注册内存时被挂起。恢复后第一次 stat 已经过期，索引发布前的检查能在名字变得可见之前拒绝它。[时间契约](../../src/client/fs/README.md#L257)分别约束上传时长与 stat 新鲜度，fs 默认上限分别为 3 小时和 1 分钟。前者从调用上传工厂开始，包含等待协程调度的时间。

现在取块长 1 MiB，先在 `2 MiB + 4 KiB` 写 8 KiB，再在偏移 0 写 64 KiB。

1. [writeImpl](../../src/client/blobdir/Write.cc#L140) 先用减法检查范围，避免加法回绕。两字节块号最多支持 65536 块，例中对象上限 64 GiB。第一次写的片段进数据 2，第二次写留在本地 `chunk0Buf_`。长度取最大写入终点，仍为 `2 MiB + 12 KiB`。
2. [completeDataChunks](../../src/client/blobdir/Write.cc#L233) 遍历块号 1 至 2。块 1 完全缺失，发 `onlyExtendChunk` 扩至 1 MiB。块 2 的已写终点正好是 12 KiB，无需再扩。每组最多 4096 个扩展操作，这个数限制向量大小，不能用来推算并发 RPC 数。
3. [commitDataPhase](../../src/client/blobdir/Write.cc#L370) 将块 0 补到 1 MiB，未写部分填零。若借来的缓冲只有 256 KiB，就分 4 次写完后单独提交索引。整个过程只借一个注册缓冲。空对象则完全跳过数据阶段。
4. [commitImpl](../../src/client/blobdir/Write.cc#L326) 执行最终检查，然后尝试索引提交。成功后先释放暂存缓冲，才等待旧代清理。这里能直接解释为何发布端延迟可能高于新索引开始可读所需的时间。

<a name="fig-23"></a>

**图 23　三块数据怎样随一次索引提交换代** · [图索引](README.md#按图阅读)

```text
New generation X                                 Logical size
  D0  [ 64 KiB data  | 960 KiB zeros ]               1024 KiB
  D1  [ 1024 KiB zeros, onlyExtendChunk ]            1024 KiB
  D2  [  4 KiB zeros |   8 KiB data  ]                 12 KiB
                                                     --------
                                                     2060 KiB

D2 write --> D1 extend --> D0 flush (4 x 256 KiB)
                                 |
                                 v
                           preIndexCheck
                                 |
                                 v
[name -> A] ------------> index CAS succeeds ----------> [name -> X]
                                 |
                                 v
                       release staging buffer --> clean up A
```

这里假设旧代 A 仍在，暂存缓冲为 256 KiB，且本次替换成功。上半图按文件偏移排列，下半图按实际写出顺序排列。新代 X 的空洞读成零，即使 A 在相同位置曾写过数据，也不会把它拼进 X。

本例只交给客户端 72 KiB，却建立了覆盖 2060 KiB 逻辑范围的 3 块数据。极端稀疏写在末尾落一个字节，仍可能产生数万个扩展操作。这个推导描述元数据和逻辑长度，无法仅凭它推算物理落盘字节。

若调用者已经持有整份注册缓冲，可对全新 session 使用 [commitWhole](../../src/client/blobdir/Write.cc#L291)。同链且允许合批时直接借用调用者内存的子区间，否则把块 0 和其他块一起写。还有一个容易忽略的取舍，[combinedCommitEligible](../../src/client/blobdir/BlobDirectory.cc#L141) 在 Blob 后端开启直接 EC 写并达到相应整块门槛时会放弃合批。原因在于内联索引必须走原始 CR 客户端，强迫数据跟它合批会跳过直接 EC 写。即使后续动态检查使数据回退到 CR，前面的合批机会也已经错过。详见[第 05 章](05-erasure-coding.md)。

## 4. CAS 能证明什么

[putIndexRecord](../../src/client/blobdir/Write.cc#L629) 将可选回执、可选数据 0、索引按顺序组成同链 `batchMultiUpdate`。索引设 `InlineChunk`，期望 ETag 为空时用 `FailIfExists`，非空时用 `TagMatchOrCreate`。后一个标志有一个关键语义，名字已经消失时仍可创建。条件替换的调用者不能据此要求“仅当旧版仍在时更新”。

沿 [commitIndexWithRetry](../../src/client/blobdir/Write.cc#L460) 手动交错一次无条件替换。假设写者 W 拿到过旧代 A 的提示，自己的 UUID 为 X。

| 时刻 | 存储中的名字 | W 得到的证据与处理 |
| --- | --- | --- |
| t0 | B | 以 A 为期望值执行 CAS，冲突返回 B。旧提示只决定第一次尝试，尚不能宣称 W 被覆盖 |
| t1 | B | 回读内联索引，取得 B 的长度、布局和时间。单独的冲突 ETag 无法告诉 W 将来要清几块 |
| t2 | C | 另一个写者完成 B 到 C 的替换，W 对 B 的 CAS 又失败，响应携带 C |
| t3 | C | W 在本次提交期间确实观察到 B 再到 C，返回 `Superseded{B,C}`，清理 X。B 的清理由真正替换它的写者负责 |

为什么不能凭“先没看见名字、后来出现 B”直接返回被覆盖？因为 B 可能是必须保证创建前不存在的独占创建。若把 W 排在它之前，B 就不该创建成功。代码只把提交期间观察到的已存在版本再次变化当作充分证据。`Superseded` 允许把 W 排在竞争写之前，X 没有实际发布。若 t2 时 CAS 成功，则返回 `Published`，并按 B 的几何信息清理 B。替换时间至少比已知前驱大 1 微秒，防止本机时钟落后造成 mtime 倒退。

另一个分支是响应丢失。重放条件写时发现赢家 ETag 以自己的 UUID 开头，说明曾经成功，即使该 UUID 已经附加序号。若启用了提交回执，即便名字后来已指向别代，重放时[回执已存在](../../src/client/blobdir/Write.cc#L694)也能证明上次同批提交成功。传输失败、独立的数据写错误或整批中止回声则无法给出同样的结论。协议会封闭结果不明的 session，保留现场。调用者遇到提交抛异常或被取消时也应丢弃 session，不能再按未发布处理。FUSE [提交入口](../../src/fuse/virt/BlobFileNode.cc#L306)还把独占创建失败映射为关闭阶段可见的 `EEXIST`。

## 5. 范围读为何要区分过期与损坏

读取上面的对象，范围从 `1 MiB - 4 KiB` 开始，请求 2 MiB。[readBlobImpl](../../src/client/blobdir/Read.cc#L206) 按已知长度截断，构造覆盖块 0 尾部 4 KiB、块 1 全部 1024 KiB、块 2 前 12 KiB 的三个 IO，直接填入目标缓冲，总计 1040 KiB。三个 IO 都使用同一份版本和布局。

假设块 0 已读完，另一写者替换名字并清掉旧代，块 2 返回不存在。[错误分流](../../src/client/blobdir/Read.cc#L241)会在缺块或短读时重读索引。名字消失或版本变化返回 `kStaleVersion`，并使共享的读版本失效。名字仍指向完全相同的版本却读不全，返回 `kFoundBug`。网络等其他错误保留本来的状态。显然不能只对块 2 重试最新版本，那会交出横跨两代的内容。

[惰性读句柄](../../src/client/blobdir/Read.cc#L87)用协程锁串行化首次选版，开启首次重验证时可把查询与按提示预读并行。重验证发现版本变化会按新版本重读整个范围。一旦固定下来，后续读直接使用选定版本。固定版本能阻止拼接两代内容，却不能阻止旧代被清理。收到过期错误后，应用如需一份完整新对象，应从头重新选择版本。

批量列目录也有类似边界。[listBlobs](../../src/client/blobdir/Read.cc#L354) 在每条链上按降序翻页，取本页最小 ID 作下一页排他上界，累积整个结果。[BlobScan::next](../../src/client/fs/BlobScan.cc#L93) 只在去重后的链间共享最多 1024 个条目的预算。预算 10、3 条链时各分得 4、3、3。预算小于链数就轮转，很多空链可能使一次调用等待多轮。它严格验证返回顺序和范围，出错不推进游标。[扫描契约](../../src/client/fs/README.md#L305)明确并发修改期间没有全目录快照。

## 6. 单名删除和整个目录的回收

[removeBlob](../../src/client/blobdir/Remove.cc#L86) 先读索引再带 ETag 删除。若 A 在中间被换成 B，旧条件不能删掉 B。但方法会回到循环重新读取，下一轮有可能成功删掉 B。这保证“清理的代与实际删除的代一致”，并不保证“只删除调用开始那一刻的 A”。重复删除发现没有移除索引时，交给原删除方负责后续清理。

[非递归 rmdir](../../src/meta/store/ops/Remove.cc#L156) 须向 Storage 探测是否有用户索引。空目录探测与 FDB 事务没有跨系统原子性，探测之后仍可能有在途 put。目录删除优先，Meta 留下无链接 inode 作墓碑，保留清理所需的历史布局。递归删除检查递归权限，跳过额外判空。

[延迟计算](../../src/meta/components/GcManager.cc#L463)用文件基础延迟加 [blob_dir_gc_delay](../../src/meta/base/Config.h#L158)，后者默认 30 分钟。观察 [GcBlob 任务](../../src/meta/components/GcQueues.cc#L1120)可见三道保护。

1. 先在事务内检验墓碑并持久化 `sweepStarted`。若上次中断留下该标志，重排任务并重新等待完整窗口，避免把半清理后的空结果当作安全证据。
2. [removeDirChunks](../../src/client/blobdir/Remove.cc#L136) 在首次删除前验证两个命名空间的范围和链集合。先清索引布局的整个索引前缀，包含回执，再清索引布局和历史数据布局并集中的数据前缀。
3. 本轮还删到了东西就再等一个窗口。完整一轮删到零个对象才在完成事务里删除 inode。墓碑缺失则报告不一致，因为此时已经丢失了确认扫全所需的布局。

仍存活目录中的孤立数据有不同的处置边界。[清理计数器](../../src/client/blobdir/Remove.cc#L22)和[不确定提交计数器](../../src/client/blobdir/Write.cc#L23)的注释把遗留对象交给后续 scrub 比对索引和数据集合。仅凭目录墓碑队列无法证明线上已经部署这种定期比对，也无法给出活目录孤儿的回收上限。操作上应同时观察 `blob_dir.commit.uncertain`、`blob_dir.cleanup_failed` 与实际空间变化，避免把一次删除成功解释为所有字节都已释放。

## 7. 怎样验证以上推断

在已经配置好 `build/dev` 的仓库根目录运行。目标 [test_blobdir](../../tests/blobdir/CMakeLists.txt#L1) 直接编译若干 FUSE 状态组件，无需实际挂载。参数化用例的名称带后端前后缀，过滤器需保留通配符。

```bash
cmake --build build/dev --target test_blobdir -j 4
./build/dev/tests/test_blobdir --gtest_filter='*RandomOrderSparsePut*:*StagingSmallerThanChunk*:*CommitWholeOnAnotherChain*'
./build/dev/tests/test_blobdir --gtest_filter='*GuardedDeleteRacesRebind*:*CommitIdempotentAfterLostResponse*:*SameUuidNewSequence*:*RemoveDirChunksCoversDataLayouts*'
```

第一组对照[乱序稀疏写](../../tests/blobdir/TestBlobDirectoryIO.cc#L1285)、[小缓冲分段](../../tests/blobdir/TestBlobDirectoryIO.cc#L1038)和[跨链首块](../../tests/blobdir/TestBlobDirectoryIO.cc#L2004)，记录进入索引阶段前尚未发出的数据操作。第二组分别核对[删除和重绑](../../tests/blobdir/TestBlobDirectoryIO.cc#L1562)、[模拟响应丢失](../../tests/blobdir/TestBlobDirectoryIO.cc#L1692)、[同 UUID 新序号](../../tests/blobdir/TestBlobDirectoryIO.cc#L493)及[跨历史布局回收](../../tests/blobdir/TestBlobDirectoryIO.cc#L2073)。最有价值的断点是 `commitIndexWithRetry` 返回之前，记下本次期望的 ETag、实际赢家、是否封闭 session，以及随后被清理的 UUID。仅检查最终文件名能读，无法发现误清理、泄漏或幂等确认路径没有被覆盖。
