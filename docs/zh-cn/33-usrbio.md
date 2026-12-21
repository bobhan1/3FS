# 33 USRBIO 从 Python 切片到共享环的完成项

[返回导读](README.md)

[第 03 章](03-file-io.md)介绍了一次文件 IO 如何映射到 chunk。本章从训练数据加载器的角度再往前走一步。设进程有一块 8 MiB 的共享内存和一个可容纳 4 项的读环。它希望用同一批内存反复装入样本。请求什么时候能被挂载进程看见？哪个时刻能再填入一个请求？什么时候可以覆盖第一个样本？

这三个问题分别由提交队列、参数槽和应用持有的数据区决定。把三者混为一谈，会出现“队列看起来空了仍然 EAGAIN”或“结果字节数正确，训练样本却串了”的现象。

## 1. 从 Python 入口找到真正持有资源的对象

低层入口是 [hf3fs_fuse.io](../../hf3fs_fuse/io.py#L10)。Python 类主要负责包装，真正分配资源、保存引用和等待完成的逻辑在 [pybind11 扩展](../../src/lib/py/fuse_io_binding.cc#L22) 与 [C 接口实现](../../src/lib/api/FuseIo.cc#L353)。

| Python 入口 | 对应动作 | 资源归属 |
|---|---|---|
| `register_fd(fd)` | [hf3fs_reg_fd](../../src/lib/api/FuseIo.cc#L1158) 读 inode 和打开模式，登记到本进程数组 | 默认由应用持有文件描述符，注销后才关闭 |
| `make_owner_iovec(mount, size)` | [iovcreate](../../src/lib/py/fuse_io_binding.cc#L318) 调用 `hf3fs_iovcreate2` | owner 持有共享内存，全部 IO 和借用结束后 `destroy()` |
| `make_iovec(shm, mount)` | [Python 创建注册链接](../../hf3fs_fuse/io.py#L76)，扩展调用 `hf3fs_iovwrap` | Python 端管理原 SharedMemory，包装对象管理链接 |
| `make_ioring(...)` | [扩展构造函数](../../src/lib/py/fuse_io_binding.cc#L375) 选择 `iorcreate4` 或 `iorcreate5` | 每个环固定读写方向，有独立共享区和保存进行中切片的数组 |

先把两种 fd 分开。登记文件 fd 是让 C 库能在准备请求时找到目标 inode 和访问模式。另一种“按 fd 注册”指守护进程通过文件描述符取得共享内存和唤醒管道。后者可以关掉，前者仍然需要。文件 fd 未注册时准备请求返回 `-EBADF`，拿只读 fd 准备写入返回 `-EACCES`，环方向不符则为 `-EINVAL`。[准备阶段检查](../../src/lib/api/FuseIo.cc#L1239)发生在申请参数槽之前。

另有 [hf3fs_fuse.high_level](../../hf3fs_fuse/high_level.py#L1) 入口。[set_buffer](../../src/lib/py/high_level_binding.cc#L27) 保存 Python 缓冲对象引用，内部工作线程拥有自己的 [IOV 和读写环](../../src/lib/api/HighLevelFuseIo.cc#L156)。[写入](../../src/lib/api/HighLevelFuseIo.cc#L370) 会将用户字节复制进共享区，[读回](../../src/lib/api/HighLevelFuseIo.cc#L267) 只复制实际返回的字节。比较两套接口时，要把这些复制和工作队列时间也算进去。即使用低层接口，[read_file](../../hf3fs_fuse/io.py#L141) 在没有回调时仍会创建 bytes，在回调模式下则要注意下轮读会覆盖同一块内存。

## 2. 应用与挂载进程如何指向同一段字节

两个进程的虚拟地址可以完全不同。应用把注册时的 16 字节 ID 和相对偏移写入请求，挂载进程按 ID 找本地映射，再加同一个偏移。文件端也类似，实际请求使用 inode ID 和文件偏移。[IoArgs](../../src/fuse/IoRing.h#L31) 中的 userdata 是随完成项原样送回的标记，守护进程无需理解 Python 对象。

<a name="fig-33"></a>

**图 33　两个虚拟地址如何落到同一段共享数据** · [图索引](README.md#按图阅读)

```text
  application              shared ring                FUSE mount

  prepare -----------> IoArgs[i]: bufId, bufOff
                        SQE: i, userdata -----------> resolve bufId
                                                           |
  base A + bufOff                                   base B + bufOff
         |                                                 |
         |               shared data IOV                   |
         +-------------------+         +-------------------+
                             |         |
                             v         v
                 +----------+-----------+----------+
                 |          |   bytes   |          |
                 +----------+-----------+----------+

  consume <---------- CQE: i, result, userdata <----- I/O complete
```

上排传递定位信息，中间是另一块共享映射，下排交还结果。挂载进程用 `i` 找到参数槽，再用 `bufId` 找到缓冲区。完成后，应用凭 CQE 中的 `i` [回收槽位](../../src/lib/api/FuseIo.cc#L1399)，Python 绑定也用它[取回原来的切片](../../src/lib/py/fuse_io_binding.cc#L550)。两个进程可以把同一 IOV 映射到不同的基址 A、B。图中的 `bytes` 由同一偏移定位，文件偏移另由 `fileOff` 给出。

### 两条注册路径

[regModeLocked](../../src/lib/api/FuseIo.cc#L93) 首次使用某挂载点时探测 `3fs-virt/iovs/features`，将决定缓存在进程内。样例 [iov_fd_register](../../configs/hf3fs_fuse_main.toml#L33) 为 false。即使挂载支持，应用也可以在进程启动前用 `HF3FS_USRBIO_FD_REG=0` 选择路径协议。

- **路径注册**使用可由守护进程打开的共享内存路径。典型的是 `/dev/shm` 下的文件。应用在挂载点的 `3fs-virt/iovs` 下创建注册链接，守护进程解析名字中的 UUID、块大小和环参数。Python 的 `make_iovec(shm, ...)` 自己构造路径链接，不能仅凭挂载已启用 fd 注册就假设它在用 memfd。
- **fd 注册**用 `fd:<n>` 标识缓冲，环再带上管道读端编号。[IovsNode](../../src/fuse/virt/IovsNode.cc#L126)接收注册并区分普通缓冲与环。守护进程通过请求进程的文件描述符取得对象，免去双方共享同一个 `/dev/shm` 视图的要求。自动创建路径遇到 `EOPNOTSUPP` 时，[库切回共享内存路径](../../src/lib/api/FuseIo.cc#L379)，其他错误需按原始返回码处理。

[挂载端的 IovTable](../../src/fuse/IovTable.cc#L253) 记录用户、PID、进程启动时间及缓冲类型。普通数据区会交给 [ShmBuf::registerForIO](../../src/lib/common/Shm.cc#L107) 分块注册存储 IO 缓冲。仅存放请求和结果的环不需要这一步。注册可以交给执行器处理，所以单独量 `make_owner_iovec` 的耗时不一定涵盖第一笔 IO 取得内存句柄的等待。

### 一个与文件 chunk 无关的边界

设 8 MiB IOV 的 `block_size` 为 2 MiB，切片从 1.5 MiB 开始，长 1 MiB。整个切片都在 IOV 内，Python 也能构造它。但 [ShmBufForIO::memh](../../src/lib/common/Shm.h#L108) 会比较首尾字节所属注册块，结果分别为 0 和 1，单个请求无法获取一个覆盖它的句柄。这个错误可能到完成项才出现。应在 2 MiB 边界拆成两个 512 KiB 请求，第二个文件偏移同时增加 512 KiB。文件布局的 chunk 边界还会在后面的存储路径单独处理。

## 3. 准备请求时，哪些东西已经对外可见

[共享布局](../../src/fuse/IoRing.h#L181) 中有 SQ 和 CQ 的四个头尾标记、参数数组、完成项数组、提交项数组和同步所需空间。按可用容量 N 申请时，内部使用 N+1 个环位置，用空一格区分满和空。不要靠手算结构体大小分配，可以调用 `ioring.size_for_entries(N)`。Python 包装对象的 `ring.ior.entries` 读取 C 层实际可用容量。

```text
应用进程                               FUSE 挂载进程
alloc 参数槽 i，写 IoArgs[i]
发布 SQE(index=i, userdata) ─────────→ 复制 SQE 到独立 job，推进 sqeTail
                                       读取 IoArgs[i]，查文件和缓冲映射
                                       执行存储 IO，发布 CQE
回收 CQE(index=i, result, userdata) ←── 推进 cqeHead，通知等待者
推进 cqeTail，归还参数槽 i
消费对应的样本，最后把数据区交还缓冲池
```

[普通模式](../../src/fuse/IoRing.h#L273) 在 `prepare` 内写 SQE 并推进 `sqeHead`。如果另一个环触发扫描，挂载进程此时就可以拿到请求。写入数据必须在 prepare 前填完，读入目标从 prepare 起也应由这次请求独占。`submit` 负责提醒守护进程有工作。

[严格批模式](../../src/lib/api/FuseIo.cc#L1078) 先写入尚未发布的位置。[submit](../../src/fuse/IoRing.h#L303) 把这一批最后一个请求的 `ioLen` 最高位置为 1，再一次性推进头指针。取实际长度会屏蔽这个位。[jobsToProcStrict](../../src/fuse/IoRingQueue.cc#L27) 找到批尾后才按整批认领，前提是能为整批预留完成位置。空批次再次 submit 不会重写旧标记。批内 IO 可以分别成功或失败。

Python 绑定里 `batch=True` 走 `iorcreate5`，深度和成批等待设为 0，传给构造函数的 `io_depth` 和 `timeout` 不参与这条路径。普通构造走 `iorcreate4` 并传递这两个参数。`priority` 虽然仍在 Python 签名中，[实现明确忽略它](../../src/lib/py/fuse_io_binding.cc#L389)。

## 4. Doorbell 传递什么，为什么唤醒数对不上请求数

[ringDoorbell](../../src/lib/api/FuseIo.cc#L856) 对 fd 注册的环写一个字节，其他环向提交信号量 post。管道是[每个进程、每个挂载点共享一对](../../src/lib/api/FuseIo.cc#L145)，使用非阻塞写。管道满时里面已有待处理的提醒。这个位置出现的 EAGAIN 和准备请求时的槽位耗尽有不同含义。

守护进程通过 [IoRingDoorbells::wait](../../src/fuse/IoRingDoorbell.cc#L111) 用 epoll 等待多个管道。一次唤醒可读走多个字节，[watchDoorbells](../../src/fuse/FuseClients.cc#L515) 把本轮最多扫描次数限制为 1024。另一条 [IoWatch](../../src/fuse/FuseClients.cc#L528) 路径处理提交信号量，并可在近期活跃时自旋。两者都会进入 [scanIoRings](../../src/fuse/FuseClients.cc#L479)，遍历有未认领 SQE 的环，向工作队列投递任务，持续到该轮没有新任务。

所以一个提醒能推动许多请求，也可能发现没有新请求。尤其是 [wait_for_ios](../../src/lib/api/FuseIo.cc#L1402) 消费 CQE 后还会敲一次门，告诉守护进程完成队列现在有空位。这里不能直接调用 submit，否则等待线程可能把另一个线程尚未准备好的严格批次发布出去。

### io_depth 控制每次怎样取任务

[普通认领逻辑](../../src/fuse/IoRingQueue.cc#L55) 的 `io_depth` 和可用环容量是两个参数。下面假设 CQ 空位足够，当前有 6 个已发布请求，且未触发其他调度限制。

| 配置 | 可以怎样认领 | 尾批影响 |
|---|---|---|
| 0 | 一次取 6 个 | 繁忙时还可能受每环在途任务数、最小认领数等限制 |
| 4 | 先取 4 个 | 剩下 2 个要等新请求凑满，再次敲门也凑不出 4 个 |
| -4，构造时 timeout 为 0 | 先取 4 个，再取 2 个 | 每次上限为 4 |
| -4，构造时 timeout 为 5 | 满 4 个可先走，遇到不足 4 个时开始计时 | 后续检查达到约 5 毫秒后才可取尾批，实际调度还取决于检查时机 |

正深度配成 4，应用只准备 3 个就一直等第一个结果，会互相等待。若业务按变长批次提交，可让应用显式划分严格批次，或使用可处理尾批的深度。构造时的 [timeout 单位是毫秒](../../src/lib/api/FuseIo.cc#L933)，与稍后 Python 等结果的 timeout 分属两段代码。

## 5. 背压算例与乱序完成

令可用容量为 4。[认领时的计算](../../src/fuse/IoRingQueue.cc#L90)为 `可再认领数 = 4 - processing_ - cqeCount()`。这里的 `processing_` 包含已认领但还排在工作队列中的请求。认领前先预留一个未来的完成位置，保证工作线程完成后能写回结果。

| 时刻 | 未认领 SQE | 已认领未完成 | 未收取 CQE | 可再次分配的参数槽 |
|---|---:|---:|---:|---:|
| 应用准备 A、B、C、D | 4 | 0 | 0 | 0 |
| 两个任务各取两项 | 0 | 4 | 0 | 0 |
| 后一个任务先完成 C、D | 0 | 2 | 2 | 0 |
| 应用收取 C | 0 | 2 | 1 | 1 |
| 应用在空槽准备 E | 1 | 2 | 1 | 0 |

[appendSqes](../../src/fuse/IoRingQueue.cc#L6) 把索引和 userdata 复制到 job 后即可推进 SQ 尾指针。慢任务持有自己的副本，后来的提交可以绕环复用 SQ 位置。参数区的索引则一直保留到应用收取 CQE。[测试](../../tests/client/TestIoRingSqReuse.cc#L295)专门构造了 SQ 被取空、CQ 尚未收取时仍然无法申请参数槽的情况。

如果准备时返回 `-EAGAIN`，本次没有成功加入请求。[C 库](../../src/lib/api/FuseIo.cc#L1261)在拿不到参数槽时直接返回，在写入 SQ 失败时会归还已取的槽。Python 端会见到对应的 [OSError](../../src/lib/py/fuse_io_binding.cc#L52)。常用处理是提交已有的请求，收取若干完成项并交付结果，只重试刚才未加入的那一项。正深度模式仍需保证尾批有机会凑齐。

如果 C 的下游还在处理其数据，即使参数槽已经可用，E 也要选择另一块空闲数据区。对于重复利用共享内存的加载器，应分别统计挂起请求数和已交给下游、尚未释放的块数。

## 6. CQE 如何重新变成 Python 对象

[prepare 绑定](../../src/lib/py/fuse_io_binding.cc#L422)先对 userdata 增加一次引用，释放 GIL 后调用 `hf3fs_prep_io`。失败时回退引用，成功时按返回的参数槽编号将传入的 IOV 切片存入 `self->iovs[index]`。切片自身由 [__getitem__](../../src/lib/py/fuse_io_binding.cc#L216) 创建，沿用底层缓冲 ID 并保留基对象引用，只允许步长 1。

挂载进程[检查打开状态和缓冲所有者](../../src/fuse/IoRing.cc#L153)，取得内存句柄，再由 [PioV](../../src/fuse/IoRing.cc#L230) 处理普通文件数据。完成时 [completeSqes](../../src/fuse/IoRingQueue.cc#L183) 把每项结果写回，负的内部错误映射成负 errno，一批只需一次完成信号量通知。不同 job 完成顺序可不同。

[C 等待函数](../../src/lib/api/FuseIo.cc#L1370)先复制完成信息，再通过原子比较更新 `cqeTail`，成功后才计入返回值和释放参数槽。没有足够结果时会用约 1 毫秒的等待片反复检查，超时返回已收到的数量。[Python wait](../../src/lib/py/fuse_io_binding.cc#L488) 再按每个 CQE 的 index 取回先前保存的切片，把 result 写到该对象，重新取得 GIL 后接管 userdata 的引用。

这段代码可以解释几个看起来反常的结果。

- **同一个切片对象重复提交。** result 和 userdata 是回写在切片上的字段。给多个在途请求传同一个对象，返回列表中可能有多个引用指向同一对象，字段被后来结果覆盖。每笔请求都创建独立切片，并让并行读目标互不重叠。
- **不传参数的 wait。** 默认 `min_results=0`、`max_results=0`，内部至少分配一个 CQE，循环至少调用一次 C 接口。这一调用可立即返回空列表或一个结果。只设 `min_results=N` 时，最大值会提升到 N。需要收齐一批时显式设置并累计实际返回数。Python 相对超时可传 `datetime.timedelta`，扩展换算成绝对时间。超时或部分返回不会撤销其余请求。
- **正数也要检查。** IO 成功的 result 表示字节数，可能少于切片长度。读到空洞时还受 [read_hole_zerofill 和禁止读洞标志](../../src/fuse/IoRing.cc#L103)影响。仅消费前 result 字节，不能把复用缓冲区尾部的旧数据拼进当前样本。写入则逐项核对结果，然后按需求同步文件长度，参见[测试中的 force_fsync](../../tests/fuse/usrbio_fd_reg.py#L97)。

[C 接口并发约定](../../src/lib/api/hf3fs_fuse_io.h#L250) 允许同进程的多个线程并发准备普通环，严格批次要求由同一线程准备和提交，多进程共用一个环还需要自行串行化。Python 绑定在原生 prepare 返回后才登记切片，原生 wait 归还参数槽后才取走对应的 Python 引用。不能仅从底层支持并发推出这一层索引交接也完全同步。下面采用一个线程管理一个环，其他线程通过队列接收已完成的结果。C 层另有可选的 [poll 完成 fd](../../src/lib/api/hf3fs_fuse_io.h#L269)，它报告 CQ 可读，仍需调用 wait 收取，不应自行读写或关闭。它与提交方向的 doorbell 管道用途不同。

<a name="flow-33"></a>

### 收齐四项写结果，能发布检查点了吗

把前面的加载器换成检查点写者。一个线程管理容量为 4 的严格批写环，写一个全新的临时文件。仍用 8 MiB 的 IOV，A、B、C、D 四个切片各取一个 2 MiB 注册块的前 1 MiB，缓冲区起点分别是 0、2、4、6 MiB，文件起点却是 0、1、2、3 MiB。设文件 chunk 为 512 KiB，不再细分。沿左边追应用交出的地址，沿中间追一个 job，右边是独立的集群服务。

**全景图 33　四个切片、八个块和最后一次长度确认** · [放大查看](figures/33.svg) · [全景索引](README.md#跨组件图解)

```text
┌────── 写进程  Python / C ──────┐            ┌───── 同机  FUSE 挂载进程 ──────┐              集群
│ 8 MiB IOV，每 2 MiB 注册一块   │            │       映射同一份共享内存       │
│ ┌──────┬──────┬──────┬──────┐  │            │ ┌────────────────────────────┐ │
│ │  A   │  B   │  C   │  D   │  │  共享 IOV  │ │ bufId 加 bufOff 找数据切片 │ │
│ └──────┴──────┴──────┴──────┘  │            │ └────────────────────────────┘ │
│ 每块只用前 1 MiB               │            │ 每笔检查注册区、文件和权限     │
├────────────────────────────────┤            ├────────────────────────────────┤
│ ① prepare 四笔，尚未发布       │            │                                │
│ IoArgs[i] = 缓冲区与文件区间   │            │                                │
│ SQE = (i, userdata)            │  共享 SQ   │ 等到看见批尾，才能认领整批     │
│ ② submit 设置 D 的批尾标志     │───────────►│ jobsToProcStrict 检查 CQ 余量  │
│ 一次推进 sqeHead，通知挂载端   │  doorbell  │    │ 余量不足则本轮等待        │
│                                │            │    ▼                           │
│ SQ 位置可重用                  │◄─ sqeTail ─│ ③ 复制四项至一个 IoRingJob     │
│ 参数槽和数据切片仍占用         │            │    │                           │      ┌──── Storage ─────┐
│                                │            │    ▼                           │      │ 按链分组         │
│ 应用可做其他工作               │            │ PioV 逐项拆成两个 512 KiB 写   │─────►│ 链头接收         │
│ 保留 A 至 D，不覆盖任何切片    │            │ A 0,1   B 2,3   C 4,5   D 6,7  │      │ 副本转发与提交   │
│                                │            │ finishIo 按原请求合并八个结果  │◄─────│ 返回逐项结果     │
│                                │            │    │                           │      └──────────────────┘
│                                │  共享 CQ   │    ▼ finishWrite               │
│ ④ wait 取回完成项              │◄── CQE ────│ completeSqes 写四项并通知一次  │
│ 推进 cqeTail，归还参数槽       │            │                                │
│ 按 i 取回切片和 result         │            │                                │
├────────────────────────────────┤            ├────────────────────────────────┤
│ ⑤ 核对 A、B、C、D 各 1 MiB     │            │                                │      ┌────── Meta ──────┐
│ ├─ 缺项或失败，禁止发布        │            │                                │      │ 返回文件属性     │
│ └─ 全对，force_fsync(fd)       │── ioctl ──►│ 独占本挂载的 inode 门锁        │─────►│ 与截断版本       │
│                                │            │    │ 查长可带提示              │      └──────────────────┘
│                                │            │    ▼                           │      ┌──── Storage ─────┐
│                                │            │ stat 后按布局查询相关链        │─────►│ 取末块位置       │
│                                │            │ 取最大末端，附上截断版本       │◄─────│ 与块内长度       │
│                                │            │    │                           │      └──────────────────┘
│                                │            │    ▼                           │      ┌────── Meta ──────┐
│                                │            │ sync 交由 Meta 确认长度        │─────►│ 合并或回查       │
│ 检查同步和关闭的结果           │◄── 应答 ───│ 若提示取不到，由 Meta 查长     │◄─────│ 必要时更新 inode │
│ ⑥ 报告本分片的完成状态         │            │                                │      └──────────────────┘
└────────────────────────────────┘            └────────────────────────────────┘

    协调者等齐所有分片并写好清单 ──► rename 版本目录 ──► 替换 latest 链接 ──► 评测机固定版本读取
```

**① 和 ② 先交参数，再通知。** B 的 `IoArgs` 带着 2 MiB 的缓冲区偏移与 1 MiB 的文件偏移。[SQE](../../src/fuse/IoRing.h#L53) 只带参数槽号和 userdata。这里的 `prepare` 走 [addSqeOnly](../../src/fuse/IoRing.h#L290)，不会前移公开的队头。[submit](../../src/lib/api/FuseIo.cc#L1322) 标记最后一笔并整体发布，随后通过管道或信号量唤醒挂载端。把 B 改成从 IOV 的 1.5 MiB 读满 1 MiB 会怎么样？它会跨注册边界，[取句柄](../../src/lib/common/Shm.h#L108)就可能失败，此时还轮不到 PioV 按文件 chunk 切分。

**③ 和 ④ 两种槽位分开归还。** 空环正好有四个可预留的完成位置。[认领整批](../../src/fuse/IoRingQueue.cc#L27)后，挂载进程[复制 SQE 并前移 tail](../../src/fuse/IoRingQueue.cc#L6)，此时 SQ 可以为空，四个参数槽仍全部占用。B 拆成块 2 和 3，两笔 [WriteIO](../../src/fuse/PioV.cc#L149) 携带同一个批内下标。即使块 3 先到，应用也不会收到两个 B。[逐项汇总](../../src/fuse/IoResult.h#L12)后，挂载端先 [finishWrite](../../src/fuse/IoRing.cc#L382)，再按原 SQE 顺序[写出四条 CQE](../../src/fuse/IoRingQueue.cc#L183)。应用成功消费对应 CQE 才能归还参数槽。写缓冲里若还保留着应用重试要用的唯一副本，也要等决定是否重试再覆盖它。

**⑤ 为什么查到 4 MiB 仍然可能缺数据。** 在纸上删掉 B 对应的两次写，保留 D。即使只有 A、C、D 写入成功，最后一个块的编号仍是 7。[沿各链取逻辑末端最大值](../../src/fbs/meta/FileOperation.cc#L46)，结果仍是 `7 × 512 KiB + 512 KiB = 4 MiB`。这说明查长能回答最后一个字节在哪里，不能证明中间每段都存在。上图的发布协议要求四个区间分别匹配预期长度，出错或短写都停止发布。等待超时而结果未收齐时，仍要保留在途请求的缓冲区。

**⑥ 文件长度与版本入口由不同的操作确认。** 走[回归示例使用的 force_fsync](../../tests/fuse/usrbio_fd_reg.py#L97) 时，Python 通过 [ioctl](../../src/lib/py/fuse_io_binding.cc#L119) 进入挂载端的 [ForceFsync](../../src/fuse/AsyncFuse.cc#L3697)。它[独占本挂载的 inode 门锁](../../src/fuse/AsyncFuse.cc#L884)，跳过普通写提示。[默认配置](../../configs/hf3fs_fuse_main.toml#L24)下，挂载端先取最新属性，再[直接向 Storage 查长](../../src/client/meta/MetaClientImpl.cc#L1662)。若取属性失败、查询失败或结果比已有长度短，就[不给提示](../../src/fuse/AsyncFuse.cc#L599)，留给 Meta 根据事务内证据判断。可用 `fuse.force_fsync_length_hint` 的 `hinted`、`stat_failed`、`query_failed`、`shorter` 区分这四条路径。整个过程只解决该文件的长度问题。等全部写者确认后，应用再[发布版本目录并替换入口](35-casebook.md#fig-35)。

## 7. 最小读实验

在已安装与挂载进程兼容的 Python 扩展、准备好可读的普通 3FS 文件后，把路径作为脚本第一个参数。选择内容已稳定、大小至少 8192 字节的连续文件。示例用两个独立切片反向映射文件位置，故意让缓冲偏移与文件偏移不同。适合在测试环境看对象关联，示例无超时等待，依赖健康的挂载与存储服务。

```python
import os
import sys
import hf3fs_fuse.io as io

path = sys.argv[1]
mount = io.extract_mount_point(path)
size = 4096
buf = io.make_owner_iovec(mount, 2 * size)
ring = io.make_ioring(mount, 2, for_read=True, batch=True)
fd = os.open(path, os.O_RDONLY)
try:
    io.register_fd(fd)
    try:
        ring.prepare(buf[:size], True, fd, size, userdata=(0, size))
        ring.prepare(buf[size:2 * size], True, fd, 0, userdata=(size, 0))
        ring.submit()
        done = ring.wait(min_results=2, max_results=2)
        assert len(done) == 2
        assert {item.userdata for item in done} == {(0, size), (size, 0)}
        for item in done:
            buffer_off, file_off = item.userdata
            if item.result < 0:
                raise OSError(-item.result, os.strerror(-item.result))
            assert item.base_off == buffer_off
            assert item.result == size
            assert bytes(item) == os.pread(fd, size, file_off)
            print(buffer_off, file_off, item.result)
        del item, done
    finally:
        io.deregister_fd(fd)
finally:
    os.close(fd)
    del ring
    buf.destroy()
```

预期输出包括 `0 4096 4096` 与 `4096 0 4096`。用 userdata 关联结果，即使改成多个独立批次也不依赖返回顺序。示例用 `bytes` 和 `pread` 做内容核对，会引入额外复制和 IO，测吞吐时应移出计时段。生产程序还要处理提交或等待中途异常，先确认已发布请求的状态并排空，再销毁缓冲。不能照搬正常路径的释放顺序去处理仍有在途请求的超时。

## 8. 跨挂载复用和异常退出

[跨挂载测试](../../tests/fuse/iovshare.py#L146)先用 A 的读环装入 owner IOV，再用 `iovshare` 把该缓冲注册到 B，在 B 的独立写环使用。注册名在原 UUID 和可选块大小后追加 `.s`。同一片字节在两个守护进程分别建立映射，可以省掉重新复制，但仍要等 A 的读完成才允许 B 读走，并等 B 完成才能复用。

[hf3fs_iovshare](../../src/lib/api/FuseIo.cc#L676) 拒绝没有底层持有句柄的 wrapped IOV、环本身以及指向同一个挂载守护进程的别名。重复分享到同一目标会返回 `EEXIST`。如果源使用 memfd，目标只支持路径注册，这块既有内存无法自动变成一个有路径的文件，返回 `EOPNOTSUPP`。[iovunshare](../../src/lib/api/FuseIo.cc#L798) 只删目标的共享注册。收齐 B 的完成项后先 unshare，等所有借用结束再 destroy owner。Python 的共享句柄会[持有源对象引用](../../src/lib/py/fuse_io_binding.cc#L285)，显式 destroy 仍会解除映射，已经导出的 memoryview 也应先释放。

进程崩溃时，库通过 [rememberIovDir](../../src/lib/api/FuseIo.cc#L55) 持有的目录 fd 提供清扫机会。[releasedir](../../src/fuse/virt/IovsNode.cc#L277) 等同一所有者最后一次目录打开释放，核对 PID 和进程启动时间，再移除对应注册。清扫共享句柄不会删除 owner 的共享文件。fork 后继承已有目录 fd 会影响归属和释放时机，[接口说明](../../src/lib/api/hf3fs_fuse_io.h#L145) 特别提醒在打开目标 iovs 目录之前 fork 的条件。让长期存活的所有者进程负责注册和注销，能简化这类问题。Python userdata 的指针也只适合返回原解释器进程使用。

## 9. 可验证的性能假设

| 想验证什么 | 可观测量和实验入口 |
|---|---|
| 先认领是否会让旧任务读到被重用的 SQE | [TestIoRingSqReuse](../../tests/client/TestIoRingSqReuse.cc#L101) 延迟首个任务启动，另看[绕环后旧任务不能扩展](../../tests/client/TestIoRingSqReuse.cc#L229) |
| Python 引用能否跨越异步执行 | [fuse_io.py](../../tests/fuse/fuse_io.py#L86) 连续准备 64 项，删除原始引用、触发垃圾回收，再检查弱引用何时消失 |
| fd 注册是否真正生效 | [usrbio_fd_reg.py](../../tests/fuse/usrbio_fd_reg.py#L1) 对照两个 fd 挂载和一个路径挂载，核对链接、进程映射及真实读写 |
| 缓冲区、打开模式和用户是否匹配 | [usrbio_access.py](../../tests/fuse/usrbio_access.py#L39) 等待异步 RELEASE 生效，比较实际文件打开状态与守护进程检查结果 |
| 合并是否改善吞吐 | 对照[样例参数](../../configs/hf3fs_fuse_main.toml#L26)和 [startJob](../../src/fuse/IoRingQueue.cc#L138)，分别记录 `fuse_io.extended_ios`、完成延迟、每次收取项数、应用端 EAGAIN 次数和 CPU 占用 |

最后一项要固定请求大小、并发环数和下游消费速度。扩展只针对深度为 0 的非严格任务，且可被最大项数和字节数限制。样例 `io_job_extend_cap=0` 时不会扩展。若瓶颈是应用拿到结果后长时间不释放数据区，提高服务端任务并发可能只会更早耗尽缓冲池。集成测试的[分组入口](../../tests/fuse/run.sh#L1256)还会检查 Python 扩展和测试二进制是否存在，判断覆盖率时要同时检查跳过信息。
