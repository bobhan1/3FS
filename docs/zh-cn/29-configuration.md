# 29 从一项配置的四次变化看版本、热更新与回滚

[返回导读](README.md) · [I/O 等待](09-rdma.md) · [部署与排障](11-operations.md) · [共享带宽策略](27-rdma-admission.md) · [路由快照](30-routing.md)

同一台 Storage 上，管理服务的模板是 128，环境变量要求 64，进程回读却是 32。三份证据可能同时正确。要定位参数，至少要记录配置键、目标进程、配置来源、读取时刻，以及该值何时进入执行路径。下面追 `server.aio_read_worker.min_complete`，同时对照同节的 `num_threads`。

## 1. 两个字段放在一起，生效时机相差很远

| 字段 | 在哪里读取 | 修改后最早能影响什么 |
| --- | --- | --- |
| `num_threads` | [AioReadWorker::start](../../src/storage/aio/AioReadWorker.cc#L18) 启动前读一次，按数量添加执行任务 | 下次创建这批 worker |
| `max_events` | 每个工作线程启动时初始化自己的 IoUringStatus | 新建 ring 的容量 |
| `min_complete` | [工作循环](../../src/storage/aio/AioReadWorker.cc#L78) 每次 reap 前读取 | 后续一次读取该值的 reap。已经进入等待的调用不会因改值而重新发起 |
| `ioengine`、`enable_io_uring` | [配置声明](../../src/storage/aio/AioReadWorker.h#L24) 已弃用，模板中仍能看到旧值 | 不能用来证明运行的是 libaio |

[生成模板](../../configs/storage_main.toml#L92) 中前三个数为 32、512 和 128。前两个用 `CONFIG_ITEM`，第三个用 `CONFIG_HOT_UPDATED_ITEM`。就算把第三个从 128 降到 64，当前若只有 5 个已提交待完成的段，[reap](../../src/storage/aio/AioStatus.cc#L243) 的等待目标仍可能都是 5。验证热改要区分“进程读到新值”和“工作负载触及新边界”。

## 2. 进程启动时，模板、环境、命令行按什么顺序合成

[Storage 主函数](../../src/storage/storage.cpp#L36) 使用 TwoPhaseApplication。[加载主配置](../../src/common/app/TwoPhaseApplication.h#L51) 与启动引导阶段分开，沿 [loadConfigTemplate 与 initConfig](../../src/common/app/Utils.cc#L292) 可还原顺序。

1. 指定 `--cfg` 时读取本地文件。未指定且 `--use_local_cfg` 为真时，取配置对象当前导出的内容。再否则调用 launcher。通过 [MgmtdClientFetcher](../../src/core/app/MgmtdClientFetcher.cc#L17) 取配置时，用节点类型和版本 0 请求管理端。
2. 用本进程 AppInfo 渲染模板，在非热更新模式解析，允许初始化静态项。模板原文相同也可能因渲染上下文不同而生成不同结果。
3. [环境覆盖](../../src/common/app/Utils.cc#L194) 读取 `HF_3FS_CONF_OVERRIDES`，处理弃用键和不认识的键，再更新对应值。未知键有 DFATAL 路径，调试构建与发布构建表现可能不同。已知键值不合法也可能使启动失败。
4. 启动命令的 `--config.*` 覆盖最后应用。运行时下发时需重新看代码，启动优先级并非一个永久保留的合并层。

[configPushable](../../src/common/app/TwoPhaseApplication.h#L97) 要求没有指定上述本地主配置来源。拿着相同配置文件手动启动的测试进程，可能从一开始就拒绝管理端下发。它仍可以提供配置查询接口。其他启动框架的条件需查其实现。

## 3. 三条管理命令改变的对象

| 操作 | 请求发给谁 | 持久化与生效边界 |
| --- | --- | --- |
| [set-config](../../src/client/cli/admin/SetConfig.cc#L38) | 按节点类型向 mgmtd 发送文件内容和说明 | 管理端为该类型生成新版本。返回时其他进程可以尚未接收 |
| [hot-update-config](../../src/client/cli/admin/HotUpdateConfig.cc#L46) | 直接给目标进程的 Core 发 TOML 更新 | 更新运行中配置对象，这条路径不创建 mgmtd 模板版本。重启或下次集中配置可能覆盖 |
| [get-config](../../src/client/cli/admin/GetConfig.cc#L98) | 按类型查 mgmtd，按节点、客户端或地址查对应 Core | 类型结果是版本化配置内容，节点结果是实际对象序列化。`-l` 列出类型版本 |

`hot-update-config -t STORAGE` 与 `set-config -t STORAGE` 的 `-t` 尤其容易混淆。前者 [刷新路由并遍历当时活跃的节点](../../src/client/cli/admin/HotUpdateConfig.cc#L72)，逐个等待 RPC，把成功或错误写到各行。中间失败可出现部分节点已改、部分未改，离线节点没有通过这次循环收到更新。后者的 [SetConfigOperation](../../src/mgmtd/ops/SetConfigOperation.cc#L6) 在主节点校验身份、获取写锁、按节点类型查旧版本、生成新版本，先用读写事务持久化，再更新内存快照。

该发布入口接收整段配置内容，[管理端返回的新版本](../../src/mgmtd/ops/SetConfigOperation.cc#L30) 不附带所有目标节点完成解析的证明。发布方也没有传入“期望的旧版本号”做条件写。两位维护者都从 v10 编辑完整模板，先后发布成 v11 和 v12，后一个文件若没有合并前一个的改动，版本递增仍可能丢掉前一人的配置意图。发布前应重新比对基线和完整差异。

## 4. 沿心跳走一遍版本 10 到 12

假设 Storage 暂时没有与管理服务成功交互，错过了 v11。它下一次带 v10 的心跳到达时，mgmtd 已有 v12。

1. [MgmtdData::checkConfigVersion](../../src/mgmtd/service/MgmtdData.cc#L11) 检查类型和版本范围。上报版本比服务端最新还大时返回错误。正常落后走 [getConfig](../../src/mgmtd/service/MgmtdData.cc#L35)，latest 为真时可以从 10 直接到 12。版本相同通常不附送内容。不能依靠客户端先应用 v11 的某个增量。
2. [轻量心跳](../../src/mgmtd/ops/HeartbeatOperation.cc#L252) 和 [更新节点状态的心跳](../../src/mgmtd/ops/HeartbeatOperation.cc#L332) 都能附带新配置。客户端会话另走 [ExtendClientSession](../../src/mgmtd/ops/ExtendClientSessionOperation.cc#L35)，不应套用 Storage 的心跳周期。
3. [MgmtdClient 处理回包](../../src/client/mgmtd/MgmtdClient.cc#L1216) 先前进心跳版本，再检查配置监听器。注册了监听器且应用失败时，配置版本保持旧值，后面可以再次收到新内容。没有监听器时这条分支会记警告并前进版本。把版本追平当作实际参数已变的证据会漏掉这一分支。
4. [Storage 注册监听器](../../src/storage/service/Components.cc#L121)。有 NewCoreService 时通过弱引用调用 [updateConfig](../../src/core/new_service/NewCoreService.cc#L9)，对象已销毁则返回失败，另一条入口走 [ApplicationBase](../../src/common/app/ApplicationBase.cc#L135)。两者都检查是否允许下发，成功后调用应用更新钩子。
5. 配置对象改变以后，管理端要等后续上报才能看到节点携带的新版本和状态。`hbVersion`、`configVersion`、`routingInfoVersion` 含义不同，一次心跳成功不要求三者同时增加。

<a name="fig-29"></a>

**图 29　收到 v12、应用 v12 和上报 v12 是三件事** · [图索引](README.md#按图阅读)

```text
   Storage (v10)                                 mgmtd (v12)
        |                                             |
        |---------- heartbeat: config v10 ----------->|
        |<--------- latest config: v12 ---------------|
        |                                             |
        +-- hbVersion advances                        |
        |                                             |
        +-- listener OK ----> v12 -- next HB: v12 --->|
        |                                             |
        +-- listener fails -> v10 -- next HB: v10 --->|
        |<--------- latest config: v12 ---------------|  retry
```

从 `hbVersion` 下方选一条分支看，两个 `next HB` 互斥。图中假设服务器仍停在 v12，Storage 已注册监听器。应用失败时下次还可再拿 v12。若进程根本没有监听器，客户端可能丢弃内容却推进版本，还要回读实际字段。

对 MGMTD 类型还有特殊路径。[发布者自身](../../src/mgmtd/ops/SetConfigOperation.cc#L39) 在更新内存快照时可直接调用 updater，失败时新的持久化模板与自身运行版本也可能暂时不同。

## 5. 源码中的 atomicallyUpdate 保证到哪一步

[字符串版本](../../src/common/utils/ConfigBase.h#L776) 先克隆当前配置，在副本上试更新，再对真实对象执行同一更新。对普通标量，[先解析和校验](../../src/common/utils/ConfigBase.h#L482) 再比较新旧。热更新时，静态字段若值没变可以通过，确实改变才返回 `Not support hot update`。将可热改字段和一个变化的静态字段一起提交，按这条预检路径应在副本阶段失败，不能期待静态项被悄悄跳过。

[递归更新](../../src/common/utils/ConfigBase.h#L617) 按表项进入子节，弃用键可以跳过，未知键返回错误。每一节处理完调用自己的回调并做整体验证。副本预检解决的是本对象的一次输入检查，跨进程 RPC、已执行的设备副作用、外部资源分配没有被包进同一个事务。[共享带宽](27-rdma-admission.md) 中即使请求的比例变了，还要确认跨进程发布的端口策略。

[ConfigManager::updateConfig](../../src/common/app/ConfigManager.cc#L77) 先渲染和应用模板，再单独重加环境覆盖，随后计算状态和记录结果。环境覆盖若在第二步失败，前面已经对真实对象应用的字段不能仅靠返回错误推断全部还原。直接 [hotUpdateConfig](../../src/common/app/ConfigManager.cc#L103) 则按需渲染、更新、重新比对状态，没有在末尾重加环境层，也没有以这次补丁替换原始模板。

以同一个可热更字段为例，假设每一步校验均通过，集中下发被允许，其他字段与期望一致。

| 时刻 | 新输入 | 进程实际值 | 原因 |
| --- | --- | --- | --- |
| 启动 | 模板 128，环境 64，启动命令 48 | 48 | 命令行最后应用 |
| 收到新版模板 | 模板 96，环境仍为 64 | 64 | 重加环境覆盖，启动命令没有在这个函数重放 |
| 单机热改 | 指定 32 | 32 | 本次直接改运行值，没有重新覆盖为 64 |
| 再次收到新模板 | 模板 128，环境仍为 64 | 64 | 环境覆盖重新生效 |
| 以同样启动命令重启 | 模板 128，环境 64，命令 48 | 48 | 重新走初始化顺序 |

对应 [集中更新测试](../../tests/common/utils/TestConfig.cc#L784) 和 [直接热改测试](../../tests/common/utils/TestConfig.cc#L819)。示例数值用于展示覆盖次序，没有推荐将某个节点设为 32。

## 6. 用版本、状态、最后记录和实值做交叉检查

[状态计算](../../src/common/app/ConfigManager.cc#L23) 用默认对象重新应用最近一份非空模板和环境覆盖，再按调用选项与真实对象比较。构造期望对象失败可得到 FAILED，比较有差异得到 DIRTY，日志只展示有限数量的差异。直接热改造成 DIRTY 可以是计划中的临时偏差。另一方面，一次配置推送若在更新状态前就失败，旧状态可能仍留着。不能只告警 DIRTY，也不能只看 NORMAL。

[最后更新记录](../../src/client/cli/admin/GetLastConfigUpdateRecord.cc#L62) 显示最近保存的时间、说明和结果。`updateConfig` 会记录成功或错误，[直接热改入口](../../src/core/new_service/NewCoreService.cc#L104) 所走的 `hotUpdateConfig` 没有对应的记录步骤。旧时间不能独自否定一次临时热改。应使用 [Core 实际值](../../src/core/new_service/NewCoreService.cc#L61) 和该次命令的逐节点返回交叉确认。

以下在具备权限的 FS demo 环境读取，示例节点 10001，输出留在新建的本地目录。版本 10 的查询仅在该版本存在时有意义，示例没有执行任何线上更新。

```bash
(
    set -eu
    umask 077
    out=$(mktemp -d)
    printf '%s\n' "$out"
    admin_cli --cfg admin_cli.toml -- get-config -l
    admin_cli --cfg admin_cli.toml -- get-config -t STORAGE -o "$out/template.toml"
    admin_cli --cfg admin_cli.toml -- get-config -n 10001 -o "$out/runtime.toml"
    admin_cli --cfg admin_cli.toml -- get-last-config-update-record -n 10001
    admin_cli --cfg admin_cli.toml -- list-nodes
)
```

历史版本可按 [精确版本分支](../../src/client/cli/admin/GetConfig.cc#L124) 用 `get-config -t STORAGE -v 10 -o v10.toml` 单独读出。模板可能包含需渲染的内容，比较前先确定渲染上下文，避免把完整配置、环境内容直接复制到公共日志。

回滚也分两条路径。临时热改按节点恢复当初读到的值，若期间集中版本已变化，先按新基线重算。持久化模板需要合并期间别人的变更，以新版本重新发布需要恢复的内容。随后逐节点核对版本、状态、实值和实际 I/O 采样。若改动涉及静态字段，还要安排相应生命周期的重新初始化，并重新验证服务状态。
