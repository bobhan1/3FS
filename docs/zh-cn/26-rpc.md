# 26 一次异步 RPC 到底有几份超时预算

[返回导读](README.md) · [批量 I/O](09-rdma.md) · [Meta 缓存目录](18-meta-cache.md) · [路由分发](30-routing.md)

假设发起一次 `batchRead`，给 RPC 设置 1 秒超时。0.8 秒后取得连接，服务端排队和执行花了 0.75 秒，客户端在第 1.6 秒收到了成功响应。这与配置相容吗？如果第 1.8 秒响应丢了，哪些东西可以立刻复用？先跟踪一个 RPC，不把业务层的重选副本、刷新路由、整批重试算进来。

## 1. 一条消息从哪些对象中穿过

```mermaid
sequenceDiagram
    participant C as 调用方协程
    participant W as Waiter 与定时线程
    participant T as 客户端连接与收发线程
    participant P as 服务端 Processor
    participant S as 服务方法
    C->>W: bind，登记协程帧里的 Item
    C->>C: 构造 MessagePacket 并序列化
    C->>T: acquireTransport，等待就绪
    T-->>C: 取得 Transport
    C->>T: send，移交 WriteList
    C->>W: schedule，挂上响应超时
    T->>P: 发送请求
    P->>S: 解包、调度、检查是否过期
    S-->>P: Result 或预先写好的响应
    P-->>T: 返回携带原 UUID 的响应
    T->>W: post，尝试摘除对应 Item
    W-->>C: 唤醒，反序列化业务响应
```

图按典型完成顺序展开。`send` 返回后，客户端的两个执行流可以并行，响应甚至可能先于调用方开始等待。必须先登记等待者，才能把请求交给发送线程。接收方无需等待调用方抵达 `co_await`。

