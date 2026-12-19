# 10 读懂 10.8 TiB/s，再设计自己的性能实验

[返回导读](README.md) · [I/O 队列](09-rdma.md) · [监控 SQL](11-operations.md) · [数字复算](12-labs.md) · [磁盘限速](20-storage-qos.md) · [缓存放大](35-casebook.md)

“能跑多少”要先明确分子、分母、节点集合、时间窗和失败处理。一次读取在应用、客户端、网卡、磁盘上可能有四个字节数。缓存会减少盘读，跨块与对齐可能增加盘读，纠删码可能多读校验片，重试又会增加流量。先选一个主要目标，再让其他层解释差异。

## 1. 哪些数字能放一起比较

下表来自 [vnext 论文第 5–7 节](../3fs_paper.pdf#page=8)、[本版 README](../../README.md#performance) 和 [旧 main 的 README](https://github.com/deepseek-ai/3FS/blob/e23f2af4a0c39a4270888737a35a7327a5e59a5d/README.md#performance)。它们是上游的生产观测或测试，本章没有在本地复现这些数字。

| 对象与范围 | 时间窗或负载 | 观测 | 可以回答的问题 |
| --- | --- | --- | --- |
| 旧版 180 存储节点，单机双 200 Gbit/s，约 500 余客户端 | 有训练背景流量的大块读压力测试 | 聚合读约 6.6 TiB/s | 给定硬件和压力测试的量级 |
| 240 存储节点，每台 20 块 30.72 TB SSD、双 400 Gbit/s RoCE | 一天混合后训练和评测任务 | 读均值 0.96、峰值 4.67 TiB/s，写均值 0.25、峰值 3.23 TiB/s | 平时与检查点突发之间的差距 |
| 300 节点独立 KVCache 实例，约 100 PiB | 一天实际推理请求 | 读均值 6.3、峰值 10.8 TiB/s，写均值 530、峰值 858 GiB/s | 大容量缓存的总体流量，单个请求取齐所需缓存的中位数为 14.7 ms |
| 单个 200 Gbit/s 客户端 | 按小时抽测一天，随机读写，多档并发 | 高并发下 POSIX AIO 与 USRBIO 都可接近 23 GiB/s，低并发 4 KiB 读约 350 µs | 单机网络接近饱和时的接口差别 |
| 元数据与回收 | 论文第 5.3 节各项操作 | 只读 open 约 97 万次/秒，创建约 6.9 万文件/秒，删除约 4.65 万文件/秒，大文件回收约 78 万块/秒 | 读事务、会话写入、删除目录项与物理回收的成本差距 |

用 10.8 除以 6.6 算“升级加速比”会混入节点数、硬件、负载和测试方法变化。把 14.7 ms 当单个 chunk 的读延迟，同样会误判排队。观测到的 TTL 下界来自上次访问至淘汰的间隔，在 [论文图 8](../3fs_paper.pdf#page=11) 是一周观测，不能拿它当 SDK 的过期时间保证。

![240 节点混合负载的一天，短周期写入尖峰与持续读取并存](../images/cluster_scale_bandwidth.png)

**练习一，检查点为何要求很高的瞬时带宽。** 近似把每 20 分钟一次的 6 秒写峰看成 3 TiB/s 的矩形，单次约 18 TiB，摊到 1200 秒只有 15.36 GiB/s。若只能提供 1 TiB/s，同一批数据至少需要 18 秒。实际峰值不是完美矩形，图上也有其他写入，因此不能把这个估算当成训练任务的精确大小或整个集群的平均写流量。

**练习二，恢复速度是否和耗时相符。** [论文图 4、5](../3fs_paper.pdf#page=9) 的换盘事件涉及约 25 TiB 副本数据。4 GiB/s 的后台同步需约 106.7 分钟，接近报告的 108 分钟。该盘同时有约 2.5 GiB/s 前台 I/O，本地延迟约从 2 ms 增至 4 ms，四个采样客户端的变化较小。条带分散了受影响请求，但热点集中在这块盘或需要等待所有子请求时，结论可能不同。

**练习三，应用吞吐和存储带宽的区别。** [论文第 6.1 节](../3fs_paper.pdf#page=10) 的 GraySort 将 110.5 TiB 排完用时 1814 秒。按原始数据量除以墙钟时间约为 3.66 TiB/min。分区、落盘、再读和排序会多次访问同一份数据，测得的存储峰值读 1105.3 GiB/s、写 230.05 GiB/s，双副本服务端聚合写为 460.1 GiB/s。应用吞吐、峰值和副本流量各有用途。

## 2. 先做一个能被实测推翻的预算

- **网络上界。** 200 Gbit/s 除以 8 再除以 2³⁰ 得到约 23.28 GiB/s，尚未扣除协议、拥塞和软件成本。300 台各双 400 Gbit/s 的单向名义总量约 27.28 TiB/s。10.8 TiB/s 约占这项算术上限的 40%，无法据此断言剩余 60% 都可供应用使用，副本、EC、恢复、拓扑和客户端汇聚限制都未计入。
- **并发需求。** 稳态下平均在途数约为完成速率乘以平均停留时间。目标 20 GiB/s，平均每次 512 KiB、假设均值 1 ms，需要 40960 IOPS 和约 41 个在途操作。换作 4 KiB、假定均值 350 µs，需要约 524 万 IOPS 和 1836 个在途操作。后者更容易先耗尽 CPU、队列槽和每秒 RPC 预算。这里用假设均值做敏感性分析。
- **内存预算。** 20 GiB/s × 1 ms 仅有效载荷就约 20.48 MiB。若排队使均值升至 4 ms，维持吞吐要约 81.92 MiB 在途。额外考虑注册内存粒度、各池的预留、写入源缓冲、EC 工作区和超时回收。队列深度是上限，实际占用从并发和驻留时间反推。
- **空间预算。** 240 × 20 × 30.72 TB 换算成约 131 PiB 原始容量，双副本理论可用约 65.5 PiB，论文给出的集群规模约 64 PiB。两者接近，不能把差额直接归因于某一种元数据或预留。EC 还要考虑 [转换时两份数据并存](05-erasure-coding.md)。
- **尾部放大。** 假定 32 个独立子请求各有 1% 概率超过某时延，等全部完成时至少一个超时延的概率是 `1−0.99^32≈27.5%`。真实请求会共享网卡、SSD 和队列，独立性通常不成立。这个例子说明为何要同时记录单片和整批时间。

<a name="fig-10"></a>

**图 10　等齐 32 个子请求时，谁决定整批耗时** · [图索引](README.md#按图阅读)

```text
                 start                 threshold           last reply
                   |                       |                   |
 request 01        |==========>            |                   |
 request 02        |=================>     |                   |
 ...               |                       |                   |
 request 31        |====================>  |                   |
 request 32        |==========================================>|
                   |                       |                   |
 batch             |<------------ wait for all 32 ------------>|
                                           |<--- overrun ----->|
```

横向是相对时间。这个例子中，继续加速前 31 个请求不会缩短整批等待。做对照实验时，把同一批的最后一个目标、发出时间和回包时间配起来，就能区分最后一笔是排队后才发出，还是很早发出却迟迟没回来。图中条长不代表实测延迟。

## 3. 可重复的只读 fio 实验

先完成 [文件系统 demo](../../deploy/demo/fs/README.md) 或使用隔离测试挂载，按 [插件说明](../../benchmarks/fio_usrbio/README.md) 用同一份已配置 fio 源码、头文件和二进制构建插件。准备专用、已实际写满且至少 64 MiB 的文件。小范围重复读只适合验证流程，性能测试另备超过相关缓存容量的数据集。下面的命令限制为读，仍会给集群施加负载。

```bash
(
    set -eu
    : "${FIO_SRC_DIR:?set the configured fio source directory}"
    : "${MOUNT_3FS:?set the 3FS mount path}"
    : "${TEST_FILE:?set an existing populated file on this mount}"
    plugin="$PWD/benchmarks/fio_usrbio/hf3fs_usrbio.so"
    test -r "$plugin" && test -r "$TEST_FILE" || exit 1
    test "$(stat -c %s "$TEST_FILE")" -ge 67108864
    result_dir=$(mktemp -d)
    echo "$result_dir"
    "$FIO_SRC_DIR/fio" --enghelp="$plugin"
    for bs in 4k 512k 2m; do
        for depth in 1 8 32; do
            "$FIO_SRC_DIR/fio" --readonly --allow_file_create=0 --name="read-$bs-$depth" \
                --ioengine="external:$plugin" --mountpoint="$MOUNT_3FS" --filename="$TEST_FILE" \
                --rw=randread --bs="$bs" --size=64m --ior_batch=1 --numjobs=1 \
                --iodepth="$depth" --iodepth_batch_submit="$depth" \
                --iodepth_batch_complete_min="$depth" --iodepth_batch_complete_max="$depth" \
                --lat_percentiles=1 --clat_percentiles=0 --randrepeat=1 \
                --time_based=1 --ramp_time=5 --runtime=30 --output-format=json \
                --output="$result_dir/$bs-$depth.json"
        done
    done
)
```

[插件 commit 回调](../../benchmarks/fio_usrbio/hf3fs_usrbio.cpp#L138) 在提交阶段等待一批完成，并检查完成编号重复、错误和短读。只看 clat 会遗漏等待，要用总延迟 lat。`ior_batch=0` 可用于比较连续环，但插件本身仍在 commit 中回收整批，因此不能把它当作始终维持固定在途量的应用。

读取 JSON 时先检查每个 job 的 error、实际完成字节和深度分布，再取 `read.bw_bytes`、`read.iops`、`read.lat_ns.percentile`。不同 fio 版本字段可能不同。不要对多个 job 的 P99 取平均。建议固定数据、原始布局、二进制、核绑定和背景流量，每个点重复至少三次，交替顺序记录中位结果与离散程度。比较入口时再加入 POSIX 和 native FS，并确认缓存、对齐和并发模型相同。

## 4. 把一次调参写成可以否定的实验

[普通模板](../../configs/hf3fs_fuse_main.toml#L749) 和 [demo 覆盖](../../deploy/demo/fs/hf3fs_fuse_main.toml#L32) 已经有多项差别。demo 启用待发送合并，采用 FillToLimit，读批 2MB、1024 项，全局并发 256、单节点 16。普通模板是 Balanced、64MB、128 项、32 和 8。直接比较两套配置无法归因。

| 观测 | 单变量实验 | 支持原猜测的信号 | 反例及下一步 |
| --- | --- | --- | --- |
| 单机带宽低，盘和网卡都闲 | 固定块长，逐级提高客户端深度 | 完成速率随深度增长，平均延迟缓慢上升 | 只有队列上升时，查单节点许可、CPU 和布局 |
| 小读 RPC 太多 | 仅改变 `merge_pending_read_batches` | 有竞争时每请求操作数上升，RPC/s 降，业务字节不降 | 等许可时间很短、目标过散或参数不兼容时难以合并 |
| 大批次尾部慢 | 固定上限，仅比较 Balanced 和 FillToLimit | 批内大小离散度及最后一批耗时改变 | 单盘慢会同时拖累两种策略，按目标分解 |
| 小块覆盖写慢 | 固定有效写入量，比较追加、同位置覆盖、整块替换 | 盘读写字节相对应用写入放大不同 | 分开统计 COW、双副本转发、EC 和后台整理 |
| 缓存效果忽好忽坏 | 相同热度轨迹，分别跑冷启动、稳态、超过缓存的扫描 | 盘读下降且端到端 P99 下降 | 填充造成读放大或挤走热点时降低填充范围 |
| 恢复时偶发长尾 | 对齐恢复时间窗，分受影响链和其余链 | 仅相交子集的等待明显上升 | 所有链同步变慢时查共享网卡、线程池或限流 |

记录每轮的 git SHA、编译类型、主机和进程数量、网卡与盘拓扑、实际配置、文件大小与布局、客户端 CPU、业务字节、网卡双向字节、盘读写、平均延迟、P50/P99/P99.9、错误、重试和恢复进度。改变一个参数后用原值重跑。若收益仅来自少做校验、降低冗余或遗漏失败请求，要单独说明语义变化。

## 5. 为什么接收端也需要控制发送方

[论文第 7 节](../3fs_paper.pdf#page=12) 的生产实例使用接收端许可抑制 incast。多个 storage 可能同时把数据推给一台客户端，单个发送方都很空闲，汇入同一个接收端的瞬时总量却超出端口能力。合批让发往同一个节点的一组读共享传输机会，小请求逐一发出会反复消耗许可。

实际读代码时沿 [客户端设置标志](../../src/common/net/Client.h#L128) → [服务器判断 controlRDMA 和非零超时](../../src/storage/service/StorageOperator.cc#L1040) → [反向申请传输](../../src/common/serde/CallContext.cc#L17) 阅读。这里申请失败会增加 `common.apply_rdma_transmission.timeout` 并返回，原路径继续检查设备信号量和请求时效。它与 [Pull 接收端的准入](../../src/common/net/RDMAPull.cc#L420) 有不同的失败处理。

论文实例和 FS demo 都出现 32 这个数，demo [服务端申请超时](../../deploy/demo/fs/storage_main.toml#L33) 为 1 秒。生成配置中的 [客户端开关](../../configs/hf3fs_fuse_main.toml#L524) 默认关闭，[服务端该超时](../../configs/storage_main.toml#L987) 为 0。机器上若有多个进程，还要看 [跨进程端口级共享](../../src/common/net/RDMAControl.cc#L24) 是否真正启用及策略是否匹配。一次实验必须记录发送端、接收端和作用域，单看一个并发值没有解释力。
