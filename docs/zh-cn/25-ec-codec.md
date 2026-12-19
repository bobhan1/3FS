# 25 纠删码的字节布局、ISA-L 编码与单片重建

[返回导读](README.md)

一份 13 字节的数据按 4+2 编码，为什么需要 24 字节的缓冲？丢一片只想读 2 字节，必须先找回整个对象吗？同样使用 ISA-L，为什么通用 Blob 还要先创建一个 liberasurecode 实例？本章把这几个问题连起来，从内存地址追到真正参与计算的字节。放置和故障恢复流程见[第 05 章](05-erasure-coding.md)，KVCache 的对象生命周期见[第 06 章](06-kvcache.md)。

## 1. 先分清三个入口

| 入口 | 输入与所有权 | 结果交给谁 |
| --- | --- | --- |
| [IErasureCode](../../src/erasure_coding/IErasureCode.h#L23) 和 [ErasureCode](../../src/erasure_coding/ErasureCode.cc#L89) | 向 liberasurecode 传入连续数据，库分配带片头的数据片、校验片 | 返回持有库分配结果的对象，`getRef` 提供跳过片头的视图 |
| [IsalErasureCodeHelper](../../src/erasure_coding/IsalErasureCodeHelper.h#L52) | 调用者提供连续数据区和校验输出区，或直接给两组分片指针 | ISA-L 写进指定的校验输出区或单片恢复区 |
| [blob::encodeFragments](../../src/client/storage/blob/ECEncode.cc#L11) | 接收 RDMA 数据缓冲和若干校验缓冲，切片、补零、调用 helper | 每片返回 `RDMABuf` 视图和覆盖整片的校验值，可继续构建存储 IO |

[通用 Blob 写入](../../src/client/storage/blob/Encode.cc#L135)对 `ISA_L_RS_VAND` 和 `ISA_L_RS_CAUCHY` 走直接编码，其他类型尝试委托给 liberasurecode。后者会逐片对比数据部分，把库生成的校验部分复制到注册内存。通用 Blob 的范围重建仍然走 `IErasureCode::reconstruct`。[KVCache 的 ecEncode](../../src/client/kvcache/KvCacheWrite.cc#L1027) 则从连续缓冲尾部切出校验区，编解码都走 ISA-L helper。

[helper 的创建条件](../../src/erasure_coding/IsalErasureCodeHelper.cc#L79)为 `k > 0, m > 0, k+m ≤ 256` 且编码类型受支持。这个 256 不能用作所有调用者的配置上限。仓库附带的 liberasurecode 定义 [EC_MAX_FRAGMENTS 为 32](../../third_party/liberasurecode/include/erasurecode/erasurecode.h#L35)，[创建实例](../../third_party/liberasurecode/src/erasurecode.c#L287)时实际执行该约束。[prepareFragments](../../src/client/storage/blob/Encode.cc#L242) 在申请校验区以前就检查通用实例，保证即使写入能走直接编码，读和后续分片操作也有可用实例。仅看 helper 的参数检查容易误判整条路径能接受哪些布局。

## 2. 摊开 13 字节的内存

令逻辑长度为 L，数据片 k 个，校验片 m 个。令 `F = ceil(L / k)`，数据区大小 `kF`，校验区大小 `mF`，补零数量 `P = kF - L`。对正的 L，`0 ≤ P < k`。以下数值是十六进制字节，区间使用十进制半开偏移。

```text
L = 13, k = 4, m = 2, F = 4, P = 3

片号     区间        字节
D0      [ 0,  4)    01 02 03 04
D1      [ 4,  8)    05 06 07 08
D2      [ 8, 12)    09 0a 0b 0c
D3      [12, 16)    0d 00 00 00
P0      [16, 20)    根据矩阵第 4 行计算
P1      [20, 24)    根据矩阵第 5 行计算
```

直接用 `ceil(13 × 6 / 4)` 会得到 20，短了 4 字节。必须先对每片长度取整，再乘片数。更小的边界是 `L=1, k=4, m=2`，此时后三个数据片完全由补零构成。即使应用只使用 1 字节，连续工作区也需 6 字节。这里计算的是编解码净载荷，不包含元数据、协议头、磁盘分配粒度和额外副本。

[连续接口](../../src/erasure_coding/IsalErasureCodeHelper.cc#L123)在数据区末尾执行 `memset`，必须保证 `[L,kF)` 可写。把只分配了 L 字节的只读视图交给它，再另外分配 mF 字节校验区，仍然不满足契约。[指针数组接口](../../src/erasure_coding/IsalErasureCodeHelper.cc#L157)则接收 k 个已经补齐的输入，各自至少 F 字节，另给 m 个可写输出。前者拒绝零长度，后者把 `blockSize=0` 作为空操作直接返回。

[RDMA 包装](../../src/client/storage/blob/ECEncode.cc#L28)先检查数据区能覆盖 kF，再补零并对每片调用 `subrange`。当 DMA 池按更大的尺寸提供校验缓冲时，代码会再次截到 F，否则片尾多出的字节会改变校验范围。[tailParityBufs](../../src/client/storage/blob/ECEncode.cc#L79)要求整个缓冲能装下 `(k+m)F`。通用 Blob 的 [prepareFragments](../../src/client/storage/blob/Encode.cc#L249) 允许只给足数据区，再从 DMA 池另借 m 个校验区。`parityAlloc` 由调用者持有，后续 IO 使用这些地址时仍需保持分配有效。

所谓零拷贝在这里有明确边界，输入分片不必逐个复制，编码器能把校验结果直接写到发送缓冲。补零、生成校验片、计算每片 CRC 仍要访问内存。另一种生命周期陷阱出现在 [EncodeFragments::getRef](../../src/erasure_coding/ErasureCode.cc#L28)，返回的 `span` 引用库分配的内存，拥有者析构后会执行 `liberasurecode_encode_cleanup`。仅保存返回的视图无法延长底层数据寿命。

## 3. 两个校验片怎么来

[初始化](../../src/erasure_coding/IsalErasureCodeHelper.cc#L56)按编码类型调用 `gf_gen_rs_matrix` 或 `gf_gen_cauchy1_matrix`，生成一个 `(k+m) × k` 的矩阵 G。系统码保留原数据，因此前 k 行是单位矩阵。后 m 行才是生成校验片所需的系数。代码把矩阵指针向后跳过 `k × k` 个字节，从第一条校验行开始调用 `ec_init_tables`。

对每个片内偏移 t，取出 `D0[t] … D(k-1)[t]` 组成向量 D。编码得到 `Y = G × D`。对应到一个校验字节，下面的计算式可在[静态库测试的逐字节参考实现](../../tests/erasure_coding/TestStaticIsal.c#L35)中找到。

```text
P[r][t] = gf_mul(G[k+r,0], D0[t])
        XOR gf_mul(G[k+r,1], D1[t])
        XOR ...
        XOR gf_mul(G[k+r,k-1], D(k-1)[t])
```

`gf_mul` 是字节有限域上的乘法，加法用异或。对 13 字节例子的片内偏移 1，四个输入是 `02, 06, 0a, 00`，其中最后一个系数乘到零，贡献为零。若用一行全 1 的系数做演示，输出为 `02 XOR 06 XOR 0a XOR 00 = 0e`。真实系数按编码类型和具体行读取，不能把任意校验片都当作简单异或。关键性质是**偏移 t 的结果只依赖各输入片相同偏移 t 的字节**。这个性质直接决定后面为何能只恢复一段范围。

helper 持久保留 `(k+m) × k` 字节矩阵和 `32 × k × m` 字节查表区。4+2 是 24 加 256 字节，8+4 是 96 加 1024 字节，均未计对象和分配器开销。表尺寸只依赖编码参数，与对象大小无关。因此对大量小对象，复用已经初始化的表尤其值得关注。

## 4. 同一个编码参数为什么会有两份缓存

[ISA-L helper 缓存](../../src/erasure_coding/IsalErasureCodeHelper.cc#L95)以 `(type,k,m)` 为键。先拿读锁，未命中时在锁外建矩阵和表，最后持写锁 `emplace`，返回容器中的实例。两个线程同时首次访问时可能各建一份，只有一个结果留在缓存。之后编码和重建只读实例状态，每个请求自己管理缓冲与临时变量。[KVCache 启动阶段](../../src/client/kvcache/KvCacheClient.cc#L387)还会根据映射预建 helper。

[Blob 层的工厂](../../src/client/storage/blob/ErasureCode.h#L15)以完整 `EncodingArgs` 为键，包含 `wordSize`。读锁未命中后先获取写锁，再查一次并在锁内创建。源代码解释了差异，liberasurecode 有进程级描述符注册表，两个重复实例中落败的那个随即析构，会引入与其他线程查询描述符并发的创建和销毁。对它照搬 helper 的锁外初始化会破坏这层生命周期约束。

此外 [getCachedInstance](../../src/client/storage/blob/ErasureCode.h#L49) 在线程本地缓存实例和对齐大小，命中后减少共享锁和反复查库的开销。[BlobMeta::getErasureCode](../../src/client/storage/blob/Blob.h#L205) 以全局对象长期存活为前提，向单次 IO 暴露裸指针，并要求这里的 `alignSize` 为 1。若将来给全局缓存加容量淘汰，需首先重新证明线程本地对象和跨协程的裸指针在 IO 完成前仍然有效。

## 5. 恢复一片为什么只需要一个输出行

取 4+2 布局，数据片编号 0 到 3，校验片编号 4、5。假设只拿到片 `[5, 2, 0, 4]`，要恢复 D1 与 D3。按 [reconstruct](../../src/erasure_coding/IsalErasureCodeHelper.cc#L179) 的顺序逐步走。

1. 检查目标编号、输入计数和输出指针。构造以片号索引的 `available[256]`，超范围编号被忽略，重复编号落到同一槽。若目标本来就在其中，函数直接复制。若目标缺失，则按编号升序取前 k 个非空槽，本例为 `[0,2,4,5]`，同时重排对应的数据指针。
2. [抽取矩阵行](../../src/erasure_coding/IsalErasureCodeHelper.cc#L229)。依次复制 G 的第 0、2、4、5 行，得到 4×4 矩阵 A。每个偏移处手中的字节向量为 `Z = [D0,D2,P0,P1]`，满足 `Z = A × D`。若把收到的字节保持网络完成顺序，却把系数行排成片号顺序，等式就不再成立。
3. 调用 `gf_invert_matrix` 得到 `A⁻¹`。由于 `D = A⁻¹ × Z`，恢复 D1 只需抽出逆矩阵的第 1 行。把这行交给 `ec_init_tables(k,1,...)`，复用编码函数 `ec_encode_data` 直接产生一个输出片。恢复 D3 则用第 3 行。
4. 若另一次故障缺的是校验片，例如使用 `[0,1,3,4]` 恢复 P1，就要先算 `G[5,:] × A⁻¹` 作为恢复行。对应[代码](../../src/erasure_coding/IsalErasureCodeHelper.cc#L242)的双层循环，外层遍历列，内层用 `gf_mul` 和异或累加，再走相同的单输出编码函数。

<a name="fig-25"></a>

**图 25　同一组幸存片如何分别恢复 D1 和 D3** · [图索引](README.md#按图阅读)

```text
           Arrivals: 5,2,0,4  (P1,D2,D0,P0)
                             |
           +-----------------+-----------------+
           v                                   v
    reconstruct(1)                      reconstruct(3)
    ids: 0,2,4,5                        ids: 0,2,4,5
    Z: D0,D2,P0,P1                      Z: D0,D2,P0,P1
    A: G[0,2,4,5]                       A: G[0,2,4,5]
           |                                   |
           v                                   v
    gf_invert_matrix                    gf_invert_matrix
    row 1 of A^-1                       row 3 of A^-1
           |                                   |
           v                                   v
    ec_encode_data --> D1               ec_encode_data --> D3
```

两列对应 KVCache 依次发起的两次调用。每列的 `Z` 和 `A` 都按相同片号排列，`G[0,2,4,5]` 表示抽取四行。沿两列向下看，直到从逆矩阵取出恢复行时，目标片号才让两条计算路径出现分歧。

再看一个能手算的 2+1 教学例子。令校验行是 `[1,1]`，某列的 D0、D1 为 `35` 和 `a6`，得到 P0 为 `93`。仅有 D0、P0 时，A 的两行是 `[1,0]`、`[1,1]`，在上述运算下 A 的逆仍是它自己。恢复行 `[1,1]` 得到 `35 XOR 93 = a6`。大对象只是把同样的行运算应用到连续的许多列。

计数达到 k 也不必然能解码。输入 `[0,0,4,5]` 的数组长度为 4，目标 D1 缺失时只有三个不同来源，函数会返回 `not enough unique fragments`。若矩阵求逆失败也会返回错误，此函数没有继续枚举另一组 k 片。它接收的是裸字节和片号，不能检查哪些片属于同一个版本。这个条件必须由上层提前保证。

[KVCache 的解码循环](../../src/client/kvcache/KvCacheRead.cc#L101)优先选可用数据片，用校验片补足 k 个输入。全是数据片则直接返回。上面的 D1、D3 都缺失时，它会用同一组输入分别调用两次 helper，每次都新建两个 `k × k` 数组并求逆。可研究的优化是在一次请求内复用逆矩阵，构造多个恢复行一起输出。应分别测单片故障和多片故障，并检查新增缓冲、错误处理与向量化收益。当前源码并未做这种合并。

## 6. 部分读取的实际放大

普通 Blob 的 [getECRanges](../../src/client/storage/blob/ECReadInternal.h#L123) 把对象区间与每片区间求交，再减掉即将被覆盖的部分，最后转换为片内偏移。若读 `[0,16)`，同一片内打算覆盖 `[4,8)`，需要读回的只有 `[0,4)`、`[8,16)`。显式的整片修复则[拒绝同时带覆盖区间](../../src/client/storage/blob/ECRead.cc#L343)，因为后面会核对完整片的内容。

考虑 4+2，片长 1 MiB，读取完全落在 D1 内的一段 4 KiB。D1 可用时，范围计划只有那一片的 4 KiB。D1 所在链不可用时，[重建计划](../../src/client/storage/blob/ECRead.cc#L55)把这段按编解码对齐要求扩展，从其余可用片中选 4 个，都读相同的片内区间。[选片函数](../../src/erasure_coding/ErasureCode.cc#L159)优先包含本来就要读的健康片，剩余所需从候选里抽样。本例按 1 字节对齐，净载荷为 16 KiB，额外 12 KiB，尚未计协议头和设备层读放大。

如果改成读取整个 4 MiB 对象，仍然只缺 D1，需要 D0、D2、D3 加一个校验片。原本就要读的三片与重建需要的区间[合并去重](../../src/client/storage/blob/ECRead.cc#L31)，计划总量仍是 4 MiB。此时字节放大为零，但会增加解码、内存访问和等待其他链的成本。由此也能看出，直接给所有降级读套一个固定的 k 倍放大系数会严重高估大范围请求。

[createReads](../../src/client/storage/blob/ECRead.cc#L115) 先统计最终区间数，给扁平 IO 数组和 IOBuffer 数组预留容量。前者有被引用的 `span`，后者的元素地址被 IO 保存，扩容可能使这些引用失效。可落在最终数据区的范围直接指向调用者缓冲，额外大范围优先复用尾部空间，再取池中缓冲。[finishRead](../../src/client/storage/blob/ECRead.cc#L168) 先查已读区间是否覆盖目标，避免重复复制。只有缺失范围才收集覆盖相同列的片段，调用通用重建接口并拷出需要的子区间。

## 7. KVCache 以额外读换取什么

[KVCache::readEC](../../src/client/kvcache/KvCacheRead.cc#L727)要求缓冲容纳所有 `k+m` 片，因为后续可能退到全片扫描。实际首轮读取数量由[选择函数](../../src/client/kvcache/KvCacheRead.cc#L54)决定，为 `min(k + min(extra,m), 可用链数)`。可用链少于 k 就提前失败。默认[额外片数为 0、优先读数据片的概率为 1](../../src/client/kvcache/KvCacheClient.h#L1159)。

在 4+2、每片 1 MiB 时，`extra=1` 且所有链可用，首轮向 5 片发读，净请求量比只读 4 片多 25%，用户工作区仍需 6 MiB。[ReadQuorum](../../src/client/kvcache/KvCacheRead.cc#L766)按组 ETag 统计有效结果，凑齐 k 个后可以停止重试剩余请求。这不保证立刻取消所有已经发出的 IO。若返回 5 个成功状态却只有 3 个 ETag 正确，仍会进入[全片扫描](../../src/client/kvcache/KvCacheRead.cc#L802)。匹配版本的 4 个里若有校验片，就在缓冲里缺失的数据槽直接恢复。

[结果分类](../../src/client/kvcache/KvCacheRead.cc#L30)将 ETag 不一致和明确缺片归入确定性失败，其他 IO 错误归入暂时失败。恢复出用户数据和修复存储分片是两个步骤，后者由[读后修复逻辑](../../src/client/kvcache/KvCacheRead.cc#L830)按条件触发。简单地把一次超时也视为磁盘内容损坏，会把暂时的负载尖峰变成额外写压力。

## 8. CRC 究竟覆盖哪些字节

回到 13 字节例子。元数据里保存的是原始 13 字节的 CRC。每个数据片的 CRC 覆盖 4 字节，按顺序合并四个结果，相当于校验了 16 字节。直接比较会误报。正确的对照是把原 CRC 与三个零字节的 CRC 按长度合并。只合并数据片，不能再把两个校验片的 CRC 追加进去。

- Blob 写入的 [verifyFragmentChecksums](../../src/client/storage/blob/Encode.cc#L162) 比较这两侧，用于发现初次算 CRC 后、编码读取缓冲期间发生的内容变化。它不能代替调用者在异步写完成前对源缓冲的独占管理。
- KVCache 开启读取校验后，[verifyECDataChecksum](../../src/client/kvcache/KvCacheRead.cc#L161) 优先复用数据 IO 返回的 CRC，恢复出的片则从内存重新计算，再补齐期望侧的零字节。
- 通用 Blob [完整读取](../../src/client/storage/blob/ECRead.cc#L619)按实际请求字节与 BlobMeta 比较。显式修复还可执行[额外校验](../../src/client/storage/blob/ECRead.cc#L231)，利用手中已有的完整片和刚恢复的片，在本地重算缺失的数据片。若手边完整片少于 k，或校验类型为 NONE，则会跳过此项。小范围读成功不代表已经验证整份对象。

## 9. 用测试把兼容性、恢复能力和成本分开

在完成依赖准备和测试构建配置的仓库根目录执行。构建关系可查 [ISA-L](../../cmake/ISAL.cmake#L19)、[liberasurecode](../../cmake/LibErasureCode.cmake#L24) 与[测试目标](../../tests/erasure_coding/CMakeLists.txt#L1)。

```bash
cmake --build build/dev --target test_static_isal test_erasure_coding -j 4
./build/dev/tests/test_static_isal
./build/dev/tests/test_erasure_coding --gtest_filter='TestIsalHelper.*:TestErasureCoding.PartialReconstruct:TestErasureCoding.CachedFactoryConcurrentCreate'
cmake --build build/dev --target test_storage_blob_client test_kvcache_client -j 4
./build/dev/tests/test_storage_blob_client --gtest_filter='BlobClientTestBase.CorruptBufferDuringDirectWriteEC:BlobClientTestBase.WriteEncodeAndReconstruct'
./build/dev/tests/test_kvcache_client --gtest_filter='KvCacheFragmentLossTest.*'
```

1. [静态库用例](../../tests/erasure_coding/TestStaticIsal.c#L47)拦截动态装载调用，验证两种 ISA-L 后端可以直接完成编码、解码和重建。它还在源指针数组末尾放置不可读页，检查库只访问约定的 k 个源指针。
2. [逐字节对照](../../tests/erasure_coding/TestErasureCoding.cc#L365)覆盖短于 k、刚好整分、补零、分散校验区等情况。只测“自己写、自己解”不足以发现新实现与旧数据格式不一致。[枚举用例](../../tests/erasure_coding/TestErasureCoding.cc#L535)对 4+2 的每种矩阵检查 15 组四片子集，每组恢复余下 2 片，共 30 次单片比较。结论仅覆盖测试中列出的参数。
3. [写缓冲变化测试](../../tests/storage/blob/TestBlobClientInterface.cc#L2265)在定义 `NDEBUG` 时会跳过，要确认实际构建类型。再对照 [KVCache 丢片用例](../../tests/kvcache/TestKvCacheClient.cc#L2219)，区分读恢复成功、超过冗余能力和修复是否落盘。
4. 做性能实验时固定对象总字节与并发度，先改变请求范围，再独立改变丢片数和 `extra`。Blob 用[重建额外字节与片数](../../src/client/storage/blob/ECRead.cc#L444)核对计划，KVCache 用[完整扫描次数和解码字节](../../src/client/kvcache/Metrics.cc#L36)核对退化路径，同时记录 CPU、实际网络流量和 P99。若全对象降级读的额外字节接近零而 CPU 显著上升，应优先区分矩阵求逆、校验重算和内存复制，不能仅凭吞吐下降认定带宽已饱和。
