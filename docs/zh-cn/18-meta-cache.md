# 18 Meta Cache Directory 如何判定一个旧值还能不能用

[返回导读](README.md)

Meta A 缓存了“目录 P 下没有 latest”，Meta B 随后在 P 下创建了 latest。A 可能还保留着原来的负缓存，B 也不需要知道哪些进程读过这个名字。3FS 把问题转成一个可以在读取时回答的判断题。**这个缓存值取自版本 V，此后有哪些写入可能影响它，是否还有写入没结束？**

下面沿着 [MetaServer::setupCache](../../src/meta/service/MetaServer.cc#L192)、[目录进程启动](../../src/meta_cache_directory/server/MetaCacheDirectoryServer.cc#L34)和一次跨 Meta 写入看协议。读到“目录”时要分清文件系统的父目录 P 和独立的 `meta_cache_directory` 服务。后者协调元数据缓存的有效性，返回文件名和属性的内容仍由 Meta 提供。

## 1. 先定位缓存值、验证信息和控制记录

| 位置 | 保存什么 | 谁使用 |
|---|---|---|
| Meta 进程的 [MetaCache](../../src/meta/components/MetaCache.cc#L137) | 点查的结果或不存在的标记、目录分页结果及其版本 | 当前 Meta 处理 lookup、getattr、list 等请求 |
| 目录进程的 [DirectoryShard](../../src/meta_cache_directory/server/DirectoryShard.cc#L208) | 每个桶公开一个 64 位值，私有状态记录写者数、版本上界和注册信息 | 读者通过 RDMA READ 查看公开值，写者通过 RPC 登记和完成 |
| FDB 的[控制键和提交屏障键](../../src/meta_cache_directory/common/Protocol.h#L92) | 每个逻辑分片的模式、实例及内存描述、版本下限，另有用于声明冲突的键空间 | 所有 Meta 和目录实例协调启停、处理迟到提交 |
| 客户端和内核 | [native FS 的 stat 缓存](../../src/client/fs/Client.h#L144)、[FUSE 的属性和目录项有效期](../../configs/hf3fs_fuse_main.toml#L2) | 有些请求在到达 Meta 前就已返回 |

因此排查“第二次 stat 很快”要先确定请求是否进入 Meta。反过来，观察到一次目录 RDMA READ，也只能说明请求读了验证信息，未必使用了本地值。

[样例配置](../../configs/meta_main.toml#L745)默认 `enable_read = false`，即使 `fill_on_read` 和 `fill_on_commit` 为真也不能据此宣布缓存命中。Meta 启动时仍会[调用 setupCache](../../src/meta/service/MetaServer.cc#L136)，建立控制视图、校验器、写入追踪和引擎包装。这样同一集群内有的 Meta 关闭缓存读，有的打开，前者发出的写入仍参与协议。手工直接修改原始 FDB 键不经过这层包装，以下证明依赖所有相关写入都被追踪。

## 2. 为什么创建一个名字还要动另一个桶

[MetaKeyPolicy::dependenciesOf](../../src/meta/components/MetaCache.cc#L127) 将收集到的元数据键映射成依赖。写目录项 `DENT(P, latest)` 产生两个依赖，一个是完整键的点依赖，一个是前 12 字节的前缀依赖，对应 P 的目录枚举。写 `INOD(N)` 产生点依赖。若一次跨目录 rename 只改了源和目标两个目录项，就需要覆盖两个名字和两个父目录的枚举结果。同目录改名时父目录依赖可合并。

这解释了一个易被忽略的反例。A 缓存了 P 下的第一页，页面已经填满，旧结果没有 latest。B 新增一个排序更靠前的名字，会把原来的末项挤到下一页。只追踪页面中现存名字无法发现这次插入。让目录页依赖共同的父前缀可以覆盖这种变化，代价是目录其他部分的改名也可能让这页失效。用 [ListPagesHitRdmaCacheAndInvalidateAfterChanges](../../tests/integration/TestMetaCacheIntegration.cc#L403) 跟踪这条路径。

[协议布局](../../src/meta_cache_directory/common/Protocol.h#L73) 固定使用 33 位桶号，高 7 位选择 128 个逻辑分片之一，低 26 位是表内索引。点和前缀使用不同的哈希种子。[Dependency::buckets](../../src/meta_cache_directory/common/Protocol.h#L121) 排序去重后，一次写入同一桶只需登记一次。哈希碰撞使无关的键也可能被判过期或正被写入，验证通过后取值仍使用完整缓存键。

### 做一次内存预算

每张公开表需要 `2^26 × 8 = 536870912` 字节，即 512 MiB。[节点归属](../../src/meta_cache_directory/server/MetaCacheDirectoryConfig.h#L80)按 `cache_nodes` 下标轮转分配，再把本机分片按顺序分组。假设列表有 4 个节点，下标为 1 的节点拿到 1、5、9，直到 125，共 32 个逻辑分片。

| `shards_per_table` | 这个节点的表数 | 仅公开表占用 |
|---|---|---|
| 1 | 32 | 16 GiB |
| 4 | 8 | 4 GiB |
| 10 | 4 | 2 GiB |

[分配代码](../../src/meta_cache_directory/server/DirectoryShard.cc#L84) 为同组逻辑分片暴露同一张表。低 26 位相同的桶共享计数和上界，节省内存也增加了相互影响的机会。控制记录和生命周期仍按逻辑分片独立管理。预算还需留出活跃注册、私有桶状态和读会话等内存。实际启动可核对 `Cache directory memory plan` 日志。[目录服务模板](../../configs/meta_cache_directory_main.toml#L248)里的 `cache_nodes` 为空，启动检查要求非空列表、本节点确实有分片，以及一个带地址的 RDMA 服务组。

## 3. 一次命中的判定过程

这里没有为每个名字订阅失效通知。Meta 在后台刷新一份覆盖所有分片的控制快照，拿到有时限的许可。每次真正尝试命中时，再查对应桶。以 [loadOne](../../src/meta/components/MetaCache.cc#L598) 的正常校验路径为例，设本地缓存版本 V 为 120。

1. 先看本进程是否允许缓存读。热切换开关时，[setReadEnabled](../../src/meta/components/MetaCache.cc#L222) 递增代数并关闭入口。重新打开要用独立控制事务取新读版本作为下限，等取完后核对代数。上一次打开的迟到响应不能开启这一次。若本地下限已经到 125，旧值无须逐条遍历清除也会被挡住。
2. [Validator::validateOne](../../src/meta_cache_directory/client/Validator.cc#L60) 从控制快照取有效的 Active 许可。假设分片激活时的下限是 130，V 过旧，可以省掉远端读取。若下限只有 100，继续验证桶。
3. [RpcDirectory::readOne](../../src/meta_cache_directory/client/Directory.cc#L250) 取得连接和暂存槽，对描述符指向的地址发起 8 字节 RDMA READ。即使超时也要等在途请求结束后才能复用缓冲区。多项验证还可以合并相同桶的读取，见[批量测试](../../tests/meta_cache_directory/client/TestValidator.cc#L82)。
4. 若桶值为 119 或 120，版本检查通过。若为 121，返回 Stale。若为 `UINT64_MAX`，返回 Locked。无许可、读失败、公开值编码非法等走 Unavailable。发布端的 [publish](../../src/meta_cache_directory/server/DirectoryShard.cc#L219) 用对齐的原子写，源码还明确要求部署平台保证网卡可见性与 64 位 RDMA 读取不撕裂。
5. [settle](../../src/meta/components/MetaCache.cc#L497) 会把有效负缓存计为 Negative，其他有效值为 Hit。无效的候选被移除，回到 FDB 读取。Stale 可以尝试填入新值，Locked 和 Unavailable 会禁止本次事务填充，避免在验证条件差时反复装入无效候选。

这些条件适用于该值的校验。一组键需要怎样组合成一次 stat，还要看 [Stat 操作](../../src/meta/store/ops/Stat.cc#L285) 对不同结果的处理。不能仅凭两个键都曾通过校验，就断言它们来自同一个 FDB 快照。

## 4. 两个写者交错时，谁负责解锁

读路径能信任的前提是写路径先登记再提交。沿 [TrackedTransaction::commit](../../src/meta_cache_directory/client/TrackedTransaction.h#L147) 阅读。没有受追踪依赖时直接交给底层。有依赖时，[Writer::prepareImpl](../../src/meta_cache_directory/client/Writer.cc#L134) 固定业务事务的读版本，声明控制键和需要的提交屏障读冲突，随后按分片检查写许可。需要登记的分片走批量 begin。返回后再检查取消和许可期限，才允许进入原生提交。注册期间就已过期的许可会让这一次放弃并返回可重试错误。

设某桶公开值初始为 105，两个写者 A、B 触及同一个桶。它们可以写不同键，甚至属于同表的不同逻辑分片。对照 [beginImpl](../../src/meta_cache_directory/server/DirectoryShard.cc#L241) 和 [finishLocked](../../src/meta_cache_directory/server/DirectoryShard.cc#L309) 手算下面的顺序。

| 事件 | 写者数 | 私有上界 | 公开值 |
|---|---|---|---|
| A 登记成功 | 1 | 105 | Locked |
| B 登记成功 | 2 | 105 | Locked |
| A 的相同登记再次到达 | 2 | 105 | Locked |
| B 先完成，提交版本 132 | 1 | 132 | Locked |
| A 后完成，提交版本 128 | 0 | 132 | 132 |

<a name="fig-18"></a>

**图 18　两个写者共用一个桶，最后一条完成消息才解锁** · [图索引](README.md#按图阅读)

```text
time       A.begin      B.begin      B.finish(132)   A.finish(128)
              |            |              |               |
writers   0 --+---- 1 -----+------ 2 -----+------- 1 -----+-- 0
              |            |              |               |
public  105 --+------------------ Locked -----------------+-- 132
                                    |                          |
reader V=120                        v                          v
                              FDB, no fill              Stale, reload
```

横轴按目录服务收到消息的顺序排列，省略 A 的重复登记。A 的提交版本较小，完成消息却来得更晚。若读者拿着版本 120 的缓存副本，在锁定期间校验会禁止本次事务回填。换一笔读事务在解锁后校验同版本副本，120 低于 132，此时回源读到的新值有机会进入缓存。

重复 begin 必须与原登记的桶和屏障一致。每个完成消息只释放自己的登记。若 B 已完成，A 仍挂起，即使 A 实际早就提交，读者也先绕过缓存。若 A 确认冲突，完成时不带新版本上界，只释放计数。

有一个更精细的分支。若两笔提交都得到 132，第二次合并相同上界时会将其提高到 133，最大可编码值处饱和。原因在于写者能直接把自己提交的值填回缓存，同版本的两份写入载荷未必代表该版本的最终组合。提高下限可以保守拒绝这两份候选。即使两笔登记之间桶曾空闲，新建私有状态也会从公开值继承上界。对照[等版本与空闲间隔测试](../../tests/meta_cache_directory/server/TestDirectoryShard.cc#L83)。

## 5. 为什么丢了完成消息不能按超时直接解锁

提交前丢 begin 回复时，Meta 尚可放弃业务提交，并对那些可能已经送达的登记做清理。提交后情况不同。[Writer::complete](../../src/meta_cache_directory/client/Writer.cc#L246) 使用[第 17 章](17-fdb.md)的结果分类。已知结果会在前台等待一次 [finish](../../src/meta_cache_directory/client/Writer.cc#L86)。若发送失败，原业务结果仍然保留，遗留登记交给服务端。提交结果未知时，客户端不会猜测版本，也不会直接解锁。

假设 A 在版本 120 开始，登记后连接断了。10 秒后仍无消息，若服务端只按时间恢复旧值 105，而 A 正在迟到提交，读者就可能继续使用过时副本。[recoverBatch](../../src/meta_cache_directory/server/DirectoryShard.cc#L494) 对这个问题有两种处理方法。

- 样例里 `max_write_transaction_life_versions = 0`。写者在 100000 个 token 中随机取一个，对应键加入业务事务读冲突集。服务端收集遗留登记，调用 [fenceTokens](../../src/meta_cache_directory/common/ControlStore.cc#L333) 提交写冲突屏障。若屏障提交版本为 180，之前已经完成的提交被 180 覆盖，尚未完成却基于旧版本的 A 会与屏障冲突。服务端回来后还要核对登记标识、开始时间和屏障，避免误释放新登记。
- 非零配置把上界预先固定为读版本加指定版本差。恢复时可以立即发布一个将来的上界，让过旧候选全部失效。[CommitFence 契约](../../src/meta_cache_directory/common/Protocol.h#L168)要求部署环境能保证提交版本不超过它。仅凭墙钟超时或观察到的常见延迟，无法证明这个条件。

设定 `scan_stale_for` 的意义是决定何时值得尝试恢复。真正给出安全上界的是屏障提交或已经兑现的部署约束。可从[丢确认和未知提交测试](../../tests/meta_cache_directory/client/TestWriter.cc#L153)观察各分支。

<a name="flow-18"></a>

### 一个名字创建成功后，负缓存和空目录页怎么办

回到开头的两个 Meta。设 P 原来为空，A 在 FDB 读版本 120 缓存了两份答案，点查说没有 latest，列目录说已经到结尾。现在 B 创建 latest，拿到了提交版本 132，发给缓存目录的完成请求却未送达。A 下次还能把旧答案返回给客户端吗？

假定请求已经穿过内核和客户端缓存，Meta 读缓存已开启，相关分片处于 Active，本地及分片下限均为 100。为便于画图，选取落在同一分片的两个不同桶 p、q，初值都是 105，只有 B 这一个写者。图中省略新 inode 的独立依赖。版本号均为推演值。

**全景图 18　一次创建如何同时挡住两种旧答案** · [放大查看](figures/18.svg) · [全景索引](README.md#跨组件图解)

```text
┌─ Meta A  读者 ──────────────────────────────┐           ┌─ Meta B  写者 ──────────────────────────────┐
│ lookup(P, latest)          list(P)          │           │ create(P, latest)                           │
│       │                      │              │           │    │     TrackedTransaction                 │
│       ▼                      ▼              │           │    ▼                                        │
│ 负缓存 @120          空页 @120, stamp=105   │           │  DENT(P, latest) ─┬─ 完整键 ─► p            │
│       │                      │              │           │    │              └─ 前缀 P ─► q            │
│       └────► Validator ◄─────┘              │           │    │                                        │
│                 │                           │           │    ▼                                        │
│      ControlView 许可和分片下限             │           │  [1] 固定读版本，声明读冲突                 │
│                 │                           │           │    │                                        │
│          [4] 按需验证桶值                   │           │  [2] beginBatch ─OK► [3] 提交业务事务       │
│          点桶 p 或前缀桶 q                  │           │    │                  │     │ B 得到 132  │ │
└─────────────────┬───────────────────────────┘           └────┼──────────────────┼─────┼─────────────┼─┘
                  │ RDMA READ                                  │ 登记 p、q        │     │             ▲
                  │ 每桶 8 B                                   │ 携带 token t     │     │             │
                  ▼                                            ▼                  │     │             │
┌─ 缓存目录进程  DirectoryShard ──────────────────────────────────────────────┐   │     │ DENT+inode  │
│ 公开表                                  私有登记                            │   │     │             │
│ ┌───────┬────────────┬──────────┐         attempt + shard                   │   │     │             │
│ │ 桶号  │  begin 后  │ 恢复成功 │         startedAt                         │   │     │ 提交版本    │
│ ├───────┼────────────┼──────────┤         commitFence = token(t)            │ finish  │ 132         │
│ │   p   │   Locked   │    180   │         buckets = [p, q]                  │ 未送达  │             │
│ │   q   │   Locked   │    180   │              │                            │   │     │             │
│ └───────┴────────────┴──────────┘              ▼                            │ X◄┘     │             │
│            ▲                             [5] recoverBatch                   │         │             │
│            └──── 复核登记，最后一个写者退出 ───┘                            │         │             │
└────────────────────────────────────────────────┬────────────────────────────┘         │             │
                                                 │                  ▲                   │             │
[4] Locked 时，A 直接向 FDB 回源                 │ 屏障事务         │ 返回 180          │             │
      │                                          │                  │                   │             │
      ▼                                          ▼                  │                   ▼             │
┌─ FoundationDB ────────────────────────────────────────────────────┴─────────────────────────────────┴─┐
│ 读事务                          屏障事务                         业务事务                             │
│ snapshotGetNoFill               fenceTokens(t)                   写目录项和 inode                     │
│ 或目录范围读                    写冲突 RDCF(t)                   读冲突 RDCF(t) 与 RDCC(shard)        │
│                                      └──────── 同一 token ─────────────┘                              │
├───────────────────────────────────────────────────────────────────────────────────────────────────────┤
│ 独立控制记录 RDCC(shard)   模式、实例、RDMA 描述符、版本下限 ──► 两端 ControlView 周期刷新            │
└───────────────────────────────────────────────────────────────────────────────────────────────────────┘
```

**1、2 从右上角跟踪写者。** B 在[同一次准备](../../src/meta_cache_directory/client/Writer.cc#L150)中固定业务读版本，选定 token t。它给控制键和屏障键分别声明读冲突，前者防止分片切换，后者供迟到提交检查。同一目录项派生出两个桶，目录进程[先记私有登记，再把公开字置为 Locked](../../src/meta_cache_directory/server/DirectoryShard.cc#L297)。登记成功、许可仍有效，B 才能[提交业务事务](../../src/meta_cache_directory/client/TrackedTransaction.h#L159)。整个过程无需定位曾读过 P 的所有 Meta。

**3、4 分清提交结果与读者许可。** 132 已经生效，B [等过一次 finish 后保留提交结果](../../src/meta_cache_directory/client/Writer.cc#L86)。图中的 X 特指请求没到目录进程。若只丢了回复，目录进程可能早已处理完。此时在 A 各做一次新查询，两个桶若仍为 Locked，点查[移除候选且禁止本事务回填](../../src/meta/components/MetaCache.cc#L608)，列目录[丢弃本次取到的片段并回源](../../src/meta/components/MetaCache.cc#L803)。只要新读快照已包含这笔创建，A 就能从 FDB 读到 latest。RDMA 只传校验字，文件名和属性不经过目录进程。

**5 比较恢复前后两次独立的读。** 假设另一个 Meta 还保留同样的旧副本。目录进程对 t [提交写冲突范围](../../src/meta_cache_directory/common/ControlStore.cc#L333)，成功后[复核登记](../../src/meta_cache_directory/server/DirectoryShard.cc#L537)，把两桶上界推到 180。这个数代表恢复屏障，文件创建仍发生在 132。点查用[读版本与桶值比较](../../src/meta_cache_directory/client/Validator.cc#L47)，120 小于 180。列目录则将片段的旧印记 105 与[新的印记](../../src/meta_cache_directory/client/Validator.cc#L106) `max(180, 100)` 比较，[不相等就不能拼页](../../src/meta/components/MetaCache.cc#L813)。即使列目录的事务早已固定在版本 150，能看见 latest，也[不能把这份结果标为 180 回填](../../src/meta/components/MetaCache.cc#L722)。

验证时可沿两条故障分支读测试。[屏障失败](../../tests/meta_cache_directory/server/TestDirectoryShard.cc#L762)时桶保持 Locked，[旧快照读目录](../../tests/meta/components/TestMetaCache.cc#L674)时可以向本次调用者返回该快照的内容，缓存占用仍为零。

## 6. 目录进程宕机后，为什么读写恢复时间不同

[ControlView::refresh](../../src/meta_cache_directory/client/ControlView.cc#L24) 在一个新快照中读版本和全部控制记录，成功后整体发布，版本相同时按请求开始时间确定新旧。[许可期限](../../src/meta_cache_directory/common/Protocol.h#L43)是 5 秒，从刷新开始算。若某次刷新含重试共耗时 4 秒，拿到的许可只剩约 1 秒。[后台刷新](../../src/meta_cache_directory/client/ControlView.cc#L89)配置间隔为期限的三分之一。失败时旧许可继续老化。

| 当前有效许可中的状态 | 受追踪写入 | 缓存读 |
|---|---|---|
| 已成功观察到记录缺失，或 Bypass | 正常模式仍声明冲突，免登记提交 | 不允许 |
| WriteOnly | 必须登记 | 不允许 |
| Active | 必须登记 | 允许进一步校验 |
| Drain | 必须登记 | 不签发新的读许可 |
| 尚未取得许可，或许可过期 | 返回可重试错误 | 回源 |

尤其要区分“成功查到没有控制记录”和“控制查询失败”，见 [Permit](../../src/meta_cache_directory/client/ControlView.h#L17) 与[写者缺许可处理](../../src/meta_cache_directory/client/Writer.cc#L185)。读失败可以转向 FDB。目录仍处于 Active 但注册不可达时，写入可能暂时受阻。

[启用过程](../../src/meta_cache_directory/common/ControlStore.cc#L157)先装入 WriteOnly，确认后等待 7.5 秒让旧的 Bypass 许可消退，再次核对同一实例，把 Active 和由本次提交版本填入的下限一起发布。即使一个旧写者在许可到期前已经进入提交，控制键的写冲突也会拦住跨越切换的旧事务。7.5 秒来自协议对时钟速率比的假设，计时采用包含系统挂起时间的 BootClock。

[退出过程](../../src/meta_cache_directory/common/ControlStore.cc#L206)从 Active 进入 Drain，确认后再经过[等待与复查](../../src/meta_cache_directory/common/ControlStore.cc#L235)进入 Bypass。WriteOnly 从未发放缓存读许可，可以直接转 Bypass。原实例退役后不复用其身份。[恢复测试](../../tests/meta_cache_directory/server/TestShardLifecycle.cc#L349)核对新实例标识和激活下限。

[客户端控制器](../../src/meta_cache_directory/client/DirectoryController.cc#L97)会对持续失败的实例发起退役。[样例](../../configs/meta_main.toml#L759)里控制器轮询 100 毫秒，探测间隔 500 毫秒，失败持续 10 秒达到提交退役的条件。这些时间还要加上 RPC、FDB 确认、安全等待和许可刷新，不能承诺故障发生后第 10 秒写入必然恢复。

## 7. 验证时先排除三个误判

1. **连接不足与校验不通过。** [Validator 的计数](../../src/meta_cache_directory/client/Validator.cc#L12)区分 `read_bypassed` 的 buffer、connection 标签和 `read_failed`。前者可从暂存槽、连接准备程度查起。再对比 [control.shard_mode](../../src/meta_cache_directory/common/ControlStore.cc#L13) 与控制刷新失败，判断是否大面积失去许可。
2. **并发写与缓存错误。** [抽样审计](../../src/meta/components/MetaCache.cc#L289)跳过早于缓存版本的快照，用不回填的读取得原始值，再次验证原来的桶。只有校验仍然有效而内容不同，才视为不一致。[auditMismatch](../../src/meta/components/MetaCache.cc#L196)会关闭本地缓存读并返回可重试错误，日志注明关闭延续到进程重启。样例抽样率为 5%，另有限制并发的配置。基准测试跳过校验或跳过写屏障的开关会破坏上述前提。
3. **读会话与缓存许可。** 目录进程还维护独立的[读会话表](../../src/meta_cache_directory/server/MetaCacheDirectoryServer.cc#L116)，由 [ReadSessionManager](../../src/meta/components/ReadSessionManager.cc#L29) 报告和查询 inode 的持有状态。[读会话配置](../../configs/meta_main.toml#L783)单独控制启用。它会影响[删除后的回收判断](19-trash.md)，与某个目录项的缓存值能否返回是两种判断。

局部验证可使用 [test_meta_cache_directory](../../tests/meta_cache_directory/CMakeLists.txt#L1) 选择 `TestDirectoryShard.*:TestValidator.*:TestMetaCacheDirectoryWriter.*:TestControlView.*`。具备集成测试环境后，再读 [CachedReadsStayCorrectAndDegradeWithoutTheDirectory](../../tests/integration/TestMetaCacheIntegration.cc#L280) 与 [BatchStatHitsRdmaCacheAndObservesAnotherWriter](../../tests/integration/TestMetaCacheIntegration.cc#L342)。前一组便于锁定版本比较和交错顺序，后一组可以检查跨进程读写、失去目录服务后的实际行为。
