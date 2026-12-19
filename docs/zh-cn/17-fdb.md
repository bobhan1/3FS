# 17 从一次元数据事务看 FoundationDB 适配层

[返回导读](README.md)

[第 02 章](02-metadata.md)讲目录、inode 和会话如何组成一次操作，[第 16 章](16-coroutines.md)讲协程在哪里挂起和恢复。本章固定一个更小的问题。两个请求都根据某个键的旧值做了决定，如果其中一个先提交，另一个在哪里被拦下？再加一层难度，如果提交的回复丢失，谁有资格决定重试？

先区分四个生命周期。FDB 网络线程属于进程，数据库句柄由引擎持有，3FS 为操作创建事务包装对象，一次 `reset` 或成功处理可重试错误又会在同一对象内开始新的尝试。四层都有自己的状态。尤其要小心把“复用事务对象”读成“继续使用同一个快照”。

## 1. Hybrid 如何选后端

[MetaServer 初始化](../../src/meta/service/MetaServer.cc#L128)把新旧两套配置都传给 [HybridKvEngine::selectConfig](../../src/fdb/HybridKvEngine.cc#L94)。这里用整块配置做选择。以 [meta_main.toml](../../configs/meta_main.toml#L496) 的层级为例，启动前可以自己推演下表。

| `server.kv_engine` 里的设置 | 外层 `server` 的设置 | 实际选择 |
|---|---|---|
| `use_memkv = false`，内层 FDB 集群文件为空，只调了内层 `location_cache_size` | 外层选 FDB，集群文件为 A | 整套外层 FDB，内层调参无效 |
| 内层选 FDB，集群文件为 B | 外层集群文件为 A，还调过事务大小 | 整套内层 FDB，外层大小设置不会继承 |
| 内层 `use_memkv = true` | 外层有可用的 FDB 配置 | 内存引擎 |

排查“改参数没生效”时，先搜启动日志里的 `KV configuration source=`、`backend=` 和 `clusterFile source=`。这里的回退只发生在配置选择时。已经选择 FDB 的进程遇到网络故障不会切到 MemKV 继续接收写入。[配置单测](../../tests/common/kv/TestHybridKvEngine.cc#L47)把只改内层调参、显式指定集群文件、内层选择内存三种情况分开验证。

选中 FDB 后，[fromFdb](../../src/fdb/HybridKvEngine.cc#L68)从同一个 context 建立 [maxDbCount()](../../src/fdb/FDBContext.h#L43) 个数据库句柄，单客户端模式取 1，多客户端模式取 `multipleClientThreadNum()`。每次 [createReadWriteTransaction](../../src/fdb/HybridKvEngine.cc#L123) 随机选一个包装引擎，之后这笔事务的读写共用该句柄。因此增加句柄数可能改变客户端排队和负载分布，同一热点键的冲突关系仍然存在。MemKV 路径只有一个实例。

还有一条独立的 [controlEngine](../../src/fdb/HybridKvEngine.cc#L116) 路径。FDB 模式通过 `call_once` 按需创建控制句柄。比较 [getDBImpl](../../src/fdb/FDBContext.cc#L160) 的两条分支，普通句柄可按配置开启 `casual_read_risky`，控制句柄跳过这个分支，还给事务加上 `SKIP_GRV_CACHE`。这里保留了配置项在源码中的拼写。后面[元数据缓存目录](18-meta-cache.md)需要用控制读续期，重复拿到已经缓存的读版本会影响对当前控制状态的判断。

再往下，[FDBNetworkGuard](../../src/fdb/FDBContext.cc#L37)管理进程内的网络初始化和退出。销毁时要求活跃 context 数归零，然后停止网络并等待线程结束。服务退出卡住或者测试里按顺序构造多个服务，先对照[生命周期测试](../../tests/common/kv/fdb/TestFDBNetworkGuard.cc#L18)核对线程、context 和 guard 的销毁顺序。

## 2. 事务何时真的发出请求

从 [FDBKVEngine](../../src/fdb/FDBKVEngine.h#L23) 拿到的是持有数据库引用的包装对象。调用 [OpWrapper::run](../../src/fdb/FDBTransaction.cc#L250) 时先检查当前尝试能否执行该操作，再由 [prepare](../../src/fdb/FDBTransaction.cc#L312) 按需创建原生事务。把重试上限提前设置到包装对象、移动该对象，都可以在没有原生事务时完成。这使得读请求完全命中上层缓存时有机会避开原生事务创建。相应地，创建错误也可能延迟到第一次使用才暴露。可对照[并发首次访问和创建失败测试](../../tests/common/kv/fdb/TestLazyFDBTransaction.cc#L168)。

一次尝试中，多个协程可能都想知道读版本。例如数据已经从 FDB 读回，上层准备将它填入缓存，还得知道这个结果对应哪个快照。关键实现位于 [Transaction::prefetchReadVersion](../../src/fdb/FDB.cc#L236) 和 [getReadVersion](../../src/fdb/FDB.cc#L279)。

1. 允许预取时，点读或范围读先触发预取。没开预取时，显式查询读版本也会触发同一段逻辑。`call_once` 让本次尝试共享一个原生读版本 future。
2. 回调可能在注册过程中同步执行。[ReadVersionState](../../src/fdb/FDB.cc#L190)先写结果，再用 release 发布 `ready`，最后兑现共享 promise。后来的读者用 acquire 检查标志，结果已就绪时可直接取得版本或错误。
3. 回调只持有这一次尝试的共享状态。注册失败会在同一状态上发布错误。等待者的协程取消和对整个原生事务调用 `cancel` 是两件事，后者会标记事务并调用 FDB 的取消接口。
4. [reset](../../src/fdb/FDB.cc#L254) 和 [onError](../../src/fdb/FDB.cc#L362) 都清除这次读版本状态。假设尝试 A 的回调迟到，尝试 B 已经开始取新版本，A 能填的只有 A 自己那份结果。让回调保存事务对象裸指针就容易在这里发生跨尝试写入，甚至访问已销毁对象。

[读版本测试](../../tests/common/kv/fdb/TestFDBReadVersionFuture.cc#L290)专门构造共享等待、取消、重试和回调晚到的情况。性能分析也要区分三种计数。业务调用若干次 `getReadVersion`，可共享一次显式原生 future，后者的数量也不能直接当作集群上的网络往返次数。

## 3. 用两笔事务推演冲突

设键 K 表示一个位置是否空闲，初始值为 0。A 和 B 均想先观察再更新。按以下顺序执行，先让 A 读，再让 B 读写并成功提交，最后提交 A。表中的“可以提交”只考虑 K 造成的这一次冲突。

<a name="fig-17"></a>

**图 17　先读后写的事务为什么会在提交时冲突** · [图索引](README.md#按图阅读)

```text
time    A (read version 100)           B
  |     get(K) -> 0                    |
  |     read range [K, K + 0x00)       get(K) -> 0
  |     |                              set(K, 2)
  |     |                              write range [K, K + 0x00)
  |     |                              commit -> OK (132)
  |     set(K, 1)                      |
  v     commit -> kConflict <----------+
```

100 和 132 是示例版本，`K + 0x00` 表示在键末尾追加一个零字节。A 在 B 提交后才调用 `set`，读版本仍停在 100。B 在这段时间内提交的写冲突范围与 A 的读冲突范围有交集。即使把 A 的写目标换成 X，交集依然存在。

| A 的操作 | B 的操作 | 轮到 A 提交时 |
|---|---|---|
| `get(K)` 得 0，准备 `set(K,1)` | `set(K,2)` 后提交 | 读过的 K 已变化，A 冲突 |
| `snapshotGet(K)` 得 0，准备 `set(K,1)` | 同上 | 快照读没有为 K 建立相同的读冲突保护，A 可以覆盖 B |
| 快照读后显式 `addReadConflict(K)`，再写另一个键 X | 同上 | 即使 X 与 K 完全不同，A 的前提已失效，仍会冲突 |
| `get(K)` 后准备写 X | B 仅添加覆盖 K 的写冲突范围并提交 | B 不需要改 K 的值也能阻止 A 使用旧判断完成写入 |

最后一行值得单独动手跟踪。[ConflictOnlyBarrierHasAVersionAndRejectsAnOlderReader](../../tests/common/kv/fdb/TestLazyFDBTransaction.cc#L215)建立半开区间 `[K, K + 0x00)`，提交后取到非负提交版本，再验证老读者写入失败。这种屏障能让旧状态下已经出发的写请求在提交点被发现。[单键读冲突](../../src/fdb/FDBTransaction.cc#L401)也是通过 `keyAfter` 构造范围。只覆盖键 K 和覆盖所有以 K 开头的键是两种不同的需求，拿单键区间检查目录前缀会漏掉子项。

范围读还有一个易错点。[getRange](../../src/fdb/FDBTransaction.cc#L353) 给起点 selector 传 `!begin.inclusive`，给终点传 `end.inclusive`，偏移量都取 1。假设有 a、b、c、d 四个键，希望取 `(a,c]`，起点走到第一个大于 a 的键，终点走到第一个大于 c 的键，实际返回 b、c。若分页只取到 b，下一页从 b 的开区间继续。翻页时若新建了事务，还要独立考虑读版本是否改变，端点正确只能解决边界重复。

## 4. 写入、提交与提交版本

[set](../../src/fdb/FDBTransaction.cc#L436) 通过 mutation 检查后把写入交给原生事务，返回成功仅表示这一步被接受。要将提交时才确定的版本写进键，可以看 [setVersionstampedKey](../../src/fdb/FDBTransaction.cc#L444)。例如前缀长 4 字节，接着预留 10 字节，再放 2 字节后缀，则键模板长 16 字节，偏移为 4。[appendOffset](../../src/fdb/FDBTransaction.cc#L220) 在模板末尾追加小端 32 位偏移，传给原子操作的参数长 20 字节。若错把偏移写成 7，剩下的 9 字节放不下版本戳，在本地就会收到参数错误。[版本戳测试](../../tests/common/kv/fdb/TestFDBTransaction.cc#L258)给出了读取结果的办法。

[commit](../../src/fdb/FDBTransaction.cc#L487) 会结束当前尝试。包装层记录是否确实观察到提交成功，[getCommittedVersionResult](../../src/fdb/FDBTransaction.cc#L569) 还会检查底层返回码和版本非负。只读快照版本无法代替提交版本。`reset` 清理提交标志、错误码和写入保护状态，恢复配置，还会重新应用这笔事务单独设置的重试延迟上限。单测 [CommitEndsTheAttemptUntilReset](../../tests/common/kv/fdb/TestFDBTransaction.cc#L322) 用来检查提交后继续复用对象的错误。

## 5. 失败后要做两个判断

第一个问题是这笔提交是否可能已经生效。[convertError](../../src/fdb/FDBTransaction.cc#L164)把 FDB 错误映射到 3FS 状态，[classifyCommitOutcome](../../src/fdb/FDBTransaction.cc#L232)再根据是否开始提交判断结果。

| 观察结果 | 分类 | 对维护其他状态的代码意味着什么 |
|---|---|---|
| 尚未开始提交，或已知冲突、事务过旧、事务过大等明确拒绝 | `NoEffect` | 可以按本次未生效处理 |
| 已开始提交并确认成功 | `Committed` | 后续若依赖精确版本，还要检查取版本是否成功 |
| 已开始提交，遇到提交结果未知等不在明确拒绝列表中的错误 | `Unknown` | 不能直接宣布旧缓存安全，也不能凭错误响应断言数据已写入 |

第二个问题是调用方是否可以重新执行。[FDBRetryStrategy](../../src/fdb/FDBRetryStrategy.h#L53)先检查次数和错误类型。能取得原生错误码时，根据 `retryMaybeCommitted` 选择允许所有可重试错误，或仅允许确定未提交的可重试错误。通过 FDB 谓词判断后，还要等 [onError](../../src/fdb/FDBTransaction.cc#L524) 成功，事务才可以再试。没有原生错误码、或传入其他事务实现时，走 [defaultBackoff](../../src/fdb/FDBRetryStrategy.h#L105)，本地检查可重试性、重置、睡眠。后一路从 10 毫秒起按倍数增长，基准值封顶，睡眠再乘约 0.8 到 1.2 的随机因子。不能用这串固定数字预测原生 FDB 的实际等待。

[MetaOperator](../../src/meta/service/MetaOperator.cc#L367)读取 [Meta 重试配置](../../configs/meta_main.toml#L797)，样例为最多重试 10 次、最大退避 1 秒。在没有其他退出条件时，首次尝试加重试最多执行 11 次。[OperationDriver](../../src/meta/store/Operation.h#L164)还会采用具体操作对未知提交的重试策略，每轮开始检查请求截止时间。若只剩 5 毫秒却进入一次更长的退避，下轮检查可能直接退出。次数上限无法推导出请求耗时上限。

用一次丢回复来串起两层。假定某写操作启用了持久幂等检查，它的修改和结果记录同笔提交，FDB 已经提交，调用者收到 `kMaybeCommitted`。允许重试时，[runAndCommit](../../src/meta/store/Operation.h#L232)再次按请求标识读到结果，直接返回。若 handler 给出需保存的最终错误，驱动先重置以丢弃半成品，再查一次幂等记录，才单独写下错误。第二次查询可以发现并发重复请求已经提交的结果。未启用记录的操作需要另外证明重放安全，事务层没有替业务完成这个证明。

## 6. 如何验证和排查

[测试目标](../../tests/common/CMakeLists.txt#L3)为 `test_common`。在已编译环境将下列变量设为实际路径，集群必须是可写、隔离的测试 FDB，相关用例会写键。[FDBTestBase](../../tests/common/kv/fdb/FDBTestBase.h#L13) 没有看到 `FDB_UNITTEST_CLUSTER` 时会跳过用例，核对输出里的执行数和跳过数。

```bash
export FDB_UNITTEST_CLUSTER=/path/to/test/fdb.cluster
TEST_COMMON=./build/dev/tests/test_common
"$TEST_COMMON" --gtest_filter='HybridKvEngine.*:TestLazyFDBTransaction.*:TestFDBReadVersionFuture.*'
"$TEST_COMMON" --gtest_filter='TestFDBTransaction.TransactionConflict:TestFDBTransaction.MutationsTooLargeAreNotRetried:TestFDBTransaction.VersionstampedKey'
```

[TransactionConflict](../../tests/common/kv/fdb/TestFDBTransaction.cc#L162) 以 8 个并发任务重复访问 100 个键，分别使用普通读、快照读和显式读冲突。测试比较的是有无冲突，实际次数随调度变化。[事务过大测试](../../tests/common/kv/fdb/TestFDBTransaction.cc#L245) 则验证同样的超大请求不会靠原样重试解决。

观察线上延迟时，可先分开看[操作指标](../../src/fdb/FDBTransaction.cc#L138)中的 `fdb_latency_get`、`fdb_latency_commit` 与 `fdb.retry_conflict`、`fdb.retry_other`、`fdb.retry_backoff`。提交尾延迟升高而冲突次数平稳时，再检查 [fdb.network_busyness](../../src/fdb/HybridKvEngine.cc#L42) 是否集中在个别实例。这个指标按引擎名和句柄编号标记，原始值乘 1000 后取整，读到 800 对应约 0.8。引擎名为空或重复会缺少相应上报。若冲突和退避一起上升，优先找多个操作反复读取再改写的共同键，结合前面的交错判断哪些读依赖必须保留，再考虑缩短事务或拆小批次。
