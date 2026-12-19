# 28 从日志推回真实操作，先确定一行代表什么

[返回导读](README.md) · [元数据事务](02-metadata.md) · [链复制](04-chain-replication.md) · [监控 SQL](11-operations.md) · [故障测试](15-fault-testing.md)

一次目录改名，业务只收到了一个成功结果，Parquet 中却找到了多行相似记录。一次包含几十个 chunk 的批读失败，平台却只告警一次。两者都可能由采集方式解释。先从生成记录的代码推导计量单位，再决定能否用日志复原操作次数。

## 1. 先选四种证据中的一种

| 想回答的问题 | 优先观察 | 仍需补什么 |
| --- | --- | --- |
| 这一分钟哪台机器的哪类操作变慢 | [聚合指标与分布](11-operations.md) | 同一请求的细节、失败和未完成样本 |
| 哪个目标盘出了什么错 | [Storage ImportantEvent](../../src/storage/event/Event.h#L16) 输出的 JSON，及其低基数计数 | 一次通知覆盖几个子请求，是否存在重复采集 |
| 目录里哪个名字移动到何处 | [Meta Event 与 MetaEventTrace](../../src/meta/event/Event.h#L32) | 最终目录项、inode 和相关事务结果 |
| 一次写在本地、转发和提交分别走到哪一步 | [StorageEventTrace](../../src/fbs/storage/Common.h#L1422) | 路由版本、各副本版本和客户端收到的结果 |

例如 Storage 的 [batchRead 错误遍历](../../src/storage/service/StorageOperator.cc#L880) 在本次遍历内维护两套路径集合。假设同盘 20 项 `kChunkReadFailed`、3 项 `kChunkMetadataGetError`，另一个盘 1 项 `kChunkReadFailed`。若各项都经过该分支且日志正常，生成 2 个 DiskReadFailure 和 1 个 RocksDBFailure。换一批，相同路径可以再次报告。按路径去重使事件中保存的 target 和 read_io 仅代表该类错误在该路径上遇到的一个样本。

[ImportantEvent::report](../../src/storage/event/Event.cc#L69) 先送本地诊断日志，再尽力报告 `storage.important_event`。JSON 有微秒时间、类型、组件、来源、schema 版本，还能附上目标、路径和原始报错。指标用稳定维度。[reportBeforeFatal](../../src/storage/event/Event.cc#L85) 还会维持旧 `storage.fatal` 序列。两者同时增长不能简单相加。[带类型事件与通用 fatal 的抑制守卫](../../src/storage/event/Event.h#L75) 要跨越紧接着的失败日志语句，构造事件失败时则保留通用回退路径。对照 [TestImportantEvent](../../tests/storage/event/TestImportantEvent.cc#L125)。

## 2. 一次 rename 重试会留下几行

沿 [RenameOp](../../src/meta/store/ops/Rename.cc#L465) 看，写入新的目标目录项后，操作对象分别追加 JSON 事件和结构化轨迹，随后返回成功给事务框架。外层 [runAndCommit](../../src/meta/store/Operation.h#L232) 还有提交步骤。JSON 的旧目标 inode 和链接数在覆盖场景下很有用，结构化轨迹则带源、目的父目录和名字。两份字段集合并不相同，甚至 `oflags` 在这里借用了 OpenFlags 来保存 rename 标志。

关键是 [重试循环](../../src/meta/store/Operation.h#L184) 持有同一个操作对象。基类 [retry 和 finish](../../src/meta/store/Operation.h#L64) 中，失败重试调用 `clearEvents()`，最终结果成功才遍历两个容器。再看 [clearEvents 的函数体](../../src/meta/store/Operation.h#L126)，它只清 `events_`，`traces_` 是另一份向量。

| 时刻 | 操作 | JSON 待发数 | 轨迹待发数 |
| --- | --- | --- | --- |
| T1 | 第一次 RenameOp 已追加事件和轨迹，事务尚未提交 | 1 | 1 |
| T2 | 提交冲突，执行基类 retry，策略允许重试 | 0 | 1 |
| T3 | 第二次重新执行业务，再次走到追加处 | 1 | 2 |
| T4 | 第二次提交成功，调用 finish | 尝试写 1 条 | 尝试写 2 条 |

这是对明确交错的源码推演，未在 FDB 上实际注入冲突。前提包括两次都到达追加点、第二次确实重跑 handler、使用该基类行为、日志已启用且写入正常。第一次若在追加前失败，或者第二次通过幂等记录直接返回，就不能套用 T3。最终失败时也不会进入基类成功分支。部分 [批处理操作](../../src/meta/store/ops/BatchOperation.cc#L1426) 在各自 waiter 的 finish 才构造输出，必须按实际入口核对。

建议的最小验证是让第一次提交在追加记录后产生可重试冲突，第二次通过。分别保留尝试次数、两容器长度、事务提交结果、源和目标的最终目录项、关闭后的文件行。再跑一次“追加前失败”和一次“最终失败”作对照。仅靠相近时间戳和同名路径无法判定发生了两次改名。[MetaEventTrace 默认值](../../src/meta/event/Event.h#L99) 里 requestId 为零，不能假设每个生产者都赋了可去重的请求 ID。读 [addTrace](../../src/meta/store/Operation.h#L133) 时要看它实际补了哪些字段。

## 3. 为什么收集一次写的轨迹要改变 C++ 对象析构顺序

[StorageOperator](../../src/storage/service/StorageOperator.cc#L1500) 为每个已经准备到相应阶段的子操作构造一份更新请求快照，复制时排除原有 next，再用 trace 自己的 next 串起来。后面分阶段填充 [本地更新结果](../../src/storage/service/StorageOperator.cc#L1723)、[转发结果与提交参数](../../src/storage/service/StorageOperator.cc#L1895)、[最终提交结果](../../src/storage/service/StorageOperator.cc#L2016)。若在中途返回，之前已有快照可能仍然输出。后半段字段的默认值不能单独证明后半段执行过。

[StructuredTraceLog::newEntry](../../src/analytics/StructuredTraceLog.h#L113) 返回带自定义删除器的 shared_ptr。最后一份引用销毁时，删除器在当前线程调用 `append`，然后才 delete。这让早退路径也能留下已有内容，同时把日志的等待成本挂在最后一个所有者身上。删除器捕获日志对象的 this，生命周期还要求日志对象覆盖这些引用。

看 [headTrace 与 chunkLocks 的作用域](../../src/storage/service/StorageOperator.cc#L1388)。先登记 trace 释放的退出动作，再取得锁并登记解锁动作，随后建立操作上下文。退出时反序执行。操作上下文先消失，链头保持快照存活，先解除 chunk 锁，后释放 trace。这样别的请求可以先获取 chunk 锁，即使当前执行线程随后在日志写入器上等待。换成每个子操作只持有自己的最后一份引用，就可能把追加耗时带回持锁区间。

[recordUpdateCleanup](../../src/storage/service/StorageOperator.cc#L287) 将资源移动进短作用域，真正析构之后才报告。排查时把 [storage.update_cleanup 的各 tag](../../src/storage/service/StorageOperator.cc#L91) 分开。`trace_release` 拉长而 `chunk_unlock` 正常时，先核对写入器等待、编码和文件系统。记录锁释放本身的耗时无法替代测量整个持锁区间。

## 4. 写入器池怎样把日志压力传给请求线程

[append](../../src/analytics/StructuredTraceLog.h#L121) 在调用线程复制消息并借 writer，执行 `operator<<`，归还后才检查是否需要轮转。无可用 writer 又达到上限时，[getOrCreateWriter](../../src/analytics/StructuredTraceLog.h#L271) 使用 `std::condition_variable::wait`。即使上层是协程，这一段也会阻塞执行该协程的线程。一次追加可能包含等待、建文件、编码、压缩与实际 I/O。

以 `max_num_writers = 1` 为例，A 已借走唯一 writer，B 等待追加，F 在后面等轮转，C 再来追加。[wakeWaiters](../../src/analytics/StructuredTraceLog.h#L298) 先在锁内将 writer 或创建名额交给队首，再通知。A 不能通过立即再次申请插队。B 归还后 F 取走旧 writer，重建时保留原来的名额，直到新文件创建成功或释放名额。若创建失败，[失败处理](../../src/analytics/StructuredTraceLog.h#L352) 回收预留数、禁用写入、唤醒等待者。若 writer 编码出错，[归还路径](../../src/analytics/StructuredTraceLog.h#L332) 会先关闭坏 writer，避免重新启用时继续复用。

<a name="fig-28"></a>

**图 28　只有一个 writer 时，轮转会挡住谁** · [图索引](README.md#按图阅读)

```text
              A                B                F                C
           append           append           rotate           append
              |                |                |                |
              |   owns         : waiting        : waiting        : waiting
              +--------------->|                :                :
                               |   owns         :                :
                               +--------------->|                :
                                                | close old      :
                                                | open new       :
                                                +--------------->|
                                                                 | owns
                                                                 v
                                                                pool
```

每个横箭头表示移交 writer 或其名额，点线表示等待。F 拿到旧 writer 时，B 已经归还 writer，C 仍然无法使用这个名额。即使轮转异步执行，C 所在的业务线程也会等到有可用 writer。这里假设轮转成功且没有关闭日志。

| 场景 | 触发线程 | 完成条件 |
| --- | --- | --- |
| 普通 append | 业务线程、GC 线程或最后释放引用的线程 | 本行编码与归还完成，可能等待 writer |
| 到达轮转时刻 | 完成追加的线程检查时间，尝试发起异步任务 | 已有轮转未结束可跳过，本次不用等新任务完成 |
| 热关闭或收缩 writer 数 | 配置回调执行线程 | [回调](../../src/analytics/StructuredTraceLog.h#L84) 或 [收缩路径](../../src/analytics/StructuredTraceLog.h#L421) 调用同步 flush，需要等待 |
| 关闭日志 | 关闭者置 stopping，叫醒等待者 | [close](../../src/analytics/StructuredTraceLog.h#L254) 等已有轮转再完成最终轮转，关闭后不补建 |

[flush](../../src/analytics/StructuredTraceLog.h#L147) 通过互斥量管理上次任务的 future。同步模式也可以由 `std::async` 运行实际轮转，区别在调用方是否等待。若新线程创建失败，[周期轮转跳过，同步调用内联执行](../../src/analytics/StructuredTraceLog.h#L236)。异步模式的 `trace_log.flush_latency` 计时在发起函数的作用域里，不能直接当文件后台关闭耗时。轮转检查由追加触发，空闲文件不会因为配置了 30 秒就严格每 30 秒自动关闭。

## 5. 怎样读取 Parquet 才不会把空记录算成 Create

[文件路径](../../src/analytics/StructuredTraceLog.h#L374) 按本地日期和主机分目录，文件名还有类型、时间和序号。[trace_meta](../../src/analytics/StructuredTraceLog.h#L35) 带主机和秒级时间。结合上面的删除器机制，这个时间贴近追加时刻，无法当成事务提交时间，也无法分辨同秒内的先后。

健康 writer 轮转关闭前会 [追加一条只有 trace_meta 显式赋值的记录](../../src/analytics/StructuredTraceLog.h#L193)。其余字段取构造默认，Meta 的枚举默认恰好是 Create。有三个正常关闭的文件、各写入一百条真实轨迹，简单数行会得到 303。判断时应保留文件身份和文件内顺序，先核对正常关闭和末行，再决定是否剔除。异常中断可能没有尾行或缺页脚，不能无条件每文件减一。默认构造也未必逐字节为零，见 [上游回读断言](../../tests/analytics/TestStructuredTraceLog.cc#L166)。

名字和路径可能包含非 UTF-8 字节。[Meta 指明四个二进制列](../../src/meta/event/Event.h#L110)，[writerOptions](../../src/analytics/StructuredTraceLog.h#L395) 将选择传给 Parquet 写入器。需要精确匹配时保留字节列，展示用的替换字符串不能作为连接键。读 [MetaEventTraceRoundTrip](../../tests/analytics/TestStructuredTraceLog.cc#L178) 时留意同时验证了原值往返和列的逻辑类型。

最后核实配置。当前 [Meta 模板](../../configs/meta_main.toml#L636) 与 [Storage 模板](../../configs/storage_main.toml#L1003) 为关闭、1 小时、1 个 writer。类的 [编译期默认](../../src/analytics/StructuredTraceLog.h#L58) 则随 NDEBUG 变化。即使关闭，[open](../../src/analytics/StructuredTraceLog.h#L106) 也允许创建 writer，[Meta](../../src/meta/service/MetaOperator.cc#L249) 和 [Storage](../../src/storage/service/StorageOperator.cc#L341) 启动都会检查返回值。排查启动失败时仍要查目录与打开文件的错误。

另一个值得练习的配置是 `max_row_group_length`。这一版在 StructuredTraceLog 中声明它，沿 `writerOptions()` 只看到二进制列选择，[底层选项](../../src/analytics/SerdeObjectWriter.h#L22) 用的是 `maxRowGroupBytes`。没有看到将模板中的 100000 行传下去的路径。要验证分组变化应看实际文件元数据，不能根据配置名推定生效。

## 6. 把性能猜测变成对照实验

在相同构建、同一硬件和相同更新批次下，依次比较关闭轨迹、单 writer、多个 writer。每组记录每秒更新数、请求尾延迟、`trace_log.append_latency`、`trace_log.create_latency`、`trace_release`、单文件大小与磁盘带宽。加 writer 后等待下降但吞吐不变，检查瓶颈是否转为压缩 CPU 或文件系统。若关闭仍有开销，回看创建快照与 append 中检查开关的先后。测试目录应独立，相关用例会清理自己的输出。

建议优先阅读 [关闭唤醒排队者](../../tests/analytics/TestStructuredTraceLogFailure.cc#L200)、[轮转失败恢复](../../tests/analytics/TestStructuredTraceLogFailure.cc#L153)、[上限收缩再放大](../../tests/analytics/TestStructuredTraceLogFailure.cc#L270) 和 [关闭等待在途轮转](../../tests/analytics/TestStructuredTraceLogFailure.cc#L314)。这些用例验证 writer 生命周期，不能替代前面的 rename 提交冲突实验。