[ClientContext::call](../../src/common/serde/ClientContext.h#L45) 先复制当前请求选项，再以 [UserRequestOptions](../../src/common/net/RequestOptions.h#L28) 覆盖显式设置的字段。`Waiter::Item` 在协程帧内活到调用完成。外层 [MessagePacket](../../src/common/serde/MessagePacket.h#L78) 装入 UUID、服务和方法编号、标志、版本字段、payload 和可选时间戳。服务与方法用于分发，UUID 用于本次 RPC 的响应匹配。写入重放仍需 [链复制协议](04-chain-replication.md) 中的业务标识。

沿着 [SerdeBuffer::create](../../src/common/net/WriteItem.h#L57) 看内存布局。开启 `largeObjectSerialization` 时先算长度，再为业务包、8 字节报文头和进程内的管理区一次预留空间。可以减少扩容时整段复制，代价是提前遍历对象。末尾写入序列化时刻，之后才做可选整包压缩和校验。整包压缩开关比较的是这一块分配的 `capacity`，不能仅凭业务 payload 有多少字节断定一定触发。

[MessageHeader](../../src/common/net/MessageHeader.h#L13) 的两个 32 位字段表示校验信息和包体大小。低字节携带 Serde 标识和整包压缩位。大小不含 8 字节头，发送和 [二进制收包](../../src/common/net/Transport.cc#L405) 都会拒绝达到或超过 `kMessageMaxSize` 的包体。这个边界约束 RPC 帧的大小，单边 RDMA 搬运的数据可走独立路径。

用一个粘包例子观察对象寿命。A 的包体 80 字节，B 的包体 100 字节，首轮收到 110 字节。扫描先越过 A 的 88 字节，B 已有 22 字节，包含 8 字节头和 14 字节正文，仍缺 86 字节。[createFromRemain](../../src/common/net/MessageHeader.cc#L19) 把 22 字节复制到新接收区，旧区截掉尾巴后交给处理器。[cloneMessage](../../src/common/net/MessageHeader.h#L62) 对完整消息创建视图，截去头和其他消息。处理器可以继续引用 A，连接可以继续收 B。这里省下完整消息的深复制，但残片仍可能移动。

## 2. 把 1 秒拆成三张时间表

| 谁在计时 | 起点与终点 | 哪些时间不在其中 |
| --- | --- | --- |
| 客户端等连接 | [acquireTransport](../../src/common/serde/ClientContext.h#L103) 传入完整 timeout，直到得到就绪连接或失败 | 前面的业务排队、构造和序列化，后面的响应等待 |
| 客户端等响应 | 移交发送后 [schedule](../../src/common/serde/ClientContext.h#L132) 再传入完整 timeout，直到有人取走等待项 | 取连接的耗时、超时后关闭连接与业务清理 |
| 服务端判断是否过期 | [解出外层包](../../src/common/net/Processor.h#L216) 后用本机单调时钟起算，拿 [报文中的微秒预算](../../src/common/serde/CallContext.h#L92) 比较 | 客户端建连、发包等待、入站传输和此前的整包解压 |

前两份预算顺序使用。第三份与第二份重叠，不能把三者直接相加。举例从 0 ms 发起，800 ms 拿到连接并挂响应定时，850 ms 服务端解包，1600 ms 收到响应。等待响应只用了约 800 ms。若 1800 ms 客户端定时器先触发，服务端此时本地已过 950 ms，仍可能判断未过期。实际唤醒还受定时器精度、线程调度和清理影响。这也解释了为什么客户端看到 1.6 秒成功与超时参数相容，为什么给 1 秒也不能宣称调用一定在 2 秒以内返回。

[线上的超时值](../../src/common/serde/ClientContext.h#L58) 依赖可选时间戳。支持用户信息的请求在预算为正时即使关闭性能统计也要带它，部分 [控制请求](../../src/client/storage/StorageMessenger.cc#L94) 也主动带上。没有时间戳或预算非正时，服务端 `remainingTime()` 返回空。开启拒绝过期请求后，[CallContext::call](../../src/common/serde/CallContext.h#L166) 在调用服务方法前检查。已经进入服务方法的任务能否中止，要再查各阶段是否检查过期和如何等待在途 I/O。

另外两条入口要分开。已持有 `Transport*` 的反向调用 [直接发送](../../src/common/serde/ClientContext.h#L121)，跳过取连接。同步 [callSync](../../src/common/serde/ClientContext.h#L246) 取规范顺序的首地址连接，收发沿用同一个 `startTime`，没有异步 Waiter 的第二次计时。

### 多个地址会把第一份预算翻倍吗

看 [ConnectionManager::acquire](../../src/common/net/TransportPool.cc#L860)。全 RDMA 地址交给 `acquireEndpoint`，单 TCP 地址有单独入口。多个 TCP 地址先试健康地址上的现成连接，处于抑制期的地址放到队尾。循环内各地址共享同一截止时刻。每次按本轮剩余地址数分摊余量，受 [failover_slice](../../src/common/net/TransportPool.h#L125) 和 [最短分片](../../src/common/net/TransportPool.cc#L42) 约束，剩余预算是最终上限。

假设两个 TCP 地址，剩余 800 ms，采用默认 1 秒分片上限。第一个分得 400 ms，若仅用 20 ms 即失败，第二个取得的余量约为 780 ms。若只剩 80 ms，最短 100 ms 也不能补出额外预算。切片耗尽与已确认的 socket 失败分别计数，符合条件的 TCP 失败跨地址和轮次累计。读 [AcquireDeadlinePreemptsRetryLimit](../../tests/common/net/TestMultiAddress.cc#L413) 和 [AcquireCountsTCPFailuresAcrossAddresses](../../tests/common/net/TestMultiAddress.cc#L494) 可以区分“时间先用完”和“失败次数先用完”。

## 3. 回复和定时器同时到，谁能碰调用方的内存

[bind](../../src/common/net/Waiter.h#L39) 按线程成批领取 UUID，当前一批 256 个，登记到 [256 个分片中的引用表](../../src/common/net/Waiter.h#L156)。UUID 分配次序不能代表不同线程的实际发送顺序。映射里放 `Item&`，对应的协程帧必须活到所有可能访问它的完成路径退出临界阶段。

<a name="fig-26"></a>

**图 26　谁先取走等待项，谁负责唤醒协程** · [图索引](README.md#按图阅读)

```text
      post(response)                         timeout(uuid)
             |                                     |
             +------------------+------------------+
                                v
              find(uuid) under the shard lock
              take Item* and erase the entry
                                |
              +-----------------+-----------------+
              v                                   v
       post wins                           timeout wins
       save buf + packet                   set kTimeout
       release permit if held              release permit if held
       baton.post()                        baton.post()
              |                                   |
              v                                   v
       timer: UUID absent                  reply: UUID absent
```

两列表示回复和定时器各自获胜的情形。`find` 返回前已在分片锁内摘除映射，另一方即使赶在赢家调用 `baton.post()` 之前到达，也已经取不到 `Item`。这次唤醒只涉及等待协程，远端缓冲区能否复用还要看下一节。

- 回复先到时，[post](../../src/common/net/Waiter.h#L81) 经 [find](../../src/common/net/Waiter.h#L139) 在对应锁内取地址并删除映射，转入缓冲区与包视图、释放传输许可，最后唤醒协程。`find` 在这里有删除副作用。要保留 `buf`，因为 `payload` 仍是引用接收内存的 `string_view`。
- 定时器先到时，[timeout](../../src/common/net/Waiter.h#L117) 用同样的取走动作，把错误写入等待项。晚到的响应查不到 UUID，不能再完成第二次。计时任务可以留在堆里直至到期，[Timer 线程](../../src/common/net/Waiter.cc#L62) 批量收集并检查登记表，堆里任务数不能直接当作在途 RPC 数。
- 连接出错时，[清理同一连接上的等待者](../../src/common/net/Waiter.h#L120) 也可以产生 `kTimeout`。多个请求同一时刻超时，先对齐出错的 Transport 和 [清理调用](../../src/common/net/Transport.cc#L613)，逐个核对它们实际经过了多长时间。

[TimeoutBeforeWait](../../tests/common/net/TestWaiter.cc#L50) 刻意让超时先发生，再进入等待。测试说明先通知后等待也能结束。它没有模拟设备仍在访问缓冲区。等待项的唯一完成保护了协程，网卡手里的旧地址另有一层约束。

## 4. 超时后保留连接，需要证明什么

[StorageMessenger](../../src/client/storage/StorageMessenger.cc#L28) 按请求实际字段重算 `closeTransportOnTimeout`，把结果写入局部选项副本。下面假设允许保留安全请求的连接。

| 请求样本 | 超时策略依据 | 建议构造的反例 |
| --- | --- | --- |
| 两个内联读、一个带有效远端缓冲描述符的读 | 扫过全部 payload，任一个有效即要隔离旧访问 | 将远端项放在最后，长度设零仍保留有效描述符 |
| Pull 读且旧描述符已清空 | Pull 另有 ticket 和在途操作回收协议 | 给同批混入旧描述符，应重新要求隔离 |
| 链式写，头部内联，后继非零写缺内联数据 | 遍历 `next`，没有其他保护时要求隔离 | 只改提示位，检查路径仍取决于实际载荷 |
| 设置 `CHECK_RDMA_BUFFER` 的写或更新 | 协议另有保护，独立于新加的保留连接优化 | 动态关闭保留开关，检查已有保护仍生效 |
| 明确列举的纯消息请求 | 编译期递归检查字段，未分类请求默认保守 | 为消息类型添加带远端缓冲区的新字段应重审策略 |

[超时处理](../../src/common/serde/ClientContext.h#L144) 有绑定的连接且需要隔离时等待 `closeIB`，并让后续选择降低该地址的优先级。允许保留连接时仍检查活性，避免繁忙服务因每次超时都重连而放大开销。对照 [逐项读测试](../../tests/storage/client/TestStorageMessenger.cc#L406) 和 [热切换测试](../../tests/storage/client/TestStorageMessenger.cc#L359)。旧连接是否还会碰缓冲区、服务端是否执行过业务、是否能安全重复业务操作，是三个独立问题。

[mayHaveBeenSent](../../src/common/net/RequestOptions.h#L38) 仅在本次异步调用本地有效。移交给 Transport 之前置真，即使随后 `send` 返回失败也保持真，因为并发发送者可能已经取走请求。它能帮 [目录批请求](../../src/meta_cache_directory/client/Directory.cc#L87) 分离“确定未移交”与“结果未知”。要判定已提交仍需要业务端状态。

## 5. 指标叫 network，里面有多少是真正在传输

打开 [Timestamp 的公式](../../src/common/serde/MessagePacket.h#L60)，按同一个请求的时间点计算。假设客户端 called、serialized、received、waked 分别为 0、2、92、95 ms，服务端本地时钟上的 received、waked、serialized 为 600、610、660 ms。

| 观测 | 结果 | 读数解释 |
| --- | --- | --- |
| total | 95 ms | 调用到客户端解出响应并记时 |
| inflight | 90 ms | 92 减 2，序列化时间戳之后到收到外层包 |
| server | 60 ms | 660 减 600，包含服务端排队 |
| queue | 10 ms | 610 减 600，已含在 server 中 |
| network | 30 ms | 90 减 60，包含取连接、发送排队、部分压缩与收包解压等 |
| pre-send 与 post-recv | 2 和 3 ms | 校验恒等式为 2 + 30 + 60 + 3 = 95 |

两台机器各算本机时间差，固定时钟偏移可以抵消。墙钟在请求内发生跳变仍会污染样本。整包响应解压发生在 [记录 clientReceived 之前](../../src/common/net/Processor.h#L188)，仅压缩 payload 则在 [唤醒后解压](../../src/common/serde/ClientContext.h#L177)。切换压缩策略可能让耗时从 network 移到 post-recv，即使总延迟相同。

最后核对 [指标上报](../../src/common/serde/ClientContext.cc#L77) 和 [提前返回路径](../../src/common/serde/ClientContext.h#L174)。没有收到可解码响应的超时不会走到完整的成功收包计时位置。若慢请求大量超时，观察到的延迟分位数可能反而降低。将发起数、连接失败数、响应超时数、成功解包数与分段延迟一起看，先确定每个样本集合，再选择该优化连接、服务端排队还是序列化。
