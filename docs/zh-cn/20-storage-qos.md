# 20 存储端用户限速与低优先级公平排队

[返回导读](README.md) · [链复制](04-chain-replication.md) · [热块缓存](21-hot-chunk-cache.md) · [副本同步](22-resync.md)

一块盘上，用户 A 提前提交了 16 个大请求，用户 B 迟一点提交 32 个小请求。两人都没有超过各自的带宽上限，B 仍可能长时间等不到磁盘。再设 A 正在等待另一个节点的复制回包，此时 B 还需要等 A 吗？要回答这些问题，需要分别追踪**速率预算、磁盘派发槽位、RPC 并发容量**。它们按照不同的条件分配，也在不同的时刻归还。

本章以一个 storage 进程中的 `StorageOperator` 为单位，沿普通客户端读写追踪用户 QoS。下面的算例都只讨论明确列出的约束，数值用于手算。实际吞吐还要经过网络、锁、复制和设备。

## 1. 从一块盘判断策略是否生效

[生成配置](../../configs/storage_main.toml#L1010)中 `disk_rules = []`，`low_fair_queue_depth = 0`，`max_user_bandwidth_ratio = 0.0`。依次关闭磁盘速率限制、低优先级公平排队、单个 UID 的比例限制。单改其中一项未必能看到效果。比如把深度改成 8，磁盘仍然没有任何速率规则，读写入口就无法产生交给公平队列的计费项。

从以下四步排查一条具体请求。

1. **定位磁盘。** [初始化](../../src/storage/service/StorageOperator.cc#L346)按盘索引收集 `diskInfos().manufacturer` 和介质类型。多个 target 落在同一个 `diskIndex` 上，共用该盘的预算和深度。另一台机器上相同编号的盘有自己的状态。因此单机设置 50% 的 UID 比例，并不能推出一个跨节点用户在全系统有某个固定的带宽上限。
2. **确定命中的完整规则。** [refreshDiskRates](../../src/storage/service/UserQosLimiter.h#L408)从后往前找第一条匹配项。型号精确值和前缀互斥，介质条件与型号条件同时满足才算匹配。没有条件可作为通配。命中的一条规则提供完整策略，缺失维度关闭，显式填写零速率会被[配置校验](../../src/storage/service/UserQosLimiter.h#L87)拒绝。
3. **确认方向有预算。** 一条规则可以只限读或只限写，每个方向可以只限字节或只限 IOPS。[rateEnabled](../../src/storage/service/UserQosLimiter.h#L198)既有全局快速判断，也有具体盘判断。不要从全局存在读预算推断这次读一定计费。服务端在 [spaceInfos](../../src/storage/service/StorageOperator.cc#L2878) 中填入从 0 开始的 `qosRuleIndex`。索引存在只说明匹配，仍要看这个方向设置了哪些字段。
4. **确认 UID 和入口。** [classify](../../src/storage/service/UserQosLimiter.h#L225)先查高优先级集合，再查中优先级，剩余都是低优先级。[userQosAdmission](../../src/storage/service/StorageOperator.cc#L449)还要求有计费项、调用者传入 `PendingFairDispatch`、深度非零且属于低优先级，才会把共享预算的申请推迟到公平派发阶段。

例如规则 0 对所有盘限读 100 IOPS、限写 80 IOPS，规则 1 对某型号前缀只写了读 200 IOPS，规则 2 对 SSD 没填任何速率。匹配该前缀的 HDD 按 200 IOPS 限读，写不限速。匹配同一前缀的 SSD 落在规则 2，两方向都跳过磁盘限速。调换规则顺序会改变结果。旧的全局 `read_iops_per_disk` 等字段已经[标为废弃](../../src/storage/service/UserQosLimiter.h#L126)。

[配置声明](../../src/storage/service/UserQosLimiter.h#L117)也区分了热更新和普通选项。规则列表、UID 集合、最大等待时间、比例等支持热更新，两个 `low_fair_queue_*` 字段使用普通 `CONFIG_ITEM`。规则回调[原子发布新的共享指针](../../src/storage/service/UserQosLimiter.h#L184)，已进入延期派发的请求带着原来的速率快照继续走。限速桶存放在独立的 `disks_` 中，[已有时间债务可以跨规则重载保留](../../tests/storage/service/TestUserQosLimiter.cc#L779)。改完规则立刻观察一笔请求，可能同时看到新速率和旧请求留下的消耗。

## 2. 把一次请求换算成磁盘工作

[读计费](../../src/storage/service/StorageOperator.cc#L420)从准备完元数据的读任务出发，略过准备失败、命中热块缓存、数据内联和有效长度为零的条目。对有预算的盘，调用 [prepareReadSegments](../../src/storage/aio/BatchReadJob.cc#L91)，把对齐后的逻辑读范围和物理 extent 求交。按盘累加 `segment.length` 和段数。这里用的是计划读取的段长度，可能包含对齐填充，甚至大于真正需要返回的 `requiredLength`。

假设用户读区间为 `[4095,4097)`，该路径按 4096 字节对齐，块足够长，两个相邻逻辑 extent 在 4096 处分界，则 2 字节读产生 8192 字节、2 次 I/O 的计费。若一个连续 extent 覆盖整个范围，同样的逻辑读只记 1 次 I/O。若缓存命中，该条目对磁盘记零。混合批次中有一个未命中条目需要等待时，整个请求仍可能一起延迟。

[写计费](../../src/storage/service/StorageOperator.cc#L164)遍历 payload，只对 `isWrite()` 的成员累加长度，每个算一次 I/O。两个 4 KiB 写和一个删除产生 8 KiB、2 次 I/O。底层的读改写、日志、回收都可能改变实际设备流量。比较 QoS 与块设备统计时，先把这个估算口径记下来。

## 3. 令牌桶如何让中低优先级看到剩余容量

[TokenBucketRateLimiter](../../src/common/utils/TokenBucketRateLimiter.h#L94)用一个原子时间戳 T 表示已预留的服务进度。忽略取整，把所有时间换成秒，对同一个维度计算：

```text
cost = 本次单位数 / 速率
T'   = max(T, now) + cost
wait = max(0, T' - now - max(burst_seconds, cost))
```

如果等待超过上限，当前桶拒绝，T 不前进。否则用 CAS 更新到 T'，失败就依据新的 T 重算。突发容忍度至少覆盖本次成本，空闲时大请求也能获得一次机会，后续请求会看到它消耗的时间。

举例来说，盘限 100 IOPS，突发 0.05 秒，最大等待 30 ms，关闭私有保底。近似同时到达 4、3、2 次 I/O 三批请求，初始无债务。第一批使 T 领先 40 ms，立即通过。第二批使 T 领先 70 ms，需要等 20 ms。第三批若通过，T 将领先 90 ms，需要等 40 ms，于是被拒绝，T 仍领先 70 ms。限速器返回等待值，实际的挂起由外层协程完成。后来的请求能看见前一个仍在睡眠的请求已经预留了预算。

[优先级级联](../../src/storage/service/UserQosLimiter.h#L337)为每块盘的每个方向、每个维度维护中低两个共享桶。两桶都按盘的完整速率补充。

| 请求 | 自己如何获得准入 | 如何影响其他级别 |
|---|---|---|
| 高 | 绕过单 UID 和共享速率等待 | 对中、低桶都执行 [forceCharge](../../src/common/utils/TokenBucketRateLimiter.h#L127)，强制扣费受时间债务上限控制，默认 3 秒 |
| 中 | 先检查单 UID，再从中优先级桶预留 | 本盘该级准入成功才扣低优先级桶，即使用了保底也会扣 |
| 低 | 先检查单 UID，再从低优先级桶预留 | 不向上扣费。启用公平派发时两步之间还隔着槽位竞争 |

<a name="fig-20"></a>

**图 20　三种优先级如何消耗同一块盘的预算** · [图索引](README.md#按图阅读)

```text
          High                    Medium                     Low
            |                        |                        |
            |                     UID cap                  UID cap
            |                        |                        |
            |                        |                   prepare I/O
            |                        |                        |
            |                        |                 fair queue slot
            |                        |                        |
            v                        v                        v
     forceCharge(M)              reserve M                reserve L
            |                   or M floor               or L floor
            |                        |                        |
            |                   if admitted                   |
            v                        v                        v
     forceCharge(L)           forceCharge(L)           no charge to M
```

M 和 L 分别是中、低优先级共享桶。图中假设启用了单 UID 限制、低优先级公平派发和私有保底，展示一块盘上同一方向、同一计费维度的扣费顺序。沿低优先级一列往下读，即使已经拿到派发槽位，也可能还要等 L 桶的预算。

[保底](../../src/storage/service/UserQosLimiter.h#L495)按维度独立尝试。对应共享桶无法在时限内接受请求，才尝试此级别的私有桶。中、低默认各有 10 IOPS 保底，字节保底默认关闭，盘规则没有启用的维度也不会启用相应保底。因此，只测 100 IOPS 上限却保留默认保底，单个低优先级流有机会用到共享的 100 再加私有的 10。反过来，高优先级把字节桶占满时，只有 IOPS 保底也救不了一个同时需要两种额度的读请求。

[单 UID 比例](../../src/storage/service/UserQosLimiter.h#L260)按每盘预算相乘，字节速率取整数，IOPS 可保留小数。[用户状态](../../src/storage/service/UserQosLimiter.h#L558)按盘和 UID 拼键，散列到 64 个分片，在每个分片访问计数到 1024 的倍数时清理读写桶都已恢复空闲的记录。若只允许 0.5 IOPS，单笔就能产生 2 秒成本。过早删除当前没在排队的 UID 会把这笔消耗一并抹去。

默认读写各用各的桶。规则里的 `share_read_write_bucket` 打开后，两个方向都记入读桶，仍各用自己的速率。例如读 100 MiB/s、写 50 MiB/s 的盘，读 50 MiB 和写 25 MiB 各花 0.5 秒，合计消耗一秒字节预算。即使读写速率分桶，低优先级公平队列的槽位仍按盘共用。

## 4. 哪些资源会在排队时被占住

按启用公平派发的低优先级请求追踪。下表中的“槽位”专指 `UserQosFairQueue::Permit`。RPC 层另有[协程池及其 UID 配置](../../configs/storage_main.toml#L442)。

| 阶段 | 客户端批读 | 客户端向链头写 |
|---|---|---|
| 早期准入 | 元数据准备、网卡检查之后，[申请单 UID 预算](../../src/storage/service/StorageOperator.cc#L772) | 定位链头，[申请单 UID 预算](../../src/storage/service/StorageOperator.cc#L1151)，再尝试写信号量、进入可靠更新 |
| 先准备资源 | [申请所需缓冲区](../../src/storage/service/StorageOperator.cc#L785) | [锁住 chunk 并重查目标](../../src/storage/service/StorageOperator.cc#L1394)，准备数据、核对更新条件 |
| 争取派发 | [拿槽位，再预留共享速率](../../src/storage/service/StorageOperator.cc#L833)，随后投递 AIO | [同样拿槽位再申请共享速率](../../src/storage/service/StorageOperator.cc#L1678)，随后并行执行各项 `doUpdate` |
| 释放槽位 | [batch.complete 返回后](../../src/storage/service/StorageOperator.cc#L874)，不等完整 RPC 结束 | [本地 Persist 完成后](../../src/storage/service/StorageOperator.cc#L1866)，不等后继复制和最终 Commit |

这里有两种反向影响。等待写锁、申请缓冲区时不给磁盘占位，其他就绪请求可以先走。反过来，争槽位时写请求已经持锁，读请求可能持有大缓冲区。拿到槽位后若还要等共享额度，槽位也会随之占用。因此队列更深未必能降低端到端延迟。锁竞争、缓冲区压力与磁盘空闲可能同时出现。

[早期准入](../../src/storage/service/StorageOperator.cc#L467)在关闭公平派发、优先级非低或调用者没有提供延期状态时，会一次计算单 UID 与共享额度，取较长等待。每个阶段的[跨盘预留](../../src/storage/service/StorageOperator.cc#L245)也取最长等待，只睡一次。前面已成功的桶不会因为后续维度、另一块盘或后续执行失败而回滚。例如先成功扣字节、再因 IOPS 拒绝，稍后重试可能看到剩余字节变少。公平队列的跨盘槽位则要求同时授予，两种资源的失败语义不同。

[延期派发](../../src/storage/service/StorageOperator.cc#L501)还要处理时间预算。若低优先级最大等待 500 ms、RPC 还剩 300 ms，初始上限为 240 ms。单 UID 阶段花 40 ms 后剩 200 ms。准备资源耗费 100 ms，派发时 RPC 只剩 160 ms，重新用剩余时间的 80% 收紧到 128 ms。排槽位再花 80 ms，留给共享预算约 48 ms。这个算例忽略了计算开销。两道关口之间的资源准备由 RPC 剩余时间间接约束，不能简单把全部经过时间都算成 QoS 排队。

## 5. 手推公平队列的服务顺序

[计费成本](../../src/storage/service/UserQosLimiter.h#L214)取按字节、按 IOPS 估计服务时间的较大者，分别向上取整到纳秒。未启用的维度仍用名义值 `100_MB` 每秒或 100 IOPS 估算排序成本，不会因此开启限速。[队列入口](../../src/storage/service/UserQosFairQueue.cc#L298)按盘排序，拒绝重复盘号和零 I/O。深度 3 时，一个有 7 段的不可分批次可以独占全部 3 个槽位，公平成本仍按全部 7 段计算。

[每盘状态](../../src/storage/service/UserQosFairQueue.cc#L36)中每个 UID 有一个 FIFO 和累计服务值 `finish`。有序集合 `heads` 只放每个活跃 UID 的队首，先比较已经获得的服务量，再比较入队先后。第一次排队从当前虚拟时钟起步。无竞争且所有盘都放得下时，[快速授予](../../src/storage/service/UserQosFairQueue.cc#L335)直接更新时钟和在途量。竞争出现后，[单盘派发](../../src/storage/service/UserQosFairQueue.cc#L150)遇到最靠前且槽位不够的请求会停下，给大批次腾出空间。

回到开头，假设深度为 1，已有请求暂时占满槽位，A 和 B 在释放前都排好，A 每笔成本 4，B 每笔成本 1。把起始时钟记作相对零点。

| 获得槽位的次序 | A 的 finish | B 的 finish | 原因 |
|---|---|---|---|
| A | 4 | 0 | 起点相同，A 的请求先入队 |
| B、B、B、B | 4 | 4 | 每次都选累计服务较少的队首 |
| A | 8 | 4 | 再次相同，A 的下一笔仍较早入队 |

[授予时](../../src/storage/service/UserQosFairQueue.cc#L99) UID 支付完整成本，盘时钟候选值为 `max(clock, finish) + cost / 活跃队首数`，再受剩余最小队首的约束且不倒退。这样昂贵的第一次请求有机会先跑，后续请求要偿还已经取得的服务。若一个 UID 暂时没有排队项而服务值仍高，`dormant` 保留这笔记录，防止逐个串行提交重置进度。时钟追上它，或[整盘释放至完全空闲](../../src/storage/service/UserQosFairQueue.cc#L253)时再清理。

## 6. 两块盘如何避免各占一半

跨盘批读 X 同时需要 D0、D1 各一个槽位，两盘深度都是 1。[混合派发](../../src/storage/service/UserQosFairQueue.cc#L163)要求 X 在每块盘都是本 UID 的队首，再按各盘 `finish - clock` 的平均值排序，同分用入队顺序。所有涉及的盘在同一把状态锁下更新。一次扫描中批准某个批次后，先挡住本轮对相同盘的继续授予，有进展再重算。

1. D1 正忙，D0 空闲。X 放不下，首次选择缺槽的 D1 作为 `drainPivot`。D0 仍能让其他用户反复借用，X 没有预先锁住 D0 的槽。
2. D1 释放，此时 D0 恰好被借用。[调度器](../../src/storage/service/UserQosFairQueue.cc#L220)发现原先等待的 D1 已够用，转入 `drainAll`，在这次排序中阻止排在 X 后面的请求继续填满相关盘。
3. D0 的借用者完成，两盘一起满足，X 同时取得两盘槽位。这样既允许早期利用空盘，又减少两个盘轮流空闲导致 X 一直错过的情况。

[等待上限和取消](../../src/storage/service/UserQosFairQueue.cc#L370)也参与调度。每盘每 UID 默认最多积压 64 个等待请求，设为 0 只允许立即授予。等待协程超时后重新加锁，仍在队列就从所有相关盘移除并尝试派发。已经授予却撞上取消时，临时 Permit 析构归还槽位。唤醒 Promise 在[离开锁以后](../../src/storage/service/UserQosFairQueue.cc#L52)才兑现，避免内联恢复的协程再次进入调度器时卡在同一把锁上。单盘更新一个活跃队首只需有序集合操作，多盘竞争需要遍历、排序和重复扫描。观察 CPU 成本时要记录每批涉及多少盘和有多少活跃 UID。

## 7. 复制、拒绝和指标的边界

普通前台复制在后继本地更新前[按高优先级方式记账](../../src/storage/service/StorageOperator.cc#L1690)，压缩本盘中低级预算，不在这里等待公平队列。后台 `fromResyncWorker` 写会[规范化 UID](../../src/storage/service/StorageOperator.cc#L1214)，在[锁前执行速率准入](../../src/storage/service/StorageOperator.cc#L1365)，传入的延期状态为空。前驱为同步补读完整镜像时也有[独立读预算检查](../../src/storage/service/ReliableForwarding.cc#L356)。仅凭 `isSyncing` 无法判断请求会不会按后台任务节流。

公平派发被拒绝时还没有执行第一笔数据修改。[ReliableUpdate](../../src/storage/service/ReliableUpdate.cc#L136)看到 `writeAdmission->rejected` 会保留通道上一笔执行结果。这样同一通道既可以重试被拒的新请求，也能重放上一笔已完成的请求。客户端可通过 [failFastIfBandwidthThrottled](../../src/client/storage/StorageClient.h#L201) 让限速错误走快速失败判断。

观察 [QosWait](../../src/storage/service/StorageOperator.cc#L202) 时要结合日志。真正睡眠或挂队才触发 `observe`，两段之间暂停计时，最终合并成一个 `storage.qos_wait` 样本，`storage.qos_wait.bytes` 统计这些样本的计费字节。立即拒绝可能只有 `storage.qos_rejected`。同样的 `kBandwidthThrottled` 也可能来自[网卡发送限速](../../src/storage/service/StorageOperator.cc#L744)。写信号量失败则是 `kRequestRefused`，RPC 期限耗尽可能得到 `kRequestExpired`。先分清拒绝者，再决定应看哪段等待。

## 8. 用已有测试验证推导

在已配置构建目录的环境里，先跑无需构造完整存储服务的两个测试套件。

```bash
cmake --build build/dev --target test_storage_service -j 4
./build/dev/tests/test_storage_service --gtest_filter='TestUserQosLimiter.*:TestUserQosFairQueue.*'
```

- [单盘成本实验](../../tests/storage/service/TestUserQosFairQueue.cc#L43)先持有槽位，用 `ManualExecutor` 把 A、B 都排好再释放。它检查前 20 次授予中小请求占 15 到 17 次，以及每户最终完成总数。这比只对比两个线程最终吞吐更能区分成本公平和先来先服务。
- [跨盘借用实验](../../tests/storage/service/TestUserQosFairQueue.cc#L94)在释放 D1 前反复借用 D0，再持有 D0 释放 D1，检查后来的 D0 请求不能抢先。继续读[取消实验](../../tests/storage/service/TestUserQosFairQueue.cc#L152)，看两个盘的等待名额是否都被回收。
- 服务级实验应放在隔离测试集群。[本地 Persist 占槽](../../tests/storage/service/TestUserQos.cc#L268)暂停测试工作线程并等待明确指标，验证低优先级读写会被挡住、中高级仍可读，移除读限速后低级读也恢复。[另一条链共盘](../../tests/storage/service/TestUserQos.cc#L388)分别阻塞链头锁和后继锁，验证两段等待不会长期占用本地派发槽。两组实验共同界定槽位生存期，单看一条慢写的总时长无法得出这个结论。

这些测试检查确定条件下的准入、排序和资源释放。若要评估真实尾延迟，保持逻辑吞吐相同，分别改变 extent 数、混合批次跨盘数、长短请求比例，记录各 UID 的完成字节与段数、排队时间分位数、失败重试、锁等待和设备利用率。这样才能区分成本估算偏差、跨盘排队开销与底层介质饱和。
