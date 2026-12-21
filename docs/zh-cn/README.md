# 3FS vnext 中文源码导读

从一个实际问题开始。训练进程已经把每个分片都写完了，另一台机器为什么还可能读到旧长度？如果存储节点刚好掉线，客户端应当重新查文件名、刷新链路由，还是对同一个操作重试？把这两个问题追到底，就能看清 3FS 如何在目录事务、并行 I/O 和故障恢复之间划分责任。

本导读基于 [deepseek-ai/3FS 的 vnext 快照 1ef19c8](https://github.com/deepseek-ai/3FS/tree/1ef19c8e60e3f6f5efdaa95c640c5ca7969bfc03)，与 [main 快照 e23f2af](https://github.com/deepseek-ai/3FS/tree/e23f2af4a0c39a4270888737a35a7327a5e59a5d) 对照。建议打开 [仓库随附论文](../3fs_paper.pdf) 和 [架构图](../images/3fs_architecture.png)，边读边在源码链接处核对。文中的行号对应上述 vnext 快照。

全书分成 35 篇。第一次阅读可以从 [一份 512 GiB 检查点的发布](01-architecture.md) 开始，已有分布式存储经验则可以直接试 [综合案例](35-casebook.md)。建议先看[跨组件图解](#跨组件图解)，再用[局部图索引](#按图阅读)查具体的状态变化和数据布局。每篇顶部都能返回这里。

先看两台机器如何分别写入和读取同一份检查点。文件数据直接往返于挂载进程与 Storage 之间，文件名、长度和副本位置则由不同的服务维护。下面的图展开了挂载进程与存储节点的内部结构，[沿六步读源码](01-architecture.md#flow-01)可以看到中间副本掉线后哪些信息需要重查。

![训练和评测机器经两个独立挂载客户端访问同一副本链](figures/01.svg)

## 跨组件图解

八张大图用同一套方式读。先找到请求从哪个进程发出，沿箭头看接收方从哪里取状态，再折回去找调用方能据以继续的那次确认。图内的步骤编号表示阅读顺序，具体能否并发要看图下的推演。点题目可跳到正文，点「大图」能打开固定排版的 SVG，方便放大查看。

| 顺着哪条路径读 | 在图上找什么 | 放大 |
| --- | --- | --- |
| [01 训练机写，评测机读](01-architecture.md#flow-01) | 两个挂载进程、Meta、mgmtd、FDB、三个 Storage 和各自的本地引擎。中间副本离线时，哪一层需要重新寻址？ | [大图](figures/01.svg) |
| [33 从 Python 写环到检查点发布](33-usrbio.md#flow-33) | SQE 被取走、CQE 可回收、长度已同步、整轮可读取，这四件事分别由谁确认？ | [大图](figures/33.svg) |
| [09 一批读的两条返回路径](09-rdma.md#flow-09) | 四项共申请 8 KiB，为什么成功读取 4 KiB，RDMA 只写回 3 KiB？ | [大图](figures/09.svg) |
| [22 前台写撞上副本同步](22-resync.md#flow-22) | 历史扫描与新写并行，为什么 4 KiB 的覆盖可能让后继收到整个块？ | [大图](figures/22.svg) |
| [05 从双副本切换到纠删码](05-erasure-coding.md#flow-05) | 后台转换和前台覆盖同时发生，谁能改变读入口，半成品由谁清掉？ | [大图](figures/05.svg) |
| [06 推理缓存的降级读与修复](06-kvcache.md#flow-06) | 一次请求如何认出同代分片？取回值后，为什么仍要判断能否修复？ | [大图](figures/06.svg) |
| [18 元数据提交后的缓存验证](18-meta-cache.md#flow-18) | 写者在 FDB 提交后失联，另一台 Meta 的旧目录项和旧列表页还能用吗？ | [大图](figures/18.svg) |
| [30 千个客户端同时刷新路由](30-routing.md#flow-30) | 哪些请求能共享一次确认、一个快照或一份编码结果，哪些必须再问主节点？ | [大图](figures/30.svg) |

<a name="fig-00"></a>

**图 00　从客户端入口到存储节点**

```text
  CLIENTS                            METADATA AND CONTROL

  +-------------------------+        +---------+       +--------------+
  | mount: FUSE and USRBIO  |--open->|  Meta   |------>|              |
  | native FS: in process   |        +---------+       | FoundationDB |
  +-------------------------+        +---------+       |              |
  | KVCache SDK: by key     |        |  mgmtd  |------>|              |
  +-----+--------+----------+        +----+----+       +--------------+
        |        ^                        |
        |        +-------- routing -------+
        |
        |   DATA PATH
        v
  +-----+-------------------+        +-----------------+
  |     Storage cluster     |<-------| EC / GC workers |
  |   +-----------------+   |        +-----------------+
  |   |  Chunk Engine   |   |
  |   +--------+--------+   |
  +------------+------------+
               |
               +-------> RocksDB index
               +-------> local data files
```

从左上角选入口。普通文件先向 Meta 取得布局，KVCache 按键定位。三种客户端都用管理服务提供的路由直连 Storage。左侧向下的箭头是三个入口共用的数据路径。图中省略了客户端主动刷新、服务心跳和 Meta 查长度等辅助调用，具体关系见[第 01 章](01-architecture.md)。

## 按图阅读

下面的 35 张局部图用来放大流程中的单个环节，图号对应章号。点击题目直接跳到图和解读，在终端里可以搜索 `图 03` 这样的编号。每张图使用等宽 ASCII 字符，图中文字保留源码中的英文名称。

| 主题 | 图解 |
| --- | --- |
| 从文件到检查点 | [01 客户端寻址](01-architecture.md#fig-01) · [03 跨块切分](03-file-io.md#fig-03) · [33 共享缓冲区](33-usrbio.md#fig-33) · [35 两次改名](35-casebook.md#fig-35) |
| 名字与事务 | [02 丢失回包](02-metadata.md#fig-02) · [17 FDB 冲突](17-fdb.md#fig-17) · [18 多写者解锁](18-meta-cache.md#fig-18) · [19 恢复与清理](19-trash.md#fig-19) |
| 写入与恢复 | [04 副本版本](04-chain-replication.md#fig-04) · [07 写时复制](07-chunk-engine.md#fig-07) · [08 切链](08-placement.md#fig-08) · [22 两层游标](22-resync.md#fig-22) · [14 布局迁移](14-migration.md#fig-14) |
| 分片与键值 | [05 CR 与 EC 分组](05-erasure-coding.md#fig-05) · [25 缺片恢复](25-ec-codec.md#fig-25) · [06 覆盖可见性](06-kvcache.md#fig-06) · [24 淘汰竞争](24-kvcache-gc.md#fig-24) · [13 共享块](13-blobkv.md#fig-13) · [23 稀疏写](23-blobdir.md#fig-23) |
| 网络与调度 | [09 RDMA 方向](09-rdma.md#fig-09) · [16 协程等待环](16-coroutines.md#fig-16) · [26 RPC 超时](26-rpc.md#fig-26) · [27 多端口限流](27-rdma-admission.md#fig-27) |
| 性能与实验 | [10 批次拖尾](10-performance.md#fig-10) · [12 故障后负载](12-labs.md#fig-12) · [15 停服时序](15-fault-testing.md#fig-15) · [20 磁盘预算](20-storage-qos.md#fig-20) · [21 旧读回填](21-hot-chunk-cache.md#fig-21) · [31 预约重试](31-deep-labs.md#fig-31) |
| 观测与管理 | [11 指标入库](11-operations.md#fig-11) · [28 日志阻塞](28-tracing.md#fig-28) · [29 配置下发](29-configuration.md#fig-29) · [30 路由缓存](30-routing.md#fig-30) · [32 分配头部](32-memory.md#fig-32) · [34 同步进度](34-webui.md#fig-34) |

## 先选一条路线

| 如果你想了解 | 建议阅读顺序 | 读完尝试回答 |
| --- | --- | --- |
| 这次更新的重点 | [架构](01-architecture.md) → [纠删码](05-erasure-coding.md) → [KVCache](06-kvcache.md) → [BlobKV](13-blobkv.md) | 同样是分片写到一半失败，普通 Blob 与推理缓存的读者各能看到什么 |
| 一次文件写入 | [文件 I/O](03-file-io.md) → [元数据](02-metadata.md) → [链复制](04-chain-replication.md) → [本地引擎](07-chunk-engine.md) | 写返回、长度发布、命名空间切换和旧数据回收分别由谁决定 |
| 性能与优化 | [离线实验](12-labs.md) → [数据放置](08-placement.md) → [RDMA 与队列](09-rdma.md) → [性能实验](10-performance.md) → [监控](11-operations.md) | 大批次何时省 RPC，何时反而拖慢最晚完成的请求 |
| C++、Rust 与并发 | [协程调度](16-coroutines.md) → [缓冲区生命周期](09-rdma.md) → [Rust 引擎](07-chunk-engine.md) → [故障测试](15-fault-testing.md) | 取消、超时、COW 和延迟释放分别保护谁手里的指针 |
| 运维与可靠性 | [部署与观测](11-operations.md) → [切链](08-placement.md) → [副本恢复](04-chain-replication.md) → [迁移](14-migration.md) → [故障验证](15-fault-testing.md) | 如何分别证明服务已恢复、冗余已补齐、旧空间可复用 |
| 元数据一致性 | [事务适配](17-fdb.md) → [重放](02-metadata.md) → [缓存目录](18-meta-cache.md) → [回收站](19-trash.md) | 写者中途退出时，元数据结果、缓存许可和最终空间归还有什么关系 |
| 性能异常 | [RPC 计时](26-rpc.md) → [磁盘限速](20-storage-qos.md) → [热块缓存](21-hot-chunk-cache.md) → [网卡限速](27-rdma-admission.md) → [内存](32-memory.md) | 同样一次读，设备、网络和进程分别按多少字节计费 |
| 线上排查 | [配置](29-configuration.md) → [路由分发](30-routing.md) → [副本同步](22-resync.md) → [WebUI](34-webui.md) → [事件轨迹](28-tracing.md) | 看见节点恢复后，怎样证明实际请求已经使用新路径 |
| 动手验证 | [基础实验](12-labs.md) → [进阶实验](31-deep-labs.md) → [综合推演](35-casebook.md) | 不启动集群可以验证哪些断言，哪些结论必须借助故障注入和真实负载 |

## 这次更新从哪里看

2026 年 12 月 18 日的 `vnext` 有两条提交。[aa790ac](https://github.com/deepseek-ai/3FS/commit/aa790ac36e2bb74ef06f2fba50da1ceaff3062f2) 是完整快照，随后 [690c46a](https://github.com/deepseek-ai/3FS/commit/690c46a99e692b3ed167db959214253db160feb0) 修正了 WebUI 文档链接。12 月 19 日的 [1ef19c8](https://github.com/deepseek-ai/3FS/commit/1ef19c8e60e3f6f5efdaa95c640c5ca7969bfc03) 修复了批量读失败时重复移动同一个错误对象的问题，见 [第 09 章](09-rdma.md)。

`main` 与 `vnext` 没有共同祖先，下面按目录树比较，不能从这份历史还原内部每个改动的顺序或归属 PR。

| 方向 | 旧树与新树之间最有学习价值的差别 | 追踪入口 |
| --- | --- | --- |
| 冗余 | 在链复制之上增加 CR/EC 映射、分片编解码、后台转换和重建，发布元数据与写分片分开 | [映射](../../src/fbs/mgmtd/CrEcMappingInfo.h)、[Blob 存储客户端](../../src/client/storage/blob)、[EC worker](../../src/ec_worker) |
| 推理 | 以前有 KVCache 应用和性能数据，这次提供专门 SDK，按键直访 chunk，独立处理覆盖、读修复与淘汰 | [SDK](../../src/client/kvcache/lib/README.md)、[GC worker](../../src/gc_worker)、[单机例子](../../deploy/demo/kvcache/README.md) |
| 文件与对象接口 | FUSE、USRBIO 继续可用，另有独立原生文件客户端、Blob 目录和 BlobKV，持有连接与发布数据的方式各异 | [原生文件接口](../../src/client/fs/README.md)、[Python 接口](../../src/lib/py/README.md)、[BlobKV](../../src/client/blob_kv/README.md) |
| 布局与介质 | 从创建时的布局选择，延伸到渐进条带、可迁移布局、分段 COW 和故障均衡放置 | [布局测试](../../tests/meta/TestProgressiveStripe.cc)、[放置工具](../../deploy/data_placement/README.md)、[引擎文档](../../src/storage/chunk_engine/README.md) |
| 工程与验证 | 论文、分组件 demo、容器、仪表盘、故障调度与回放测试可以互相核对 | [论文](../3fs_paper.pdf)、[容器](../../docker/README.md)、[仪表盘](../../deploy/grafana/README.md)、[管理服务测试](../../tests/mgmtd/chaos) |

在有两份历史的本地仓库执行以下命令，不需要切换工作树。两棵树直接比较得到 2409 个文件变化，新增 871951 行、删除 40349 行。仅 `src/sql/sqlite3` 就贡献了 30 万行以上的新增内容，另有仪表盘 JSON 等，不能把总行数等同于核心实现规模。

```bash
git log --oneline 1ef19c8
git diff --shortstat e23f2af 1ef19c8
git diff --shortstat e23f2af 1ef19c8 -- src ':!src/sql/sqlite3'
git diff --dirstat=files,0 e23f2af 1ef19c8 -- src tests
git show e23f2af:docs/design_notes.md
```

## 基础章节与主要调用路径

| 章 | 从源码回答的问题 |
| --- | --- |
| [01 系统架构](01-architecture.md) | 用 64 个分片发布检查点，拆开路径解析、数据放置、提交确认与应用发布 |
| [02 元数据事务](02-metadata.md) | 目录项、inode、FDB 冲突、请求重放、负缓存、会话快照和 GC 怎样配合 |
| [03 文件 I/O](03-file-io.md) | FUSE、USRBIO、原生 FS 如何拆请求，fdatasync、fsync 与 close 各等到哪一步 |
| [04 链复制](04-chain-replication.md) | 追踪版本 41 到 42，拆解锁顺序、逐跳提交、响应丢失与同步期间覆盖 |
| [05 纠删码](05-erasure-coding.md) | 算清转换峰值，推演通用 Blob 从双副本切到 4+2、部分更新、降级读取和补片 |
| [06 KVCache](06-kvcache.md) | 前缀树如何映射到链，覆盖何时返回 miss，读修复与淘汰有哪些条件 |
| [07 Rust Chunk Engine](07-chunk-engine.md) | 从 C++ 到 Rust，跟踪槽位分配、分段 COW、读者引用、日志和压缩 |
| [08 放置与路由](08-placement.md) | 由文件偏移手算链，比较节点对均衡、链表版本、心跳和 LASTSRV |
| [09 RDMA 与异步 I/O](09-rdma.md) | 一次批读的队列、许可、热块缓存、io_uring、RDMA Write 和 Pull 各等多久 |
| [10 性能分析](10-performance.md) | 读懂生产图表、换算带宽和并发，用只读 fio 做单变量对照 |
| [11 部署与排障](11-operations.md) | 验收两套 demo，回读配置，核对指标采集、重复计量与分位数 |
| [12 四个离线实验](12-labs.md) | 验证故障后流量、条带边界、跨语言布局重放和性能预算 |
| [13 BlobKV](13-blobkv.md) | 小值打包何时目录先满，多块大值如何发布，墓碑和延迟压缩如何避免复活旧值 |
| [14 文件布局迁移](14-migration.md) | 谁驱动任务，写打开如何被限制，何时切换主布局，清理记录能证明什么 |
| [15 故障测试](15-fault-testing.md) | 如何控制丢回复、服务停止和选主交错，如何检查测试真的触发了预期故障 |
| [16 协程与快速读](16-coroutines.md) | 逐轮推演事务调度器，区分工作合并与原子操作，分析直接执行和快速读回退 |

## 深入专题

以下各章都可以从一个具体问题读起。若想检验自己能否把几个模块串起来，可以先做 [第 35 章的四道案例题](35-casebook.md)，再回到相应实现查证。

### 元数据、客户端和数据生命周期

| 专题 | 读完可以解释 |
| --- | --- |
| [17 FoundationDB 适配层](17-fdb.md) | Hybrid 如何选后端，快照读与冲突区间如何影响并发，事务失败后谁决定重试 |
| [18 Meta Cache Directory](18-meta-cache.md) | 缓存数据和验证信息分别在哪里，如何用控制许可和 RDMA 验证旧读，写者消失后为何不能直接解锁 |
| [19 删除、回收站与恢复](19-trash.md) | 为什么删除 20 TiB 后容量不动，Python 与 Rust 工具怎样按时间桶处理，何时仍有恢复路径 |
| [23 BlobDir](23-blobdir.md) | 文件名、数据代次和打开句柄如何对应，稀疏写、条件发布与整目录回收在哪里交错 |
| [24 KVCache GC](24-kvcache-gc.md) | 从一块盘算出链预算，合并访问时间并筛选候选，为什么关闭容量淘汰仍有删除 |
| [25 EC 编解码](25-ec-codec.md) | 13 字节按 4+2 为何需要 24 字节，ISA-L 如何重建单片，分片上限、CRC 与范围读如何关联 |
| [33 Python 与 USRBIO](33-usrbio.md) | 一个切片如何跨进程传递，SQ、CQ、参数槽和 Python 引用何时各自可复用 |

### 数据面、网络与性能

| 专题 | 读完可以解释 |
| --- | --- |
| [20 Storage QoS](20-storage-qos.md) | 高优先级流量怎样占用共享预算，多盘请求怎样排队，按 UID 的公平调度会持有哪些资源 |
| [21 热块缓存](21-hot-chunk-cache.md) | 旧读晚回填为何不会冒充新值，一次短读能放大多少，谁仍持有被淘汰的内存 |
| [22 副本同步](22-resync.md) | 全量与分页如何比较两端元数据，前台覆盖和后台补块怎样交错，如何判定可重新服务 |
| [26 异步 RPC](26-rpc.md) | 超时设置为 1 秒为何用时 1.6 秒仍可成功，迟到回复和定时器怎样竞争同一请求 |
| [27 节点共享 RDMA 限速](27-rdma-admission.md) | 每端口带宽与全机并发如何跨进程核算，参与者阈值不同时谁能继续，异常退出怎样归还 |
| [30 路由分发](30-routing.md) | 主节点快照、从节点合并确认、序列化缓存各省掉什么，版本相同的两张表为什么仍可能不同 |
| [32 内存统计与 RSS](32-memory.md) | 分配计数、注册池、共享映射和 Rust 对象哪些会重叠，如何把逻辑容量与物理驻留对齐 |

### 观测、变更和动手验证

| 专题 | 读完可以解释 |
| --- | --- |
| [28 日志与 Parquet 轨迹](28-tracing.md) | 一次 rename 能留下几条记录，writer 关闭为何会多一行，如何从析构顺序判断日志是否在锁内阻塞 |
| [29 配置生命周期](29-configuration.md) | 同一字段怎样经历启动、环境覆盖、集中发布和单机热改，如何验证实际生效和恢复旧值 |
| [31 四个进阶实验](31-deep-labs.md) | 编译限速算法，控制一次原子更新冲突，枚举旧读回填，构造过早复用路由的反例，核对生成模板 |
| [34 WebUI 与 Rust 客户端](34-webui.md) | 盘和链告警如何聚合，为什么同一页面上的数字可能属于多个采集时刻 |
| [35 综合推演与复盘表](35-casebook.md) | 排查检查点混读、缓存命中与磁盘读放大、故障恢复拖尾、推理命中率与首 token 延迟背离 |

## 读论文时建议标出的五处差异

1. [论文第 6 页](../3fs_paper.pdf#page=6) 以周期上报解释长度更新。实际可见性还取决于写缓冲、同步类型、Meta 的策略和读者句柄。见 [03](03-file-io.md)。
2. [论文第 7 页](../3fs_paper.pdf#page=7) 讨论有待提交版本时的处理。[普通 batchRead](../../src/storage/service/StorageOperator.cc#L611) 和引擎本地读视图需要单独跟踪。第 [04](04-chain-replication.md) 章给出了跨副本时序的验证方案，未把本地读推演写成集群实测结论。
3. [论文中用于说明转换的块长和时间](../3fs_paper.pdf#page=7)、[EC worker 的配置](../../configs/ec_worker_main.toml) 和 [KVCache demo 的阈值](../../deploy/demo/kvcache/kvcache.toml) 分属不同场景。先确认走哪一种客户端，再谈编码参数。
4. [第 4 节](../3fs_paper.pdf#page=7) 的失联保护和 [第 7 节](../3fs_paper.pdf#page=12) 的拥塞控制是生产部署经验，生成配置与 demo 覆盖可以不同。见 [08](08-placement.md) 和 [10](10-performance.md)。
5. [第 6.2 节](../3fs_paper.pdf#page=10) 的 KVCache 命中率和观察到的保留时长取决于负载、容量和淘汰。SDK 的写入成功不承诺固定存活时间，实际收益还取决于可复用的连续前缀。

## 如何复核

跨组件图的原稿就在各章的 `text` 代码块中。框线占一列，汉字占两列。改图后在仓库根目录执行 `python3 docs/zh-cn/figures/render.py` 更新固定排版的 SVG，追加 `--check` 可以只检查是否与原稿一致。生成工具只依赖 Python 标准库。

- **源码定位**使用仓库相对路径和行号。GitHub 可直接跳行，本地阅读器若忽略 `#L` 片段，可按文中函数名搜索。切到其他版本后应先重新定位符号。
- **已验证的实验**包括第 [12](12-labs.md) 和 [31](31-deep-labs.md) 章的八个本地实验，以及 [CMake 选项检查](../../tests/scripts/test_cmake_options.cmake) 与 [WebUI 告警测试](../../src/client/hf3fs-webui/tests/disk_alerts.test.js)。实验中明确区分直接调用仓库实现、用简化类型编译单个算法、验证模型和读取模板。
- **证据范围**包括源码、上游测试的预期行为和论文观测。第 [35 章](35-casebook.md) 的案例和算例均为教学构造。没有编译完整 3FS 或启动真实集群，没有在目标环境执行故障注入、ClickHouse 查询或 fio 压测。
- **准备测试**可先看 [11](11-operations.md)。常规 C++ 测试示例使用 `dev` 预设的 `build/dev`，故障注入单独指定构建目录。运行 Google Test 时确认过滤器匹配数量、跳过数量和环境前提。FUSE、FDB、RDMA 与 io_uring 的依赖随测试变化。
