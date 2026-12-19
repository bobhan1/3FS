# 14 文件布局迁移，怎样切换主布局并保护并发访问

[返回导读](README.md) · [对照目录删除的回收路径](19-trash.md)

假设一个数据集从小文件逐渐演变为大文件，希望把已有文件从旧链表搬到新链表，顺便将 chunk 从 512 KiB 调成 2 MiB。修改父目录的布局只能影响后续创建，已有 inode 仍按自己的布局寻址。vnext 提供普通文件的双布局迁移路径。**迁移期间保留旧布局供读取，并限制新的可写打开。** 这适合研究停止写入后的数据搬迁。源码没有给出同一文件持续双写、自动追增量并无缝切换的保证。

## 先找对执行入口

[admin_cli 注册的 migrate-files](../../src/client/cli/admin/registerAdminCommands.cc#L193) 在调用进程内构造 [JobExecutor](../../src/client/cli/admin/MigrateFiles.cc#L115)，提交每个路径的任务，驱动事件循环并等待工作任务。另有独立的 [migration_main](../../src/migration/main.cpp#L5)，但其 [MigrationService 的 enqueue 和 list](../../src/migration/service/Service.cc#L13) 当前都返回 `kNotImplemented`。仅启动服务通过不了一次真实的数据迁移验收。

有三份进度值得分别保存。

| 位置 | 记录什么 | 重启后能回答的问题 |
| --- | --- | --- |
| [JobStore 与 FileStore](../../src/migration/worker/JobExecutor.cc#L42) | SQL 中的 job、路径游标、inode、每文件步骤和计数，仓库附有 [SQLite 示例](../../src/migration/migration.toml) | 执行器上次走到哪里 |
| [Meta 的文件 inode](../../src/meta/store/ops/StartMigration.cc#L56) | layout、secondaryLayout、secondaryLayoutStatus | 当前客户端应该用哪套映射 |
| [Storage 中的 chunk](../../src/migration/worker/Task.cc#L45) | 按 inode 和布局版本列出的 chunk 元数据及其数据 | 目标是否完整，旧布局的数据是否仍存在 |

一个 job 会启动 [CopyTask 和 CleanupTask](../../src/migration/worker/JobExecutor.cc#L161)，两者可重叠。只有 SQL 写进度、Meta 改布局、Storage 写数据这三个步骤各自的结果，找不到把三者合成单个事务的机制。排障时应记录 job ID、inode ID、两套布局版本和链表版本，仅凭路径无法区分改名或同名重建。

## 以一个 inode 为单位切换

设旧布局为 A，版本 7，目标布局 B，版本 8。状态描述的是 secondaryLayout 在当前阶段的角色。

| 事务成功后 | 主布局 | 第二布局 | 主要约束 |
| --- | --- | --- | --- |
| 起始 INVALID | A | 无 | 此时可以发起迁移 |
| [startMigration](../../src/meta/store/ops/StartMigration.cc#L22) 后 MIGRATING | A | B，复制目标 | 现有写会话必须清空，常规可写 open 被拒绝 |
| [completeMigration](../../src/meta/store/ops/CompleteMigration.cc#L36) 后 STALE | B | A，旧数据 | 可写 open 的迁移限制解除。此时不能开始下一次迁移 |
| [removeSecondLayout](../../src/meta/store/ops/RemoveSecondLayout.cc#L34) 后 INVALID | B | 无 | 第二布局信息从 inode 清除，旧块是否释放还要查 Storage |

开始时检查文件仍有名字、是普通文件、调用者具备写权限、布局能力匹配且没有 lazy EOF。若涉及渐进条带，**写入第二布局时就已跨过格式升级边界**，即使尚未切换也不能假定可以降级。目标版本由旧版本加一再对 `int16_t` 最大值取模。即使两套布局恰好用了同一条链，同一序号的 [ChunkId](../../src/fbs/meta/Schema.cc#L62) 仍通过布局版本区分。切换时交换两份布局，原本开启动态条带的文件还会把 dynStripe 调到新布局全宽，使后续查长覆盖新布局可能写入的范围。

### 同时发生写打开时谁赢

设迁移事务 M 读到“没有写会话”，另一事务 W 同时开始可写打开。

- 若 W 先提交，[FileSession::checkExists](../../src/meta/store/FileSession.cc#L174) 在查空时已把会话前缀加入 M 的读冲突范围。W 插入会话后，M 无法沿用原判断，重试时能发现该写者。
- 若 M 先提交，[storeForOpen](../../src/meta/store/FileSession.cc#L230) 给 W 声明了对 inode 的读冲突，旧事务不能绕过状态变化。重读后，[普通 open](../../src/meta/store/ops/Open.cc#L165) 和 [批量 create 打开已有文件](../../src/meta/store/ops/BatchOperation.cc#L1134) 都会拒绝 MIGRATING 下的可写请求。只读请求仍要通过常规权限等检查。

这个推演依赖会话登记。[allow_sessionless_write_open](../../src/meta/base/Config.h#L277) 默认允许无会话写打开，先前已打开的此类写者不会被 M 扫到。应用必须先停写并排空旧写句柄，尤其要确认没有无会话写者。选择较早的 cutoffTime 只能筛选文件，不能证明写者都退出了。

## 数据移动的主角是目标 Storage

[CopyTask::run](../../src/migration/worker/CopyTask.cc#L238) 递归走目录，选择 `mtime < cutoffTime` 且 `length >= cutoffSize` 的普通文件。注意大小相等也会被选中。[JobReq](../../src/fbs/migration/SerdeService.h#L40) 默认文件并发为 64，[执行器](../../src/migration/worker/JobExecutor.h#L23) 还分别控制线程数与运行中 job 数。三者都不能直接解释成并行 RPC 数。

以连续写满前两块、第三块只写 256 KiB 的 1.25 MiB 文件为例。为让这个例子进入任务，须把 [CLI 默认的 2 MiB 筛选阈值](../../src/client/cli/admin/MigrateFiles.cc#L45) 调小。目标 chunk 大小假设为 1 MiB。

```text
源 A0 512 KiB ─┐
               ├─ CopyIO 0 ─→ B0 1024 KiB
源 A1 512 KiB ─┘
源 A2 256 KiB ─── CopyIO 1 ─→ B1  256 KiB
```

1. [CopyTask::copy](../../src/migration/worker/CopyTask.cc#L42) 列出源块，按源和目标各自的剩余空间切出片段，每个目标块创建一条 CopyIO。每个 SourceChunk 携带源链、块 ID、预期版本、偏移和长度。执行器保存的是复制计划，数据本体由存储端取回。
2. [StorageOperator::doCopy](../../src/storage/service/StorageOperator.cc#L3175) 检查片段总长度，在目标上转成从零偏移开始的 WRITE，进入 reliableUpdate。[RemoteChunkReader](../../src/storage/service/RemoteChunkReader.cc#L68) 将目标缓冲切成子区间，向源端发起带校验的批量读。它比较读取返回的 commitVer 与计划里的版本，缺块按版本 0 处理，匹配后短读区域才补零。源端限流会尽快向上返回，让发起者在目标释放块锁后退避。
3. [执行器再次列出目标](../../src/migration/worker/CopyTask.cc#L134)，核对目标块数与计划数量，再对比按块顺序和长度[组合的校验值](../../src/migration/worker/Task.cc#L87)。校验通过才调用 completeMigration。Meta 的切换事务检查状态和布局存在性，实际复制验证由执行器完成。

对 1 TiB 的稠密文件，512 KiB 源块约 209.7 万个，2 MiB 目标块约 52.4 万个。[listChunks](../../src/migration/worker/Task.cc#L45) 会物化元数据映射，复制计划也为整个文件构造向量。即使数据流不经执行器，迁移超大文件仍应观察执行器内存、列块成本、源链读流量、目标写放大和正常业务尾延迟。

## 切换、重试和清理分别能保证什么

<a name="fig-14"></a>

**图 14　复制数据和切换主布局发生在不同位置** · [图索引](README.md#按图阅读)

```text
  inode            startMigration      completeMigration    removeSecondLayout
                        |                      |                     |
  primary    A7 --------+-------- A7 ----------+-------- B8 ---------+-- B8
  secondary  none ------+-------- B8 ----------+-------- A7 ---------+-- none
                        |                      |                     |
  Storage               |   source A7          |                     |
                        |       |              |                     |
                        |       v  copy        |                     |
                        |   target B8          |                     |
                        |                      |                     |
                     MIGRATING               STALE                INVALID
```

从中间的 `completeMigration` 竖线看，B8 在复制时就存在，到这次 Meta 事务提交才成为主布局。复制由目标端拉取。最后一列只说明 inode 已不再记录 A7，盘上旧块是否腾空需要另找证据。

**复制中断。** [CopyTask](../../src/migration/worker/CopyTask.cc#L223) 会查询 Pending、Copying、CopyFailed。再次调用 startMigration 出错时，代码仍会 [stat 检查实际状态](../../src/migration/worker/CopyTask.cc#L12)，见到 MIGRATING 就沿用现有第二布局，见到 STALE 则跳过复制。这里没有逐个目标块的持久化断点，也没有比较所有作业参数。应先核对现存布局是否正是预期目标，避免重叠任务操作同一 inode。停止任务也不会自动把 MIGRATING 还原为 INVALID。

**读者拿着旧布局。** 已有句柄可能继续尝试 A。[FUSE](../../src/fuse/AsyncFuse.cc#L2544) 和 [USRBIO](../../src/fuse/IoRing.cc#L287) 的一个补救分支要求发现缺块、设置了 `migration_layout_timeout` 且布局快照足够旧，才重新 stat 并在布局变化时重试。[该参数默认未设置](../../src/fuse/FuseConfig.h#L119)。原生 FS 开启 fillZero 后，[发现缺块且布局已变](../../src/client/fs/Client.cc#L417) 会报错，需 sync 或重开。旧块仍能读到时，不会触发这个缺块分支。切换后若很快恢复写入，旧句柄可能继续读到旧数据，清理阶段的两套校验也可能不再一致。

**清理结束。** [CleanupTask](../../src/migration/worker/CleanupTask.cc#L92) 等待已复制记录超过 transitionSecs，默认 3600 秒。这个时间基于记录更新时间，没有逐个等待读者确认。[clean](../../src/migration/worker/CleanupTask.cc#L7) 比较两套布局的校验后调 removeSecondLayout。[MetaClient](../../src/client/meta/MetaClientImpl.cc#L1865) 发送该 RPC，Meta 清除第二布局字段。沿这条成功返回路径没有看到删除旧 chunk 的 Storage 调用。因此不能把 Cleaned 计数当作已释放容量。另一路 [文件删除 GC](../../src/meta/components/FileHelper.cc#L256) 能遍历仍记录在待回收文件上的两个布局，不能据此证明已经解除关联的旧块也会清除。

还有两个可直接验证的边界。清理查询包含 CleanFailed，但后续只挑 Copied 入队，不能假定失败项会自动恢复。[doneCopy 与 doneClean](../../src/fbs/migration/SerdeService.h#L75) 把相应失败数计入完成条件，启用 continueOnErr 时应逐文件核对结果。以上是源码中的分支行为，尚未通过真实集群故障注入验证。

## 用测试区分已覆盖和待补的行为

在已配置测试的独立构建环境中运行，FDB 用例需要专用测试库，Storage 参数化用例还需满足相应后端依赖。

```bash
cmake --build build/dev --target test_meta test_storage_client -j 4
./build/dev/tests/test_meta --gtest_filter='TestMigration/*.Migration:TestBatchCreateReplay/*.MigrationWriteChecksAgreeAcrossCreatePaths:TestProgressiveLayout.MigrationRequiresSecondaryLayoutCapability'
./build/dev/tests/test_storage_client --gtest_filter='StorageSubsystem/TestStorageClientInterface.BatchCopy/*'
```

[元数据状态测试](../../tests/meta/store/ops/TestMigration.cc#L33) 使用空文件，[并发访问规则测试](../../tests/meta/store/ops/TestBatchCreateReplay.cc#L337) 验证不同 create 路径在切换前后的判断。[BatchCopy 测试](../../tests/storage/client/TestStorageClientInterface.cc#L2338) 验证补零和版本变化，还演示整批调用成功时部分 IO 仍可出错。它显式跳过 Blob 后端，对应 [Blob 的 batchCopy](../../src/client/storage/blob/StorageClientBlobImpl.h#L836) 仍返回未实现。

进一步验收应在隔离环境用可丢弃的稠密、稀疏和非整块文件分别测试。保存原始字节、逻辑长度和两套布局的 chunk 清单，分别在复制中途、切换后未更新 SQL、清理后检查。特别要对照稀疏文件补零后的完整内容与聚合校验结果，并独立确认旧版本 chunk 的存量。只有这些证据才能回答“读到的数据是否一致”和“空间是否回收”两个问题。
