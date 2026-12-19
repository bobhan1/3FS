# 32 进程内存、分配计数与 RSS 如何对账

[返回导读](README.md) · [块引擎](07-chunk-engine.md) · [网络路径](09-rdma.md) · [热块缓存](21-hot-chunk-cache.md) · [配置](29-configuration.md) · [用户态 I/O](33-usrbio.md)

假设一台 storage 启动后，`common.ib.rdma_buf_mem` 比启动前多出 8 GiB，`memory_allocator.used_bytes` 也多出约 8 GiB，进程 RSS 却只多出约 8 GiB。先别把前两项相加。沿着一次分配从调用者追到物理页，会发现同一段地址在多处留下了记录。反过来，进程通过共享映射获得了几 GiB 数据，两个计数器也可能几乎没动。

| 观察层 | 它回答什么 | 它看不到什么 |
|---|---|---|
| 组件 | 哪个池持有多少容量，缓存里有多少条目 | 页是否驻留，底层分配器多留了多少空间 |
| 3FS 分配包装函数 | 经过哪些入口的请求提交了多少字节 | 未经该入口的分配，尚未汇报的线程本地增量 |
| jemalloc | 交给当前分配器的内存如何分布在活动页、元数据和保留映射之间 | 直接映射的共享段，交给其他分配器的内存 |
| Linux | 进程当前有哪些常驻映射，共享页分摊后各占多少 | 哪个业务对象拥有一页，池中哪一段正在服务请求 |

## 1. 先确认二进制里究竟编进了什么

