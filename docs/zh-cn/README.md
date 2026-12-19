# 3FS vnext 中文源码导读

从一个实际问题开始。训练进程已经把每个分片都写完了，另一台机器为什么还可能读到旧长度？如果存储节点刚好掉线，客户端应当重新查文件名、刷新链路由，还是对同一个操作重试？把这两个问题追到底，就能看清 3FS 如何在目录事务、并行 I/O 和故障恢复之间划分责任。

本导读基于 [deepseek-ai/3FS 的 vnext 快照 1ef19c8](https://github.com/deepseek-ai/3FS/tree/1ef19c8e60e3f6f5efdaa95c640c5ca7969bfc03)，与 [main 快照 e23f2af](https://github.com/deepseek-ai/3FS/tree/e23f2af4a0c39a4270888737a35a7327a5e59a5d) 对照。建议打开 [仓库随附论文](../3fs_paper.pdf) 和 [架构图](../images/3fs_architecture.png)，边读边在源码链接处核对。文中的行号对应上述 vnext 快照。

## 先选一条路线

| 如果你想了解 | 建议阅读顺序 | 读完尝试回答 |
| --- | --- | --- |
| 这次更新的重点 | [架构](01-architecture.md) → [纠删码](05-erasure-coding.md) → [KVCache](06-kvcache.md) → [BlobKV](13-blobkv.md) | 同样是分片写到一半失败，普通 Blob 与推理缓存的读者各能看到什么 |
| 一次文件写入 | [文件 I/O](03-file-io.md) → [元数据](02-metadata.md) → [链复制](04-chain-replication.md) → [本地引擎](07-chunk-engine.md) | 写返回、长度发布、命名空间切换和旧数据回收分别由谁决定 |
| 性能与优化 | [离线实验](12-labs.md) → [数据放置](08-placement.md) → [RDMA 与队列](09-rdma.md) → [性能实验](10-performance.md) → [监控](11-operations.md) | 大批次何时省 RPC，何时反而拖慢最晚完成的请求 |
| C++、Rust 与并发 | [协程调度](16-coroutines.md) → [缓冲区生命周期](09-rdma.md) → [Rust 引擎](07-chunk-engine.md) → [故障测试](15-fault-testing.md) | 取消、超时、COW 和延迟释放分别保护谁手里的指针 |
| 运维与可靠性 | [部署与观测](11-operations.md) → [切链](08-placement.md) → [副本恢复](04-chain-replication.md) → [迁移](14-migration.md) → [故障验证](15-fault-testing.md) | 如何分别证明服务已恢复、冗余已补齐、旧空间可复用 |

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

## 全部章节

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

## 读论文时建议标出的五处差异

1. [论文第 6 页](../3fs_paper.pdf#page=6) 以周期上报解释长度更新。实际可见性还取决于写缓冲、同步类型、Meta 的策略和读者句柄。见 [03](03-file-io.md)。
2. [论文第 7 页](../3fs_paper.pdf#page=7) 讨论有待提交版本时的处理。[普通 batchRead](../../src/storage/service/StorageOperator.cc#L611) 和引擎本地读视图需要单独跟踪。第 [04](04-chain-replication.md) 章给出了跨副本时序的验证方案，未把本地读推演写成集群实测结论。
3. [论文中用于说明转换的块长和时间](../3fs_paper.pdf#page=7)、[EC worker 的配置](../../configs/ec_worker_main.toml) 和 [KVCache demo 的阈值](../../deploy/demo/kvcache/kvcache.toml) 分属不同场景。先确认走哪一种客户端，再谈编码参数。
4. [第 4 节](../3fs_paper.pdf#page=7) 的失联保护和 [第 7 节](../3fs_paper.pdf#page=12) 的拥塞控制是生产部署经验，生成配置与 demo 覆盖可以不同。见 [08](08-placement.md) 和 [10](10-performance.md)。
5. [第 6.2 节](../3fs_paper.pdf#page=10) 的 KVCache 命中率和观察到的保留时长取决于负载、容量和淘汰。SDK 的写入成功不承诺固定存活时间，实际收益还取决于可复用的连续前缀。

## 如何复核

- **源码定位**使用仓库相对路径和行号。GitHub 可直接跳行，本地阅读器若忽略 `#L` 片段，可按文中函数名搜索。切到其他版本后应先重新定位符号。
- **实验范围**以第 12 章的四个本地实验为限。它们已按文中命令跑通。性能数字引自仓库材料或明确给出假设的推算。其余章节的构建、集群、故障注入、SQL 和 fio 命令提供复查入口，没有在真实 3FS 集群上运行。
- **准备测试**可先看 [11](11-operations.md)。多数示例使用 `dev` 预设的 `build/dev`，故障注入单独指定构建目录。运行 Google Test 时确认过滤器匹配数量、跳过数量和环境前提。FUSE、FDB、RDMA 与 io_uring 的依赖随测试变化。
