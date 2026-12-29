# -*- coding: utf-8 -*-
"""P0 改造单元测试：热路径直读 / 拥挤恢复 / 点击自愈。

用假设备喂帧序列，不需要真机。假设备的 dump_hierarchy 直接抛错，
保证热路径没有偷偷走回带空帧重试等待的旧读取方式。

运行：python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import argparse
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.dunpiao import clock_sync, engine, probe, reflow, recovery  # noqa: E402


def node(**attrs):
    children = attrs.pop("children", "")
    base = {
        "package": "cn.damai",
        "class": "android.widget.TextView",
        "clickable": "false",
        "enabled": "true",
        "visible-to-user": "true",
        "text": "",
        "content-desc": "",
        "bounds": "[0,0][100,100]",
        "resource-id": "",
    }
    base.update(attrs)
    rendered = " ".join(f'{k}="{v}"' for k, v in base.items())
    return f"<node {rendered}>{children}</node>"


def hierarchy(*nodes):
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<hierarchy rotation="0">' + "".join(nodes) + "</hierarchy>"
    )


def detail_xml(cta_text="立即购买"):
    return hierarchy(
        node(**{
            "resource-id": "cn.damai:id/project_title_tv1",
            "text": "测试演出",
            "bounds": "[0,100][1000,200]",
        }),
        node(**{
            "resource-id": (
                "cn.damai:id/trade_project_detail_"
                "purchase_status_bar_container_fl"
            ),
            "class": "android.widget.FrameLayout",
            "bounds": "[315,2508][1170,2643]",
            "children": node(**{
                "text": cta_text,
                "clickable": "true",
                "bounds": "[700,2520][1100,2630]",
            }),
        }),
    )


def sku_xml():
    return hierarchy(
        node(**{
            "resource-id": "cn.damai:id/project_detail_perform_price_flowlayout",
            "class": "android.widget.FrameLayout",
            "bounds": "[0,1500][1200,2200]",
            "children": node(**{
                "class": "android.widget.FrameLayout",
                "clickable": "true",
                "bounds": "[40,1600][560,1750]",
                "children": node(text="看台", bounds="[60,1620][300,1700]"),
            }),
        }),
        node(**{
            "resource-id": "cn.damai:id/layout_num",
            "class": "android.widget.LinearLayout",
            "bounds": "[0,2300][1200,2450]",
        }),
        node(**{
            "resource-id": "cn.damai:id/btn_buy_view",
            "text": "确定",
            "clickable": "true",
            "bounds": "[726,2514][1137,2646]",
        }),
    )


def order_xml(checked=True, congestion=False, with_total=True):
    nodes = [
        node(text="确认购买", bounds="[0,100][400,180]"),
        node(text="×1张", bounds="[0,300][200,360]"),
        node(**{
            "text": "立即提交",
            "clickable": "true",
            "bounds": "[747,2515][1137,2647]",
        }),
        node(**{
            "class": "android.widget.LinearLayout",
            "bounds": "[0,600][1200,760]",
            "children": (
                node(**{
                    "resource-id": "cn.damai:id/text_name",
                    "text": "张三",
                    "bounds": "[100,620][400,700]",
                })
                + node(**{
                    "resource-id": "cn.damai:id/checkbox",
                    "class": "android.widget.CheckBox",
                    "clickable": "true",
                    "checked": "true" if checked else "false",
                    "bounds": "[1000,620][1100,720]",
                })
            ),
        }),
    ]
    if with_total:
        nodes.append(node(text="¥588.00", bounds="[0,400][300,470]"))
    if congestion:
        nodes.append(node(**{
            "resource-id": "cn.damai:id/state_view_tip",
            "text": "抢票人数太多，请稍后再试",
            "bounds": "[200,1100][1000,1200]",
        }))
        nodes.append(node(**{
            "resource-id": "cn.damai:id/state_view_btn",
            "text": "努力刷新",
            "clickable": "true",
            "bounds": "[400,1300][800,1420]",
        }))
    return hierarchy(*nodes)


class _JsonRpc:
    def __init__(self, device):
        self.device = device

    def dumpWindowHierarchy(self, *args, http_timeout=None):
        self.device.reads += 1
        return self.device.frame_fn(self.device)


class _Adb:
    def __init__(self, device):
        self.device = device

    def shell(self, cmd):
        self.device.taps.append(cmd)


class FakeDevice:
    """frame_fn(device) -> xml 字符串；taps 记录 shell 点击命令。"""

    def __init__(self, frame_fn):
        self.frame_fn = frame_fn
        self.taps = []
        self.reads = 0
        self.settings = {"max_depth": 50, "wait_timeout": 0}
        self.jsonrpc = _JsonRpc(self)
        self.adb_device = _Adb(self)

    def window_size(self):
        return 1200, 2670

    def dump_hierarchy(self, **options):
        raise AssertionError("热路径不应调用 dump_hierarchy")

    def shell(self, cmd, timeout=None):
        self.taps.append(cmd)

        class _Resp:
            output = ""

        return _Resp()


class P0TestCase(unittest.TestCase):
    def make_runner(self, device, **kwargs):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        runner = engine.Runner(
            device, Path(tmp.name), "588.00", target_price="588", **kwargs
        )
        runner.price_index = 0
        self.addCleanup(runner.close_io)
        runner.tap_retry_window = 0.2
        runner.tap_final_window = 0.3
        runner.congestion_refresh_interval = 0
        return runner


class DirectReadTest(P0TestCase):
    def test_wait_rush_entry_skips_empty_frames_without_dump_hierarchy(self):
        frames = ["", '<hierarchy rotation="0" />', sku_xml()]
        device = FakeDevice(
            lambda d: frames.pop(0) if frames else sku_xml()
        )
        runner = self.make_runner(device)
        entry, snapshot = runner.wait_rush_entry(timeout=1.0, preselect=True)
        self.assertEqual(entry, "sku_page")
        self.assertIsNotNone(snapshot)

    def test_read_sale_snapshot_empty_frame_returns_unknown(self):
        device = FakeDevice(lambda d: "")
        runner = self.make_runner(device)
        _xml, _root, rep, method = runner.read_sale_snapshot()
        self.assertEqual(method, "空帧")
        self.assertEqual(rep["state"], "unknown_or_other")

    def test_wait_until_reads_direct_frames(self):
        device = FakeDevice(lambda d: order_xml())
        runner = self.make_runner(device)
        root, rep = runner.wait_until(
            lambda rt, report: engine.order_fields_ready(report),
            "s3_load", timeout=1.0, poll_interval=0.05,
            order_transition=True,
        )
        self.assertIsNotNone(root)
        self.assertEqual(rep["state"], "order_confirm_page")


class CongestionTest(P0TestCase):
    def prepare(self, device, **kwargs):
        runner = self.make_runner(device, **kwargs)
        root = ET.fromstring(order_xml(congestion=True))
        rep = probe.analyze(root, "cn.damai")
        return runner, runner.prepare_rush_order(root, rep, ["张三"])

    def test_congestion_refresh_recovers(self):
        device = FakeDevice(
            lambda d: order_xml(congestion=True) if not d.taps else order_xml()
        )
        _runner, result = self.prepare(device)
        self.assertIsNotNone(result)
        self.assertEqual(len(device.taps), 1)
        # 点的是「努力刷新」中心 (600,1360)
        self.assertIn("input tap 600 1360", device.taps[0])

    def test_congestion_refresh_is_bounded(self):
        device = FakeDevice(lambda d: order_xml(congestion=True))
        _runner, result = self.prepare(device, congestion_refresh_max=2)
        self.assertIsNone(result)
        self.assertEqual(len(device.taps), 2)

    def test_congestion_refresh_disabled(self):
        device = FakeDevice(lambda d: order_xml(congestion=True))
        _runner, result = self.prepare(device, congestion_refresh_max=0)
        self.assertIsNone(result)
        self.assertEqual(device.taps, [])


class TapRetryTest(P0TestCase):
    def test_cta_retry_after_staying_on_detail(self):
        device = FakeDevice(
            lambda d: detail_xml() if not d.taps else sku_xml()
        )
        runner = self.make_runner(device, tap_retries=1)
        entry, _snapshot = runner.wait_entry_with_cta_retry(
            [315, 2508, 1170, 2643], preselect=True,
        )
        self.assertEqual(entry, "sku_page")
        self.assertEqual(len(device.taps), 1)

    def test_cta_no_retry_when_guard_blocked(self):
        device = FakeDevice(lambda d: detail_xml(cta_text="已售罄"))
        runner = self.make_runner(device, tap_retries=1)
        entry, _snapshot = runner.wait_entry_with_cta_retry(
            [315, 2508, 1170, 2643], preselect=True,
        )
        self.assertIsNone(entry)
        self.assertEqual(device.taps, [])

    def test_confirm_retry_after_staying_on_sku(self):
        device = FakeDevice(
            lambda d: sku_xml() if not d.taps else order_xml()
        )
        runner = self.make_runner(device, tap_retries=1)
        snapshot = runner.wait_order_with_confirm_retry()
        self.assertIsNotNone(snapshot)
        self.assertEqual(len(device.taps), 1)
        # 点的是确定按钮中心 (931,2580)
        self.assertIn("input tap 931 2580", device.taps[0])

    def test_confirm_no_retry_on_unknown_page(self):
        device = FakeDevice(lambda d: hierarchy(node(text="加载中")))
        runner = self.make_runner(device, tap_retries=1)
        snapshot = runner.wait_order_with_confirm_retry()
        self.assertIsNone(snapshot)
        self.assertEqual(device.taps, [])

    def test_attendee_retry_until_checked(self):
        device = FakeDevice(
            lambda d: order_xml(checked=len(d.taps) >= 2)
        )
        runner = self.make_runner(device, tap_retries=2)
        root = ET.fromstring(order_xml(checked=False))
        rep = probe.analyze(root, "cn.damai")
        result = runner.prepare_rush_order(root, rep, ["张三"])
        self.assertIsNotNone(result)
        self.assertEqual(len(device.taps), 2)

    def test_attendee_no_toggle_when_checked_but_fields_late(self):
        def frame(d):
            if not d.taps:
                return order_xml(checked=False)
            # 首击后已勾选但金额迟到几帧，之后字段齐全
            return order_xml(checked=True, with_total=d.reads > 8)

        device = FakeDevice(frame)
        runner = self.make_runner(device, tap_retries=2)
        root = ET.fromstring(order_xml(checked=False))
        rep = probe.analyze(root, "cn.damai")
        result = runner.prepare_rush_order(root, rep, ["张三"])
        self.assertIsNotNone(result)
        self.assertEqual(len(device.taps), 1)


class WiringTest(P0TestCase):
    def test_arg_defaults(self):
        parser = argparse.ArgumentParser()
        engine.add_common_args(parser)
        engine.add_rush_args(parser)
        args = parser.parse_args([])
        self.assertEqual(args.tap_retries, 2)
        self.assertEqual(args.congestion_refresh_max, 6)

    def test_prepare_tiers_uses_injected_read_root(self):
        root = ET.fromstring(sku_xml())
        got_root, tier_bounds = reflow.prepare_tiers(
            object(), lambda msg: None, 0, None,
            read_root=lambda: root,
        )
        self.assertIs(got_root, root)
        self.assertEqual(tier_bounds, [40, 1600, 560, 1750])


class IterationTest(P0TestCase):
    def test_async_tap_returns_before_shell_finishes(self):
        import threading

        release = threading.Event()
        device = FakeDevice(lambda d: detail_xml())

        def blocking_shell(cmd):
            release.wait(timeout=2.0)
            device.taps.append(cmd)

        device.adb_device.shell = blocking_shell
        runner = self.make_runner(device)
        runner.tap([0, 0, 100, 100], "异步点击", wait=False)
        self.assertEqual(device.taps, [])  # 还没等 shell 返回
        release.set()
        self.assertTrue(runner.join_pending_tap())
        self.assertEqual(len(device.taps), 1)

    def test_deferred_io_writes_log_and_xml(self):
        device = FakeDevice(lambda d: detail_xml())
        runner = self.make_runner(device)
        runner.log("hello-io")
        runner.defer_xml("evidence.xml", "<hierarchy />")
        runner.flush_io()
        self.assertIn("hello-io", (runner.out / "run.log").read_text())
        self.assertEqual(
            (runner.out / "evidence.xml").read_text(), "<hierarchy />"
        )

    def test_recovery_clean_frame_skips_fingerprint(self):
        root = ET.fromstring(order_xml())
        result = recovery.inspect_transient_failure(root, "cn.damai", "")
        self.assertFalse(result["transient"])
        self.assertEqual(result["layout_fingerprint"], "")
        self.assertIsNone(result["retry_coords"])

    def test_speculative_confirm_reaches_order(self):
        device = FakeDevice(
            lambda d: sku_xml() if not d.taps else order_xml()
        )
        runner = self.make_runner(device, speculative_confirm_ms=10)
        import time as _time

        snapshot = runner.speculative_confirm(_time.monotonic(), (931, 2580))
        self.assertIsNotNone(snapshot)
        self.assertIn("input tap 931 2580", device.taps[0])

    def test_ntp_offset_measurement_with_fake_socket(self):
        import struct

        def stamp(unix_seconds):
            whole = int(unix_seconds) + 2208988800
            fraction = int((unix_seconds - int(unix_seconds)) * 2**32)
            return struct.pack("!II", whole, fraction)

        class FakeSock:
            def __init__(self, *args):
                pass

            def settimeout(self, timeout):
                pass

            def sendto(self, data, addr):
                pass

            def recvfrom(self, size):
                packet = bytearray(48)
                # 服务器比本地快 0.2s：receive/transmit 均为本地+0.2
                packet[32:40] = stamp(1000.2)
                packet[40:48] = stamp(1000.2)
                return bytes(packet), ("127.0.0.1", 123)

            def close(self):
                pass

        times = iter([1000.0, 1000.0])
        observation = clock_sync.measure_ntp_offset(
            servers=("fake",), sock_factory=FakeSock,
            clock=lambda: next(times),
        )
        self.assertIsNotNone(observation)
        self.assertAlmostEqual(observation.offset_seconds, 0.2, places=3)
        self.assertEqual(observation.source, "ntp_measured")

    def test_preflight_warns_and_warms(self):
        device = FakeDevice(lambda d: detail_xml())
        device.shell = lambda cmd, timeout=None: type(
            "R", (), {"output": "1.0" if "animation" in cmd else
                      "level: 90\ntemperature: 450"}
        )()
        runner = self.make_runner(device)
        engine.preflight(device, runner)  # 不抛错即通过
        runner.flush_io()
        log_text = (runner.out / "run.log").read_text()
        self.assertIn("动画缩放", log_text)
        self.assertIn("热降频", log_text)

    def test_new_arg_defaults(self):
        parser = argparse.ArgumentParser()
        engine.add_common_args(parser)
        engine.add_rush_args(parser)
        args = parser.parse_args([])
        self.assertFalse(args.no_sale_prewarm)
        self.assertEqual(args.speculative_confirm_ms, 0)
        self.assertEqual(args.cta_lead_ms, 0)

    def test_classify_submit_result(self):
        self.assertEqual(
            engine.classify_submit_result("抢票人数太多 请继续尝试"),
            "congestion",
        )
        self.assertEqual(
            engine.classify_submit_result("下单成功 待付款"), "success"
        )
        self.assertEqual(
            engine.classify_submit_result("提交中 请稍候"), "processing"
        )
        self.assertEqual(engine.classify_submit_result("确认购买"), "unknown")
        self.assertEqual(
            engine.submit_activity_state("cn.damai.DmOrderActivity"), "order"
        )
        self.assertEqual(
            engine.submit_activity_state("com.alipay.PayActivity"), "payment"
        )
        self.assertEqual(engine.submit_activity_state(""), "unknown")


if __name__ == "__main__":
    unittest.main()
