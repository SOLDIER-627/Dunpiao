#!/usr/bin/env python
"""热路径通道基准：在真机上量各读取/点击通道的真实耗时。

默认只读不点击，停在大麦详情页或票档页运行即可：
    .venv/bin/python scripts/benchmark_hot_path.py --runs 20

量什么：
- 直读帧：完整 / 活动窗口 / 浅深度 22 / 浅深度 16 / 压缩树
- dump_hierarchy（旧路径对照，含空帧重试风险）
- 选择器 exists（定向查询对照）
- adb shell 空命令（点击通道的传输下限）
- --tap-x/--tap-y 给定时额外量 shell input tap（会真的点击，
  请选无害位置，如状态栏空白处）

输出中位数与 P95（ms）。用它决定 --perf-experiment order-depth、
--speculative-confirm-ms 等参数是否值得开。
"""
from __future__ import annotations

import argparse
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def bench(name, fn, runs):
    samples = []
    errors = 0
    for _ in range(runs):
        started = time.monotonic()
        try:
            fn()
        except Exception:
            errors += 1
        samples.append((time.monotonic() - started) * 1000)
    samples.sort()
    median = statistics.median(samples)
    p95 = samples[min(len(samples) - 1, int(len(samples) * 0.95))]
    print(f"{name:28s} median {median:7.1f}ms  p95 {p95:7.1f}ms"
          f"  min {samples[0]:7.1f}ms  errors {errors}/{runs}")


def main() -> int:
    parser = argparse.ArgumentParser(description="热路径通道基准（默认只读）")
    parser.add_argument("--serial", default=None)
    parser.add_argument("--runs", type=int, default=20)
    parser.add_argument("--tap-x", type=int, default=None,
                        help="可选：真点击基准的 x（会真的点屏幕）")
    parser.add_argument("--tap-y", type=int, default=None)
    args = parser.parse_args()

    import uiautomator2 as u2

    d = u2.connect(args.serial)
    d.settings["wait_timeout"] = 0
    d.settings["operation_delay"] = (0, 0)
    depth = d.settings.get("max_depth", 50)
    print(f"device {d.serial} window {d.window_size()} max_depth {depth}")

    def direct(active, max_depth, compressed=False):
        options = (compressed, max_depth, True) if active else (compressed, max_depth)
        return d.jsonrpc.dumpWindowHierarchy(*options, http_timeout=2.0)

    bench("直读 完整帧", lambda: direct(False, depth), args.runs)
    bench("直读 活动窗口", lambda: direct(True, depth), args.runs)
    bench("直读 浅22 活动", lambda: direct(True, 22), args.runs)
    bench("直读 浅16 活动", lambda: direct(True, 16), args.runs)
    bench("直读 压缩 活动", lambda: direct(True, depth, compressed=True), args.runs)
    bench("dump_hierarchy 旧路径", lambda: d.dump_hierarchy(), args.runs)
    bench(
        "选择器 exists",
        lambda: d(resourceId="cn.damai:id/btn_buy_view").exists,
        args.runs,
    )
    adb = getattr(d, "adb_device", None)
    if adb is not None:
        bench("adb shell true", lambda: adb.shell("true"), args.runs)
    if args.tap_x is not None and args.tap_y is not None:
        print(f"警告：将真的点击 ({args.tap_x},{args.tap_y}) {args.runs} 次")
        bench(
            "shell input tap",
            lambda: adb.shell(f"input tap {args.tap_x} {args.tap_y}"),
            args.runs,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
