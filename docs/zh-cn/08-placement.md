# 08 从文件偏移到一块盘，故障时哪些映射会变

[返回导读](README.md) · 前置阅读 [文件 I/O](03-file-io.md) · 关联 [链复制](04-chain-replication.md) · [可运行的布局实验](12-labs.md) · [路由快照](30-routing.md)

假设一个已打开的训练文件落在三副本链 A→B→C 上，B 的盘坏了。客户端必须继续找到原来的数据，同时避开 B。解决这两个要求的关键是把映射分为两段。inode 保存可重算的逻辑布局，管理服务发布每条链当前的成员和状态。故障一般改变后半段，客户端无须逐文件更新 inode。

## 1. 先手算一次寻址

以普通文件、单一数据布局为例。设 chunk 大小为 512 KiB，条带宽度为 4，使用固定轮转。文件指定表 7 的版本 3，表中依次是链 `[11, 22, 33, 44, 55, 66]`。假定文件展开后的索引列表为 `[5, 7, 6, 8]`。这是教学输入，用于展示表尾回绕。

| 计算 | 结果 | 代码 |
| --- | --- | --- |
| 读区间从 1 MiB − 4 KiB 起，长 12 KiB | chunk 1 的最后 4 KiB 和 chunk 2 的开头 8 KiB | [布局字段](../../src/fbs/meta/Schema.h#L75) |
| 零基 chunk 序号取模 4 | slot 1、2 | [chainSlot](../../src/fbs/meta/Schema.cc#L208) |
| 用 slot 取文件的链索引 | `ChainRef(7,3,7)`、`ChainRef(7,3,6)` | [getChainOfChunk](../../src/fbs/meta/Schema.cc#L244) |
| 查指定表版本，将一基索引换成 `(index - 1) % 6` | 表下标 0、5，即链 11、66 | [getChainId](../../src/fbs/mgmtd/RoutingInfo.cc#L22) |
| 取当前链成员，按读策略挑 serving target | 例如链 11 的 A 与链 66 的另一个节点 | [TargetSelection](../../src/client/storage/TargetSelection.cc#L14) |

这里有三个容易算错的地方。第一，slot 从零开始，表索引从一开始。第二，表 ID 与版本均为 0 时，`getChainId` 把 index 直接当链 ID。只有版本为 0 且指定表时，查表函数取最新版本。第三，两个片段不一定是两个 RPC，发往同一节点的多个读可以合批。

[ChainRange::getChainIndexList](../../src/fbs/meta/Schema.cc#L165) 从起点生成连续索引，按布局决定是否洗牌并缓存。另一种 `ChainList` 直接给出索引列表。[BalancedChainAllocator](../../src/meta/components/BalancedChainAllocator.cc#L728) 在可用的匹配状态中取起点、固定表版本并选择 seed，还有回退到轮转分配器的路径。因此“文件随机放置”包括创建时的选择和此后的确定性重放。每次读取都重新随机选择链会丢失定位信息，副本选择则可以随时变化。

## 2. 小文件为何不用立刻铺满所有节点

普通轮转令第 i 个 chunk 落在 `i % W`。例如 W=200，8 个 chunk 就可能涉及 8 条链。渐进条带引入配额 Q 和增长因子 G。把 [测试的真实参数](../../tests/meta/TestProgressiveStripe.cc#L83) 代入 `W=200, Q=8, G=4`，每块 512 KiB，可得到下表。区间左闭右开。

| chunk 范围 | 该阶段新增数据使用的 slot | 走到阶段末总共用过的 slot 数 | 文件末端 |
| --- | --- | ---: | ---: |
| [0, 8) | 0 | 1 | 4 MiB |
| [8, 32) | 1–3 | 4 | 16 MiB |
| [32, 128) | 4–15 | 16 | 64 MiB |
| [128, 512) | 16–63 | 64 | 256 MiB |
| [512, 1600) | 64–199 | 200 | 800 MiB |
| [1600, ∞) | 0–199 循环 | 200 | 无上限 |

最重要的一步是**扩宽阶段只轮转新增的槽位**。例如 i=32 时从 slot 4 开始。如果在每次扩宽后立刻对全部槽位取模，早期槽位会多吃几轮。现在前 1600 块恰好每个槽位 8 块，且扩宽不搬迁旧块。代价是刚开始写的并行度有限，头几个 MiB 可能成为单链热点。测小对象、顺序追加和随机大偏移写时应分开统计。

映射和授权还要分开读。[stripeForEndOffset 与 authorizedChunks](../../src/fbs/meta/Schema.cc#L231) 用末端字节判断需要覆盖多少槽位，反向计算某次授权可覆盖的 chunk 上界。4 MiB 正好覆盖第一阶段，再写一字节就跨到下一阶段。稀疏写也得按末端算。授权为 0 或满宽时上界走无穷大分支，不能把 0 理解成“无权写入”。目录模板中的禁用哨兵与实体布局的零值见 [Schema.h](../../src/fbs/meta/Schema.h#L191)。

### 一个编译选项为何能影响旧文件

布局保存了 seed，重放还需要固定从随机数到下标的映射以及消耗随机数的顺序。对比 [Shuffle.h](../../src/common/utils/Shuffle.h#L38) 的两种采样实现和 [测试向量](../../tests/common/utils/TestShuffle.cc#L96)。同一个 seed 在短向量上可能一致，在长向量上却不同。分配器通过 `find_safe_seed` 筛选种子，但读取历史数据、混用语言和更换工具链时仍须核对 `HF3FS_SHUFFLE_METHOD`。例如 [Rust 的 expand_chain_range](../../src/client/hf3fs-client/src/shuffle.rs#L113) 调用 GCC 10 兼容实现。第 12 章把这段 Rust 直接跑给 C++ 的参考向量作比较。

## 3. 不只平衡容量，还要平衡坏一台之后的流量

设 v 台不同节点，每条链含 k 台，每台参加 r 条，共 b 条，任意一对节点共同出现在 λ 条链。数两遍成员和同伴，得 `vr=bk` 与 `r(k−1)=λ(v−1)`。这是平衡不完全区组设计（BIBD）的必要条件。实际约束还可能有机架、物理主机、网卡和盘位，整除也不保证存在可行解。

以 [官方五节点例子](../../deploy/data_placement/README.md) 为例，单个盘位上 v=5、k=3、r=6，故 b=10、λ=3。枚举所有三元组恰好可行。每台故障会影响 6 条链，另外 4 台各与它同链 3 次。假设每条受影响的链原先由故障节点服务 1 单位读，两个幸存者均分，则每台额外承担 1.5 单位。16 个盘位重复产生 160 条链、480 个 target。这里的流量结论依赖等热、均分两个假设，写链头、热点文件和恢复源都可能打破它。

[生成器](../../deploy/data_placement/src/setup/gen_chain_table.py#L21) 把矩阵落实到主机和盘，产生链表与 target 命令。[验证器](../../deploy/data_placement/src/model/bibd_verify.py#L45) 对每一对节点计算列集合交集。只检查行和、列和会漏掉“每台容量完全一样、同伴高度集中”的坏布局。[EC 回退分析](../../deploy/data_placement/src/setup/ec_cr_fallback_load.py#L57) 又多了一维，故障盘涉及的整个 EC 组若回退到 CR，各幸存盘会同时减少部分 EC 分片写、增加部分副本写。脚本模拟的是假设场景，实际回退条件要看 [EC 实现](05-erasure-coding.md)。

## 4. 四种版本各自回答什么问题

| 对象 | 问题 | 改变时检查什么 |
| --- | --- | --- |
| ChainTableVersion | 文件当初按哪一版有序表解释 index | [SetChainTable](../../src/mgmtd/ops/SetChainTableOperation.cc#L60) 对比链列表与描述，相同返回现有版本，有变更才递增，保留版本维度 |
| ChainVersion | 这条链现在的服务成员与顺序是什么 | [appendChangedChains](../../src/mgmtd/service/MgmtdData.cc#L154) 对比状态转换前后，变更时推进单链版本 |
| RoutingInfoVersion | 客户端上次获取的全局视图是否需要刷新 | [刷新请求与返回](../../src/client/mgmtd/MgmtdClient.cc#L1014) 携带当前版本，强刷发 0 |
| chunk 的更新和提交版本 | 一个具体对象的写入推进到哪里 | [链复制](04-chain-replication.md) 追同一 chain、chunk 和请求身份 |

[主节点取得租约](../../src/mgmtd/background/MgmtdLeaseExtender.cc#L152) 时加载节点、表、链、配置和 CR/EC 映射等，在事务中以新租约起点作校验。正常情况下，[链更新任务](../../src/mgmtd/background/MgmtdChainsUpdater.cc#L25) 选出变动的候选链，分批持久化，再应用到内存视图。只有重要信息变化而链本身未变时，代码设置标记交由版本更新任务合并推进。别把“收到心跳”和“所有客户端同时看见新拓扑”画成同一事件。

[GetRoutingInfo](../../src/mgmtd/ops/GetRoutingInfoOperation.cc#L45) 还支持经 follower 分担请求。开启服务端 relay、请求允许且版本非零才可进入。follower 要拿到请求到达后经主节点确认的视图，无法确认或请求方版本更高时转回主节点。版本相同可以返回空快照。客户端 [updateRoutingInfo](../../src/client/mgmtd/MgmtdClient.cc#L1092) 会区分复用旧内容、接受新内容、启动阶段丢弃不完整视图。观察到 RPC 成功不能单独证明拓扑已变。

## 5. 把 B 掉盘推演到底

[心跳检查](../../src/mgmtd/background/MgmtdHeartbeatChecker.cc#L31) 分别检查 node 和 target 的单调时钟时间戳，超时可标记节点 `HEARTBEAT_FAILED`、target 本地状态 `OFFLINE`。随后 [generateNewChain](../../src/mgmtd/service/updateChain.cc#L25) 用上一轮公开状态和本轮本地状态推导新公开状态。下表假设 A、C 始终健康且未启用偏好顺序调整。

| 阶段 | B 的本地状态 | 新公开顺序及结果 |
| --- | --- | --- |
| 稳态 | UPTODATE | A、B、C 都 SERVING |
| B 超时 | OFFLINE | A、C 保持 SERVING，B 移到末尾 OFFLINE |
| B 恢复通信 | ONLINE | 有服务副本且无其他同步者，B 进入 SYNCING |
| 同步未完 | ONLINE | B 保持 SYNCING，后续候选可处于 WAITING |
| B 追平 | UPTODATE | B 由 SYNCING 晋升，顺序可为 A、C、B |

<a name="fig-08"></a>

**图 08　切链期间的读候选与写转发** · [图索引](README.md#按图阅读)

```text
                 write forwarding                read candidates

steady           [A] ---> [B] ---> [C]            A, B, C
  |
  v
B offline        [A] ---> [C]      B:OFFLINE      A, C
  |
  v
B online         [A] ---> [C] ...> B:SYNCING      A, C
  |
  v
B up to date     [A] ---> [C] ---> [B]            A, C, B
```

方括号标出 `SERVING` 成员。B 刚上线时，客户端[只从服务成员中选读目标](../../src/client/storage/StorageClientImpl.cc#L157)，C 却已把 B [设为同步后继](../../src/storage/service/TargetMap.cc#L414)。虚线表示 C 还会向 B [转发前台更新](../../src/storage/service/ReliableForwarding.cc#L269)，局部覆盖时可能需要发送完整块。

若原有 SERVING 全部失联，代码保留第一个为 LASTSRV。此时另一台机器先 ONLINE 并不足以证明内容最新。该分支宁可等待原先的恢复依据，自动转换与管理操作 `rotateLastSrv` 必须分开分析。可对照 [三副本恢复测试](../../tests/mgmtd/TestUpdateChain.cc#L504) 和 [状态机测试](../../tests/mgmtd/TestUpdateChain.cc#L1175)。

## 6. 恢复时间要分段计

[mgmtd 默认配置](../../configs/mgmtd_main.toml#L248) 中心跳失效阈值为 1 分钟，[检查任务](../../src/mgmtd/background/MgmtdBackgroundRunner.cc#L66) 的周期是 10 秒，链更新周期 1 秒。[storage 的管理客户端](../../configs/storage_main.toml#L592) 自动心跳和自动刷新各 10 秒。判断超时用严格小于，检测阶段还受上一次有效心跳和扫描相位影响。RPC 失败、主动刷新、选主、目标重建和数据追赶都另行计时，几个默认周期相加不能作为恢复 SLA。

论文第 4 节描述失联服务会停止服务。对照 [心跳超期检查](../../src/client/mgmtd/MgmtdClient.cc#L555) 和 [storage 事件回调](../../src/storage/service/Components.cc#L110)，`longest_heartbeat_free_interval=0ns` 会跳过这项检查，生成配置正是 0。现场应核对实际进程生效值及其他请求校验，不能仅凭论文推断发生了自动退出。relay 的服务端和客户端超时在上述模板中也均为 0。

排障时按时间收集最后心跳、`found timeouted nodes`、`append changed chain`、客户端路由版本、首次成功重试、恢复目标 UPTODATE。分别计算业务停顿和冗余恢复时间。业务恢复后仍可能只有两个副本，这是继续维护前必须回答的问题。
