# 27 多个进程共用一块网卡，带宽和并发谁说了算

[返回导读](README.md) · [RDMA 数据方向](09-rdma.md) · [服务端排队](20-storage-qos.md) · [RPC 超时](26-rpc.md) · [可执行推演](31-deep-labs.md)

假设一台训练节点同时有四个读进程，各自都把接收带宽限制在同一 200 Gbit/s 端口的 60%。如果各算各的账，合计预算是线速的 2.4 倍。存储节点面对的是四个各自健康的请求流，接收机却可能排队。要理解 3FS 的解法，先问三个问题。谁知道最终接收端口、谁知道客户端还在等、谁能在进程异常退出时还回一个许可？

## 1. 同样收数据，两条控制路径的约束不同

| 路径 | 谁触发以及何时申请 | 失败后还会不会发数据 | 并发许可由谁释放 |
| --- | --- | --- | --- |
| 普通读，Storage 主动 RDMA Write | [Storage 拼装批次](../../src/storage/service/StorageOperator.cc#L1019) 后，满足控制位和非零申请超时才经原连接反向调用 apply | [申请失败](../../src/common/serde/CallContext.cc#L17) 只记错误和计数，Storage 还会等本地设备信号量并检查请求是否过期，仍可能 post | 客户端将许可挂到原始 RPC 的 [Waiter](../../src/common/net/Waiter.h#L64)，响应或错误完成时释放 |
| Pull 读，客户端主动 RDMA Read | [接收端组好目的区](../../src/common/net/RDMAPull.cc#L393)，在实际协商的设备与端口调用 acquireRead | 准入失败设置 transferError，跳过 post。成功后还要在锁内重查取消和过期 | [ReadGuard](../../src/common/net/RDMAControl.cc#L343) 随作用域退出，和控制 RPC 的 Waiter 分开 |
| 内联传输 | 字节在消息中，传统回写若 `writeBytes == 0` 直接跳过 | 受消息队列和连接约束 | 没有上述单边数据许可 |

从模板追到真实入口。FUSE 的 [storage.net_client](../../configs/hf3fs_fuse_main.toml#L524) 默认关闭 `enable_rdma_control`，其 [rdma_control 子表](../../configs/hf3fs_fuse_main.toml#L601) 也关闭 `enable_node_shared`，并发上限 64，带宽比例 0，突发容忍 0.1 秒。比例 0 表示跳过带宽限速。Storage 的 [rdma_transmission_req_timeout](../../configs/storage_main.toml#L987) 模板为零。默认值取自这份生成配置，部署可覆盖。

[Client::updateDefaultOptions](../../src/common/net/Client.h#L128) 在显式打开控制，或者共享状态已就绪且要求启用时，给请求置控制位。只改客户端仍可能被服务端零超时挡住。反过来，[Pull 接收路径](../../src/common/net/RDMAPull.cc#L420) 直接调本机 limiter，并不等待传统反向申请。通过 [Client 构造](../../src/common/net/Client.h#L50) 可以看到两条路径共用一个 `RDMAControlImpl`。排查时先核对流量究竟走哪条路径，再检查对应进程和配置节。

## 2. 把三个“共享”拆开

| 资源 | 本地路径 | 节点共享路径 |
| --- | --- | --- |
| 带宽 | 每个 limiter 内按设备 ID 管理 [NicBandwidthLimiter](../../src/common/net/RDMAControl.cc#L238) | 共享目录下每个设备名、端口号对应 [一份映射文件](../../src/common/net/NodeSharedRDMABandwidth.cc#L135) |
| 并发数 | limiter 实例内的信号量 | [同一目录的记录文件](../../src/common/net/NodeSharedConcurrency.cc#L19) 对应一组 System V 信号量，跨端口合计 |
| 控制策略 | 各自配置 | 带宽遵从已发布的端口策略，并发阈值每次按申请者的配置判定 |

<a name="fig-27"></a>

**图 27　按端口分开的带宽和跨端口共用的并发数** · [图索引](README.md#按图阅读)

```text
   process A                                  process B
       |                                          |
       v                                          v
  +----------------------+               +----------------------+
  | device X, port 1     |               | device X, port 2     |
  | bandwidth: TAT 1     |               | bandwidth: TAT 2     |
  +----+-----------------+               +--------+-------------+
       | wait until eligible                      | wait until eligible
       v                                          v
  +-------------------------------------------------------------+
  | shared System V semaphore: one in-flight count across ports |
  +----+------------------------------------------+-------------+
       |                                          |
  try with A's limit                         try with B's limit
```

假设两个进程加入同一组节点共享资源。交换它们使用的端口，带宽预约会跟着端口走，并发计数仍共用。若 B 改走端口 1，它还会与 A 竞争同一份预约时间 `TAT`。下方两条出口表示两次独立申请，能否通过要分别按申请者的阈值判断。

因此两端口各自还有带宽，仍可能卡在同一并发总数。两个容器都写 `/dev/shm` 不能证明共享成功，要核实看到的是同一组文件和同一套 IPC 资源。[记录校验](../../src/common/net/NodeSharedConcurrency.cc#L47) 包含设备号和 inode，[打开信号量集合](../../src/common/net/NodeSharedConcurrency.cc#L115) 还核对 ID、数量和身份数据。只拷贝记录文件无法重建另一进程的运行状态。

[启动初始化](../../src/common/net/RDMAControl.cc#L86) 对已知的设备和可用端口附加映射。启动时某个端口无速率，可在可用后 [首次预留时补建](../../src/common/net/RDMAControl.cc#L158)。启用共享时初始化失败会返回错误，关闭共享时失败则警告并保留本地路径。后者缓存了启动结果，修好目录再热开不等于重新初始化。对应 [DisabledInitializationFailureStaysLocalAfterDirectoryRepair](../../tests/common/net/TestRDMANodeSharedSwitch.cc#L52)。

## 3. 用一根时间轴代替每秒清零的计数器

[共享带宽策略](../../src/common/net/NodeSharedRDMABandwidth.cc#L32) 先把设备速率换成字节每秒，再乘比例。[端口初始化](../../src/common/net/RDMAControl.cc#L72) 使用每 Gbit/s 对应 125000000 B/s。200 Gbit/s、60% 得到 15000000000 B/s，即约 13.97 GiB/s。若突发时间为 0.1 秒，用名义速率算出的突发量是 1.5 GB。这个数不代表驻留内存大小。

[reserve](../../src/common/net/NodeSharedRDMABandwidth.cc#L228) 读取共享策略和单调时钟，将对同一 `tat` 的跨进程 CAS 传给 [reserveWithin](../../src/common/utils/TokenBucketRateLimiter.h#L94)。`tat` 是按当前已接受流量推得的理论到达时间。下式忽略整数溢出和 CAS 重试，时间都用纳秒。

```text
cost  = floor(bytes × 1e9 / rate)
burst = max(floor(burstSeconds × 1e9), cost)
next  = max(tat, now) + cost
wait  = max(0, next - now - burst)
若 wait > maxWait，拒绝，tat 不变
否则尝试原子替换 tat 为 next，失败则用竞争者写入的新值重算
```

以 1000 MB/s、10 ms 突发为例，MB 用十进制。A、B、C 几乎同时到达，同一份初始空闲预算，假设按表中顺序赢得原子更新。

| 申请 | 到达时间 | 数据量 | 最长可等 | 算出的等待 | 处理后的 tat |
| --- | --- | --- | --- | --- | --- |
| A | 0 ms | 8 MB | 0 ms | 0 ms | 8 ms |
| B | 0 ms | 8 MB | 7 ms | 6 ms | 16 ms |
| C | 0 ms | 4 MB | 8 ms | 10 ms，拒绝 | 16 ms |
| C 重试 | 3 ms | 4 MB | 8 ms | 7 ms | 20 ms |
| D | 30 ms | 32 MB | 0 ms | 0 ms | 62 ms |
| E | 30 ms | 1 MB | 30 ms | 23 ms | 63 ms |

D 是最容易推错的一行。[burstNanos](../../src/common/utils/TokenBucketRateLimiter.h#L168) 对本次申请至少给出一次完整传输的容忍量，否则一个大于名义桶容量的请求可能永远无法通过。D 在空闲时立刻放行，后面的 E 会感受到时间被推远。减小突发时间能平滑多次申请，无法把一次 32 MB 的传输自动切成若干 1 MB 请求。

## 4. 为什么先预约带宽，再抢并发

[共享路径](../../src/common/net/RDMAControl.cc#L180) 等到带宽预约允许的时刻才开始抢并发。拥塞时，等待未来带宽的协程不会一直占着稀缺并发槽位。反面是预约成功后若调用取消或并发迟迟拿不到，这条路径没有将 `tat` 退回。要区分两种失败，预约时就超预算不会扣账，预约成功后放弃传输可能已经消耗了后续时段的额度。后面另有成功预约者时，直接回滚共享时间也会覆盖别人的进度。

- Pull 会取 `post_timeout` 和调用剩余预算的较小值用于准入。预约预计无法按时满足就报过期。正式 [read.post](../../src/common/net/RDMAPull.cc#L440) 仍传自己的 post 超时，需单独核算在途阶段和取消回收。
- 传统反向申请没有携带原请求的剩余截止时刻。共享路径最多提前 50 ms 预约，暂时订不到就睡 1 ms 再试，同时通过 [原 UUID 与 Transport](../../src/common/net/RDMAControl.cc#L311) 检查原调用是否还在。50 ms 是每次向前看的窗口，无法当作总等待上限。老对端不带字节数时仍取并发额度。
- 并发不足时从 50 µs 开始退避，翻倍至 1 ms。每轮重新读调用方的并发阈值。途中切换本地与共享时，[许可记录取得时的后端](../../src/common/net/RDMAControl.h#L58)，归还不会查新开关猜测来源。已排队的请求也保留最初选择的后端。

反向 RPC 即使返回成功也未必挂上了许可。原调用可能刚刚消失，[setTransmissionPermit](../../src/common/net/Waiter.h#L64) 还会拒绝重复挂载或共享路径的连接不匹配，申请者必须当场归还。反向 RPC 超时也未必阻止传输。因此传统控制的实际效果要连同 `common.apply_rdma_transmission.timeout` 和端口字节统计观察。

## 5. 两个进程的并发上限不同，会按最小值运行吗

[tryAcquire](../../src/common/net/NodeSharedConcurrency.cc#L261) 用 4096 减去在途数作为空闲值。调用者给出阈值 L，截到 4096，零则直接拿不到。一次 `semop` 提交三项操作，先试减 `4096 - L + 1`，再加回同样的量，最后减 1 并记 `SEM_UNDO`。三步整体生效，避免两个进程同时读到“还有一个名额”并各取一个。

设现有 63 个传输。A 的阈值 64，要求至少 4033 个空闲槽，实际恰有 4033，可以取得。此时 B 的阈值 128，要求至少 3969 个空闲槽，实际 4032，仍能取得。下一次 A 看到 65 个在途，必须等到降到 63 才能再取。因此全机观测到 65 并不能推断 A 的阈值失效。这种判定没有给低阈值进程预留份额，讨论公平性需再看调用方与 [服务端调度](20-storage-qos.md)。

[主动释放](../../src/common/net/NodeSharedConcurrency.cc#L285) 先修改本句柄持有数，再用逆操作抵消退出补偿，内核调用失败会恢复本地计数。进程异常退出时利用内核的撤销记录归还并发槽。正常最后一个持有者 [关闭时](../../src/common/net/NodeSharedConcurrency.cc#L228) 尝试删除信号量集合，保留用于会合的 inode。fork 后继承文件描述符和继承撤销记录的语义不同，子进程必须另开自己的句柄。对照 [进程死亡](../../tests/common/net/TestNodeSharedConcurrency.cc#L135)、[末槽竞争](../../tests/common/net/TestNodeSharedConcurrency.cc#L169) 和 [初始化中断](../../tests/common/net/TestNodeSharedConcurrency.cc#L264) 测试。

## 6. 热更新为什么既有拒绝又有跟随

共享带宽文件里的 [两个策略槽](../../src/common/net/NodeSharedRDMABandwidth.cc#L81) 交替写入，先填不活动槽，再发布 generation。读者读前后核对代次，避免把两次发布中的速率和突发拼在一起。传输预约的 `tat` 单独保存，换策略不清空。

启动即参与时遇到已有不同策略，[RequireMatch](../../src/common/net/NodeSharedRDMABandwidth.cc#L195) 会拒绝。运行中从休眠状态加入时，[FollowPublished](../../src/common/net/NodeSharedRDMABandwidth.cc#L218) 可以先按现有策略运行并报告不一致。后者的 [Following 状态](../../src/common/net/RDMAControl.cc#L37) 不会把尚未接受的本地策略当作下次更新的合法旧值。

假设 A、B 都从 60% 开始，A 先更新到 70%。B 随后想从 60% 改到 80%，[发布函数](../../src/common/net/NodeSharedRDMABandwidth.cc#L265) 发现当前值既非它以为的旧值也非目标值，拒绝覆盖。B 可以先跟到 70%，再协调下一步更新。已有成员在策略更新冲突时仍能用已发布策略预约，首次加入失败且尚无成员身份的情况另作处理。对应 [落后者追赶测试](../../tests/common/net/TestRDMAControl.cc#L208)。

## 7. 怎样设计一次能区分原因的测量

在隔离环境固定数据集、读大小和单端口，分四轮测单客户端、同机两个独立客户端、同机两个共享客户端、共享后再加第二端口。先固定高并发阈值只改变带宽，再固定带宽只改变一个调用者的并发阈值。每轮记录两进程完成字节、物理端口接收字节、过期与反向申请失败、请求大小分布和尾延迟。将平均窗口拉长到超过突发时间，并单列刚启动的峰值。

[common.rdma_control.current](../../src/common/net/RDMAControl.cc#L292) 来自 limiter 自己的 `current_`，没有读取全机信号量。反向申请的 [wait_latency 与 prepare_latency](../../src/common/net/RDMAControl.cc#L331) 也有不同起止点。若共享后仍超过预算，依次核对实际端口、控制位与服务端开关、对端是否报告 bytes、是否发生申请超时后继续传输，再看参与进程是否真的共用一套资源。若带宽没到目标而等待陡增，分别检查并发门槛、预约后取消和服务端设备排队。以上是实验设计，未在 RDMA 集群跑出测量值。
