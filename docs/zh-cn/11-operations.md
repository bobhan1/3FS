# 11 从单机验证到线上排障，先确认观测的对象

[返回导读](README.md) · [路由状态机](08-placement.md) · [性能实验](10-performance.md) · [故障测试](15-fault-testing.md) · [实际配置](29-configuration.md) · [WebUI](34-webui.md)

本章把环境、读写结果、路由和指标连起来。命令依赖各自的前置条件。这里没有启动服务、修改系统配置或接入实际 ClickHouse，以下是据当前源码和部署文件整理的验证流程。

## 1. 最小环境应该验证什么

[构建说明](../../README.md#build-3fs) 和 [CMakePresets.json](../../CMakePresets.json#L9) 是当前版本入口。只读源码和跑 [离线算例](12-labs.md) 不需要整套依赖。准备编译时要按仓库锁定的版本初始化子模块，避免跟随第三方默认分支。dev 使用带符号的 RelWithDebInfo 并开启测试，release 默认关闭测试。完整带测构建在 8 路并行下，上游建议预留约 32 GiB 内存、60 GiB 磁盘，嵌套依赖也会并发。下面仅构建一个测试目标。

```bash
git submodule status
git submodule update --init --recursive
cmake --list-presets
cmake --preset dev -DHF3FS_DEPENDENCY_BUILD_JOBS=4
cmake --build --preset dev --target test_monitor_collector -j 4
ctest --test-dir build/dev --output-on-failure -R test_monitor_collector
```

这一步检验基础构建和 [collector 单测](../../tests/monitor_collector)，缺少服务端和客户端程序时还需完成完整构建。CMake 会获取 Boost、FDB 等依赖，离线环境应检查 [Boost.cmake](../../cmake/Boost.cmake) 与 [FoundationDB.cmake](../../cmake/FoundationDB.cmake)。若要分析 CPU，在独立构建目录开启 `HF3FS_ENABLE_FRAME_POINTER`，先验证符号和调用栈是否可读，再做火焰图比较。不要混用 sanitizer 和优化构建的吞吐数字。

### 两套 demo 的依赖差异

| 检查点 | [文件系统 demo](../../deploy/demo/fs/README.md) | [KVCache demo](../../deploy/demo/kvcache/README.md) |
| --- | --- | --- |
| 环境 | 独立空 FDB、可用 RDMA、支持 O_DIRECT 的盘、io_uring、memlock、nofile、FUSE | 同样需要 FDB、RDMA、盘和 io_uring，数据接口不依赖 FUSE 挂载 |
| 服务启动顺序 | 管理员与集群配置 → mgmtd → 注册节点 → storage → target 和链表 → Meta → FUSE | 管理员与集群配置 → mgmtd → 注册节点 → storage → CR/EC 链表和映射 → SDK 配置 → GC worker |
| 进入下一步的标志 | 1 为 PRIMARY_MGMTD，10001 和 51 对应服务心跳连接，4 个目标 SERVING-UPTODATE，`mountpoint mnt` 成功 | 1 为主，10001 和 20001 心跳连接，7 个目标 SERVING-UPTODATE，四条 CR 链对应一个 2+1 EC 组 |
| 数据验收 | `small` 长度 64 KiB 的 chunk、宽度 1，`stream` 为 4 MiB、最大宽度 4，按说明写后分别用 cmp 校验 | 选择 4KB 和 128KB 各写读一轮，使用不同前缀，`--verify` 后应为 32 ops、0 not_found、0 errors |
| 停止 | 先卸载，再依次停 Meta、storage、mgmtd，最后停自建 FDB | 先停 GC worker，再停 storage、mgmtd 和自建 FDB |

两套 demo 使用重合的端口和节点 ID，应分别用独立的空实例与工作目录。先确认挂载成功再做文件测试，否则可能只测到本地目录。单机 Soft-RoCE 可以帮助验证协议，不能代表物理网络的带宽或失效域。[FS 的四个目标](../../deploy/demo/fs/chains.csv) 和 [KVCache 的七个目标](../../deploy/demo/kvcache/chains.csv) 都是每链一个 target，且放在同一主机。它们不能验证多机副本切换。进一步部署参见 [容器](../../docker/README.md)、[systemd](../../deploy/systemd/README.md) 和 [多机放置](../../deploy/data_placement/README.md)。

### 更新源码和升级集群是两件独立的事

切换代码分支不会变更在线数据。评估旧集群时至少核对三项。第一，[目标加载](../../src/storage/store/StorageTarget.cc#L223) 要求 `only_chunk_engine`，还校验路径和设备 UUID。第二，[布局重放](08-placement.md) 要与历史 shuffle 实现兼容。第三，[文件布局迁移](14-migration.md) 和存储节点的底层磁盘格式转换处于不同层次，不能用一次文件迁移命令替代目标格式验证。没有混合版本读写和回滚实测时，不应从源码快照推导可直接滚动升级。

## 2. 路由有问题时，保留两份视图

以下是对已授权测试集群的只读查询，命令中节点、表、链取自 FS demo。`get-config` 输出到本地专用临时目录，配置可能包含敏感字段，整理问题时只摘出相关键。不要在不清楚当前集群的情况下重复创建 target 或上传表。

```bash
(
    set -eu
    umask 077
    cfg=admin_cli.toml
    out=$(mktemp -d)
    echo "$out"
    admin_cli --cfg "$cfg" -- list-nodes
    admin_cli --cfg "$cfg" -- list-chain-tables
    admin_cli --cfg "$cfg" -- list-chains -t 1 -v 1
    admin_cli --cfg "$cfg" -- list-targets -c 1
    admin_cli --cfg "$cfg" -- get-config -l
    admin_cli --cfg "$cfg" -- get-config -t STORAGE -o "$out/desired.toml"
    admin_cli --cfg "$cfg" -- get-config -n 10001 -o "$out/running.toml"
)
```

[GetConfig](../../src/client/cli/admin/GetConfig.cc#L98) 按类型查询管理服务发布的版本，按节点用 Core 地址查询该进程。配置缺失时先看客户端返回的版本和文件是否生成。比较时按解析后的相关键比对，模板、发布覆盖和运行时完整配置的文本差异可能很大。调参前记录原配置与版本，先在测试实例变更，回读目标进程并复测，再恢复原值回读。字段能否热更新要查声明及消费位置，存在于 TOML 不代表变更已生效。

[ListNodes](../../src/client/cli/admin/ListNodes.cc#L19) 给出进程、最后心跳和配置状态。[ListChains](../../src/client/cli/admin/ListChains.cc#L19) 显示链版本与公开、本地状态。[ListTargets](../../src/client/cli/admin/ListTargets.cc#L22) 关联 node 和 disk index，里面 HEAD/MIDDLE/TAIL 按数组位置打印。链尾存在离线或同步者时，要结合公开状态和 [服务端 TargetMap](../../src/storage/service/TargetMap.cc#L328) 解释可读写集合。

管理 CLI 的新快照与故障时业务进程的旧快照并不相同。至少同时保留故障进程的请求时间、chain ID、chain version、请求 ID、路由刷新和实际选中目标。补充 [WebUI](../../src/client/hf3fs-webui/README.md) 的链历史时，确认数据目录、轮询间隔和过滤规则，避免把两个采样点之间的事件顺序当成已知。

## 3. 指标如何从业务线程进入 ClickHouse

<a name="fig-11"></a>

**图 11　从采样到入库，两处队列在哪里** · [图索引](README.md#按图阅读)

```text
  application process                 monitor_collector

  addSample -> Recorder               +----------------------+
                  |                   | inputQueue_          |
               reporter ---- RPC ---->| one item per RPC     |
                  ^                   +----------+-----------+
                  +------ accepted --------------+  (enqueue)
                                                 |
                                           group by table
                                                 |
                                                 v
                                      +----------------------+
                                      | readyQueue_          |
                                      | one item per batch   |
                                      +----------+-----------+
                                                 |
                                              writer
                                                 v
  Grafana <---- counters / distributions <--- ClickHouse
```

先追一批非空样本。`accepted` 表示服务端已接收非空批次，合批和数据库提交可以稍后进行。[上报客户端](../../src/common/monitor/MonitorCollectorClient.cc#L24) 等待 RPC 后没有检查返回值，仅凭本地 `commit` 成功也无法证明样本已入队。反向看背压，writer 持续落后时可能先占满 `readyQueue_`，合批线程阻塞后，`inputQueue_` 也可能逐渐填满，直到上报方等待。

按 [Grafana 部署说明](../../deploy/grafana/README.md) 设置两张表、collector 的数据库连接和进程的 `common.monitor.reporters`。模板中可能是空数组，服务启动成功也可能完全没有上报。RPC 指标还要核对对应网络客户端的 `default_report_metrics`。若图表断档，先查最新样本时间、上报者集合和 collector 自身日志。

[collector](../../src/monitor_collector/service/MonitorCollectorOperator.cc#L88) 接受 RPC 后先放进有界队列，按计数和分布分表合批，按行数、估算字节、RPC 批数或等待时间冲刷，再由 [writer](../../src/monitor_collector/service/MonitorCollectorOperator.cc#L212) 提交。`monitor_collector.num_queueing_samples` 统计输入 RPC 批数，名字里的 samples 容易让人误以为是行数。`num_ready_batches`、`queue_latency`、`commit_failures` 分别反映待写批次、提交前等待和提交失败。collector 确认收到了 RPC 时，样本还可能没写进数据库。

| 类型 | 源码行为 | 聚合方式 |
| --- | --- | --- |
| 重置计数 | [collect](../../src/common/monitor/Recorder.cc#L79) 交换为零，非零时发样本 | 完整时间窗内求和再除以秒数。不要再做相邻差分 |
| 当前值 | [OperationRecorder](../../src/common/monitor/Recorder.cc#L292) 的 `.current` 不重置 | 同一时点按实例看并发，零值可能不出行，不可跨时间累加 |
| 延迟分布 | [LatencyRecorder](../../src/common/monitor/Recorder.h#L264) 向摘要加入纳秒数，[落库](../../src/common/monitor/ClickHouseClient.cc#L147) 保留统计字段 | 按 count 加权求均值。日志显示微秒时已经做过换算，SQL 由纳秒转毫秒要除以 10⁶ |
| 字节等普通分布 | [DistributionRecorder](../../src/common/monitor/Recorder.cc#L168) 只保留计数、均值和若干分位等 | 单位跟随调用者，不能一律换算成时间。不同分组的 P99 无法还原精确全局 P99 |

## 4. 两条可用于核对的查询

下面两条 SQL 的分组和聚合逻辑用本地 DuckDB 加兼容宏及合成数据交叉检查过，实际 ClickHouse 版本、权限和数据仍需现场核对。使用仓库 [monitor_tables.sql](../../deploy/sql/monitor_tables.sql) 的列名，假设库名为 hf3fs。选最近五个完整分钟，避免当前半个窗口。若采集有延迟，再将窗口回退。生产排障还应按实际进程或主机群限定客户端集合。

**核对普通读的总量和分项。** [reportTxMetrics](../../src/client/storage/StorageClientImpl.cc#L427) 对同一个 `storage_client.data_payload_bytes` 写分项和请求总量。[标签构造](../../src/client/storage/ClientRequestContext.h#L36) 表明总量只带方法 instance，分项另带 uid 和传输 tag。先把它们并排看。

```sql
SELECT toStartOfMinute(TIMESTAMP) AS minute_bucket, host, pod, instance,
       sumIf(val, tag = '' AND uid = '') AS reported_bytes,
       sumIf(val, tag IN ('rdmaTx', 'inlineTx')) AS split_bytes,
       reported_bytes / 60 / 1073741824 AS gib_per_sec
FROM hf3fs.counters
WHERE metricName = 'storage_client.data_payload_bytes'
  AND instance = 'batchRead'
  AND TIMESTAMP >= toStartOfMinute(now()) - INTERVAL 5 MINUTE
  AND TIMESTAMP < toStartOfMinute(now())
GROUP BY minute_bucket, host, pod, instance
ORDER BY minute_bucket, host, pod
```

例如一批内 RDMA 传 6 MiB、内联 2 MiB，分项合计和总量各 8 MiB，三行相加得到 16 MiB。两列长期接近时应只取其一。边界跨采集周期、缺报和进程重启会影响逐分钟相等性。对照 [现成面板查询](../../deploy/grafana/dashboards/3fs-storage-client-overview.json#L136) 时，先确认部署版本和实际标签，不能仅凭这段源码断言线上图一定翻倍。即便去重，后台任务和 EC 分片也可能复用下层客户端，应用吞吐还要从业务入口单独核算。

**查等待在哪一段上升。** 把成功和失败、不同统计单位分开看。下表中 `max_window_p99_ms` 表示该分钟内最差一条采集记录的 P99。样本量很少时它容易抖动。

```sql
SELECT toStartOfMinute(TIMESTAMP) AS minute_bucket,
       host, pod, metricName, instance, tag, uid,
       sum(count) AS samples,
       sum(count * mean) / nullIf(sum(count), 0) / 1000000 AS mean_ms,
       max(p99) / 1000000 AS max_window_p99_ms
FROM hf3fs.distributions
WHERE metricName IN (
    'storage_client.overall_latency', 'storage_client.semaphore_latency',
    'storage_client.semaphore_latency_per_server', 'storage_client.request_latency',
    'storage.read.queue_latency', 'storage.batch_read_in_queue.latency',
    'storage.wait_aio.succ_latency', 'storage.wait_sem.succ_latency',
    'storage.wait_post.succ_latency', 'storage.req_read.fail_latency')
  AND TIMESTAMP >= toStartOfMinute(now()) - INTERVAL 5 MINUTE
  AND TIMESTAMP < toStartOfMinute(now())
GROUP BY minute_bucket, host, pod, metricName, instance, tag, uid
ORDER BY minute_bucket, metricName, host, pod
```

还要注意 [Timestamp](../../src/common/serde/MessagePacket.h#L60) 用客户端在途时间减服务端收到至序列化响应的时间估计 networkLatency。排在客户端发送前的工作、服务端内部 RDMA 传输和两端线程唤醒各有归属，不能将这个差直接解释为交换机耗时。`storage.req_read_meta_only` 的[分类条件](../../src/storage/service/StorageService.cc#L157) 检查 Pull 和 RDMA 描述符，仍要排除随响应内联携带数据的情况。

## 5. 从症状回到调用栈

| 症状 | 第一个区分实验 | 接着查什么 |
| --- | --- | --- |
| 读慢，客户端看不到明显 RPC 延迟 | 对比单次调用、组批排队和单节点许可 | 扇出集中、CPU 装包、合并等待、失败重试，见 [09](09-rdma.md) |
| 写慢，链头磁盘空闲 | 按同一请求串联头、中、尾的 Persist 和 Commit | 下游同步整块转发、同一 chunk 锁等待、消息确认，见 [04](04-chain-replication.md) |
| 已写入但另一客户端看到旧长度 | 区分旧句柄、缓存 stat、新 open 和写端同步返回值 | 文件会话、长度上报、缓存有效期、局部写失败，见 [03](03-file-io.md) |
| 节点在线仍偶发读失败 | 比较请求上的链版本、目标公开状态与本地状态 | 掉盘、路由滞后、SYNCING 和恢复窗口，见 [08](08-placement.md) |
| 删除很多文件但可用容量不涨 | 分别查目录项、会话、待回收队列、物理槽和文件系统空闲量 | 删除、延迟回收、存活读者、整理和打洞，见 [02](02-metadata.md) 与 [07](07-chunk-engine.md) |
| 缓存读 miss 突增 | 固定表配置和前缀，区分覆盖窗口、片不足与淘汰 | 关联写入、EC 修复概率、容量压力和 GC，见 [06](06-kvcache.md) |

保留同一时间窗、同一批业务请求的原始错误码与成功重试，先辨别应用有没有失败，再量化多做了多少工作。只有分钟聚合数据时，最多说明症状同时出现，顺序和因果还需要请求日志或可控测试。
