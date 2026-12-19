# 16 存储客户端的协程调度与快速读路径

[返回导读](README.md) · [事务底层](17-fdb.md) · [RPC 调度与超时](26-rpc.md)

假设要并发改写一批对象。每个对象先读元数据，根据版本决定要写哪些分片，最后再更新元数据。按对象写顺序代码很自然，可如果每次读都单独发出，小请求很难合并。反过来把所有对象拆成统一的读、写、提交三步，又要处理有些对象提前结束、有些需要补读、有些要等资源的情况。3FS 允许每个对象保留自己的控制流，把一次次 `co_await` 暴露给公共调度器，让它收集当前能一起发送的 I/O。

## 先判断谁负责提交

[TransactionUDF](../../src/client/storage/StorageClientTxn.h#L236) 接收 `ExecutionContext` 和 `Transaction` 两个引用。前者提供读、写和等待，后者保存请求号、用户函数和结果。[execute](../../src/client/storage/StorageClientTxn.h#L254) 调用用户函数，拿返回值设置本次状态。对照元数据层的 [WithTransaction::runAndCommit](../../src/common/kv/WithTransaction.h#L72) 和 [FDBTransaction::commit](../../src/fdb/FDBTransaction.cc#L487)，这里没有包住用户函数的 FDB 事务，也没有在结束时一次提交所有写入的步骤。

一个常见误解是把代码中出现的三个“批”看作同一种原子性。沿着 [groupAndDispatchIO](../../src/client/storage/StorageClientTxn.cc#L480) 观察传下去的对象就能区分。

| 调用 | 下层看到的单位 | 调用方要检查什么 |
| --- | --- | --- |
| `ctx.batchUpdate({X,Y})`，示意两个操作 | 各自包装为长度 1 的 `MultiUpdateIO` | X 和 Y 可以有不同结果，分别检查 |
| `ctx.multiUpdate({X,Y})` | [构造一个覆盖整个范围的对象](../../src/client/storage/StorageClientTxn.cc#L120)，分组时保留 | [写入口检查链及版本一致](../../src/storage/service/StorageOperator.cc#L1131)，[拒绝重复 Chunk](../../src/storage/service/StorageOperator.cc#L1337)，[本地引擎原子提交该批](../../src/storage/service/StorageOperator.cc#L1987) |
| `batchTransaction` 接收多个用户函数 | 每个函数独立执行、报告结果、进入重试判断 | 查看每个 `txn.status()` 或返回的失败列表 |

最后一行尤其容易漏掉。[batchTransaction](../../src/client/storage/StorageClientTxn.cc#L226) 汇总失败后仍返回 `Void{}`。函数内部的单个 I/O 即使失败，用户代码也可以处理该错误后正常返回。反过来，X 已写成功，接下来写另一条链上的 Y 失败，用户函数返回可重试错误，[外层重试器](../../src/client/storage/StorageClientImpl.h#L1159) 会按策略保留待重试项，用新的上下文从函数开头再执行。X 的第一次写不会自动撤销。对“读取计数、加一、写回”这类操作，重跑可能多加一次。设计上要能识别已生效的请求，例如把操作标识与结果一起保存，重试时核对标识，再用版本条件防止覆盖并发修改。

观察重试要分层。[TransactionOptions](../../src/client/storage/StorageClientTxn.h#L186) 分别保留事务重试、读选项和写选项。底层读遇到临时错误后重发成功，用户函数可以只执行一次。若用户函数自己要求重试，前面成功的读写可能再走一遍。排查请求数放大时，把用户函数的执行次数、每次提交的操作数、每笔操作的发送次数分开记录，才能看清多余工作在哪一层产生。

## 一个上下文如何同时处于运行和等待

先走多事务路径。[batchTransactionWithoutRetry](../../src/client/storage/StorageClientTxn.cc#L268) 建一条队列，为每个事务创建上下文，最后追加一个收集协程，由 `collectAllRange` 等待全部任务。事务启动时在调用线程上运行到挂起点，收集协程用 `co_reschedule_on_current_executor` 让出一次执行权。每个事务都在第一次等待前做大量 CPU 计算，会推迟同批其他事务首次提交 I/O 的时刻。

[状态与事件](../../src/client/storage/StorageClientTxn.h#L31) 表达的是收集器还要等谁交工作。它和协程当前是否占着线程是两个问题。

| 动作 | 上下文状态 | 队列中出现的事件 |
| --- | --- | --- |
| 开始执行用户函数 | Start → Runnable | 无 |
| 提交一次读或写，等待完成通知 | Runnable → Runnable | BatchRead、MultiRead、BatchUpdate 或 MultiUpdate |
| 通过 `ctx.wait(task)` 等外部条件 | Runnable → Suspended | Blocked |
| 外部等待退出，作用域守卫执行 | Suspended → Runnable | Resumed |
| 用户函数结束，作用域守卫执行 | Runnable → Completed | Exited |

[enqueueWork](../../src/client/storage/StorageClientTxn.cc#L95) 的原子比较交换把 Runnable 换成自身，实际是在验证提交是否合法。随后它将局部 `Baton` 的地址写入工作项，移动工作项入队，挂起等待。此时协程帧还在，Baton 也还在。[完成通知](../../src/client/storage/StorageClientTxn.cc#L74) 先记耗时再调用 `post()`，提交者这才可以离开等待点。

[IOWork](../../src/client/storage/StorageClientTxn.h#L48) 可以移动，却只持有上下文指针、通知指针和操作范围等信息。移动 `span` 不会复制它指向的数组。并发子协程提交读时，先准备好各自的操作对象、缓冲区和注册句柄，直到所有子任务汇合前都要保持有效。举例说，提交指向 `vector` 首元素的工作后，另一个子协程继续 `push_back` 触发扩容，就可能让队列里的地址失效。把子任务分离出去并提前返回也会破坏上述生存期。

## 手推收集器的两轮执行

[collectIOWorks](../../src/client/storage/StorageClientTxn.cc#L386) 每轮建三个集合，用上下文地址去重，另用数组保存所有 I/O。开始时 `numRunnable` 等于事务数。只要本轮既没有可运行上下文也没有工作，或者三个集合的大小之和还没达到上轮的 `numRunnable`，就等待出队。否则尝试取走已经到达的事件，队列暂时为空就结束收集。全部完成时直接退出。

设 A 同时发两笔读，B 等待信号量，C 命中缓存直接结束。下面是一种可能的到达顺序，假设 B 要等 A 完成后续写入才会收到信号。

| 收集阶段 | 依次到达的事件 | 收集结束时的计数与动作 |
| --- | --- | --- |
| 第 0 轮 | A 读 1、A 读 2、B Blocked、C Exited | 两笔工作只代表一个 A。可运行 1、挂起 1、累计完成 1，发出两笔读 |
| 第 1 轮 | A 等两读都返回，提交一笔写 | 上轮只剩 1 个可运行上下文，收集器可以发写，B 仍在等 |
| 随后 | A 收到写完成通知，发信号并退出，B 恢复后提交读并最终退出 | Blocked 由 Resumed 解除，收集器持续处理，直到累计完成 3 |

把 B 的 [ctx.wait](../../src/client/storage/StorageClientTxn.h#L108) 换成直接等待信号量，第一轮就可能出现循环等待。收集器在等 B 的事件，B 在等 A 发信号，A 在等收集器派发读。另一个容易忽略的细节是 Resumed 本身就能进入可运行集合，实际 I/O 可能稍后才入队，因此轮次和用户代码行号没有固定对应关系。状态属于整个上下文，多个子协程可以各交一笔读，同时分别调用 `ctx.wait` 则会竞争同一次 Runnable → Suspended 转换。

<a name="fig-16"></a>

**图 16　漏报一次等待，三个参与者如何互相卡住** · [图索引](README.md#按图阅读)

```text
  Direct wait                         ctx.wait

  +-------- A <--------+              B -- Blocked --> collector
  |                    |                                   |
  | waits for          | waits for                         | dispatch reads
  | dispatch           | A's signal                        v
  v                    |              A <-- completions ---+
  collector            B              |
  |                    ^              | finish write, signal
  | waits for B event  |              v
  +--------------------+              B -- Resumed --> collector
```

左图沿箭头读作“等待谁”，右图沿箭头读作“通知谁”。关键差异在 B 还没拿到信号时就能发出 `Blocked`。收集器知道这一轮无需等 B 交 I/O，A 才有机会继续。已退出的 C 省略。

[派发阶段](../../src/client/storage/StorageClientTxn.cc#L511) 按目标选择模式分读组，普通读与多块读各走自己的调用，更新集中派发。各组通过当前执行器并发运行，等所有组都完成后才[逐个通知提交者](../../src/client/storage/StorageClientTxn.cc#L357)。这能合并不同控制流的请求，也会放大慢组的影响。假设读组 1 ms 完成，写组 9 ms 完成，同轮的读提交者也要等到约 9 ms 才能继续。

## 三种省开销的办法分别省在哪里

**单事务直接执行。** [direct_single_transaction](../../src/client/storage/StorageClient.h#L964) 默认开启。[每轮入口](../../src/client/storage/StorageClientTxn.cc#L259) 检查当前待执行数量，只有一个就用 [DirectExecutionContext](../../src/client/storage/StorageClientTxn.cc#L159)。它直接等待底层调用，省掉队列、收集任务和通知，`wait` 也不用发送状态事件。原来八个事务只剩一个需要重试时，同一用户调用可以先后走两种调度方式。代价是同一事务里多个子协程分别提交的工作少了一次集中合并的机会。

**普通读直接传指针数组。** [batchReadDirect](../../src/client/storage/StorageClientTxn.cc#L571) 把 `ReadIO*` 数组交给 `batchReadWithRetry`，省去逐个构造多块读包装。收集器和直接执行路径都能用它。底层的路由与重试仍然存在。

**Blob 快速读。** [read_fast_path](../../src/client/storage/blob/BatchRead.cc#L110) 控制更上层的选择。[第一轮](../../src/client/storage/blob/FastRead.cc#L355) 把每个对象的数据和元数据配成一个 `MultiReadIO`，两者在同一次请求内读取，避免链式复制和纠删码格式切换时拿到不配套的结果。仍需读取纠删码分片的对象进入[第二轮](../../src/client/storage/blob/FastRead.cc#L397)，按范围直接填入用户缓冲区。这两个阶段各是一次批调用，底层可以有多个 RPC。

快速读自己不做缺片重建。[验证分片](../../src/client/storage/blob/FastRead.cc#L232) 时，如果链不可用，可携带第一轮元数据进入常规路径。如果分片消失或 ETag 不匹配，第一轮元数据可能已旧，就舍弃提示。[回退入口](../../src/client/storage/blob/FastRead.cc#L489) 只把未解决的请求交给事务调度器，即使有提示也只在首次执行时用。缓冲区提前写入的字节还可能被回退路径覆盖，调用方要等最终状态成功再消费。

## 用测试与指标检验推演

在已配置测试依赖的隔离环境中，可用[测试目标](../../tests/storage/transaction/CMakeLists.txt#L1)对照两个分支。以下假定构建目录为 `build/dev`，用例会启动测试集群。

```bash
cmake --build build/dev --target test_storage_transaction -j 4
./build/dev/tests/test_storage_transaction --gtest_filter='TestTransactionClient.SingleTransaction*:TestTransactionClient.WaitOnlyTransactions'
```

[两个单事务用例](../../tests/storage/transaction/TestTransactionClient.cc#L745) 共用函数，只切换直接执行开关。先写三个块、核对读长度和 ETag，再并发读两个块并检查缺块错误。第一次在写成功后主动返回重试错误，第二次再次执行并带标签删除，最终要求执行次数恰好为 2。这个用例验证两条路径下的结果和重入行为，没有验证用户函数只产生一次副作用。[纯等待用例](../../tests/storage/transaction/TestTransactionClient.cc#L138) 则让 32 个事务争用 16 个许可，反复等待和睡眠，专门覆盖没有存储 I/O 时的推进。

要验证快速读回退，读 [FallbackOnReconstruct](../../tests/storage/blob/TestBlobClientInterface.cc#L3186) 如何从元数据选出数据分片 0 所在链。随机挑链可能只挑到校验分片，无法保证完整读取触发重建。再看 [ConcurrentReadWhileRewrite](../../tests/storage/blob/TestBlobClientInterface.cc#L3219) 如何把读出的完整内容与四个候选版本逐一比较，防止长度正确却混入不同版本的字节。

做性能对照时固定请求大小、并发子任务数和失败比例，分别记录端到端分位数、每次成功操作的 CPU 时间及 [txn_client 指标](../../src/client/storage/StorageClientTxn.cc#L23)。收集路径可用 `io_worker_duration` 区分收集、派发和通知，再用 `io_batch_size` 看合并收益。直接执行绕过收集器，缺少这些样本很正常。[ioLatency](../../src/client/storage/StorageClientTxn.h#L278) 累加各笔等待时间，两笔并发各等 5 ms 就可能累计 10 ms，不能把它从实际耗时里减掉来估算 CPU 开销。
