# 02 元数据事务、缓存一致性与文件回收

[返回导读](README.md) · [FDB 适配](17-fdb.md) · [缓存目录](18-meta-cache.md) · [删除与恢复](19-trash.md)

训练任务把新检查点写到 `step.tmp`，然后用 `rename("step.tmp", "latest")` 替换旧文件。另一个进程已经打开了旧 `latest`，第三个进程刚从另一台 Meta 缓存过目录。要解释它们分别会看到什么，需要回答三个问题。新名字何时生效？旧的查询结果何时不再可信？旧数据何时可以释放？

下面沿着普通文件、使用 FoundationDB（FDB）的路径追踪。Meta 服务可以在多台机器上处理同一个目录。进程本地确实有缓存、工作队列和会话快照，判断某个状态是否能跨进程存活，要看它是否随事务进入 KV。

## 从路径拆出四组键

假设父目录 inode 为 P，新文件 inode 为 N，旧文件 inode 为 O。以下是逻辑表示，编码中的前缀、字节序和二进制序列化应以源码为准。

| 键的构成 | 例子 | 这样组织解决什么问题 |
| --- | --- | --- |
| [Dentry + parent.packKey() + 原始名字](../../src/meta/store/DirEntry.cc#L44) | `D(P,latest) → O` | 同一父目录下的名字连续，可以按前缀列目录。目录项携带目标 ID、类型等信息，目录还可以携带 ACL |
| [Inode + id.packKey()](../../src/meta/store/Inode.cc#L44) | `I(O) → nlink、ACL、时间、文件布局和长度等` | 多个名字可以共享同一份文件属性。移动目录只需改目录自身的父指针、名字和相关目录项 |
| [InodeSession + inode + sessionId](../../src/meta/store/FileSession.cc#L25) | `S(O,s1)` | 记录一个文件会话，能按 inode 查是否还有写者。客户端向 mgmtd 续约是另一层状态 |
| [MetaIdempotent + requestId + clientId](../../src/meta/store/Idempotent.h#L43) | `R(req,client) → 时间和序列化结果` | 请求标识先于客户端标识，分散连续请求的写入。只对采用该机制的操作生效 |

查 `/models/step.tmp` 时，[PathResolveOp](../../src/meta/store/PathResolve.cc#L205) 从父目录逐段走，中间符号链接会继续解析，最后一段是否跟随由操作决定。每段都需要检查父目录的搜索权限。可以复用前一段目录项带来的 ACL，也可用进程本地的 ACL 缓存。当缓存的 ACL 拒绝 EXEC，代码会[绕过缓存重查](../../src/meta/store/PathResolve.cc#L310)，处理另一台 Meta 刚放宽权限的情况。这个分支只处理拒绝方向，不能从中推断所有 ACL 变化都立即全局可见。

有两个值得测的成本。路径越深，下一段所需的 inode ID 越晚拿到。同一目录内大量创建时，若每个操作都更新父 inode 的 mtime 和 ctime，并发写会争用同一键。[dir_time_granularity](../../src/meta/base/Config.h#L299) 默认 `0_s` 表示关闭这种自动更新，正数至少 100 ms。牺牲父目录时间的更新频率能减少冲突，依靠目录 mtime 触发增量扫描的应用则要先检查这个假设。

## 同一目录同时创建 100 个文件

单个名字的 [MetaOperator::create](../../src/meta/service/MetaOperator.cc#L490) 以父 inode 作为分发键。假设这一百次请求恰好进入同一批，[BatchedOp::create](../../src/meta/store/ops/BatchOperation.cc#L835) 先按名字分组，再以 8 为窗口并发处理各组。一个组完成就可补一个新组，事务重试前要等在途工作收完。这里的 8 指单批同时处理的名字组，不能解释成 8 个事务或 8 个线程。

- 一百个不同名字能利用窗口并行。每个[首次成功的创建](../../src/meta/store/ops/BatchOperation.cc#L982) 从请求或父目录取得布局，校验或分配链，分配 inode ID，为父 inode 和新名字声明读冲突，写目录项、inode 和可选的写会话。这样既能与删除父目录的事务冲突，又能发现同名竞争。
- 一百次都创建同一名字时，该组中第一个成功后，[剩余请求直接按文件已存在处理](../../src/meta/store/ops/BatchOperation.cc#L961)。若是原请求丢失回复，匹配目录项 UUID 的 [create 重放](../../src/meta/store/ops/CreateReplay.h#L15) 不能再次截断文件或重新登记会话。
- 不同名字也未必独立。若两个名字是硬链接，[批内上下文](../../src/meta/store/ops/BatchOperation.cc#L944) 仍用目标 inode ID 找到同一份状态，持该状态的协程锁处理已有文件。按名字分组之后还要按 inode 防止竞争，这正是目录项与 inode 分离带来的实现成本。

## 一次覆盖式 rename 的事务

先假定新文件已经同步好长度。目录内的重命名不会替写者完成文件发布。可以把 [RenameOp::run](../../src/meta/store/ops/Rename.cc#L256) 的普通文件分支压缩成下图。

```text
                         开始时                     FDB 成功提交后
D(P,step.tmp)              N                          不存在
D(P,latest)                O                          N，附请求 UUID
I(N)                      文件 N                     仍是文件 N
I(O)                      nlink = 1                  nlink = 0
GC 待处理记录               无                         引用 O
```

1. 同一事务并发解析源和目标，末段都不跟随符号链接。先检查目标项是否已经带有本次 UUID，再判断源是否存在、可选的源 inode 是否匹配。这样一次刚提交但回复丢失的请求还有机会重放成功。
2. [判断替换规则](../../src/meta/store/ops/Rename.cc#L281)。两个硬链接指向同一 inode 时，普通 rename 成功且保留两名，`RENAME_NOREPLACE` 在此之前就因目标存在而失败。普通目录只能替换空目录。Blob 目录的数据在 Storage，不能靠 FDB 目录项判空，所以此处拒绝直接覆盖 Blob 目录。
3. [检查父目录权限、锁和读冲突](../../src/meta/store/ops/Rename.cc#L401)。路径解析中可使用快照读，快照读本身不建立普通读冲突。这里显式加入源父 inode、源目录项、目标父 inode、目标名字四项。即使目标原来不存在，目标名字也必须纳入。同目录时两个父键相同，这四个调用不能换算成四次独立远程读取。
4. [删除源项、处理旧目标、写入新项](../../src/meta/store/ops/Rename.cc#L420)。旧目标是普通文件时，调用 [removeDst](../../src/meta/store/ops/Rename.cc#L195) 将它交给同一事务内的 GC 入口。旧目标还有其他硬链接时只减引用。交换操作则在源位置写回旧目标。目录移动还更新目录 inode 的父指针和名字。
5. [OperationDriver](../../src/meta/store/Operation.h#L164) 在外层提交。单次正常的 FDB 命名空间读取不会看到中间“两个名字都没了”的状态。两个独立 lookup 有可能跨过提交点，客户端还可能有旧缓存，不能把这些观察当成一次事务快照。

**并发推演。** 原来 A 和 B 是兄弟目录。事务 T1 要把 A 放到 B 下，同时 T2 要把 B 放到 A 下。各自的旧快照都合法。[checkLoop](../../src/meta/store/ops/Rename.cc#L73) 调用 [loadAncestors](../../src/meta/store/Inode.cc#L192)，沿目标父链使用普通读。T1 读 B、写 A，T2 读 A、写 B。若 T1 先提交，T2 对 A 的依赖会使旧尝试冲突，重试时新父链已含 B，移动被拒绝。只在本地检查旧快照是否有环就会遗漏这个交错。

## 提交结果未知时，重试能否再做一次

`not_committed` 和 `commit_unknown_result` 对调用者的含义不同。[FDB 的结果分类](../../src/fdb/FDBTransaction.cc#L232) 与 [OperationDriver 的重试循环](../../src/meta/store/Operation.h#L185) 是两个观察点。前者区分这次提交可能造成的影响，后者根据操作策略、错误和剩余时间决定是否再试。

以 `RENAME_EXCHANGE` 为例，A、B 互换一次后客户端超时，直接重做会换回原样。只查目标目录项的 UUID 也不充分，因为另一个请求可以在此期间再次改名，覆盖这个 UUID。[RenameOp::needIdempotent](../../src/meta/store/ops/Rename.cc#L63) 在具备请求身份时为交换和移入回收站启用结果记录。普通 rename 默认 `idempotent_rename=false`，普通 remove 默认 `idempotent_remove=true`，递归删除另有强制分支。对照 [RemoveOp](../../src/meta/store/ops/Remove.cc#L53) 和 [配置](../../src/meta/base/Config.h#L416)。

[runAndCommit](../../src/meta/store/Operation.h#L232) 先读 R，命中直接返回。成功时业务修改和结果一起提交。需要记录最终错误时先 reset 丢掉业务写入，再查一次 R，避免覆盖并发提交的结果，最后仅提交错误记录。重试者必须沿用同一请求身份。默认记录过期时间是 30 分钟，不能依赖无限期去重。另一个排障细节是 [RemoveOp 的一条分支](../../src/meta/store/ops/Remove.cc#L215) 在外层提交之前就记事件，看到单条删除日志仍须核对事务结果和最终目录项。

<a name="fig-02"></a>

**图 02　交换名字成功后丢了回包** · [图索引](README.md#按图阅读)

```text
 Client                      Meta                        FDB
    |                          |                          |
    |-- exchange A,B (c,r) --->|-- read R(r,c) ---------->|
    |                          |<------------------ miss -|
    |                          |-- swap A,B + store R --->| commit
    |                          |<-------------------- OK -|
    |      X <--- response ----|                          |
    |                          |                          |
    |-- retry (same c,r) ----->|-- read R(r,c) ---------->|
    |                          |<----------- hit: result -|
    |<-- saved result ---------|                          |
    |                          |                          |
```

沿纵向看两次请求。`c` 和 `r` 分别标识客户端与请求，`X` 表示回包丢失。[存储键](../../src/meta/store/Idempotent.h#L45)里请求 ID 在前，所以图中查的是 `R(r,c)`。第一次事务一起提交交换和结果记录，第二次命中记录就结束。若第一次确实没有提交，重试查不到这条记录，还得按当前目录状态重新判断能否交换。图中假定已启用结果记录且仍在保留期内。

## Meta 缓存如何判断旧名字是否可信

[配置原文](../../src/meta/base/Config.h#L185) 把读缓存和写跟踪分开。默认 `meta_cache.enable_read=false`。开启读缓存后，Meta 在取得安全的读版本下界之前继续绕过缓存。只要使用正常的写跟踪机制，写事务仍需处理依赖，所有分片都处于 BYPASS 时才可省去目录注册 RPC。这里的 cache directory 管理缓存验证信息，与文件系统里的目录树用途不同。

- **写前登记。** [MetaKeyPolicy](../../src/meta/components/MetaCache.cc#L127) 为 inode 和 dentry 登记点依赖，dentry 额外登记父前缀。这样新增 `latest` 既能让旧的“名字不存在”失效，也能让此前列目录得到的空页或 EOF 失效。只更新点键会留下错误的目录扫描结果。
- **保护提交窗口。** [TrackedTransaction](../../src/meta_cache_directory/client/TrackedTransaction.h#L147) 调用 [Writer::prepareImpl](../../src/meta_cache_directory/client/Writer.cc#L134)，为相关分片声明控制键冲突，对需要登记的分片执行 beginBatch。业务事务提交后，[Writer::complete](../../src/meta_cache_directory/client/Writer.cc#L246) 用提交版本完成登记。结果未知时留给服务端按登记时的 fence 恢复，避免客户端随意宣布旧值已安全。
- **读时验证。** [Validator::validateOne](../../src/meta_cache_directory/client/Validator.cc#L60) 先看分片是否允许读、缓存读版本是否达到分片下界，再取桶的公开状态。假设缓存值版本为 120，分片下界为 110，未锁定的桶值为 115，则该项通过。桶值为 121 则过期。桶被锁住或不可达时，[loadOne](../../src/meta/components/MetaCache.cc#L598) 回到 KV 读取，本次不重新收录该值。桶粒度允许无关键发生碰撞，代价是多查一次。
- **区分命中范围。** [CachedStatOp](../../src/meta/store/ops/Stat.cc#L197) 可以加速按 inode 或父目录加单个名字的查询。若客户端带着旧副本，名字指向和 inode 属性需要分别判断。完整路径仍需常规解析。[CachedListOp](../../src/meta/store/ops/List.cc#L176) 复用范围，要求附带属性时还要批量取 inode。目录页命中不保证整个请求都命中。

缓存验证本身也有成本。默认审计采样率为 0.05，验证命中后仍可能同步查 KV 并再次验证。确认不一致将[熔断本进程缓存读](../../src/meta/components/MetaCache.cc#L196)，热切换不会重置。对比实验要同时记录请求形态、读缓存开关、审计量和 FDB 访问量，不能用一次 FUSE 端命中推测 Meta 的命中。

## 名字消失之后，旧文件去了哪里

[GcManager::removeEntry](../../src/meta/components/GcManager.cc#L335) 把最后一次解除链接转化为持久任务。后续以普通文件 O 为例。

1. **等候。** `nlink=0` 的 inode 和待处理记录一同留下。文件大小、布局等信息还要供回收使用。[默认阶梯](../../configs/meta_main.toml#L721) 按空间样本的最大已用比例选延迟。例如样本完整时，80% 对应 1 小时，96% 对应 1 分钟。样本不完整时，[refreshGcDelays](../../src/meta/components/GcManager.cc#L421) 把基础延迟限制在 `gc_file_delay` 以内，默认 5 分钟。之后仍要考虑会话保护、排队和重试。
2. **查写会话。** [OpenOp](../../src/meta/store/ops/Open.cc#L204) 对携带会话的打开请求登记 FileSession。[SessionManager](../../src/meta/components/SessionManager.cc#L117) 使用 mgmtd 心跳和文件会话扫描识别失联客户端，清理时还判断会话本身年龄。默认 [memory 模式](../../src/meta/base/Config.h#L132) 用完整扫描快照中的 writingInodes，快照过期或缺失会暂停相关文件准入。FDB 模式可按 inode 前缀检查，空结果还要[声明范围读冲突](../../src/meta/store/FileSession.cc#L174)。
3. **避免使用太早的快照。** [普通入口的截止时间](../../src/meta/components/GcQueues.cc#L645) 在启用内存检查时取 `min(当前时间 − 延迟, 快照扫描开始时间 − grace)`。假设文件 12:00:00 删除，延迟 1 分钟，到 12:01:10 时间条件已满足。但如果最新快照 12:00:20 才开始扫描，配合默认 30 秒 grace，只覆盖到 11:59:50，仍不能放行。后续足够新的快照若查到写者，任务进入重试。快照最长年龄默认 2 分钟，已通过检查的执行批次与尚待准入的文件分开处理。
4. **回收。** [转移事务](../../src/meta/components/GcQueues.cc#L614) 删除通过检查的 inode，保留 `GcFile` 所需信息并按优先级组批。[执行队列](../../src/meta/components/GcQueues.cc#L1077) 调用 FileHelper 向 Storage 删除 chunk，失败的文件交给重试队列。交接和旧队列键清除由 [finish](../../src/meta/components/GcQueues.cc#L1043) 放在同一事务。inode 查不到与 SSD 空间已释放是两个时间点。

**已经打开旧文件的读者怎么办？** 旧句柄仍指向 O，重新查名字可能得到 N。写会话只覆盖已登记的写者。[无会话写开关](../../src/meta/base/Config.h#L277) 默认允许这类请求，GC 的写会话检查无法看到它们。[读会话保护](../../src/meta/components/ReadSessionConfig.h#L8) 是额外的尽力机制，默认关闭。启用后普通删除有最短保护延迟，GC 会在事务外查询读者并在事务内重新核对任务，未知结果保留待处理。不能仅凭持有某种只读句柄就承诺旧数据永不回收。

## 用测试复核三个关键交错

在已配置测试的构建树中，从仓库根目录执行。FDB 用例只连独立测试库，未提供 `FDB_UNITTEST_CLUSTER` 时注意查看 [跳过条件](../../tests/meta/MetaTestBase.cc#L155)。

```bash
cmake --build build/dev --target test_meta -j 4
./build/dev/tests/test_meta --gtest_filter='TestRename/*.Renameat2Conflict:TestRename/*.ExchangeRetryAfterNamespaceChanges'
./build/dev/tests/test_meta --gtest_filter='TestMetaCache.DirEntryCachesAbsenceAndReloadsAfterAChange:TestMetaCache.ListRangesAndEmptyEofAreInvalidatedByParentWrites'
./build/dev/tests/test_meta --gtest_filter='TestGcQueues.MemorySessionChecksPauseWithoutFreshSnapshot:TestGcQueues.MemoryCloseThenUnlinkWaitsForNewSnapshot'
```

先读 [交换后又改名的重试](../../tests/meta/store/ops/TestRename.cc#L562)，找出哪一步覆盖了 UUID。再读 [空目录失效](../../tests/meta/components/TestMetaCache.cc#L923)，定位没有返回任何名字时所依赖的键。最后对照 [close 后立即 unlink](../../tests/meta/components/TestGcQueues.cc#L3141)，区分扫描开始和扫描完成。实际排查回收积压时可将 [gc_session_ready、gc_effective_file_delay_ms](../../src/meta/components/GcManager.cc#L30) 与 [gc_busy、gc_queue_head_age_ms、gc_files_completed](../../src/meta/components/GcQueues.cc#L28) 对齐，先判断卡在准入、等待写者还是执行阶段，再决定是否值得增加工作线程。
