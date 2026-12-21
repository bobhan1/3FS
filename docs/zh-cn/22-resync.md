# 22 副本同步的范围扫描、差异修复与前台写交错

[返回导读](README.md) · [链复制](04-chain-replication.md) · [块引擎](07-chunk-engine.md) · [放置与切链](08-placement.md) · [服务端限速](20-storage-qos.md)

延续第 08 章的例子，原链 A、B、C 中的 B 离线过一段时间。B 回来后挂在末尾，当前服务成员是 A、C，C 的后继是正在同步的 B。这里称 C 为源端，B 为目标端。恢复面临三个问题。B 可能既少块又多块，C 和 B 不可能在同一时刻扫描完，客户端还在改写已经扫过的键。一份开局时生成的差异清单很快就会过时。

本章沿普通链复制的 `ResyncWorker` 路径展开。重点是后台任务如何限定修复范围，如何在真正发出更新时重新判断，以及出错后哪些状态可以保留。前台写的正常提交过程见第 04 章。

## 1. 谁发现任务，谁能宣布恢复

[TargetMap 更新后继](../../src/storage/service/TargetMap.cc#L404)时，服务中的 target 如果选到一个 `SYNCING` 后继，就记录后继信息并把带版本的链 ID 加入 `syncingChains_`。C 因而既能继续向 B 转发前台更新，又能从自己的路由快照发现需要修复的链。

[ResyncWorker::loop](../../src/storage/sync/ResyncWorker.cc#L196)每轮先等待约 500 ms，复制待同步链列表，打乱顺序，再按链 ID 检查任务状态。已有任务在跑，或者距离上次记录的退出时刻尚未超过 30 秒，就不再提交。注意排重键只有链 ID，执行任务携带的是链 ID 和版本。路由切换不意味着旧版本任务会立刻让出这个位置。

先核对[实际配置](../../configs/storage_main.toml#L1036)。随仓配置默认关闭 `sync_worker.enable_paged_sync` 和 `enable_rdma_pull`，使用 `syncStart` 全量交换元数据。另一个独立开关 [verify_worker.enable_resync](../../configs/storage_main.toml#L1093) 默认关闭。若打开，常规 ResyncWorker 的循环会跳过调度，由 [VerifyWorker](../../src/storage/sync/VerifyWorker.cc#L117) 创建 Resync 作业。后文两条扫描路径都属于前一种调度方式。

```mermaid
sequenceDiagram
    participant M as mgmtd
    participant C as 源端 C
    participant B as 目标端 B
    M-->>C: 新链版本，后继 B 为 SYNCING
    M-->>B: B 为 SYNCING，本地 ONLINE
    C->>B: syncStart 或按范围 syncScan
    B-->>C: 已提交和写入中的元数据
    C->>C: 对比本地信息，生成修复项
    loop 当前批次内并行处理各块
        C->>C: 加块锁，重查，必要时读整块
        C->>B: update 写完整镜像或删除
        B-->>C: 返回执行结果
    end
    C->>B: syncDone，携带链版本
    B->>B: 检查版本及期限，发布本地 UPTODATE
    B-->>C: 确认同步完成
    B-->>M: 后续心跳报告本地状态
    M-->>C: 发布 B 为 SERVING 的路由
```

图中省去了穿插其间的前台写。最后两步尤其重要。[syncDone](../../src/storage/service/StorageOperator.cc#L2853)先查目标，再进入[原子更新回调](../../src/storage/service/TargetMap.cc#L883)，在发布前检查请求是否过期。[syncReceiveDone](../../src/storage/service/TargetMap.cc#L268)按精确链版本找目标并把**本地状态**设为 `UPTODATE`。随后要由[管理端状态机](../../src/mgmtd/service/updateChain.cc#L56)根据上报信息把公开状态从 `SYNCING` 提升为 `SERVING`。这个 RPC 本身没有重扫两端内容，完成判断依靠发送方已经走完的流程。看到源端记录同步完成，也无法据此断言所有客户端已拿到新路由。

## 2. 先看默认路径的内存账单

[handleLegacySync](../../src/storage/sync/ResyncWorker.cc#L480)获取目标和后继地址，用带版本的链 ID 与源 target ID 构造内部客户端 ID。它先取得元数据并发许可，向 B 发送 `syncStart`。B 在[准入之后](../../src/storage/service/StorageOperator.cc#L2636)核对请求期限和链版本，要求公开状态为 `SYNCING`、本地为 `ONLINE`，再调用 `getAllMetadata`。

C 收到远端元数据后也[读取本地完整向量并建立哈希表](../../src/storage/sync/ResyncWorker.cc#L630)。表的键是指向本地 chunk ID 字节的 `string_view`，值引用向量中的元数据。逐条扫描 B 的记录，有本地匹配就比较并从表中移除，必要时追加写任务。没有本地匹配就追加删除任务。最后表中剩余的是 B 缺失的块。这也解释了为什么源码要在移动本地 chunk ID 之前从表中擦除对应项。

扫描期间两边的完整向量、哈希表和不断增长的操作列表可能同时存在。代码逐项清空不再使用的动态字符串，比较完后[显式释放表、两边向量及元数据许可](../../src/storage/sync/ResyncWorker.cc#L712)。此后分批先删再写，每批内并发，全部成功后才进入 [syncDone](../../src/storage/sync/ResyncWorker.cc#L780)。所谓全量交换只描述元数据，默认仍根据差异选择数据块。

打开 `enable_rdma_pull` 改变这一步的传输方式。[发送侧](../../src/storage/service/StorageOperator.cc#L2705)先序列化，检查未压缩字节数不超过双方允许的上限。请求接受压缩且服务端压缩等级非零时尝试 Zstd，只有变小才采用。[接收侧](../../src/storage/sync/ResyncWorker.cc#L568)完成 Pull，检查声明的解压大小、实际解压结果和反序列化结果。若回复直接携带元数据，取消预备的接收票据。压缩可能节省网络带宽，但接收端仍要恢复元数据向量，处理超大目标时也不能指望压缩绕过传输前的大小检查。

## 3. 分页协议如何表达“这一段确实扫完了”

[协议结构](../../src/fbs/storage/Common.h#L996)使用三种边界 `Start`、`ChunkId` 和 `End`。逻辑 ID 不含各端自己的引擎前缀。空 ID 本身可以是一个合法位置，所以需要独立的起止标记。页的含义是本次调用完整覆盖了半开区间 `[begin, coveredEnd)`。到达上界的标志必须和 `coveredEnd == upperBound` 一致。

顺序也有陷阱。[compareSyncChunkIds](../../src/fbs/storage/Common.h#L980)复现已提交键的存储顺序。空 ID 在前，首字节至少为 `0x80` 的有序编码按字节升序，其后是按字节取反排序的旧编码，共同前缀相同时短串在前。比如单字节 ID `80、81、02、01` 按这里的比较器已经排好。直接用原始字符串排序会让两端的分界判断失配。

[目标端 syncScan](../../src/storage/service/StorageOperator.cc#L2782)检查边界和非零的 `maxCommitted`，与 `syncStart` 共用准入信号量。它在读取前后各查一次链，核对目标 ID、带版本链 ID、公开状态和本地状态，随后还比较两次拿到的 `StorageTarget` 对象是否相同。一个目标在扫描时卸载重建，即使 target ID 没变，也不能交付这次结果。

[页校验函数](../../src/fbs/storage/Common.h#L1059)要求非空区间有进展、边界在请求范围内、条目严格递增、无重复且全部落在声明的区间内。一个没有条目但覆盖范围向前推进的页是有效的。相反，空页若永远返回相同起点，会使扫描停在原地。结构检查能排除这些明显错误，无法单凭有序性证明后端没有漏掉某条记录，因此还要查看引擎如何构造这一页。

### 已经持久化、尚未提交的记录放在哪里

[C++ 桥接](../../src/storage/store/ChunkEngine.cc#L189)把边界传给 Rust，返回时只投影 ID、更新版本、提交版本、链版本、块状态和校验值。写入中记录在这里表现为 `updateVer = n`、`commitVer = n - 1`、状态 `CLEAN`。仅看状态名称很容易误读，判断已提交需要看 `COMMIT` 和版本关系。

[Rust 取页](../../src/storage/chunk_engine/src/core/engine.rs#L1586)先持有该命名空间写入列表的分片保护，复制请求范围内的在写元数据，再建立并定位 RocksDB 迭代器，最后释放保护。即使命名空间当时没有在写条目，也要把保护留到迭代器建立。原因在于提交时先发布 RocksDB 批次，再从写入列表移除记录。若先获得旧的已提交视图，等写入列表已经清空才去读它，同一条新增记录可能在两边都看不见。

[引擎并发测试](../../src/storage/chunk_engine/src/core/engine.rs#L2406)用两个通道精确复现这个窗口。扫描建立迭代器后通知提交线程，提交线程发布 RocksDB 记录并通知扫描线程，此时从写入列表移除还受保护。扫描释放保护并等待提交完成，旧迭代器里仍没有已提交记录，实时写入列表也已经空了。之前复制的在写条目保证这页仍返回该键。下一次重新取页才看到已提交状态。

[已提交记录扫描](../../src/storage/chunk_engine/src/meta/meta_store.rs#L236)达到页大小后，用下一条已提交记录的 ID 作为排他上界，不消费该条的值。迭代器失效时还得检查 `status()`，否则磁盘错误会伪装成正常结束。[合并阶段](../../src/storage/chunk_engine/src/core/engine.rs#L1616)仅将落在本页范围内的写入中记录覆盖到同名已提交记录上，然后重新排序。中断的覆盖、待删除和仅存在于写入列表里的键都可能参与比较。页大小只约束已提交项，返回条数可以超过配置。

## 4. 手算稀疏后继的两层游标

用 [SparseDestinationRequiresSourceSubpagesAndTailCoverage](../../tests/storage/sync/TestPagedResync.cc#L223) 的数据。这里 ID 属于测试使用的旧编码，按数字降序出现。每页最多一个已提交项。源端 C 有 `9,8,7,6,4,3,2,1`，目标端 B 有 `10,8,5,2`。双方共有的 8、2 在 C 上链版本更新。

| B 给出的覆盖区间 | B 页中条目 | C 在该区间内依次取出的子页 | 产生的操作 |
|---|---|---|---|
| `[Start,8)` | 10 | 9 | 删除 10，补写 9 |
| `[8,5)` | 8 | 8、7、6，分三页 | 更新 8，补写 7 和 6 |
| `[5,2)` | 5 | 4、3，分两页 | 删除 5，补写 4 和 3 |
| `[2,End)` | 2 | 2、1，分两页 | 更新 2，补写 1 |

<a name="fig-22"></a>

**图 22　为什么目标端的一页要等源端的三页** · [图索引](README.md#按图阅读)

```text
Scan order     10   9     8   7   6     5   4   3     2   1   -->
             +---------+-------------+-------------+---------+
B  target    | 10   .  |  8   .   .  |  5   .   .  |  2   .  |
C  source    |  .   9  |  8   7   6  |  .   4   3  |  2   1  |
             +---------+-------------+-------------+---------+
B  cursor  Start       8             5             2        End
                       |             |
                       +-------------+    B: [8,5)
                       |  8 | 7 | 6  |    C: 3 subpages
                       +----+---+----+
C  cursor              8--->7-->6--->5
```

每个点表示该端缺少对应的键，竖线划出 B 声明覆盖的范围。把第二段放大，C 在修完 8 后仍需补写 7 和 6。只有最后一张子页也处理完，B 的游标才能推进到 5。

[外层循环](../../src/storage/sync/ResyncWorker.cc#L344)向 B 请求从 `begin` 到 End 的下一页。[内层循环](../../src/storage/sync/ResyncWorker.cc#L374)用 B 返回的 `coveredEnd` 限定 C 的查询范围。拿到 C 的一页后，只把 B 中小于该本地页排他上界的部分拿出来归并。每轮修完当前子页才推进 `localBegin`，整个远端范围结束后检查 B 的所有条目都被消费，才能推进外层游标。

为什么不取两边各一页直接做集合差？第二轮 B 只有 8，C 的第一小页也只有 8。若两边立即跳到 5，就漏掉 7 和 6。反过来，如果 B 某页比 C 稠密，把 C 第一小页以外的 B 条目当作多余块删除，也会误删。即使 B 一条已提交记录都没有，C 仍要走完到 End 的所有页。[仅有在写记录的目标测试](../../tests/storage/sync/TestPagedResync.cc#L455)还要求清除 B 遗留的三个未提交键。

## 5. 同一个键出现差异时，为什么有时跳过、有时下线

两端都有记录时使用共同的 [compareSyncChunks](../../src/storage/sync/ResyncWorker.cc#L83)。下表严格按代码顺序读，命中一行就不继续。把本次任务使用的路由链版本记作 V，块元数据里的链版本记录该块所属的写入历史，两者可以不同。

| 最先命中的条件 | 结果 | 对应的判断 |
|---|---|---|
| C 的块链版本高于 B | Write | 目标端还落在更早链版本 |
| B 更新版本与提交版本不同，或状态不为 COMMIT | Write | 优先处理目标端未完成更新 |
| C 的块链版本低于 B | C 已提交则 Fatal，否则 Skip | 源端仅有在写状态时不能直接判定已提交历史冲突 |
| 同链版本，C 的 updateVer 与 B 的 commitVer 不同 | C 已提交且块链版本不等于 V 时 Fatal，其余 Skip | 当前链仍可能在写，历史链的已提交分歧需要单独处理 |
| 上述都未命中，且选中了 HEAVY | Write | 即便校验值相同也重发完整数据 |
| 校验值不同 | 块链版本不等于 V 时 Fatal，否则 Skip | 同版本历史数据的校验冲突与当前链的并发写分开处理 |
| 其余 | Skip | 本次比较无须发送 |

`full_sync_level = HEAVY` 只在[选中的链](../../src/storage/sync/ResyncWorker.cc#L311)生效，链列表为空表示全部。它在若干版本判断之后、校验值判断之前生效，不能把它理解成无条件覆盖所有冲突。Fatal 分支在分页路径会[重查目标并请求强制下线后继](../../src/storage/sync/ResyncWorker.cc#L420)，本轮停止，不会继续发完成通知。正常跳过也只说明参与比较的字段满足分支条件，扫描没有重读每一块介质上的实际字节。

以[源端仍在写、后继已提交](../../tests/storage/sync/TestPagedResync.cc#L531)为例。C 的已提交记录为链 2、块版本 1，另有链 3、块版本 2 的在写记录。B 已提交链 3、块版本 2。若只读 C 的已提交值，会落入“源端已提交历史低于目标”的 Fatal 分支。写入列表覆盖以后，C 的 updateVer 和 B 的 commitVer 同为 2，链版本同为 3，校验也一致，就可以跳过。这个状态正好对应第 04 章中后继已提交、前驱还没收到回包的窗口。

## 6. 扫描只是制定计划，执行时重新看一眼

归并得到的 `pending` 只记录 chunk ID 和 WRITE 或 REMOVE。每个 [forward](../../src/storage/sync/ResyncWorker.cc#L811) 先占一个转发并发名额，再由 [forwardOnce](../../src/storage/sync/ResyncWorker.cc#L828) 获取源端同一把块锁，随后调用 [queryChunk](../../src/storage/store/ChunkEngine.h#L188) 重新查当前对象。这里和分页扫描读的元数据视图用途不同。

| 扫描时的计划 | 取得源端块锁前发生的前台操作 | 锁内重新判断 |
|---|---|---|
| C 没有 X，B 还有 X，计划 REMOVE | 前台重建 X 并完成复制 | 当前 X 存在且回收状态为 NORMAL，跳过删除，计入 `skip_remove_after_update` |
| C 有 Y，B 缺 Y，计划 WRITE | 前台已删除 Y | 元数据确实不存在，跳过旧写，计入 `skip_update_after_remove` |
| C 有 Z，B 缺 Z，计划 WRITE | 前台已覆盖 Z | 取最新大小，重新读完整镜像及其版本，未保存一份旧字节等待发送 |

元数据查询出现其他错误会直接失败。若后台先取得锁，前台需要等后台这次持锁操作结束，再通过正常复制把更新送到 B。由此也能看出，分页期间不会保留跨页统一的数据库快照。已经扫过的区间仍然能变化，后续变化需要前台复制覆盖。

[构造后台请求](../../src/storage/sync/ResyncWorker.cc#L860)时分配更新通道，设置内部 UID、`isSyncing` 和 `fromResyncWorker`，给 `updateVer` 初填 1。这个值很容易被误读成“所有同步写都是版本 1”。真正读完数据后，[转发层](../../src/storage/service/ReliableForwarding.cc#L372)要求实际长度覆盖整块，用读结果替换更新版本和校验值，后台写还把 `commitChainVer` 设成读到的历史链版本。发给哪个路由版本以及这块数据上次在哪个链版本提交，是两个独立信息。

### 同步期间前台覆盖为什么也要读整块

[needsSyncRead](../../src/storage/service/ReliableForwarding.cc#L269)依据后继状态和操作形状决定是否需要补读。删除和只读锁排除在外，局部写、截断、扩展以及进入这里前就标记同步的写会触发补读。前台更新有本次写准备出的 [commit 上下文](../../src/storage/service/ReliableForwarding.cc#L329)，可以直接借用该块对象。后台修复的上下文起初为空，元数据准备会重新查询。两者最终都能构造从偏移 0 开始的完整 WRITE。

[短覆盖测试](../../tests/storage/sync/TestPagedResync.cc#L385)有个比普通局部写更隐蔽的条件。旧块长 768 KiB 加 13 字节，前台写从偏移 0 覆盖 64 KiB，调用者把 `chunkSize` 也填成 64 KiB。按请求字段看好像是整块写，实际新版本仍要保留旧后缀。[转发前先看准备结果的真实长度](../../src/storage/service/ReliableForwarding.cc#L293)，必要时扩大工作范围，再判断是否补读。测试让尾端在后台修复介入前直接提供读取，逐字节验证整块，防止后续修复掩盖这一步的错误。

目标端[禁止把截断或扩展原样作为同步更新](../../src/storage/service/StorageOperator.cc#L1344)。[UpdateJob](../../src/storage/update/UpdateJob.h#L76) 和 [C++ 桥接](../../src/storage/store/ChunkEngine.cc#L408)把同步提交链版本交给引擎。Rust 要求[同步起点为零](../../src/storage/chunk_engine/src/core/engine.rs#L645)，[先检查链版本不能落后于已有元数据，再采用传入块版本](../../src/storage/chunk_engine/src/core/engine.rs#L712)。普通转发要求相邻更新版本的分支不适用于此处，否则一个缺了多个历史版本的目标无法直接补到当前镜像。

<a name="flow-22"></a>

### 两次整块转发都成功，为什么只有一次业务写

B 掉盘后，A、C 继续提供服务。B 重回链尾，缺少 64 KiB 的块 X，A、C 上的 X 已提交到版本 41。假设启用分页同步，恰在 C 列出差异之后，客户端从偏移 32 KiB 覆盖 4 KiB。假设同步期间路由稳定、没有其他写入与重试。图中间两列在同一台机器上，共用 C 的块锁。版本号指块版本。

**全景图 22　前台 4 KiB 覆盖与后台补写如何在源端交错** · [放大查看](figures/22.svg) · [全景索引](README.md#跨组件图解)

```text
                                ┌─────────── 同一台 Storage C ────────────┐
  客户端          链头 A              前台 update           ResyncWorker            目标 B        mgmtd
     │               │                     │                      │                    │            │
     ├◄──────────── ① 路由快照      SERVING [A, C]     SYNCING [B]      普通读只选 A、C ────────────┤
     │               │                     │                      ├──── syncScan ─────►┤            │
     │               │                     │                      ├◄───── 缺少 X ──────┤            │
     │               │                     │               记下 (X, WRITE)             │            │
     │               │                     │                      │                    │            │
     ├─ ② 写 4 KiB ─►┤                     │                      │                    │            │
     │          Persist v42                │                      │                    │            │
     │               ├──── 转发 4 KiB ────►┤                      │                    │            │
     │               │                  锁住 X               forwardOnce               │            │
     │               │                Persist v42            等同一把锁                │            │
     │               │               needsSyncRead                ┆                    │            │
     │               │              读出完整的新 X                ┆                    │            │
     │               │                     ├───── ③ WRITE v42，offset=0，64 KiB ──────►┤            │
     │               │                     │                      │                提交 v42         │
     │               │                     ├◄────────────── 版本与校验值 ──────────────┤            │
     │               │                Commit v42                  │                    │            │
     │               │                  释放 X                    │                    │            │
     │               ├◄─────── 确认 ───────┤                   取得 X                  │            │
     │          Commit v42                 │                      │                    │            │
     ├◄──── 成功 ────┤                     │                      │                    │            │
     │               │                     │                      │                    │            │
     │               │                     │               ④ queryChunk(X)             │            │
     │               │                     │             整块重读，得到 v42            │            │
     │               │                     │                      ├─── 64 KiB v42 ────►┤            │
     │               │                     │                      ├◄────── 确认 ───────┤            │
     │               │                     │              释放 X，继续扫描             │            │
     │               │                     │             全部成功，重查路由            │            │
     │               │                     │                      ├─── ⑤ syncDone ────►┤            │
     │               │                     │                      │                UPTODATE         │
     │               │                     │                      ├◄────── 确认 ───────┤            │
     │               │                     │                      │                    ├── 心跳 ───►┤
     │               │                     │                      │                    │        B 转服务
     ├◄──────────────── 客户端刷新到新路由    SERVING [A, C, B]    B 进入普通读候选 ────────────────┤
     │               │                     │                      │                    │            │
        ③ 这次完整写入 B 的镜像     X[0, 64 KiB)
             ┌───────────────────────────┬─────────┬─────────────────────────┐
             │       旧前缀 32 KiB       │新 4 KiB │      旧后缀 28 KiB      │
             └───────────────────────────┴─────────┴─────────────────────────┘
```

**① 有资格接收写，还没有资格分担读。** C 的 [TargetMap](../../src/storage/service/TargetMap.cc#L414) 把 B 登记为后继，并把本链加入同步列表。客户端挑选[普通读副本](../../src/client/storage/StorageClientImpl.cc#L157)时，在 B 处停止。C 的后台从 B 取得覆盖 X 的页，与本地结果归并，只把 [(X, WRITE)](../../src/storage/sync/ResyncWorker.cc#L408) 排进计划。此时没有为版本 41 保留数据副本。

**② 和 ③ 前台先拿锁。** C 在[锁内](../../src/storage/service/StorageOperator.cc#L1396)准备 42，完成 [Persist](../../src/storage/service/StorageOperator.cc#L1868) 后把磁盘调度许可交还，仍持有 X 的锁。若沿用 A 发来的 4 KiB 补丁，B 就缺了图底的前缀和后缀。C 从[本次写准备好的对象](../../src/storage/service/ReliableForwarding.cc#L337)读出完整 64 KiB，向 B [从零偏移重写](../../src/storage/service/ReliableForwarding.cc#L390)。B 提交后，C 核对版本和校验值再提交，最后轮到 A。客户端成功时，X 已经到达 B，其他块仍可能缺失。

**④ 旧计划仍可以再写一次。** [forwardOnce](../../src/storage/sync/ResyncWorker.cc#L833) 拿到锁后只重查 C 的 X。它没有再向 B 扫一次页，也没有再次调用 `compareSyncChunks`。X 仍存在，后台就按当前内容再发一份版本 42 的完整镜像。B 的[同步写分支](../../src/storage/chunk_engine/src/core/engine.rs#L720)按传入版本更新，因此同一版本出现两次并不意外。若换成后台先拿锁，则先发 41，再由前台送达 42。两种顺序都能让 B 得到相同后缀，关键在于每次读出和转发都受同一把锁保护。后台取得锁与 A 回包谁先发生，不影响这一结论。

**⑤ 用两类证据验算。** 两次成功的 C 到 B 转发都进入 [`storage.forward.syncing_bytes`](../../src/storage/service/ReliableForwarding.cc#L471)，本例合计 128 KiB，相当于用户修改量的 32 倍。这个值只计算该跳成功转发的长度，不含 A 到 C、协议头或设备内部写放大。它也不能证明 B 已恢复服务。还要确认 C [处理完整个范围并重新核对后继](../../src/storage/sync/ResyncWorker.cc#L449)，B 收到 `syncDone` 后本地转为 `UPTODATE`，再由 [mgmtd](../../src/mgmtd/service/updateChain.cc#L56) 根据心跳提升公开状态。

## 7. 控制并行度与失败时保留的资源

分页方式把阶段串在一起。先取一页远端范围，再取一个本地子页，归并后[分批并发转发并等待汇合](../../src/storage/sync/ResyncWorker.cc#L318)，全部成功才读下一子页。某笔失败时，同批其他协程可能已经完成，先前修好的页也不会因为本轮退出而回滚。下一轮从 Start 重新扫描，依据新状态判断哪些工作仍有必要。

| [默认选项](../../src/storage/sync/ResyncWorker.h#L29) | 实际约束 | 调整时先看什么 |
|---|---|---|
| `metadata_page_size = 1048576` | 单次扫描的已提交记录数 | 小页降低单页常驻量，也增加 RPC、迭代器初始化和重复扫描写入列表的次数 |
| `metadata_concurrency_limiter = 16` 的最大并发 | 共享键 0 上的元数据许可 | 全量路径在建好操作列表后释放。分页路径在整个远端范围及其子页修复期间持有 |
| `batch_size = 16` | 一次汇合前最多启动多少个修复协程 | 批内最慢任务会阻塞下一批和游标推进 |
| `batch_concurrency_limiter = 64` 的最大并发 | 每个修复块取一个名额，所有链共用 | 不应按 64 批乘以 16 块估算实际并发 |

分页的临时内存还受写入列表影响。[每次取页都会遍历本命名空间的写入列表](../../src/storage/chunk_engine/src/core/engine.rs#L1547)，可能临时复制与在写项数同阶的信息。若有 W 条在写项且要取 P 页，仅这部分检查就可能达到 P × W 次。减小页长时应同时观察写入列表规模和扫描 CPU 时间。

另一个容易忽略的资源是整张目标映射快照。[分页任务](../../src/storage/sync/ResyncWorker.cc#L284)保留必要的源存储对象和两端身份，释放初始 `TargetPtr`，在扫描和派发处再拿当前映射。一个批次仍可暂时持有旧快照。[双链测试](../../tests/storage/sync/TestPagedResync.cc#L682)在第一批卡住时离线另一条链的目标，到第二批仍阻塞时检查旧目标的弱引用已经过期。它验证长时间修复期间其他目标有机会重新加载。

## 8. 三层重试分别解决什么失败

1. **单次转发内的错误。** 后台调用 [forwardWithRetry](../../src/storage/service/ReliableForwarding.cc#L80) 时传入 `allowOutdatedChainVer=false`。路由版本不匹配会返回给上层。一般可重试转发错误可以在当前尝试内重试，源端块锁仍属于这次 `forwardOnce`。
2. **单块重新尝试。** [retryResyncChunk](../../src/storage/service/ReliableForwarding.cc#L43)专门处理拒绝、过期和后台限速。上一次尝试先释放源端块锁、通道和临时缓冲区，再等待路由变化或退避时间到达，检查本地存储对象、后继 ID 和公开状态后重新加锁尝试。首等待参数最多 100 ms，最大等待参数最多 1 秒，总预算仍来自转发配置。外层的逐块并发许可还在。访问拒绝会从内层返回，但不在这组瞬时错误里。
3. **整链重新调度。** [扫描入口](../../src/storage/service/StorageOperator.cc#L2789)等待许可后若请求已过期就失败，若已用时间至少等于剩余时间则返回 `kResourceBusy`。分页路径[处理这类错误](../../src/storage/sync/ResyncWorker.cc#L459)时设定 `retryWithoutDelay`，退出守卫不更新冷却时间。下一次仍要等调度循环重新发现这条链。普通失败通常受前述 30 秒条件限制。

兼容性回退也有明确边界。[初次远端请求](../../src/storage/sync/ResyncWorker.cc#L359)或[第一次本地查询](../../src/storage/sync/ResyncWorker.cc#L383)报告 `kInvalidMethodID`，才允许本轮回退到旧的 `syncStart` 流程。已经扫描过页面之后方法突然不可用、RPC 超时、页校验失败都不能当成结束，也不会被当作普通的不支持分页。

## 9. 如何从测试和指标判断恢复是否真的完成

[测试夹具](../../tests/storage/sync/TestPagedResync.cc#L33)用两个存储节点构造两副本，停止两套自动后台任务，再手工运行真正的同步协程。它把分页大小设为 1、批大小设为 2，便于制造边界。通过持久化后不提交来留下在写记录。先读夹具再看用例，可以避免把这些刻意放大的实验条件当成生产默认值。

```bash
cmake --build build/dev --target test_storage_sync -j 4
./build/dev/tests/test_storage_sync --gtest_filter='TestSyncScanProtocol.*:TestSyncStartSerde.*'
./build/dev/tests/test_storage_sync --gtest_filter='TestPagedResync.*:TestPagedResyncUidAdmission.*:TestFragmentedPagedResync.*:TestPagedResyncTwoChains.*'
```

第二组需要隔离的存储测试环境和相应网络、磁盘依赖。建议先读三种判断方法。

- [控制批间进度](../../tests/storage/sync/TestPagedResync.cc#L473)。同一子页共 4 写、3 删和 2 个无需操作的块。每批预先锁住一个源块，按顺序观察 `storage.syncing.remaining_chunks_count` 为 7、5、3、1、0。分页时它只代表当前子页，下一页可以重新升高，[失败退出时同样会清零](../../src/storage/sync/ResyncWorker.cc#L267)。不能将它直接换算成全链恢复百分比。
- [区分限流重试与普通超时](../../tests/storage/sync/TestPagedResync.cc#L255)。让两个修复争用目标端同一个 UID 的执行名额，持锁挡住已进入的请求，观察到 `uid_full` 再放锁，最后检查两笔都完成。[扫描超时用例](../../tests/storage/sync/TestPagedResync.cc#L628)则先把连接预热，避免连接建立耗尽短期限，再阻断扫描准入，确认本轮超时后目标仍为 ONLINE，恢复准入后重新扫描成功。
- [验证目标真实内容](../../tests/storage/sync/TestPagedResync.cc#L151)。在静止测试集上检查本地 UPTODATE、没有残留在写项、预期键数量正确、该删除的键确实不存在、每个保留键的更新版本等于提交版本。再让目标进入服务角色，强制从尾端逐字节读取。若只用默认读路由，成功可能来自一直健康的源副本。

线上追踪时按链 ID 和版本对齐[扫描、比较和派发指标](../../src/storage/sync/ResyncWorker.cc#L18)。远端页数不动而本地页数持续增加，可能正在处理稀疏目标的一个大区间。两边页数都不动且剩余修复数不降，继续看源端块锁、同步读、目标端准入和转发错误。最后把目标本地状态、管理端公开状态和实际读到的版本连起来，才能把“这次任务退出了”和“冗余已经恢复”分开。
