# 30 十万级目标的路由分发，哪些工作可以合并

[返回导读](README.md) · [故障切链](08-placement.md) · [管理服务故障测试](15-fault-testing.md) · [RPC](26-rpc.md) · [可运行的时序](31-deep-labs.md)

假设一个集群有 30 万个 target，1000 个客户端刚好都在路由变更后刷新。主节点需要回答一千次请求，是否也需要构造一千份完整对象、序列化一千遍、压缩一千遍？换一个方向问，如果从节点留着旧表，什么时候能只回答“没有变化”？这两个问题分别要求划定可以复用的计算，以及必须重新取得的事实。

## 1. 从客户端的刷新原因判断目的地

[客户端的两条入口](../../src/client/mgmtd/MgmtdClient.cc#L710) 都通过工作队列推进。`autoRefreshRoutingInfo` 传入 `viaFollower=true`，显式刷新沿用默认 false。`async=true` 时，[triggerRoutingInfoRefresh](../../src/client/mgmtd/MgmtdClient.cc#L728) 尝试获取锁，忙或已有异步任务时可以直接返回成功。调用者拿到这个返回值时，不能推断一定已发起一次新的网络请求，更不能立即断定本地路由改变。

| 触发 | 客户端向谁问 | 关键版本 |
| --- | --- | --- |
| 首次取表或强制刷新 | 主节点 | 版本 0 表示要求一份快照 |
| 出错驱动的普通刷新 | 主节点 | 通常携带当前版本，避免传回同一份大表 |
| 周期刷新且已有快照 | 条件满足时可以先问从节点 | 发给从节点时设置 allowFollower，失败后再请求主节点 |
| 从节点发起一轮确认 | 仅主节点回答专用方法 | 传从节点自己上次得到的版本，可能不同于发起请求的客户端版本 |

[FUSE 模板](../../configs/hf3fs_fuse_main.toml#L454) 的 `routing_info_relay_timeout` 和 [mgmtd 模板](../../configs/mgmtd_main.toml#L269) 的 `routing_info_relay_upstream_timeout` 都为零。先确认两端配置，不能用这套可选协议解释所有部署的刷新流量。客户端 [选候选](../../src/client/mgmtd/MgmtdClient.cc#L898) 要求节点类型和状态合适，排除自己认为的主节点，连接表中也要认识它。已有选择仍合适时继续复用。

[客户端接收条件](../../src/client/mgmtd/MgmtdClient.cc#L972) 只接受从节点的“无变化”或严格更高版本的完整表。遇到旧表、相同版本的非空表或 RPC 错误，要回到 [主节点路径](../../src/client/mgmtd/MgmtdClient.cc#L1032)。冷却时长还要等回退结果，区分主节点也失败、期间主节点已经改变以及这一次从节点尝试的成本。刷新慢时应把前一次尝试和回退分段计时。

## 2. 主节点有了版本号，为何还需要缓存年龄

[检查请求版本](../../src/mgmtd/service/MgmtdData.cc#L80) 时，客户端比管理端更新会被拒绝。取表时若两者相等，直接返回空。客户端有具体旧版本时，主节点可以复用对应当前结构版本的快照。[构造快照](../../src/mgmtd/service/MgmtdData.cc#L117) 会复制节点、链表、链、target 和 CR/EC 映射，还从 HotData 取节点最后心跳时间和目标已用空间。这些热字段能在结构版本不变时继续变化。

设当前结构版本 42，缓存也为 42，缓存构造后已经过 12 秒，`enable_routinginfo_cache=true` 且 [强刷缓存年龄上限](../../configs/mgmtd_main.toml#L260) 为 10 秒。将下面四行当作独立请求，同一起点观察。

| 请求版本 | 主节点的行为 | 可以推断什么 |
| --- | --- | --- |
| 41 | 现有 42 快照可直接复用 | 客户端拿到更新的结构，热字段仍可能是 12 秒前的 |
| 42 | 返回空 | 当前版本未变化，不能推出目标容量没变 |
| 0 | 旧缓存超过上限，重建 42 的完整快照 | 不必先把版本号推进到 43 |
| 43 | 返回版本错误 | 先排查问到的集群、管理端角色和版本历史 |

<a name="fig-30"></a>

**图 30　同一份路由快照面对四种请求** · [图索引](README.md#按图阅读)

```text
  primary = v42, cache = v42, max age = 10 s
                       |
                 request version
                       |
         +-------------+-------------+---------------+
         |             |             |               |
        43            42            41               0
         |             |             |               |
         v             v             v               v
       error         empty       reuse v42      age <= 10 s?
                                                 /        \
                                           yes (2 s)    no (12 s)
                                               |            |
                                               v            v
                                           reuse v42    rebuild v42
```

在缓存有效且版本匹配的前提下，只有最右边这条路径会看年龄。把 2 秒改成恰好 10 秒仍会命中，[比较条件](../../src/mgmtd/service/MgmtdData.cc#L112) 包含等号。把上限设成零则会关闭强刷时的缓存复用。

若将缓存年龄改为 2 秒，版本 0 也可以 [复用缓存](../../src/mgmtd/service/MgmtdData.cc#L104)。把最大年龄设为零会关闭强刷的这一复用条件。普通旧版本请求仍可命中。生成的新对象会尝试 [回填缓存](../../src/mgmtd/service/MgmtdData.cc#L144)，允许相同版本的新快照替换旧对象。

还要看缓存未命中的并发。主节点先在读锁下查看缓存，构造大对象时没有一直握着该缓存的写锁，最后才拿写锁发布。多个请求可能同时错过缓存并各自构建对象。不能由后面的“合并序列化”反推出这里也只构建一次。[answerAsPrimary](../../src/mgmtd/ops/GetRoutingInfoOperation.cc#L26) 返回时使用持有快照的共享指针，当前返回语句没有执行注释所说的额外深复制。

## 3. 从节点该等哪一轮，画出一次会答错的交错

[服务端分支](../../src/mgmtd/ops/GetRoutingInfoOperation.cc#L52) 要求启用中转、客户端允许、版本非零。从节点不能仅凭“我的表和你版本相同”就回答。正常 [confirm](../../src/mgmtd/service/RoutingInfoRelay.cc#L61) 在等协程锁前记下 `ticket = started_`，获得锁后只有 `done_ > ticket` 才复用最近完成的轮次，否则自增 started，发起一轮确认，记录结果与 done。

```mermaid
sequenceDiagram
    participant A as 客户端 A
    participant F as 从节点
    participant P as 主节点
    participant B as 客户端 B
    A->>F: 持有 v41，ticket 为 0
    F->>P: 开始第 1 轮，请确认 v41
    P-->>F: 这时仍为 v41，响应在途中
    Note over P: 路由变成 v42
    B->>F: 持有 v41，ticket 为 1
    F-->>A: 第 1 轮完成，无变化
    F->>P: 第 2 轮，请确认 v41
    P-->>F: 返回 v42
    F-->>B: 返回 v42
```

B 到达时第一轮的响应还没有交给 A，但主节点已完成那次判断。若只要求“有一个刚完成的结果”，B 会得到开始请求之前就失效的结论。`done == ticket == 1` 强制它等待下一轮。如果 B、C、D 都在第一轮进行时记下 1，B 启动第二轮后，C、D 取得锁看到 `done == 2`，可以共享第二轮结果。谁先到锁前登记 ticket，决定可共享哪一轮。

[UsesOnlyARoundStartedAfterTheRequest](../../tests/mgmtd/TestRoutingInfoRelay.cc#L449) 用挂起响应和中途升级版本制造这个窗口，还特意打开仅测试可用的故障开关，验证错误实现确实会答旧。相邻的 [16 个等待者实验](../../tests/mgmtd/TestRoutingInfoRelay.cc#L481) 用请求计数检查复用。不要把一次刷新看成固定增加一跳的网络时延，等待者可能先等前一轮结束，再等自己的确认轮次。

### 主节点回复空，从节点为什么还能回复完整表

设从节点持有 42，A 持有 41，B 持有 42，C 持有 43。主节点确认从节点的 42 没变，回复空。从节点用已有 42 分别比较客户端版本。A 得到完整 42，B 得到空，C 比确认结果还新，被拒绝后交由主节点路径处理。单看上游空响应数无法估算从节点出口字节数。若从节点本来就没有快照，空回复也不能凭空变出一份表。

## 4. 租约只解决去哪问，确认轮次解决能不能答

[runRound](../../src/mgmtd/service/RoutingInfoRelay.cc#L94) 首选可信的本地租约。在本地槽已有租约但进入可疑时间窗等条件下，尝试读取持久化租约。空槽并非总会触发 FDB 查询。若持久化租约也已接近过期、指向自己或没有可用地址，则本轮不提供确认结果。专用 [getRoutingInfoForRelay](../../src/mgmtd/ops/GetRoutingInfoOperation.cc#L78) 仍要求被请求者验证主节点角色，不允许从节点之间递归背书。

[读取租约](../../src/mgmtd/service/RoutingInfoRelay.cc#L176) 的 watchdog 值得单独读。外层持有只读事务，同时启动真正的读取和负责 [100 ms 预算](../../src/mgmtd/service/RoutingInfoRelay.cc#L22) 的协程。超时一方主动调用事务 cancel，读取先完成时取消 watchdog 的休眠，返回前等待两方结束。只给协程发取消请求不能保证底层 FDB 等待立即退出。100 ms 是读取的取消预算，没有覆盖排队、确认 RPC 和客户端回退。

[租约查询短缓存](../../src/mgmtd/service/RoutingInfoRelay.cc#L227) 还区分成功和失败后的最小再试间隔。[确认 RPC 失败](../../src/mgmtd/service/RoutingInfoRelay.cc#L151) 时保留旧快照用于之后的版本提示，但不给当前请求直接返回旧数据。核对 [失败后保留快照](../../tests/mgmtd/TestRoutingInfoRelay.cc#L509)、[读取超时](../../tests/mgmtd/TestRoutingInfoRelay.cc#L843) 与 [主切换后的单调性](../../tests/mgmtd/TestRoutingInfoRelay.cc#L1040)。

## 5. 为何不缓存整个 RPC 包

[服务返回路径](../../src/mgmtd/service/MgmtdService.h#L28) 对两种路由查询的非 HTTP 成功响应启用专门处理。每次请求的 UUID 和时间戳不同，完整包不能直接重发。[RawPayload](../../src/common/serde/MessagePacket.h#L42) 缓存的是序列化后的 `Result<GetRoutingInfoRsp>` 内容，装入 [本次响应头](../../src/common/serde/CallContext.h#L340) 再发送。复用序列化不等于消除每次组包、校验和发送字节的开销。

[RoutingInfoSerdeCache](../../src/mgmtd/service/RoutingInfoSerdeCache.h#L38) 按快照指针身份索引，容量为 5 个条目。持有共享引用防止地址在条目存活期间复用。指针身份与版本号的差别在前面的强刷例子中已经出现，同为 42 的两份对象也可能带不同的 usedSize。缓存只按版本索引会把更新的热字段误换回去。

- **同一对象的并发请求**在锁内找到或放入 SharedPromise，首个请求在锁外 [测量长度并直接序列化到目标字符串](../../src/mgmtd/service/RoutingInfoSerdeCache.h#L166)，其他协程等待同一个 future。两次遍历要求快照内容保持不变。
- **压缩请求**还可以共享另一份 promise。需要客户端 [声明能力](../../src/common/serde/ClientContext.h#L72)、服务端 [选择响应级别与阈值](../../src/common/net/Processor.cc#L141)，并满足 [payload 压缩条件](../../src/mgmtd/service/RoutingInfoSerdeCache.h#L134)。整包压缩仍需逐包处理。仅载荷模式会关闭二次整包压缩。
- **热改参数与异常**要分开。第一次对这个对象的压缩选择可以被后续请求复用，甚至包括小于阈值而返回空的结果。抛出异常时 [只重置仍等于失败 promise 的字段](../../src/mgmtd/service/RoutingInfoSerdeCache.h#L196)，防止误清已被替换的新工作。调整压缩参数后立即重测同一份对象可能看不到预想变化。

假设一个快照未压缩 40 MiB，压后 8 MiB，有 1000 个确实需要完整表的请求。理想情况下对同一对象只做一份序列化与一份压缩，但仍约有 8000 MiB 的 payload 要发送。5 个这样的条目同时持有两种字节表示，约需 240 MiB，尚未包括快照对象、构造临时空间、连接发送缓冲和被在途请求持有的淘汰项。这里的 5 是条目数上限，无法当作进程的内存硬上限。

<a name="flow-30"></a>

### 路由请求挤满队列后，谁还能向主节点确认

假设一批客户端都持有 v41，同时向从节点 F 周期刷新。F 的本地快照也是 v41。主节点 P 正要切到 v42，直连 P 的普通查表请求已经排满。此时从 F 发出的确认也会被同一条队列挡住吗？先沿图中 2、3、4、5 走一圈，再把 3 改成超时。假定两端中转超时配置均为正，服务使用普通二进制 RPC。

**全景图 30　客户端分流、从节点合并与主节点准入** · [放大查看](figures/30.svg) · [全景索引](README.md#跨组件图解)

```text
┌─ 客户端  MgmtdClient ─────────────────┐                 ┌─ 从节点 F  mgmtd ───────────────────────────┐
│ 周期刷新，手中已有 v41                │                 │ getRoutingInfo ─► routingInfoPool_          │
│        │                              │                 │                        │                    │
│        ├─ 允许中转，选中了 F          ├─── [2] v41 ────►│                    confirm()                │
│        │                              │                 │            加锁前 ticket = started_         │
│        ├─ 开关关闭或无候选 ─┐         │                 │                        │                    │
│        └─ 冷却期内 ─────────┤         │                 │            获锁后 done_ > ticket ?          │
│                             │         │                 │               否 │           是 │           │
│ 首次取表、强刷、显式刷新 ───┤         │                 │                  ▼              │           │
│                             │         │                 │           新一轮确认            │           │
│                      [1] 直达主节点   │                 │          租约选主节点           │           │
│                             │         │                 │           │                     ▼           │
│        ┌─ 新表 ► 检查安装   │         │                 │           │            复用已完成的结果     │
│        ├─ 空值 ► 保留旧版   │         │                 │           │                     │           │
│        └────── 中转成功 ◄── │         │◄── [5] 成功 ────┤           │      成功，按各请求版本回答     │
│ 错误或超时 ──► 回退主节点   │         │◄──── 拒绝 ──────┤           │      失败，保留旧表并拒绝请求   │
│        │                    │         │                 │           │      完整表可复用本机序列化缓存 │
│        │                    │         │                 │           │                           ▲     │
└────────┼────────────────────┼─────────┘                 └───────────┼───────────────────────────┼─────┘
         │                    │                                       │                           │
         │ [6] 回退           │ getRoutingInfo                        │ 携带 F 自己的版本         │
         │                    │           [3] getRoutingInfoForRelay  │                           │
         ▼                    ▼                                       ▼                [4] 确认   │
┌─ 主节点 P  mgmtd ───────────────────────────────────────────────────────────────────────────────┴─────┐
│      getRoutingInfo (5)                heartbeat (3)               getRoutingInfoForRelay (33)        │
│              │                               │                                  │                     │
│              ▼                               ▼                                  ▼                     │
│       routingInfoPool_                 heartbeatPool_                  全局处理上限，Admin            │
│              │                               │                                  │                     │
│              │                        处理心跳并回复                            │                     │
│              └───────────────────────► 主节点校验 ◄─────────────────────────────┘                     │
│                                                │                                                      │
│                               answerAsPrimary  比较版本                                               │
│                                                │                                                      │
│              ┌───────────────────┬─────────────┴─────────────────┐                                    │
│              ▼                   ▼                               ▼                                    │
│         请求超前，报错       同版本，空响应            旧版或强刷，复用或构造对象                     │
│                                                                  │                                    │
│                                本机按对象复用序列化缓存 ◄────────┘                                    │
│                                              │                                                        │
│            直达或回退时回复客户端 ◄──────────┴───────────► 确认请求回复 F                             │
└───────────────────────────────────────────────────────────────────────────────────────────────────────┘
```

**1、2 同一个入口在两台机器上有各自的容量。** 普通客户端调用 `getRoutingInfo`，方法号为 5。首取和强刷直接到 P，周期请求带着非零版本及 `allowFollower` 才可能交给 F。两端各有一个路由协程池。若 F 的池先拒绝了这批请求，连登记票号的机会都没有。可用[客户端请求序列测试](../../tests/client/TestMgmtdClient.cc#L1081)核对谁实际收到了请求。

**3 把一次确认从普通查表队列中分出来。** F 在[等锁之前取票](../../src/mgmtd/service/RoutingInfoRelay.cc#L64)，需要发起新一轮时先用租约选 P，再[用自己持有的版本](../../src/mgmtd/service/RoutingInfoRelay.cc#L143)询问 P。[方法分派](../../src/mgmtd/MgmtdServer.cc#L26)把心跳 3 和查表 5 分给不同的池，确认 33 则由 [Processor 检查全局处理上限](../../src/common/net/Processor.cc#L172)。只有 5 和 33 在主节点上汇入 [answerAsPrimary](../../src/mgmtd/ops/GetRoutingInfoOperation.cc#L20)。所以 P 的路由池满时，确认仍有机会成功。全局处理压力过大仍可拒绝它。方法 33 还要求 [Admin 级访问](../../src/fbs/mgmtd/MgmtdServiceBase.h#L24)，[准入单测](../../tests/mgmtd/TestMgmtdServerAdmission.cc#L20)检查的是静态分派与权限表。

**4、5 数一数实际发了几份大表。** 沿用第 3 节的交错，P 先确认 v41 未变，回包在途时切换到 v42。又有 16 个客户端在第一轮进行时取到票号 1。第一轮完成时 `done=1`，不满足严格大于。第二轮带回完整 v42，余下持票 1 的请求才可复用。忽略预热，从 F 到 P 有两次确认，P 发出一份大表，F 发出 16 份。按前面的 8 MiB 假设，两个出口分别传 8 MiB 和 128 MiB 大表载荷。[测试断言](../../tests/mgmtd/TestRoutingInfoRelay.cc#L481)核对了轮数和 F 内的对象身份。跨进程后 P 与 F [各自缓存序列化结果](../../src/mgmtd/service/MgmtdService.h#L28)，不能共用内存指针。

**6 把第二轮换成超时。** F [保留快照却拒绝本轮请求](../../tests/mgmtd/TestRoutingInfoRelay.cc#L525)。16 个等待者可以共享一次失败，但每个客户端仍可[独立回退到 P](../../src/client/mgmtd/MgmtdClient.cc#L1041)。若都走到回退且各发一次，P 就额外收到 16 笔方法 5。排查时应同时比较[确认轮次](../../src/mgmtd/service/RoutingInfoRelay.cc#L83)、[从节点回答](../../src/mgmtd/service/RoutingInfoRelay.cc#L56)和[客户端回退原因](../../src/client/mgmtd/MgmtdClient.cc#L928)。仅凭确认次数少，无法判断 P 的总压力是否下降。

## 6. 怎么证明优化落到了正确一层

客户端 [updateRoutingInfo](../../src/client/mgmtd/MgmtdClient.cc#L1092) 禁止版本倒退。已有表且新表处在启动期、还有节点连接中时，默认可能丢弃这次不完整表。首次启动没有旧表可用则不同。接受空响应时会用原始数据新建带本次时间的包装并采样版本，只有新快照才调用监听器。客户端刷新成功、版本变化、业务组件接到新表是三种观测。

| 要验证的假设 | 应同时观察 | 反例 |
| --- | --- | --- |
| 从节点减少了主节点请求 | [确认轮次与答案计数](../../src/mgmtd/service/RoutingInfoRelay.cc#L56)、回退主节点的次数、请求类型 | 低并发时每个周期请求都独占一轮，或大量请求为强刷 |
| 节点在追赶版本 | [管理端采样的请求版本](../../src/mgmtd/ops/GetRoutingInfoOperation.cc#L13) 与 [客户端刷新后版本](../../src/client/mgmtd/MgmtdClient.cc#L1123) | 请求版本跳过 0，客户端采样按刷新事件加权。不能把分布直接解释为机器占比 |
| 压缩让 CPU 下降 | 相同对象复用次数、请求能力位、完整响应数与字节、CPU 与延迟 | 对象频繁重建导致同一版本有多个指针，或者仍在逐包压缩 |
| 主要成本是构表 | [30 万 target 基准](../../tests/mgmtd/BenchGetRoutingInfo.cc#L99) 与 [并发基准](../../tests/mgmtd/BenchGetRoutingInfo.cc#L313) 的构建、命中、失效分支 | 基准包含模拟旧行为的深拷贝，局部计时没有覆盖整个 RPC |

读基准时特别检查 [主动清空缓存并传版本 1 的代码](../../tests/mgmtd/BenchGetRoutingInfo.cc#L150)。按实际语句判定命中条件，别按旁边“版本 0 绕过缓存”的旧注释设计实验。对字节缓存可再看 [并发合并](../../tests/mgmtd/TestRoutingInfoSerdeCache.cc#L71)、[LRU 淘汰](../../tests/mgmtd/TestRoutingInfoSerdeCache.cc#L98) 与 [压缩后往返](../../tests/mgmtd/TestRoutingInfoSerdeCache.cc#L126)。本章容量与流量为假设算例，没有本地集群性能结果。
