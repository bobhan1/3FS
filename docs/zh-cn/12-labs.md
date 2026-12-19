# 12 不搭集群也能验证的四个实验

[返回导读](README.md) · [放置与路由](08-placement.md) · [性能分析](10-performance.md) · [进阶实验](31-deep-labs.md)

在仓库根目录执行。实验 1、2、4 只需 Python 3 标准库，实验 3 需要较新的 Rust（本次使用 rustc 1.98.1）。所有输入都写在命令里，实验 1 和 3 直接调用仓库源码。它们验证局部性质，不访问集群，不需要下载依赖，也不测硬件性能。

## 1. 容量一样，掉盘后的影响会一样吗

试着构造一个反例。七台节点各占三条链，每条链三个副本，每台使用相同容量。比较两种布置。第一种把 0、1、3 在模 7 下循环平移，第二种把三个相邻点 0、1、2 平移。调用部署工具自带的 [verify](../../deploy/data_placement/src/model/bibd_verify.py#L45)。

```bash
python3 -B - <<'PY'
from collections import Counter
from itertools import combinations
from runpy import run_path

verify = run_path('deploy/data_placement/src/model/bibd_verify.py')['verify']
for label, v, blocks, r, expected in [
    ('five', 5, list(combinations(range(5), 3)), 6, {3: 10}),
    ('balanced', 7, [{i, (i+1)%7, (i+3)%7} for i in range(7)], 3, {1: 21}),
    ('adjacent', 7, [{i, (i+1)%7, (i+2)%7} for i in range(7)], 3, {0: 7, 1: 7, 2: 7}),
]:
    rows = [{j for j, b in enumerate(blocks) if i in b} for i in range(v)]
    errors, spread, lo, hi, hist = verify(rows, v, len(blocks), r, 3)
    assert not errors and hist == expected, (errors, hist)
    peers = Counter(x for b in blocks if 0 in b for x in b if x != 0)
    extra = [peers[i] / 2 for i in range(1, v)]
    assert sum(extra) == r
    print(label, hist, extra)
PY
```

| 输出 | 所有节点对的同链次数分布 | 0 号故障后各幸存者增量 |
| --- | --- | --- |
| five | 10 对各 3 次 | 1.5、1.5、1.5、1.5 |
| balanced | 21 对各 1 次 | 0.5、0.5、0.5、0.5、0.5、0.5 |
| adjacent | 0、1、2 次各 7 对 | 1、0.5、0、0、0.5、1 |

<a name="fig-12"></a>

**图 12　总增量相同，最忙的节点多承受多少** · [图索引](README.md#按图阅读)

```text
                     survivors after node 0 fails
             +-----+-----+-----+-----+-----+-----+
 node        |  1  |  2  |  3  |  4  |  5  |  6  |   sum   peak
             +-----+-----+-----+-----+-----+-----+
 balanced    |  #  |  #  |  #  |  #  |  #  |  #  |    3    0.5
 adjacent    | ##  |  #  |     |     |  #  | ##  |    3    1.0
             +-----+-----+-----+-----+-----+-----+
               # = 0.5 unit of extra read load
```

先遮住右边两列，只看 1 号和 6 号。在相邻放置中，它们各与 0 号同链两次，因而各接走两份半单位的读。用脚本中的 `peers` 可以直接核对格子里每个 `#` 的来源。

假设 0 号原本每条链承担 1 单位读，故障后在同链的两个节点均分。后两种的总增量都是 3，相邻放置的峰值却是均衡放置的两倍。再把一条链的权重改成 10，可以观察到即使同伴数均衡，也不能推出实际字节均衡。这里按节点检查，不包括机架、交换机和多盘共用主机的约束。

## 2. 用独立公式推导渐进条带

[生产算法](../../src/fbs/meta/Schema.cc#L208) 按 chunk 序号计算槽位。下面换一个方向，按阶段生成槽位序列，和 [ExactStageBoundaries](../../tests/meta/TestProgressiveStripe.cc#L83) 的已知边界比对。这是独立模型，未调用 C++ 实现。

```bash
python3 -B - <<'PY'
from collections import Counter

def stages(width, quota, growth):
    used = 0
    while used < width:
        end = min(width, max(1, used * growth))
        yield list(range(used, end)) * quota
        used = end

slots = []
for group in stages(200, 8, 4):
    print(len(slots), len(slots)+len(group), min(group), max(group))
    slots.extend(group)
assert len(slots) == 1600
assert Counter(slots) == {i: 8 for i in range(200)}
assert [slots[i] for i in (7, 8, 31, 32, 127, 128, 511, 512, 1599)] == [0, 1, 3, 4, 15, 16, 63, 64, 199]
for w in (1, 2, 3, 5, 17, 199, 200, 256):
    for q in (1, 8, 254):
        for g in (2, 3, 4, 254):
            counts = Counter(i for group in stages(w, q, g) for i in group)
            assert counts == {i: q for i in range(w)}
PY
```

预期五个阶段的末端依次是 8、32、128、512、1600，最后一段只用 64 到 199。模型只覆盖渐进阶段，之后用全宽轮转。尝试把新增区间改成从 0 开始，观察哪个断言先失败。思考当文件停在第 9 个 chunk 时，早期聚集和最终均衡如何同时成立。

## 3. 用 C++ 的测试向量检验 Rust 的布局重放

以下用 `include!` 直接引入 [Rust shuffle.rs](../../src/client/hf3fs-client/src/shuffle.rs#L78)，将一基索引还原为零基后，用与 [C++ 测试](../../tests/common/utils/TestShuffle.cc#L96) 相同的顺序计算摘要。第二个向量特意选择 GCC 10 和 GCC 11 结果不同的输入。

```bash
(
    set -eu
    scratch=$(mktemp -d)
    trap 'rm -f "$scratch/check" && rmdir "$scratch"' EXIT
    SRC_ROOT="$PWD" rustc --edition=2021 -o "$scratch/check" - <<'RS'
mod layout {
    include!(concat!(env!("SRC_ROOT"), "/src/client/hf3fs-client/src/shuffle.rs"));
}
fn main() {
    let seed = 6853942027173882469_u64;
    let small = layout::expand_chain_range(1, 9, seed);
    assert_eq!(small, [5, 7, 6, 2, 9, 4, 8, 3, 1]);
    let full = layout::expand_chain_range(1, 200, seed);
    let digest = full.into_iter().fold(14695981039346656037u64, |h, index| {
        (h ^ (index - 1) as u64).wrapping_mul(1099511628211)
    });
    assert_eq!(digest, 0x8325ce6996056dc3);
    assert_ne!(digest, 0x19102abe043a38cb);
    println!("{small:?} {digest:016x}");
}
RS
    "$scratch/check"
)
```

预期 `[5, 7, 6, 2, 9, 4, 8, 3, 1] 8325ce6996056dc3`。这只证明这两个向量上的结果，不能推出所有 seed 都兼容。若只测长度 9，两个版本都能通过。上线前要核实历史数据的构建选项，覆盖边界长度、存量 seed 和所有参与重放的客户端。

## 4. 把吞吐目标换成对并发度和恢复时间的要求

```bash
python3 -B - <<'PY'
from math import ceil

print('200 Gbit/s -> GiB/s', round(200e9 / 8 / 2**30, 2))
for kib, mean_us in [(4, 350), (512, 1000), (2048, 1000)]:
    iops = 20 * 2**20 / kib
    print(kib, 'KiB', int(iops), 'IOPS', ceil(iops * mean_us / 1e6), 'in flight')
print('25 TiB at 4 GiB/s -> min', round(25 * 1024 / 4 / 60, 2))
print('checkpoint average GiB/s', round(3 * 1024 * 6 / (20 * 60), 2))
PY
```

结果为 23.28 GiB/s。要达到 20 GiB/s，在假设的平均延迟下，4、512、2048 KiB 分别需要约 1836、41、11 个在途操作。最后两项是 106.67 分钟和 15.36 GiB/s。尝试把 512 KiB 的均值改为 4 ms，估算同样吞吐要多占多少缓冲区。这里的并发数按逻辑 I/O 计算，RPC 可以合批，跨 chunk 又会拆分。生产图中的中位数不能直接代入需要均值的公式。