[Options.cmake](../../cmake/Options.cmake#L71)先保存用户请求的 `HF3FS_ALLOCATOR_MODE`，再算实际生效值。启用 sanitizer 时，即使缓存中留着 `OVERRIDE_WITH_SIZE`，实际值也会回到 `DEFAULT`。[顶层构建脚本](../../CMakeLists.txt#L286)按实际值加宏。用仓库自带的[脚本测试](../../tests/scripts/test_cmake_options.cmake#L21)可以在无服务、无网卡的环境下验证这件事。

```bash
cmake -P tests/scripts/test_cmake_options.cmake
```

第一轮用 ASAN，观察输出中的 `effective: DEFAULT`。再关闭 ASAN，原来请求的模式恢复。排查已有部署还要匹配运行文件和构建目录，查看对应构建的配置日志。若生成过 `compile_commands.json`，核对 `storage.cpp` 和 `GlobalMemoryAllocator.cc` 两个编译单元收到的宏。上面的脚本只验证 CMake 选项逻辑。

| 实际模式 | 宏 | 分配路径 | 释放后如何读图 |
|---|---|---|---|
| `DEFAULT` | 两个宏均无 | [包装函数](../../src/memory/common/GlobalMemoryAllocator.h#L25)直接调用 malloc、free、posix_memalign | 该路径不产生 3FS 分配计数 |
| `OVERRIDE` | `OVERRIDE_CXX_NEW_DELETE` | 记录请求量，未保存长度 | 底层仍执行释放，计数器缺少减项，`used_bytes` 可以一直增长 |
| `OVERRIDE_WITH_SIZE` | 再加 `SAVE_ALLOCATE_SIZE` | 保存分配长度和原地址 | 可从已上报的增减量估计该路径的存量，包含额外头部 |

拦截范围取决于入口。[storage 主程序](../../src/storage/storage.cpp#L9)包含的[重载头文件](../../src/memory/common/OverrideCppNewDelete.h#L8)定义普通单对象与数组的全局 new/delete。这里没有定义带 `std::align_val_t` 的重载，也没有全局替换所有 C 的 malloc、Rust 的 GlobalAlloc 或 mmap。还有一些调用方显式进入包装函数，例如 [RobinHood](../../src/common/utils/RobinHood.h#L496) 和下面要追踪的 RDMA 缓冲区。

后端选择是另一项决定。非默认模式首次分配时[加载动态库](../../src/memory/common/GlobalMemoryAllocator.cc#L25)，检查 `MEMORY_ALLOCATOR_LIB_PATH` 并查找 [getMemoryAllocator 接口](../../src/memory/common/MemoryAllocatorInterface.h#L4)。变量未设或没有取得可用实例时，分配回落到 malloc 或 aligned_alloc。最终这些符号由谁提供还要看链接。[storage_main](../../src/storage/CMakeLists.txt#L7)链接了 jemalloc 目标，[jemalloc 构建规则](../../cmake/Jemalloc.cmake#L24)有独立的 profiling 和 sanitizer 分支。因此关闭 3FS 拦截后，仍有可能从 jemalloc 获得统计。

## 2. 一次申请如何变成监控中的一个点

先看 [allocate](../../src/memory/common/GlobalMemoryAllocator.cc#L75)、[memalign](../../src/memory/common/GlobalMemoryAllocator.cc#L132) 和 [deallocate](../../src/memory/common/GlobalMemoryAllocator.cc#L112)。假设启用了保存长度的模式，`alignof(max_align_t) = 16`，系统页大小为 4096 字节。

- 普通请求 1000 字节，传给后端 1016 字节。头部保存 1016 和原地址，返回指针跳过 16 字节。
- 按页对齐的请求 64 MiB，需多留 `max(4096, 16)` 字节。计入 67,112,960 字节，用户指针仍按页对齐，长度和原地址放在它之前的 16 字节内。
- 释放时回退 16 字节取回两项，按原长度减计数，按原地址释放。去掉保存长度的宏，整个减计数分支随之消失。这解释了为什么只看增长曲线会误判泄漏。

<a name="fig-32"></a>

**图 32　同样回退 16 字节，为什么不能就地释放** · [图索引](README.md#按图阅读)

```text
  allocate(1000)                         total = 1016 B

  raw              user
   |                |
   v                v
   +----------------+-------------------------------+
   | header (16 B)  | payload (1000 B)              |
   +----------------+-------------------------------+

  memalign(4096, 64 MiB)                 total = 64 MiB + 4096 B

  raw              user - 16        user
   |                |                |
   v                v                v
   +----------------+----------------+--------------------------+
   | padding 4080 B | header (16 B)  | payload (64 MiB)         |
   +----------------+----------------+--------------------------+
```

对齐分配时，`user − 16` 落在页的末尾，距离后端返回的 `raw` 还有 4080 字节。释放代码从头部取回原地址和计入的总长度，把原地址交还给分配器。只按用户请求大小减计数，会漏掉整页开销。

这些数字还没算后端按大小分级产生的取整。增加头部也可能把一次请求推到更大的分配级别。用带计数的构建验证内存优化时，要把同一负载在原构建上的 RSS 和延迟也保留下来。

[分桶函数](../../src/memory/common/AllocatedMemoryCounter.h#L20)把一次正长度分配同时记入 `Total` 和 19 个大小桶中的一个。首桶标为 `256B`，实际合并了 1 至 511 字节。下一桶 `512B` 覆盖 512 至 1023，最后一桶 `67108864B` 收下所有至少 64 MiB 的请求。上面的 1016 进入 `512B` 桶，64 MiB 加一页仍落到最后一桶。求总量取 `Total` 即可。

接着有两次汇总，时间也有两个尺度。

1. [线程本地计数器](../../src/memory/common/AllocatedMemoryCounter.cc#L116)等本线程自上次汇报以来的分配量与释放量之和达到阈值，再清空本地桶并提交增量。默认 100 MiB。[环境变量](../../src/memory/common/AllocatedMemoryCounter.cc#L28) `MEMORY_METRIC_REPORT_INTERVAL` 接收正整数字节，想用 1 MiB 就填 `1048576`。写成 `1MB` 会被 `%zd` 读出前导数字 1，从而大幅增加汇报频率。
2. [监控收集器](../../src/common/monitor/Recorder.cc#L80)再按采集周期读取。[各指标的 reset 设置](../../src/memory/common/AllocatedMemoryCounter.cc#L57)决定了 `allocated_bytes`、`deallocated_bytes` 采集后清零，`used_bytes` 保留历次净变化。汇总为零时可能没有样本。缩短采集周期无法催促空闲线程提交增量。

手推一次跨线程释放。假定都是已计入头部的数字，T1 分两次分配 50 和 10 MiB，再释放第一笔。此时累计流量 110 MiB，达到门槛，汇报分配 60、释放 50、净增 10。T2 释放最后 10 MiB 后空闲，本线程只累计了 10 MiB。对象已经全部释放，图上还留着 10 MiB。若释放线程先触发汇报，局部时间窗还可能先出现负增量。

线程退出时析构会尝试强制汇报，关闭期间有保护。线程维度另要求达到阈值，且 `MEMORY_METRIC_THREAD_COUNTER` 为非空字符串，填 `0` 也会打开。标签取自[当前线程名](../../src/memory/common/AllocatedMemoryCounter.cc#L87)，同名线程可能合并。协程跨执行器、生产者和消费者分离时，不能据此给某个请求或 UID 计算持有量。线程明细和全局总量也有可能对不上。

## 3. 算清 storage 启动时的 8 GiB

从[随仓库提供的配置](../../configs/storage_main.toml#L300)出发，[Size 的 MB](../../src/common/utils/Size.h#L16)等于 2²⁰ 字节。[服务初始化](../../src/storage/service/Components.cc#L56)进入 [BufferPool::init](../../src/storage/service/BufferPool.cc#L21)，先把两组配置换算成总容量，再按 64 MiB 向上取整，并发申请全部缓冲区，等待结果后把引用保存在 `buffers_` 中。

```text
配置容量 = 1024 × 4 MiB + 64 × 64 MiB = 8192 MiB
底层块数 = ceil(8192 / 64) = 128
更新保留 = min(ceil(128 × 0.125), 127) = 16 块
共享部分 = 128 - 16 = 112 块
```

[准入判断](../../src/storage/service/BufferPool.cc#L244)让普通分配看共享部分，更新可使用两部分。保留的 1 GiB 已经算进总池。[分配器](../../src/storage/service/BufferPool.cc#L103)把小请求按对齐后的偏移装入 16 MiB 切片，大请求在 64 MiB 块内取子区间。一次分配中两个 9 MiB 请求放不进同一片，需占两片。若每个大块里只剩三片可用，可用字节很多仍可能无法交出完整大块。释放请求时[归还索引](../../src/storage/service/BufferPool.cc#L95)，池仍握着底层引用。查看[保留与借用测试](../../tests/storage/store/TestBufferPool.cc#L112)时，分别记录业务可用块数和进程持有块数。

顺着每个底层块进入 [RDMABuf::Inner](../../src/common/net/ib/RDMABuf.cc#L117)。这里调用 `memory::memalign`，按容量增加 `common.ib.rdma_buf_mem`，随后向各 IB 设备注册同一段地址。多设备会产生多个注册对象，数据容量仍只记一次。若采用第 2 节的假设，128 次申请对 3FS 分配计数的贡献合计为 8 GiB 加 512 KiB，对 RDMA 容量计数贡献 8 GiB。二者有重叠，且前者可能尚未全部汇报。注册对象、页表与设备相关的额外开销需要单独考察。

这里容易混淆另外三条路径。

- 通用 [RDMABufPool](../../src/common/net/ib/RDMABuf.cc#L179)按需创建、复用空闲项。[releaseUnused](../../src/common/net/ib/RDMABuf.cc#L288)依据峰值活跃数和额外保留量清理。storage 上层池一直握着引用时，业务归还切片不会触发底层对象析构。可以对照 [Cleanup 测试](../../tests/common/net/ib/TestRDMABuf.cc#L248)区分两层池。
- [IBSocket](../../src/common/net/ib/IBSocket.cc#L171)也显式按页申请内存，另记 `common.ib.memused`。连接数变化可能改变这项，未必改变上面 128 块的容量。
- 客户端 [registerIOBuffer](../../src/client/storage/StorageClient.cc#L189)可通过 [createFromUserBuffer](../../src/common/net/ib/RDMABuf.cc#L60)注册调用者已有的地址。它跳过自有内存申请，析构时注销注册，用户指针由原持有者管理。仅凭 `rdma_buf_mem` 无法得到全部注册长度。

## 4. 共享映射、Rust 条目和 RocksDB 字节

看 [FUSE 收到 memfd 的分支](../../src/fuse/IovTable.cc#L202)。`mmap(MAP_SHARED)` 映射数据段，另用 new 分配一个 `ShmBuf` 管理对象。即使 C++ 拦截生效，也不能拿管理对象的大小推算被映射的数据。若两个进程各有一份映射，恰好共同使用全部 256 MiB 常驻页且没有其他映射者，这部分可在两个 RSS 中各出现 256 MiB，而 PSS 按共享份额各算约 128 MiB。要估算两个进程合起来使用了多少物理内存，优先对照 PSS。

storage 的三种缓存也要拆开看。[热块缓存](../../src/storage/service/HotChunkCache.h#L129)对条目估算字节，具体生命周期见第 21 章。另两种在[同一段配置](../../configs/storage_main.toml#L1061)里，单位却在跨语言调用时分开了。

| 调用位置 | `meta_cache_max_size` | `block_cache_size` |
|---|---|---|
| [StorageTargets 初始化](../../src/storage/store/StorageTargets.cc#L68) | 配置数值除以路径数，至少为 1 | 零保留为零，正值按路径数分摊且至少为 1 |
| [构造 EngineOption](../../src/storage/store/StorageTargets.cc#L106) 与 [Rust 适配层](../../src/storage/chunk_engine/src/cxx.rs#L40) | 传入数值并转换为 usize，未除以每条元数据大小 | 作为字节数传递 |
| [EngineConfig](../../src/storage/chunk_engine/src/core/engine.rs#L20) 与消费方 | [LruLockMap](../../src/storage/chunk_engine/src/core/engine.rs#L109)接收最大条目数 | [RocksDB](../../src/storage/chunk_engine/src/meta/rocksdb.rs#L176)在正值时配置自定义块缓存 |

假设四条路径各开一个引擎，示例 `400MB` 先解析为 419,430,400，再除以 4。每个引擎得到的容量参数是 **104,857,600 条**。把它当成每引擎 100 MiB 的内存上限会严重低估潜在占用。容量也不等于实际填入的条数，观察 [CheckWorker](../../src/storage/worker/CheckWorker.cc#L376) 汇总的 `storage.chunk_engine.meta_cache_size` 时，纵轴应标成条目。把选项改成零还要区分来源。Rust 直接打开引擎时零走默认值 2³⁰，C++ 初始化路径会先把零抬到 1。RocksDB 那一列填零只说明此处未定制缓存。

如何从条目估算量级？[Rust 集成测试](../../src/storage/chunk_engine/tests/chunk_meta_memory.rs#L29)为测试程序安装跟踪分配器，在测量窗口内按分配布局统计。64 位平台上，[连续块用例](../../src/storage/chunk_engine/tests/chunk_meta_memory.rs#L189)验证 `ChunkMeta` 本体 136 字节且构造时无需额外堆分配。[非空内联数据用例](../../src/storage/chunk_engine/tests/chunk_meta_memory.rs#L120)验证长度 L 的数据另有一次 16 + L 字节的分配。假设一百万个这样的元数据对象中十分之一各有 128 字节内联数据，仅本体和这部分内联分配就有 `1,000,000 × 136 + 100,000 × 144 = 150,400,000` 字节，约 143.4 MiB。键、引用计数、锁、索引和后端取整仍未计入。

测试中的跟踪器只覆盖测试程序。生产 Rust 调用即使最终和 C++ 使用同一个 malloc，也可能绕开 C++ new。这种情况下可在分配器总量上看到变化，却无法从 `memory_allocator.used_bytes` 单独归因给 Rust。

## 5. 把分配器日志和 Linux 采样放在同一条时间线上

[内存配置回调](../../src/common/app/Utils.cc#L221)先检查 `malloc_stats_print` 符号是否可用，随后按[配置](../../configs/storage_main.toml#L78)调用 jemalloc 的 profiling 接口和状态输出。这条路径独立于上面的动态库接口。[je_profiling](../../src/common/app/Utils.cc#L24)若已处于激活状态，会先尝试设置前缀并 dump，再决定是否切换状态。失败时可能提前返回。核实日志里的成功或失败信息及实际产物，不能只看配置开关。状态日志中读取 `JE_MALLOC_CONF` 字符串也只为打印。

[je_logstatus](../../src/common/app/Utils.cc#L82)刷新 epoch 后读取一组有交集的数值。先看 `allocated` 与活动页 `active` 的差，再看分配器自身 `metadata`。这里的 `resident` 包含活动分配、元数据和未使用的脏页，给出分配器的驻留上界，可能有尚未实际触碰的页。`mapped` 统计活动映射，和 `resident` 没有固定大小关系。`retained` 是保留的虚拟映射，单凭这一项增长不足以判断物理页增长。

下面的只读命令默认观察当前 shell。要观察服务，在有读取权限的环境中事先设置目标进程的 `PID`。每轮记录时间、进程名和可执行文件，避免服务重启后误接曲线。不同内核提供的字段会有差异。

```bash
pid=${PID:-$$}
date -Ins
readlink "/proc/$pid/exe"
grep -E '^(Name|Pid|VmSize|VmRSS|RssAnon|RssFile|RssShmem|VmLck|VmPin):' "/proc/$pid/status"
grep -E '^(Rss|Pss|Pss_Anon|Pss_File|Pss_Shmem|Private_Dirty|Shared_Dirty|Swap|Locked):' "/proc/$pid/smaps_rollup"
grep -E 'memfd:|/dev/shm/' "/proc/$pid/maps" | head -20
```

建议在隔离环境做四次对照。先记录池初始化完成、负载为零时的基线。再用一组固定键反复读取，观察稳态。第三轮保持并发和请求大小不变，改读不断扩大的键集合。最后停发，等待在途请求结束，记录多个采集周期。对齐同一进程的池容量、连接数、元数据条目、热块估计字节、分配流量和 RSS/PSS，统一把 proc 中的 kB 乘 1024 再与字节比。

- 固定键阶段分配与释放流量都高，活动存量与匿名页趋稳，优先查短命对象的分配成本。可用 [TestMemoryAllocator](../../tests/common/utils/TestMemoryAllocator.cc#L18) 对照申请与释放的调用形态。该测试分配大量内存但没有逐页写满，也没有断言 RSS。
- 扩大键集合后条目数和匿名页一起上升，先按上节计算数量级，再在独立对照组只改一个缓存容量，比较相同键数时的差异。同步记录命中率和后端读量，防止把节省的内存换成不可接受的 I/O。
- 停发后 `allocated` 回落、RSS 仍高，检查活动页差额、分配器保留的脏页和共享映射。必要时用 `/proc/$pid/smaps` 按地址段检查哪些映射仍有驻留页。若只有 `used_bytes` 持续偏高，先回到编译模式与线程汇报门槛，再决定是否需要对象级的存活分析。

这些对照能排除计数重叠、单位误读、采集滞后和映射重复计算。要把剩余增长定位到具体对象，还需要在相同工作集的重复轮次里取得可比较的存活分配栈，结合池或缓存的释放条件核验。
