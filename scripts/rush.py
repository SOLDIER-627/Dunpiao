#!/usr/bin/env python
"""抢票模式（开售）：核对详情页，等待开售后重新定位。

用法：
    # 核对手机页面和配置，读取后退出
    .venv/bin/python scripts/rush.py --check-only --wait-open 10:00

    # 无提交，只到订单页核对（演练/预演）
    .venv/bin/python scripts/rush.py --show-tag libenben_780_20261128 --expected-total 780.00

    # 开售等待 + 单次授权提交
    .venv/bin/python scripts/rush.py --wait-open 15:00 --submit \
        --show-tag renxianqi_488_20261206 --expected-total 488.00

    # 人工取消订单后闭环审计记录
    .venv/bin/python scripts/rush.py --clear-record --show-tag <tag>

流程与纪律见 docs/抢票模式.md 与 docs/原理与流程.md。付款永远人工。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.dunpiao import engine  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(
        prog="rush.py",
        description="抢票模式：核对详情页、等待开售、逐页确认",
    )
    engine.add_common_args(ap)
    engine.add_rush_args(ap)
    ap.add_argument("--simulate", action="store_true",
                    help="模拟演练：CTA 处于预约/未开售态时仍点击（不提交）")
    args = ap.parse_args()
    return engine.run(args, mode="rush")


if __name__ == "__main__":
    raise SystemExit(main())
