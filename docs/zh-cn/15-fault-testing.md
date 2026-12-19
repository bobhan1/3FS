# 15 故障测试怎么证明重试没有写错数据

[返回导读](README.md) · [从日志核对调用次数](28-tracing.md) · [时序实验](31-deep-labs.md)

同一条超时日志，背后可以是请求没发出去、操作已经提交但回复丢失，或请求仍在执行且路由刚好改变。三种情况都可能靠重试返回成功。要知道成功是否可信，先找出故障发生时**哪个状态已经生效**，再验证成功返回之后**哪些状态绝不能被改写**。

下面从三个已有测试出发。它们分别控制提交结果、存储端点和管理服务调度。实验命令供隔离环境使用，本文依据源码解释预期断言，没有实际启动集群或注入故障。

## 1. 已经发布的 Blob，重试会不会覆盖后来者

先读 [CommitMarkerAlreadyExistsSucceedsAfterConcurrentMutation](../../tests/blobdir/TestBlobDirectoryFailures.cc#L1364)。客户端甲写名字 `blob`，成功以后乙可以覆盖它。若甲没收到第一次的结果，回头查名字，只看到乙的新内容。仅凭当前索引，甲无法区分“我没写成”和“我写成后又被覆盖”。

这里的 [LostIndexResponseStorage](../../tests/blobdir/TestBlobDirectoryFailures.cc#L207) 很适合学习。它把请求交给测试集群真正执行 `batchMultiUpdate`，等调用返回，才调用 `afterIndexWrite`。若一开始直接返回超时，就跳过了最值得验证的状态。以启用 commit marker、甲创建、乙先删再建为例，事件按如下顺序发生。

```mermaid
sequenceDiagram
    participant A as 写者甲
    participant H as 测试钩子
    participant S as 测试存储服务
    participant B as 写者乙
    A->>H: 提交 generation a
    H->>S: 条件创建标记并发布索引
    S-->>H: 原批次成功
    H->>B: 暂扣结果，安排并发修改
    B->>S: 删除 a，写入 generation b
    B-->>H: b 已发布
    H->>S: 用新请求重放甲的原操作
    S-->>H: 甲的标记已存在
    H-->>A: 用重放结果替换首轮结果
    A->>S: 清理甲的标记
    S-->>A: 标记清理完成
```

[提交实现](../../src/client/blobdir/Write.cc#L639)把可选标记、存在时的数据块 0 和索引放在同一条链的一次原子批更新里。标记使用本次 put 的 UUID，带 `FailIfExists`。测试的 [replayCommit](../../tests/blobdir/TestBlobDirectoryFailures.cc#L297)重新构造请求，绕过通道的内存去重，使存储真正执行条件检查。只有这样，测试才能覆盖[识别标记已存在的逻辑](../../src/client/blobdir/Write.cc#L694)。

两个同名错误尤其容易混淆。标记返回 `AlreadyExists` 说明甲的那一代已经提交过，可以确认该次发布。若是名字索引返回 `AlreadyExists`、标记被同批中止，则只说明名字已被占用。[冲突对照用例](../../tests/blobdir/TestBlobDirectoryFailures.cc#L1448)专门检查后者。传输错误仍可能意味着结果未知，此时 [seal](../../src/client/blobdir/Write.cc#L501)防止外层把可能已提交的数据当成失败暂存物清掉。

读[断言](../../tests/blobdir/TestBlobDirectoryFailures.cc#L1406)要看三层。甲的会话返回 `Published`，没有因标记冲突再次发布。[清理标记](../../src/client/blobdir/Write.cc#L571)若失败会另记警告，已确认发布的结果保持成功。新读者仍能读到乙的 97 字节 `b`，若乙只删除则名字仍不存在。按甲的 UUID 清扫应找不到被重放复活的数据，最后再检查标记清理。测试还覆盖空对象、37 字节和跨块的 4,133 字节对象。其[夹具](../../tests/blobdir/TestBlobDirectoryFailures.cc#L236)只有一链一副本，无法据此推断多副本切链期间的行为。

## 2. 停止一个存储节点，控制故障被发现的时刻

[测试夹具](../../tests/storage/service/TestStorageServiceFailStop.cc#L29)使用 RPC 存储客户端、临时目录和一条复制链。[参数组合](../../tests/storage/service/TestStorageServiceFailStop.cc#L323)覆盖一到三副本以及各个失败位置，均启用模拟管理客户端。它把故障分成了两件独立的事。

1. [stopFailedStorageServer](../../tests/storage/service/TestStorageServiceFailStop.cc#L55) 停掉夹具里的一个服务，把旧路由指向测试持有、只绑定不监听的端口。[端点测试](../../tests/storage/service/TestStorageServiceFailStop.cc#L94)既要求连接被拒绝，也要求其他监听器不能抢占该端口，防止并行测试意外接收旧请求。
2. [setTargetOffline](../../tests/lib/UnitTestFabric.cc#L637) 把多副本场景的故障目标置为 OFFLINE 并移到链尾。单副本则标为 LASTSRV。随后 [updateRoutingInfo](../../tests/lib/UnitTestFabric.cc#L596) 把新视图交给存储服务和客户端。这里人工控制的是故障已被识别后的路由结果。

| 测试 | 路由变化发生在何时 | 主要断言 |
|---|---|---|
| [FailureUndetected](../../tests/storage/service/TestStorageServiceFailStop.cc#L121) | 端点消失，链成员仍未调整 | 请求最终失败。后继故障的分支还要求最终错误为 `kResourceBusy`。 |
| [FailureDetectedBeforeWrite](../../tests/storage/service/TestStorageServiceFailStop.cc#L148) | 发写之前 | 还有存活副本时返回完整长度，唯一副本失效时返回 `kChainUnavailable`。 |
| [FailureDetectedDuringRetry](../../tests/storage/service/TestStorageServiceFailStop.cc#L174) | 写任务启动后，尚未完成时 | 有存活副本时读回提交版本、更新版本都为 1，长度和每个字节匹配。 |
| [ConcurrentWrites](../../tests/storage/service/TestStorageServiceFailStop.cc#L234) | 同一 chunk 的十个任务仍在途时 | 多副本场景下十个结果的提交版本等于更新版本，版本集合恰为 1 到 10，最后读到版本 10。 |

<a name="fig-15"></a>

**图 15　同一次停服，切换路由的时机决定测试覆盖的路径** · [图索引](README.md#按图阅读)

```text
                           time ------------------------------------>

  Undetected        stop -- write on old route ----------------> FAIL

  BeforeWrite       stop -- update route -- write -------------> OK

  DuringRetry       stop -- start write ----+------------------> OK
                                            |
                                      update route
                                   (write in flight)
```

只看仍有幸存副本的场景。把 `update route` 这条线往左移动到写开始之前，第三个测试就失去了在途请求这一条件。要进一步定位重试发生在哪个提交阶段，需要在对应事件上设置同步点。

这个实验也展示了证据的局限。睡眠 2 秒后检查 `!isReady()` 只能确认写任务尚未结束，无法证明已经完成第一跳 Persist。应先等待协程结束再读取结果或销毁注册缓冲区。并发测试中十次写的内容都为 `0xFF`，能够检查版本集合和最终字节，却无法判断版本 10 究竟属于哪个写者。

**可以进一步做的实验。** 给十个任务分别分配不会复用的独立缓冲区，填入写者编号和不同的内容。把等待时间改为两个可控事件，先让指定后继完成本地 Commit 并暂缓回包，确认钩子已命中后才发布新路由，最后释放回包并收齐任务。按返回版本建立“版本到载荷”的映射，再定向检查每个已恢复服务的目标。若未到达钩子，单列为未覆盖，不能记为成功。这是对现有测试的扩展方案。

## 3. 管理服务选主和路由传播能否在故障后收敛

[mgmtd chaos 模拟](../../tests/mgmtd/chaos/TestMgmtdChaos.cc#L1)把多个真实的 `MgmtdOperator` 接到共享的内存 KV，每个管理实例有独立的故障视图和时钟偏移。模拟存储节点上报心跳，真实的 `MgmtdClient` 经进程内路由请求服务。后台任务可逐步调度。读这里时建议分三次看检查器。

- **每次提交。** [ChaosTransaction::commit](../../tests/mgmtd/chaos/ChaosKV.h#L133)既能在调用内部 commit 前拒绝请求，也能在成功后执行 `onCommit` 再返回 `kMaybeCommitted`。后者和第一节一样创造了“写已生效、调用者不知道”的窗口。[提交检查器](../../tests/mgmtd/chaos/TestMgmtdChaos.cc#L1107)比较已存储的链表版本与内容、target 的归属和链版本，避免只在最终状态检查而漏掉中间错误。
- **每次观察。** [接收者检查](../../tests/mgmtd/chaos/TestMgmtdChaos.cc#L1220)要求各自看到的路由版本不倒退，同一版本的链和链表内容一致。[租约检查](../../tests/mgmtd/chaos/TestMgmtdChaos.cc#L2100)在有界偏移模式下把同时自认主节点的多个实例视为违规，而 `WildSkew` 允许偏移超过假设范围，对该现象只计数。两组的通过条件不同。
- **停止故障后。** [heal](../../tests/mgmtd/chaos/TestMgmtdChaos.cc#L2275)清除故障、恢复时钟和链路、启动缺失实例，再推进调度。[收敛检查](../../tests/mgmtd/chaos/TestMgmtdChaos.cc#L2365)比较主节点内存与存储的链内容、已确认的管理写入和 EC 备份目标归属。模拟器没有逐字节重建真实磁盘数据，EC 链归属正确不能代替数据校验。

最值得借鉴的地方是[专门检查有没有测到目标窗口](../../tests/mgmtd/chaos/TestMgmtdChaos.cc#L693)。在 routing 场景、至少 800 步时，对“存在唯一主节点、从节点缓存的租约槽已到期”这一窗口，询问次数少于 50 会报告覆盖不足。次数够但一次都没有答复也会报错。仅仅没有观察到错误回复，还得排除根本没人回复的可能。

## 4. 在隔离环境选择运行

按[仓库构建说明](../../README.md)准备子模块、工具链和依赖。下例沿用 dev 预设并指定单独构建目录。先做进程内模拟。后两类夹具调用 [SetupIB](../../tests/common/net/ib/SetupIB.h#L14)并启动本地存储服务，需要可用 IB/RDMA、io_uring 与临时磁盘空间。

```bash
cmake --preset dev -B build/fault-study -DHF3FS_ENABLE_ASSERTIONS=ON -DHF3FS_DEPENDENCY_BUILD_JOBS=4
cmake --build build/fault-study --target test_mgmtd -j 4
MGMTD_CHAOS_PROFILE=routing MGMTD_CHAOS_SEEDS=11 MGMTD_CHAOS_STEPS=800 \
  ./build/fault-study/tests/test_mgmtd --gtest_filter=MgmtdChaos.BoundedSkew

cmake --build build/fault-study --target test_blobdir test_storage_service -j 4
./build/fault-study/tests/test_blobdir --gtest_filter='TestBlobDirectoryFailures.CommitMarkerAlreadyExistsSucceedsAfterConcurrentMutation'
./build/fault-study/tests/test_storage_service --gtest_filter='ThreeReplicas/TestStorageServiceFailStop.FailureDetectedDuringRetry/*'
```

如果改用 [TestFaultInjection](../../tests/storage/client/TestFaultInjection.cc#L42) 扫描随机错误，要单独验证是否打到了注入点。定义 `NDEBUG` 时，[DebugOptions](../../src/client/storage/StorageClient.h#L603)生成空标志，[FAULT_INJECTION_POINT](../../src/fbs/storage/Common.h#L64)执行正常分支。启用断言后，[倒计数](../../src/fbs/storage/Common.h#L529)减到对应检查点才会触发。检查构建参数、`Injected error` 日志和跳过用例数，不能只看进程退出码。

多种子运行可参考[批量脚本](../../tests/scripts/run_mgmtd_chaos.py#L48)。保存提交号、构建选项、过滤器、profile、seed、步数、首次违规步骤和相邻提交。心跳仍受真实单调钟影响，同一 seed 可以重放调度决策，线程交错未必相同。

旧 `main` 的 P 模型可以作为补充阅读。若本地已抓取该分支，无需切换工作树即可对照测试声明与实际启用的断言。

```bash
git show e23f2af:specs/DataStorage/PTst/TestScript.p
git show e23f2af:specs/DataStorage/PSpec/SystemSpec.p
```

例如 `MonotoneIncreasingVersionNumber` 观察提交事件，适合和第二节的版本集合检查对读。老模型没有随这份 `vnext` 快照一并发布，历史运行结果不能为新实现的重放、选主和并发语义提供通过证明。
