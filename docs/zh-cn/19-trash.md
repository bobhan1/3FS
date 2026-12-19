# 19 删除之后，怎样找回文件，空间何时归还

[返回导读](README.md)

假设有一棵占用 20 TiB 的旧检查点目录，操作者希望保留三小时的反悔机会。执行成功几秒钟后，训练脚本已经看不到它，存储监控却没动。这里要分别跟踪**原路径、回收站路径、inode 和底层 chunk**。其中任何一项消失，都不足以说明后面三项的状态。

## 1. 先确定走的是哪种删除

| 入口 | 前台发生的事 | 能否通过回收站找回 |
|---|---|---|
| 普通文件的 [FUSE unlink](../../src/fuse/AsyncFuse.cc#L2009) | 调用 Meta unlink，减少该文件的目录引用 | 没有自动生成回收站路径。别的硬链接可能仍然存在 |
| [hf3fs_cli rmtree](../../hf3fs_utils/cli.py#L130) 对回收站外路径指定 `--expire` | 将名字移进用户回收站的时间桶 | 条目仍在时可以请求移出 |
| [trash_cli](../../src/client/trash_cli/src/main.rs#L448) | 支持逐项把文件、目录、符号链接移入时间桶，输出 JSON | 看每一项实际返回的路径 |
| `hf3fs_cli rmtree` 对站内对象不带 `--expire`，或 cleaner 处理过期桶 | [请求递归删除](../../hf3fs_utils/cli.py#L171)，进入 Meta 的删除流程 | 删除提交后失去这条恢复路径 |

因此用户说“刚刚删了，快帮我恢复”，首先要拿到执行命令、原路径、具体用户、操作返回的回收站路径。后台还未删除 chunk 只能解释容量，不能自动恢复到原目录。移动成功也不产生独立的数据副本。其他硬链接或已经打开该文件的写者仍可能改变它的内容。

### 系统目录和用户目录由谁准备

[GcManager::initOrphanDirectories](../../src/meta/components/GcManager.cc#L168)在事务里创建或核验 `/trash` 和 `/trash/gc-orphans`，要求活的普通目录，设置 root 身份和不可变标志，并把后者权限设为 0700。只有提交后才发布这两个 inode ID。用户专属的 `/trash/alice` 需要单独准备。[Python Trash 构造函数](../../hf3fs_utils/trash.py#L70)会拒绝 root 用户、用户目录缺失或目录所有者不符等情况。

Rust 版的 [resolve_user](../../src/client/trash_cli/src/main.rs#L235) 从用户回收站目录的属主和属组取得实际 UID、GID，任一为 0 都拒绝。真实操作在[切换身份](../../src/client/trash_cli/src/main.rs#L265)后创建或打开时间桶。服务化使用时应按[工具部署说明](../../src/client/trash_cli/README.md)限定有特权的调用方和可选用户目录，并核对 FUSE 挂载是否允许目标用户访问。仅验证容器内有没有同名用户并不能判断这次移动会使用的身份。

## 2. 请求保留三小时，桶名为什么不同

两种工具都把一段时间内的条目聚到一个目录里。清理器从目录名解析出开始和结束时间，时间格式为 UTC+8 的 `YYYYMMDD_HHMM`。一次清理可以递归移除整个桶，避免给每个文件单独设置并扫描过期记录。

设执行时间是 2026 年 12 月 19 日 14:37:20，要求保留三小时。两种工具按自己的规则计算。

| 工具 | 桶开始时间 | 桶结束时间 | 生成的目录名 |
|---|---|---|---|
| `hf3fs_cli rmtree --expire 3h` | 14:30 | 18:00 | `3h-20261219_1430-20261219_1800` |
| `trash_cli --expire-seconds 10800` | 14:30 | 17:40 | `3h-20261219_1430-20261219_1740` |

[Python 版](../../hf3fs_utils/trash.py#L42) 从固定基准时间起按时间片向下取整，结束时间等于开始时间加保留时长再加一个时间片。`1h` 用 10 分钟片，`3h` 和 `8h` 用 30 分钟片，`1d` 用 1 小时片，`3d` 和 `7d` 用一天片。三小时的例子里，实际到桶结束尚有 3 小时 22 分 40 秒。

[Rust 版](../../src/client/trash_cli/src/main.rs#L190) 统一向下取整到 10 分钟，加指定秒数和 600 秒，再按分钟格式化。支持区间是 [3600 到 2592000 秒](../../src/client/trash_cli/src/main.rs#L23)。这里有个精度边界。若在 14:39:59 传 3659 秒，计算得 15:40:59，桶名只保存 15:40，到这个时间点仅剩 3601 秒。这个例子由格式化逻辑推算，实际清理还受扫描周期影响。要求至少保留指定秒数的任务可先向上取整到整分钟，再核对生成的结束时间。

[清理器的判断](../../src/client/trash_cleaner/src/main.rs#L218)要求目录名能拆成三段，后两段能解析，开始时间不晚于结束时间，且当前时间严格晚于结束时间。前段标签可以自定义。把标签写成 `7d` 不会覆盖最后一段时间，文件内容最近被写过也不会自动续期。

## 3. 从命令到 Meta 的一笔移动

以 Rust 工具为例。[execute](../../src/client/trash_cli/src/main.rs#L488) 先检查所有路径格式、计算桶名、解析用户身份。若有 `--debug`，到这里便生成结果。此时尚未打开每个源父目录，也没有完成实际权限、同设备、目标重名检查。一次预览成功只能说明输入通过了前半段。

实际执行的 [move_one_to_trash](../../src/client/trash_cli/src/main.rs#L375) 打开源父目录，比较设备号，以 `AT_SYMLINK_NOFOLLOW` 检查最后一个名字。即使输入是 `link/`，最后一段指向目录的符号链接也只移动链接本身。工具先试原名，重名时尝试带微秒后缀的名字，截断时还要避开 UTF-8 字符中间位置。

接下来的关键调用可以按这条链查找。

```text
trash_cli 或 hf3fs_utils.Trash.move_to_trash
  → HF3FS_IOC_MOVE(源父 inode, 源名, 目标父 inode, 目标名, moveToTrash=true)
  → AsyncFuse 调用 metaClient->rename
  → RenameOp 校验权限、目录关系和请求身份
  → 提交名字和相关 inode 的修改
```

[FUSE 的 ioctl 分支](../../src/fuse/AsyncFuse.cc#L3824) 会把标志传给 Meta。[普通 rename 分支](../../src/fuse/AsyncFuse.cc#L2224)传入 false。对从站外移进回收站的目录，[checkLoop](../../src/meta/store/ops/Rename.cc#L73) 会沿目标祖先排除环、已删除目录等情况，并要求显式移入回收站。判断依赖文件系统根下的 `trash` 目录，任意子目录恰好取名 trash 不会得到同等语义。目录从站内移到站内又是另一条分支。[测试](../../tests/meta/store/ops/TestRename.cc#L731)还覆盖了 root 也需要显式标志的场景。

这里有两个容易过度推断的地方。

- [调用条件](../../src/meta/store/ops/Rename.cc#L395)把这套祖先检查用于目录移动，不能外推给每个普通文件或符号链接。[目标已存在](../../src/meta/store/ops/Rename.cc#L297)对移入回收站且目标是普通文件有专门拒绝逻辑。Rust 客户端也会预查同名目标，但预查与随后 ioctl 之间有时间间隔，不能把所有类型的移动都当成原子的 `RENAME_NOREPLACE`。
- [递归权限预查](../../src/meta/store/DirEntry.h#L161) 使用队列和分页快照读取，`limit` 在取页前递减。每次请求的页大小由调用方传入 128，[配置样例](../../configs/meta_main.toml#L569) 中 `recursive_remove_perm_check = 1024`。这个数没有表达“只检查前 1024 个文件”，也无法保证预查遍历完整棵大树。后台仍要处理后来发现的受保护子项。

一次请求的重复提交与两个同名任务也不同。前者有有效 UUID 时，[needIdempotent](../../src/meta/store/ops/Rename.cc#L63) 对移入回收站记录幂等结果。后者各有自己的请求身份，可能得到不同后缀。Rust 的[逐项执行循环](../../src/client/trash_cli/src/main.rs#L576)遇到一项失败会继续，顶层状态仍可为 ok，退出码仍可为 0。Python 版多路径循环则会在异常处退出，先前已成功的移动继续生效。批量工具应保存每一项实际结果，失败后先核对源和目的，避免整批盲目重放。

## 4. 可逆实验与恢复竞争

以下操作只在专用测试挂载点执行，使用有普通读写权限的非 root 用户。假设管理员已准备好用户回收站，同时存在测试用户可写的 `work` 目录。例子先预览，再实际移动新建的测试目录，最后移出。使用 [HF3FS_CLI_MOUNTPOINT](../../hf3fs_utils/cli.py#L10) 指明挂载点，避免自动探测路径层数的限制。

```bash
set -eu
export HF3FS_CLI_MOUNTPOINT=/path/to/test-mount
mountpoint=$HF3FS_CLI_MOUNTPOINT
user=$(id -un)
work=$(mktemp -d "$mountpoint/work/recycle.XXXXXXXX")
mkdir "$work/checkpoint"
printf 'step 42\n' > "$work/checkpoint/manifest"
before=$(stat -c '%i' "$work/checkpoint")
trash_cli --trash-root "$mountpoint/trash" --user "$user" \
  --expire-seconds 10800 --path "$work/checkpoint" --debug
hf3fs_cli rmtree --expire 3h "$work/checkpoint"
```

确认后取 Python 命令实际打印的 `Trash path`。下段用终端读入这个完整路径，不要填上面预览的 Rust 目标。

```bash
printf '粘贴刚才返回的 Trash path 并回车\n'
IFS= read -r saved
test ! -e "$work/checkpoint"
test "$(stat -c '%i' "$saved")" = "$before"
hf3fs_cli mv "$saved" "$work/restored"
test "$(stat -c '%i' "$work/restored")" = "$before"
cat "$work/restored/manifest"
```

预期是目录 inode 保持不变，内容仍为 `step 42`。[mv](../../hf3fs_utils/cli.py#L56) 看到已存在的目标目录会再拼接源文件名，已存在的普通文件会被拒绝。底层 [FileSystem.rename](../../hf3fs_utils/fs.py#L128) 还会检查最终目标不存在、设备号及源类型。这里明确拒绝符号链接作为源。因此上面实验只覆盖普通目录，不能从“移动到站内支持链接”推导出“同一条 Python 恢复命令也支持链接”。恢复到原位置前先确认没有新任务占用该名字，优先恢复到独立路径核对。

<a name="fig-19"></a>

**图 19　回收站路径还能否用来恢复目录** · [图索引](README.md#按图阅读)

```text
       restore                              cleaner
          |                                    |
   rename B/ckpt out                    now > end of B
          |                                    |
          +----------- first commit -----------+
          |                                    |
          v                                    v
   rename succeeds                    remove B recursively
   ckpt now outside B                 B.nlink = 0
          |                                    |
          v                                    v
   GC of B excludes ckpt              restore -> kNotFound
                                      GC walks the subtree
                                               |
                                               v
                                      unlink regular file
                                          /           \
                                   nlink > 0       nlink = 0
                                   keep inode     try reclaim
```

左、右两列是两种可能的提交顺序。B 是时间桶，`ckpt` 是桶内待恢复的目录。右下方的 `nlink` 取自子树里某个普通文件，其他路径仍可能引用它。即使链接数归零，写会话也可能让回收推迟。

**恢复恰好遇到过期清理会怎样？** 设待恢复目录直接挂在桶 B 下。恢复要读 B 的状态并将名字移出。若移出先提交，后续清理 B 时已没有这个名字。若清理先把 B 的最后一个名字删除，[RenameOp::checkPermission](../../src/meta/store/ops/Rename.cc#L149) 对已删除的直接父目录会返回找不到。并发读写冲突还可能触发重新解析。能列出来的旧路径没有预留恢复权，越接近桶结束时刻越不能依赖一次先前的列表。

## 5. 清理服务做完了什么

[scan_trash](../../src/client/trash_cleaner/src/main.rs#L382) 要求根目录属主和属组都是 0，遍历一级目录时不跟随符号链接，跳过所有者或组为 0 的条目。因此受保护的 gc-orphans 不属于普通清理对象。处理用户回收站时切换到对应身份，无法识别的桶和无法删除的条目会留下相应日志。

[remove_item](../../src/client/trash_cleaner/src/main.rs#L252) 再次检查过期和用户身份，尽力枚举桶内直接子项生成 `op=list` 事件，再对用户目录下的桶名发出 `recursive=true` 的 [HF3FS_IOC_REMOVE](../../src/client/trash_cleaner/src/main.rs#L325)，单独记录 `op=remove` 和 errno。列举失败也可能继续提交删除请求。两次事件之间其他请求可以改动目录，清单只能说明当时看到了什么。服务的 [interval](../../src/client/trash_cleaner/src/main.rs#L688) 为 0 表示扫描一次就退出，这一遍会真实清理过期条目。

[Meta Remove](../../src/meta/store/ops/Remove.cc#L171) 可在前台直接删掉普通空目录。非空目录需要递归标志与权限，随后把原路径等信息交给 [GcManager::removeEntry](../../src/meta/components/GcManager.cc#L335)。同一事务对目录项与 inode 增加读冲突，减少链接数，移除目录项，并在需要时持久化 [GC 入口记录](../../src/meta/components/GcQueues.cc#L524)。清理器成功返回时，名字已经移除，20 TiB 的子树可能还没开始遍历。Blob 目录有额外的存储数据和延迟清扫逻辑，不能按元数据枚举为空直接删除。

## 6. 大目录怎样并行删，又怎样在中断后继续

[GcDirectoryTask](../../src/meta/components/GcDirectoryTask.cc#L23) 将多个待回收根按序处理。持久进度体现在剩余树和队列记录中。内存里的栈帮助定位下一批工作，进程重启后可以从剩下的名字重新遍历。[任务入口](../../src/meta/components/GcDirectoryTask.cc#L309)拿到基础并发许可后开始，满足条件时可借用空闲并发处理分出去的工作。

设一层目录有名字 a 到 z，原任务完成到 m 后，把其余范围交给另一执行单元。按 [donate](../../src/meta/components/GcDirectoryTask.cc#L480) 的划分方式，接收方处理下界之后的名字及子树，不负责删除这层目录本身。原拥有者等分出去的任务都完成，并完整确认目录为空后才能删除目录。这样独立单元不会同时争抢同一个父目录的最终删除权。

[removeEmptyDirectory](../../src/meta/components/GcDirectoryTask.cc#L1075) 会对目录项前缀加入读冲突范围，以发现清空检查之后的插入。处理任务根时还要重新读任务键，确认任务仍在本节点且首个根匹配，再一并移除 inode 和关联记录。若任务已经迁走，旧执行者不能依据内存里的副本把任务重新写回来。可用[部分批次后重试](../../tests/meta/components/TestGcDirectoryBatch.cc#L865)和[并行后丢失根删除响应](../../tests/meta/components/TestGcDirectoryBatch.cc#L1725)逐步检查。

[GC 样例](../../configs/meta_main.toml#L658)中目录并发为 4，目录项批大小为 256，拆分阈值为 16384，配额为 100000。它们分别影响可并行工作量、单次事务工作量、何时值得拆分、长任务何时让出机会。[yieldAtQuota](../../src/meta/components/GcDirectoryTask.cc#L402) 在配额边界检查竞争和续跑条件。只增加目录并发，对单个未达到拆分条件的小树帮助有限。

### 不能安全删除的条目去哪里

[moveToOrphanIfNeeded](../../src/meta/components/GcManager.cc#L70) 会检查不可变标志和递归权限等条件。某些缺少递归权限但实际为空的普通目录仍能清掉，需要保留的条目则移到系统孤儿目录，用 inode ID 和随机 UUID 组成名字。目录还要同步修改自身记录的父目录和名字。

[GCOrphan 事件](../../src/meta/components/GcManager.cc#L98) 在事务提交前记录，阶段明确为 `attempt`。提交结果未知引起重试时可能有多条日志。排查时要按 inode、源父目录、源名、目标名和原路径关联，最后读取目标元数据确认。用户回收站保留期结束后，没有约定把正常删除的数据保存在孤儿目录中。

## 7. 最后的文件和 chunk

对照 [unlinkLeaf](../../src/meta/components/GcDirectoryTask.cc#L1054) 可以看到一个关键区别。递归任务里的普通文件失去最后一个链接后，可以直接在当前事务尝试 `reclaim`。若另一个目录还有硬链接，就只更新 inode。符号链接没有待回收的文件数据。忙碌的普通文件留下已脱链 inode 和重试记录。不能把“每个子文件再等一次普通文件入口延迟”加进整棵目录的耗时估算。

单独 unlink 的普通文件则从 EntryFile 开始。入口延迟结合[空间策略](../../src/meta/components/GcManager.cc#L421)和会话条件。例如按[配置阶梯](../../configs/meta_main.toml#L697)，完整空间样本中最大使用率达 96% 时，目录基础等待缩短至 1 分钟。但[目录准入下限](../../src/meta/components/GcManager.cc#L466)取会话快照最大年龄 2 分钟加 30 秒宽限，实际至少为 2 分 30 秒。普通文件的内存会话模式还要根据[扫描开始时间计算截止点](../../src/meta/components/GcQueues.cc#L645)。启用读会话后，普通待处理文件还受最短等待约束。[持有中的文件延后重试，拿不到答案的记录原地保留](../../src/meta/components/GcQueues.cc#L738)。递归叶子首次直接回收与写会话忙碌进入 Retry 后再检查是不同路径，参见[专门的交错测试](../../tests/meta/components/TestGcQueues.cc#L3908)。

[reclaim](../../src/meta/components/GcQueues.cc#L610) 检查文件类型、链接数、不可变标志、布局和写会话。通过后删除 inode，用 `GcFile` 保留后续需要的描述。到 [files](../../src/meta/components/GcQueues.cc#L1066) 真正请求 Storage 删除 chunk 时，inode 已经不存在。小文件批次内可以开并发窗口，其他批次内按一个文件的窗口推进。正常完成一批时，只有失败文件进入重试。停机中断时保留原批次，重启后依赖 chunk 删除的幂等性。

## 8. 从症状找到对应测试

| 观察 | 先核对的证据 | 可读的测试 |
|---|---|---|
| 命令退出成功，原路径仍在 | 是否预览、每一项的 status、执行身份与返回的实际路径 | [权限失败与预览](../../tests/fuse/test_trash_cli.py#L96) |
| 过期桶仍在 | UTC+8 结束字段、扫描间隔、目录类型和归属、remove 的 errno | [有效桶与异常桶](../../tests/fuse/test_trash.sh#L90) |
| 大树删到一半就停了 | 任务配额、执行队列、权限保护、是否仍有其他硬链接 | [树外硬链接](../../tests/meta/components/TestGcDirectoryBatch.cc#L2144) |
| inode 已删，空间下降很慢 | [gc_files_enqueued、gc_files_completed、gc_queue_head_age_ms](../../src/meta/components/GcQueues.cc#L28) 及具体失败文件 | [只重试失败文件](../../tests/meta/components/TestGcQueues.cc#L2040)、[队列收尾失败](../../tests/meta/components/TestGcQueues.cc#L2108) |

无需挂载时可以先在已准备 Rust 依赖的仓库运行 `cargo test -p trash_cli`，核对桶名、路径和重名后缀。[FUSE 集成测试入口](../../tests/fuse/run.sh#L727) 的 meta 部分还会创建多用户目录、改权限并执行真实删除，只应在隔离测试挂载上使用。需要进一步分析事务重放、读会话及双布局文件时，可继续读[元数据事务](02-metadata.md)、[缓存目录](18-meta-cache.md)和[文件迁移](14-migration.md)。
