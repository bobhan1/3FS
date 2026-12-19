# 31 四个进阶实验，从反例检验并发设计

[返回导读](README.md) · [基础实验](12-labs.md) · [热块缓存](21-hot-chunk-cache.md) · [带宽控制](27-rdma-admission.md) · [配置](29-configuration.md) · [路由](30-routing.md)

在仓库根目录逐段运行。第一段用 Python 3 和支持 C++20 的 g++ 编译仓库头文件，所有产物位于临时目录。第二、三段是仅用 Python 标准库的离散事件模型。最后一段需要 Python 3.11 以上，读取仓库实际 TOML。四段都不连接服务端，不发管理请求，不要求设备和集群依赖。

## 1. 直接运行限速算法，拒绝一次会不会拖慢下一次

先手算 [第 27 章](27-rdma-admission.md) 的六次申请。除时间表外，还有一个更难通过普通压测观察的问题。两个进程都读到了空闲的桶，第一个进程成功预订，第二个进程原子更新失败时，会重新计算，还是继续拿早先的等待时间？

这段代码直接调用 [TokenBucketRateLimiter::reserveWithin](../../src/common/utils/TokenBucketRateLimiter.h#L94) 的静态重载。它允许调用方传入时钟值、当前 TAT 和比较交换函数。为避免引入完整的 [Duration.h](../../src/common/utils/Duration.h#L12) 及其依赖，在临时 include 目录提供同单位的 std::chrono 时间类型。限速算法来自原文件，既没有修改仓库，也没有执行真实跨进程原子指令。最后一轮用回调模拟另一个申请抢先成功。

```bash
python3 -B - <<'PY'
from pathlib import Path
from tempfile import TemporaryDirectory
import subprocess
with TemporaryDirectory() as tmp:
    root = Path(tmp)
    time_header = root / "common/utils/Duration.h"
    time_header.parent.mkdir(parents=True)
    time_header.write_text(r"""
#pragma once
#include <chrono>
namespace hf3fs {
using Duration = std::chrono::nanoseconds;
struct RelativeTime : Duration {
  static Duration now() {
    return std::chrono::duration_cast<Duration>(
        std::chrono::steady_clock::now().time_since_epoch());
  }
};
}
""")
    main = r"""
#include <cassert>
#include <iostream>
#include "common/utils/TokenBucketRateLimiter.h"
using namespace hf3fs;
constexpr uint64_t ms = 1000000;
int main() {
  uint64_t tat = 0;
  auto acquire = [&](uint64_t at, uint64_t mb, int budget,
                     int expect, uint64_t next) {
    auto w = TokenBucketRateLimiter::reserveWithin(
        mb * 1000000, uint64_t{1000000000}, 0.010,
        Duration{budget * 1000000LL}, at * ms, tat,
        [&](uint64_t &seen, uint64_t desired) {
          assert(seen == tat);
          tat = desired;
          return true;
        });
    assert(w ? w->count() == expect * 1000000LL : expect == -1);
    assert(tat == next * ms);
    std::cout << (w ? w->count() / 1000000 : -1) << " " << tat / ms << "\n";
  };
  acquire(0, 8, 0, 0, 8);
  acquire(0, 8, 7, 6, 16);
  acquire(0, 4, 8, -1, 16);
  acquire(3, 4, 8, 7, 20);
  acquire(30, 32, 0, 0, 62);
  acquire(30, 1, 30, 23, 63);
  unsigned attempts = 0;
  auto r = TokenBucketRateLimiter::reserveWithin(
      8000000, uint64_t{1000000000}, 0.010, Duration{7000000}, 0, 0,
      [&](uint64_t &seen, uint64_t desired) {
        if (++attempts == 1) {
          assert(desired == 8 * ms);
          seen = 8 * ms;
          return false;
        }
        assert(desired == 16 * ms);
        return true;
      });
  assert(attempts == 2 && r && r->count() == 6 * ms);
  std::cout << "CAS attempts " << attempts << ", wait 6 ms\n";
}
"""
    binary = root / "admit"
    subprocess.run(["g++", "-std=c++20", "-I", tmp, "-I", "src",
                    "-x", "c++", "-", "-o", str(binary)],
                   input=main, text=True, check=True)
    subprocess.run([str(binary)], check=True)
PY
```

输出各行是等待毫秒和新 TAT 毫秒，第三行 `-1 16` 中的 -1 是本实验表示拒绝的记号。若错误地把拒绝也记账，第四行就不能为 `7 20`。最后一次先看到 0，回调将竞争者写入的 8 ms 回填到 expected 参数，再次尝试得到 6 ms 等待。可将最后的 7 ms 预算改成 5 ms，同时把断言改为只调用回调一次且返回空，验证冲突后也会重新检查截止时刻。

<a name="fig-31"></a>

**图 31　竞争者先预约成功，第二次尝试要等多久** · [图索引](README.md#按图阅读)

```text
  caller A                                  shared TAT (ms)
     |                                             |
     |-- read ------------------------------------>|  0
     |   next = 8, wait = 0                        |
     |                                             |<-- B: 0 -> 8
     |-- CAS(expected=0, desired=8) -------------->|  8
     |<-- failed, expected now 8 ------------------|
     |                                             |
     |   next = 16, wait = 16 - 10 = 6             |
     |   budget = 7, retry allowed                 |
     |-- CAS(expected=8, desired=16) ------------->| 16
     |<-- success ---------------------------------|
     v
  return wait = 6 ms
```

图中 B 是回调模拟的竞争者。两次 CAS 使用相同的 `now=0`，右列是预约记录，时间轴向下只表示执行顺序。第二次成功之后函数返回 6 ms，真正执行等待的责任留给调用方。

真实并发与进程退出要看 [并发争用初始突发](../../tests/common/net/TestNodeSharedRDMABandwidth.cc#L138) 和 [异常退出归还并发槽](../../tests/common/net/TestNodeSharedConcurrency.cc#L135)。本实验无法验证共享目录、内存映射和内核资源。

## 2. 复现从节点过早复用结果的反例

从 [上游交错测试](../../tests/mgmtd/TestRoutingInfoRelay.cc#L449) 抽出四个事件。第一轮已向主节点取到 v41，但回复尚未在从节点完成。主节点升级到 42。随后有 16 个请求在第一轮仍进行时登记票号。最后放行第一轮回复。哪几个请求必须等第二轮？

```bash
python3 -B - <<'PY'
def simulate(accept_earlier):
    started, done, primary = 1, 0, 41
    reply_in_flight = primary
    primary += 1
    tickets = [started for _ in range(16)]
    done, last = 1, reply_in_flight
    answers = [last]
    for ticket in tickets:
        if not (done > ticket or accept_earlier):
            started += 1
            done, last = started, primary
        answers.append(last)
    return started, answers

rounds, ok = simulate(False)
bad_rounds, bad = simulate(True)
assert rounds == 2 and ok == [41] + [42]*16
assert bad_rounds == 1 and bad == [41]*17
print("rounds", rounds, "late answers at 42", ok[1:].count(42))
print("unsafe rounds", bad_rounds, "stale late answers", bad[1:].count(41))
PY
```

条件中的严格大于对应 [confirm](../../src/mgmtd/service/RoutingInfoRelay.cc#L61)。这里只处理上游都成功的情况，返回数字代表已确认版本，真正 RPC 在版本相等时会返回空。将第 16 个等待者的到达位置移到第二轮已经启动之后，它的票号将变成 2，需要第三轮。持续到达时不能承诺任意多请求永远只发两次上游 RPC。

## 3. 主动失效一次，能否排除所有晚到的旧值

固定一个逻辑键，读请求已经拿到旧对象 A。F 是旧读完成并回填，I 是写端失效缓存，P 是新对象 B 已可供新读选择，S 是新读选择 B 后查缓存。沿 [第 21 章的场景](21-hot-chunk-cache.md) 固定 I 在 P 之前、P 在 S 之前，只移动 F。观察仅按键查找与额外核对对象身份两种结果。

```bash
python3 -B - <<'PY'
from itertools import permutations
stale = []
orders = []
for order in permutations("FIPS"):
    if not order.index("I") < order.index("P") < order.index("S"):
        continue
    orders.append("".join(order))
    old, new = object(), object()
    cached, selected = None, old
    for step in order:
        if step == "F":
            cached = old
        elif step == "I":
            cached = None
        elif step == "P":
            selected = new
        else:
            key_only = cached if cached is not None else selected
            checked = cached if cached is selected else selected
            if key_only is old:
                stale.append("".join(order))
            assert checked is new
assert len(orders) == 4 and set(stale) == {"IFPS", "IPFS"}
print("key only stale", sorted(stale), "checked stale", 0)
PY
```

F 在失效后而在新查找前发生的两种顺序都能击穿只看键的策略。若 F 在 S 后才发生，这次 S 已经安全，下一次查找仍要检查。Python 对象身份是对 [Rust WeakChunk::matches](../../src/storage/chunk_engine/src/cxx.rs#L109) 的抽象，模型持续持有两个对象，不能验证 Rust 分配回收或 C++ 读句柄寿命。四种次序是给定先后约束下的枚举，不代表每种都能在所有引擎锁和读模式下发生。

## 4. 从模板自动找出需要两端一起核实的开关

下面同时读取 FUSE、Storage 和 mgmtd 的生成模板。先找出传统反向申请与路由中转的静态必要条件，再用同一个改变对比两组 io_uring 已提交数。这里的脚本故意对本次快照做断言，若将来版本变化，让失败提醒你重读调用点。

```bash
python3.11 -B - <<'PY'
import tomllib
from pathlib import Path
def load(name):
    with Path("configs", name + "_main.toml").open("rb") as stream:
        return tomllib.load(stream)
fuse = load("hf3fs_fuse")
storage = load("storage")["server"]
mgmtd = load("mgmtd")["server"]["service"]
client = fuse["storage"]["net_client"]
shared = client["rdma_control"]["enable_node_shared"]
reverse = (client["enable_rdma_control"], shared,
           storage["storage"]["rdma_transmission_req_timeout"])
relay = (fuse["mgmtd"]["routing_info_relay_timeout"],
         mgmtd["routing_info_relay_upstream_timeout"])
assert reverse == (False, False, "0ns")
assert relay == ("0ns", "0ns")
print("reverse", reverse, "relay", relay)
aio = storage["aio_read_worker"]
old, new = aio["min_complete"], 64
for submitted in [5, 160]:
    print(submitted, min(submitted, old), min(submitted, new))
assert old == 128 and aio["num_threads"] == 32 and aio["max_events"] == 512
PY
```

最后两行分别为 `5 5 5` 和 `160 128 64`。这个计算用的是 [已经提交的段数](../../src/storage/aio/AioStatus.cc#L237)，不能直接替换成业务 IO 数或队列项数。模板中开关全关只证明仓库样本状态，实际进程还需按 [第 29 章](29-configuration.md) 回读，并确认走的是普通回写还是 Pull。若实验目的是评估热更新效果，先构造足够的已提交并发，之后才比较等待、系统调用次数和 CPU。
