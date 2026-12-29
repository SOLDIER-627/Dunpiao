# -*- coding: utf-8 -*-
"""两模式共用执行引擎（抢票 / 回流）。

流程骨架 = 上游 HaTickets fast_pipeline 四阶段：
  Phase 1 详情页   单次 dump → CTA 容器坐标 → 文案护栏（同一 dump 零成本）→ shell 点击
  Phase 2 入口等待 上游 _wait_for_purchase_entry：0.45s@0.03 快查询；超时回退双击
  Phase 3 SKU 页   单次 dump → 票价卡中心（price_index / ¥价格文本匹配）+ btn_buy_view
  Phase 4 SKU 确认：抢票模式从当前页面定位后单击，回流模式沿用批次点击
  Phase 5 订单页   观演人 checkbox 补选 → 全字段核对（金额/张数/场次/观演人）
                   →（--submit）审计记录 → 提交 → 只读结果验证 → 收银台即停

两种模式的区别只在**触发阶段**：
  抢票（rush）  ：--wait-open 走 clock_sync 倒计时，到点重新核对演出及页面；
                  有可购面板的数量区时，允许复用已选票档
  回流（reflow）：进入 SKU 面板后交给 reflow.watch 周期监听目标票档，
                  缺货登记消失即接管同一套执行链；面板未选档，预选自动关闭

安全纪律（与上游一致）：
  - 提交一次：selector 回退只在首次成功点击前；提交后只读 fail-closed
  - 提交前筛查四类阻塞弹窗（consent/待支付/验证码/瞬时错误）
  - 订单全字段核对不过就不提交；审计记录 submit_record.json 只记录不拦截
"""

from __future__ import annotations

import argparse
import atexit
import datetime
import json
import queue
import re
import sys
import threading
import time
import xml.etree.ElementTree as ET
from decimal import Decimal
from http.client import RemoteDisconnected
from pathlib import Path
from zoneinfo import ZoneInfo

# 本文件在 src/dunpiao/ 下，项目根 = 上溯三层
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from src.dunpiao import probe  # noqa: E402
from src.dunpiao import recovery  # noqa: E402
from src.dunpiao import clock_sync  # noqa: E402
from src.dunpiao import coords_cache  # noqa: E402
from src.dunpiao import reflow  # noqa: E402
from src.dunpiao import runtime_lock  # noqa: E402
from src.dunpiao import maoyan as MY  # noqa: E402
from src.dunpiao import selectors as S  # noqa: E402
from src.dunpiao.selectors import CTA_CONTAINER_ID  # noqa: E402

POLL_PAGE = 0.2   # 页面态轮询间隔（上游 wait_for_page_state 默认）
POLL_FAST = 0.05  # 就绪检查轮询间隔（上游 poll_until 默认）
POLL_HOT = 0.02   # 热路径帧轮询周期上限（dump 本身更慢时不额外睡）
SALE_DETAIL_WINDOW = 0.8  # 临近开售时同一帧既检测翻转也校验当前购票入口
RUSH_EXPERIMENTS = ("transition", "order-depth", "sale-prewarm", "result-observation")
TRANSITION_READ_TIMEOUT = 0.75
# 点击自愈：首击后先等一个短窗口，仍停在原页面（新帧确认）才补点，
# 而不是单发后等满 3s 停机。窗口需大于正常转场（面板 0.15-0.30s +
# 一帧 dump 检测），太短会在转场途中误补点。
TAP_RETRY_WINDOW = 1.0
TAP_RETRY_MAX_FRAME_AGE = 0.25  # 补点依据的帧必须够新，防转场竞态
# 提交前拥挤恢复：点「努力刷新」后至少隔这么久才接受下一帧拥挤判定，
# 避免对同一帧反复点击；总次数有界，刷新后仍走全字段核对才提交。
CONGESTION_REFRESH_INTERVAL = 0.15
ORDER_PREVIEW_DEPTH = 16
ORDER_PREVIEW_BUDGET = 0.35
SALE_PREVIEW_DEPTH = 22
SALE_TZ = ZoneInfo("Asia/Shanghai")
SALE_TIME_LABEL = re.compile(r"(\d{1,2})月\s*(\d{1,2})日\s*(\d{1,2}):(\d{2})\s*(?:开抢|开售)")


def parse_sale_target(value: str, now: datetime.datetime) -> datetime.datetime:
    if " " in value.strip():
        return datetime.datetime.strptime(value.strip(), "%Y-%m-%d %H:%M").replace(tzinfo=SALE_TZ)
    return datetime.datetime.combine(
        now.astimezone(SALE_TZ).date(),
        datetime.datetime.strptime(value.strip(), "%H:%M").time(),
        tzinfo=SALE_TZ,
    )


def rush_detail_issues(rep, cfg, schedule=None, *, require_title=False):
    if rep["state"] != "detail_page":
        return [f"当前页面为 {rep['state']}，请打开大麦演出详情页"]
    issues = []
    expected_title = (cfg.get("target_title") or "").strip()
    if expected_title and expected_title != (rep.get("title") or "").strip():
        issues.append(f"演出不匹配，配置为「{expected_title}」")
    elif require_title and not expected_title:
        issues.append("请在 config.local.jsonc 填入已核对的 target_title")
    if not rep["cta"].get("container_bounds"):
        issues.append("页面没有可定位的购票入口")
    label = rep.get("sale_time_text")
    if schedule and label:
        match = SALE_TIME_LABEL.search(label)
        if not match:
            issues.append(f"无法解析页面开售时间「{label}」")
        elif tuple(map(int, match.groups())) != (
            schedule.month, schedule.day, schedule.hour, schedule.minute
        ):
            issues.append(f"开售时间不匹配，页面为「{label}」，本次设置为 {schedule:%m-%d %H:%M}")
    return issues


def reservation_panel(root):
    return any((n.get("text") or "").strip() in S.RESERVATION_TEXT_MARKERS + ("取消预约",)
               for n in root.iter("node"))


def read_hierarchy(d, label, log, **options):
    """设备关闭连接时，最多重新读取一次页面。"""
    try:
        return d.dump_hierarchy(**options)
    except RemoteDisconnected:
        log(f"{label}: 页面读取连接中断，重读一次")
        try:
            return d.dump_hierarchy(**options)
        except RemoteDisconnected:
            log(f"STOP: {label} 页面读取再次断开")
            raise


def _maoyan_order_step(d, r, root_m, info, args) -> int:
    """猫眼订单页：核对金额/票档/数量 →（--submit）点「立即支付」。"""
    r.mark("order_confirm")
    line = info.get("tier_line") or {}
    amount = info.get("amount")
    r.log(f"s3: 猫眼订单页 金额={amount!r} 票档={line.get('name')!r} "
          f"单价={line.get('price')!r} 数量={line.get('qty')}")
    def _norm_amt(v):
        try:
            return round(float(str(v).replace(",", "")), 2)
        except (TypeError, ValueError):
            return None

    if args.expected_total and amount and _norm_amt(amount) != _norm_amt(args.expected_total):
        r.log(f"STOP: 猫眼金额不符（页面 {amount} != 期望 {args.expected_total}）——不提交")
        return 1
    sub = info.get("submit")
    if sub is None:
        r.log("STOP: 猫眼订单页未找到「立即支付」")
        return 1
    r.log(f"s3: 提交按钮 {sub['hit']!r} @{sub['center']}")
    r.mark("verified")
    if not args.submit:
        r.log("RESULT: ✅ 猫眼到订单页且核对通过（未提交；加 --submit 才点立即支付）")
        return 0
    r.tap(sub["bounds"], sub["hit"])
    r.mark("submit_tap")
    time.sleep(2.0)
    root_after, _ = r.snap("s6_maoyan")
    after = MY.page_info(root_after)
    r.log(f"s4: 提交后 activity={fast_app_current(d).get('activity')} "
          f"（只读，不再点击）")
    return 0


_FOCUS_RE = re.compile(r"mCurrentFocus=Window\{[^ ]+ [^ ]+ (?P<pkg>[^\s/]+)/(?P<act>[^\s}]+)")


# 开售前 prewarm 保护（上游 sale_waiter：_PREWARM_MIN_SLACK_MS=1200 /
# _PREWARM_WARN_DURATION_MS=500）
PREWARM_MIN_SLACK_MS = 1200
PREWARM_WARN_DURATION_MS = 500


def prewarm_probe(d) -> dict:
    """开售前只读快照——**只用定向选择器查询，绝不 dump_hierarchy**。

    上游 _capture_presale_readiness 同构：一次廉价查询换 CTA 坐标，
    不做整树 dump。原因（2026-11-23 11:00 胡彦斌场实测）：dump_hierarchy
    会等 UI 空闲，开售瞬间页面从预约态翻到开售态（重绘+动画+系统浮窗），
    单次 dump 阻塞 22.8s，出点后 20s 才点 CTA，票已售罄。
    """
    info = {"ready": False, "cta_bounds": None, "source": "selector",
            "activity": None, "blocked_text": None}
    try:
        act = fast_app_current(d)
        info["activity"] = act.get("activity")
        if "ProjectDetailActivity" not in (act.get("activity") or ""):
            info["source"] = "activity_mismatch"
            return info
    except Exception:
        info["source"] = "activity_error"
        return info
    # 单次 .info 同时拿 bounds + text + contentDescription（实测 .info 126ms，
    # 拆成 exists+两次 .info 是 3 个 roundtrip ≈ 370ms）
    try:
        node = d(resourceId=CTA_CONTAINER_ID).info
    except Exception:
        info["source"] = "container_missing"
        return info
    b = (node or {}).get("bounds") or {}
    bounds = [b.get("left"), b.get("top"), b.get("right"), b.get("bottom")]
    if None in bounds:
        info["source"] = "bounds_missing"
        return info
    info["cta_bounds"] = bounds
    # 文案护栏（无文本 = Canvas/Bricks 自绘，按上游 canvas 路径放行）
    txt = ((node.get("text") or "") + " " + (node.get("contentDescription") or "")).strip()
    if txt:
        blocked = next((w for w in ("已售罄", "缺货登记", "即将开抢", "已结束") if w in txt), None)
        if blocked:
            info["blocked_text"] = blocked
            info["source"] = "text_blocked"
            return info
    info["ready"] = True
    info["source"] = "text" if txt else "canvas(no_text)"
    return info


def fast_app_current(d, *, allow_slow_fallback=True) -> dict:
    """前台 activity 快查（~90ms）。

    uiautomator2 的 app_current() 走 `dumpsys window windows`，本机 HyperOS 实测
    5.5s（该命令返回空后还会再跑一次 `dumpsys activity activities`）；而
    `dumpsys window displays | grep mCurrentFocus` 只要 ~90ms，输出同一信息。
    """
    try:
        out = d.shell(["sh", "-c", "dumpsys window displays | grep -m1 mCurrentFocus"], timeout=1).output
        m = _FOCUS_RE.search(out or "")
        if m:
            return {"package": m.group("pkg"), "activity": m.group("act")}
    except Exception:
        pass
    if allow_slow_fallback:
        try:
            return d.app_current()
        except Exception:
            pass
    return {"package": None, "activity": ""}


def cfg_serial_hint() -> str:
    """锁键回退：--serial 未给时用固定字串（本机单设备直连）。"""
    return "default"

# ---- 关键资源（上游 fast_pipeline / price_selector / orchestrator 同款）----
FLOWLAYOUT = "cn.damai:id/project_detail_perform_price_flowlayout"
LAYOUT_SKU = "cn.damai:id/layout_sku"
TV_PRICE_NAME = "cn.damai:id/tv_price_name"
BTN_BUY = "cn.damai:id/btn_buy_view"
CHECKBOX = "cn.damai:id/checkbox"
CTA_CONTAINER = "cn.damai:id/trade_project_detail_purchase_status_bar_container_fl"
SKU_MARKERS = (FLOWLAYOUT, LAYOUT_SKU, TV_PRICE_NAME)      # 上游 sku_selectors 子集
CONFIRM_TEXTS = ("确认购买", "实名观演人", "立即提交")       # 上游 _confirm_page_ready

# 开售态固定坐标（分辨率 1200×2670；2026-11-25 薛之谦、11-30 周传雄三次独立实测一致）：
#   详情页购票 CTA 容器 [315,2508,1170,2643]  → 中心 (742,2575)
#   SKU 开售态确定 btn_buy_view [726,2514,1137,2646] → 中心 (931,2580)
#   确认购买页 立即提交 [747,2515,1137,2647] → 中心 (942,2581)
# 注意：预约态 precapture 抓到的确定是宽「已预约」按钮 (690,2580)，开售态会变位——
# 抢票热路径一律以开售态固定位为准（录入流程：precapture 后人工校对 buy_xy）
SALE_BUY_XY = (931, 2580)

# ---- buy_button_guard 文案护栏（照抄上游 buy_button_guard.py）----
SAFE_TEXTS = frozenset({
    "立即购买", "立即购票", "立即抢票", "立即预定", "立即预订",
    "Book Now",
    "选座购买", "购买", "抢票", "预定",
})
BLOCKED_TEXTS = frozenset({
    "预约抢票", "预约", "预售", "即将开抢", "待开售", "未开售", "提交抢票预约",
    "立即预约", "已预约", "已售罄", "缺货登记", "已结束",
})


def cta_text_guard(root, bounds):
    """文案护栏：CTA 区域内出现 BLOCKED 文案则拒绝点击（挂已有 dump，零成本）。"""
    if not bounds:
        return True, "no_bounds"
    x1, y1, x2, y2 = bounds
    note = []
    for n in root.iter("node"):
        labels = [(n.get(attr) or "").strip() for attr in ("text", "content-desc")]
        if not any(labels):
            continue
        nb = parse_bounds(n.get("bounds"))
        if not nb:
            continue
        if nb[0] < x2 and nb[2] > x1 and nb[1] < y2 and nb[3] > y1:
            for label in labels:
                if label in BLOCKED_TEXTS:
                    return False, f"blocked_text:{label}"
                if label in SAFE_TEXTS:
                    note.append(f"safe_text:{label}")
    return True, ",".join(note) or "no_text"


def parse_bounds(s):
    return [int(x) for x in re.findall(r"\d+", s)] if s else None


def center(b):
    return ((b[0] + b[2]) // 2, (b[1] + b[3]) // 2)


def on_screen(b, w, h):
    return 0 <= b[0] < b[2] <= w and 0 <= b[1] < b[3] <= h


def point_on_screen(p, w, h):
    return (isinstance(p, (list, tuple)) and len(p) == 2
            and isinstance(p[0], int) and isinstance(p[1], int)
            and 0 <= p[0] <= w and 0 <= p[1] <= h)


def shell_taps(d, coords):
    """上游 batch_shell_taps：多条 input tap 拼进单条 shell 命令。

    走 adb 直连（d.adb_device.shell，实测 62ms）而不是 u2 服务（114ms）：
    开售瞬间 uiautomator 服务可能被页面重绘拖住，adb 通道不受影响。
    """
    if not coords:
        return
    cmd = "; ".join(f"input tap {x} {y}" for x, y in coords)
    adb = getattr(d, "adb_device", None)
    if adb is not None:
        try:
            adb.shell(cmd)
            return
        except Exception:
            pass
    d.shell(cmd)


def shell_text(d, cmd: str) -> str:
    """执行 shell 并归一化输出文本，失败返回空串。"""
    try:
        result = d.shell(cmd)
    except Exception:
        return ""
    output = getattr(result, "output", result)
    return output.strip() if isinstance(output, str) else ""


def preflight(d, r) -> None:
    """开跑前预检 + 通道预热（只警告不拦截，任何一项失败都不停机）。

    动画缩放未关、电池高温/低电、息屏都会在开售瞬间拖慢转场；
    预热 adb shell 与 jsonrpc 通道，避免首击/首帧付冷启动成本。
    """
    try:
        import importlib.metadata
        r.log(f"preflight: uiautomator2 {importlib.metadata.version('uiautomator2')}")
    except Exception:
        r.log("preflight: uiautomator2 版本未知（未锁定版本，升级后先演练）")
    for key in ("window_animation_scale", "transition_animation_scale",
                "animator_duration_scale"):
        value = shell_text(d, f"settings get global {key}")
        if value and value not in ("0", "0.0", "null"):
            r.log(f"preflight 警告: {key}={value}，建议开发者选项三档动画缩放设为 0")
    battery = shell_text(d, "dumpsys battery")
    level = re.search(r"level:\s*(\d+)", battery)
    temp = re.search(r"temperature:\s*(\d+)", battery)
    if level and int(level.group(1)) < 20:
        r.log(f"preflight 警告: 电量 {level.group(1)}%，低电可能触发省电降频")
    if temp and int(temp.group(1)) >= 400:
        r.log(f"preflight 警告: 电池温度 {int(temp.group(1)) / 10:.1f}°C，可能热降频")
    # 通道预热：adb shell 一次空命令 + jsonrpc 直读一帧（结果丢弃）
    try:
        adb = getattr(d, "adb_device", None)
        if adb is not None:
            adb.shell("true")
    except Exception:
        pass
    try:
        r.read_frame_once(active=True)
    except Exception:
        pass


SUBMIT_CONGESTION_MARKERS = ("继续尝试", "抢票人数太多", "人数过多")
SUBMIT_SUCCESS_MARKERS = ("下单成功", "订单创建成功", "创建订单成功")


def classify_submit_result(merged: str) -> str:
    """提交后同页文本分类：congestion/success/sold_out/captcha/
    pending/processing/unknown。只分类不点击，调用方决定停机方式。
    """
    if any(m in merged for m in SUBMIT_CONGESTION_MARKERS):
        return "congestion"
    if any(m in merged for m in SUBMIT_SUCCESS_MARKERS):
        return "success"
    if any(m in merged for m in ("已售罄", "库存不足", "暂时无票", "缺货登记")):
        return "sold_out"
    if any(m in merged for m in ("滑块", "人机验证", "安全验证", "验证码")):
        return "captcha"
    if "未支付" in merged:
        return "pending"
    if any(m in merged for m in ("提交中", "处理中", "排队中", "正在提交")):
        return "processing"
    return "unknown"


def continue_attempt_bounds(root):
    """提交后拥挤弹窗「继续尝试」按钮 bounds：同帧须有拥挤文案。"""
    if root is None:
        return None
    labels = visible_order_labels(root)
    if not any("继续尝试" in t for t in labels):
        return None
    if not any(m in " ".join(labels) for m in SUBMIT_CONGESTION_MARKERS):
        return None
    for n in root.iter("node"):
        text = (n.get("text") or "").strip()
        desc = (n.get("content-desc") or "").strip()
        if "继续尝试" not in (text, desc):
            continue
        if n.get("enabled") == "false" or n.get("visible-to-user") == "false":
            continue
        bounds = parse_bounds(n.get("bounds"))
        if bounds and len(bounds) == 4:
            return bounds
    return None


def submit_activity_state(activity: str) -> str:
    """无帧时用前台 activity 兜底分类：payment/order/other/unknown。"""
    key = (activity or "").casefold().rsplit(".", 1)[-1]
    if not key:
        return "unknown"
    if any(m in key for m in ("payactivity", "cashier", "alipay", "payment")):
        return "payment"
    if key.startswith("dmorder"):
        return "order"
    return "other"


def confirm_page_ready_u2(d) -> bool:
    """上游 _confirm_page_ready：checkbox 或三个文本标记任一命中。"""
    if d(resourceId=CHECKBOX).exists:
        return True
    for t in CONFIRM_TEXTS:
        if d(textContains=t).exists:
            return True
    return False


class Runner:
    def __init__(self, d, out: Path, expected_total: str, target_price=None, *,
                 experiments=(), tap_retries=2, congestion_refresh_max=6,
                 sale_prewarm=True, speculative_confirm_ms=0, cta_lead_ms=0,
                 auto_continue_max=0):
        self.d = d
        self.experiments = frozenset(experiments)
        self.out = out
        self.expected = Decimal(expected_total)
        self.target_price = target_price
        # 点击自愈补点次数（不含首击）与提交前拥挤刷新上限；0 = 关闭
        self.tap_retries = max(0, int(tap_retries))
        self.congestion_refresh_max = max(0, int(congestion_refresh_max))
        self.tap_retry_window = TAP_RETRY_WINDOW
        self.tap_final_window = 3.0  # 补点用完后的最后一轮长等待
        self.congestion_refresh_interval = CONGESTION_REFRESH_INTERVAL
        self.sale_prewarm = bool(sale_prewarm)
        self.speculative_confirm_ms = max(0, int(speculative_confirm_ms))
        self.cta_lead_ms = max(0, int(cta_lead_ms))
        self.auto_continue_max = max(0, int(auto_continue_max))
        self.out.mkdir(parents=True, exist_ok=True)
        self.w, self.h = d.window_size()
        # 各阶段耗时打点：（阶段名，monotonic）；CTA 点击为基准零点
        self.marks = []
        # 最近一帧（补点判定依据）：(root, rep) 与读完时刻
        self.last_frame = None
        self.last_frame_at = 0.0
        self.last_entry_frame = None
        self.last_entry_frame_at = 0.0
        # 热路径 IO 后台队列：日志与证据 XML 不在点击/转场串行链上落盘
        self._io_queue: queue.Queue = queue.Queue()
        self._io_thread = threading.Thread(
            target=self._io_worker, name="dunpiao-io", daemon=True,
        )
        self._io_thread.start()
        atexit.register(self.flush_io)
        # 异步点击（CTA/确定发出后立即轮询，不等 shell 返回）
        self._tap_thread = None
        self._tap_error = None
        self._tap_label = ""

    def mark(self, name: str) -> None:
        self.marks.append((name, time.monotonic()))

    def timing_summary(self) -> str:
        if not self.marks:
            return ""
        base = next((t for n, t in self.marks if n == "cta_tap"), None)
        origin = base if base is not None else self.marks[0][1]
        lines = ["=== 耗时明细 ==="]
        prev = origin
        for n, t in self.marks:
            if n == "cta_tap":
                lines.append(f"  {n:22s} 基准零点")
                continue
            lines.append(f"  {n:22s} t+{t - origin:6.3f}s  （步长 {t - prev:6.3f}s）")
            prev = t
        return "\n".join(lines)

    def _io_worker(self) -> None:
        log_file = None
        while True:
            item = self._io_queue.get()
            try:
                if item is None:
                    break
                kind, payload = item
                if kind == "log":
                    if log_file is None:
                        log_file = open(
                            self.out / "run.log", "a", encoding="utf-8",
                        )
                    log_file.write(payload + "\n")
                    log_file.flush()
                elif kind == "xml":
                    name, xml = payload
                    (self.out / name).write_text(xml, encoding="utf-8")
            except Exception:
                pass  # 证据落盘失败不能拖垮抢票主链
            finally:
                self._io_queue.task_done()
        if log_file is not None:
            log_file.close()

    def flush_io(self) -> None:
        """等后台 IO 队列排空（退出/复盘前调用）。"""
        try:
            self._io_queue.join()
        except Exception:
            pass

    def close_io(self) -> None:
        """排空并停止后台 IO 线程（测试/进程收尾用）。"""
        self.flush_io()
        self._io_queue.put(None)
        self._io_thread.join(timeout=2.0)

    def defer_xml(self, name: str, xml: str) -> None:
        """证据 XML 延后落盘，不挡点击与转场确认。"""
        if xml:
            self._io_queue.put(("xml", (name, xml)))

    def log(self, msg: str) -> None:
        line = f"[{datetime.datetime.now().strftime('%H:%M:%S.%f')[:-3]}] {msg}"
        print(line, flush=True)
        self._io_queue.put(("log", line))

    def read_frame_once(self, *, active, depth=None, timeout=TRANSITION_READ_TIMEOUT):
        """单次直读一帧（jsonrpc dumpWindowHierarchy），空帧返回 None。

        热路径一律走这里，不走 d.dump_hierarchy()：后者在空层级时会
        内部重试并固定等待约 1s（uiautomator2 的 HierarchyEmptyError
        retry），转场瞬间正是最容易读到空帧的时候，一次就吃掉抢票窗口。
        """
        deadline = time.monotonic() + max(timeout, POLL_FAST) + POLL_FAST
        return self.read_transition_frame(deadline, active=active, depth=depth)

    def read_root(self, *, active=False, timeout=1.0):
        """直读一帧的 root；空帧短轮询到 timeout，仍无帧才回退 dump_hierarchy。

        回退只为兼容旧版 u2 服务端/异常情况，正常路径不触发。
        """
        deadline = time.monotonic() + timeout
        while True:
            try:
                frame = self.read_transition_frame(deadline, active=active)
            except RemoteDisconnected:
                raise
            except Exception as exc:
                self.log(f"直读帧失败（{type(exc).__name__}），回退 dump_hierarchy")
                break
            if frame is not None:
                return frame[1]
            if time.monotonic() >= deadline:
                break
            time.sleep(POLL_FAST)
        return ET.fromstring(read_hierarchy(self.d, "read_root", self.log))

    def read_sale_snapshot(self):
        """读取当前详情帧，活动窗口读不到关键控件时回退完整窗口。

        两次都是直读单帧；读到空帧就把空帧交回调用方继续轮询，
        不在这里阻塞等待。
        """
        try:
            frame = self.read_frame_once(active=True)
        except RemoteDisconnected:
            raise
        except Exception as exc:
            self.log(f"s1_detail: 活动窗口读取失败（{type(exc).__name__}），回退完整读取")
            frame = None
        if frame is not None:
            xml, root = frame
            rep = probe.analyze(root, "cn.damai")
            if (
                rep["state"] == "detail_page"
                and rep["cta"].get("container_bounds")
                and any(n.get("package") == "cn.damai" for n in root)
            ):
                return xml, root, rep, "活动窗口"
        frame = self.read_frame_once(active=False)
        if frame is None:
            root = ET.Element("hierarchy")
            return "", root, probe.analyze(root, "cn.damai"), "空帧"
        xml, root = frame
        return xml, root, probe.analyze(root, "cn.damai"), "完整读取回退"

    def snap(self, tag: str, pixel: bool = False):
        """读取页面并保存取样证据。

        先直读轮询（空帧 50ms 一轮，最多 0.8s），仍无帧才回退
        dump_hierarchy——避免空帧触发其内部约 1s 的固定重试等待。
        """
        started = time.monotonic()
        frame = None
        deadline = started + 0.8
        while frame is None and time.monotonic() < deadline:
            try:
                frame = self.read_transition_frame(deadline, active=False)
            except RemoteDisconnected:
                raise
            except Exception:
                break
            if frame is None:
                time.sleep(POLL_FAST)
        if frame is not None:
            xml, root = frame
        else:
            xml = read_hierarchy(self.d, tag, self.log)
            root = ET.fromstring(xml)
        dumped = time.monotonic()
        rep = probe.analyze(root, "cn.damai")
        self.defer_xml(f"{tag}.xml", xml)
        if rep["state"] == "unknown_or_other":
            rep = probe.analyze(root, "cn.damai", fast_app_current(self.d).get("activity", ""))
        elapsed = time.monotonic() - started
        if elapsed >= 1:
            self.log(f"{tag}: 页面取样耗时 {elapsed:.3f}s（读取层级 {dumped - started:.3f}s）")
        cta = rep["cta"]
        if pixel and cta.get("container_present") and cta.get("container_bounds"):
            img = self.d.screenshot()
            img.save(str(self.out / f"{tag}.png"))
            try:
                cta.update(probe.pixel_check_cta(img, cta["container_bounds"]) or {})
            except Exception:
                self.log("像素验证失败（不影响分类）")
        return root, rep

    def fast_poll(self, fn, tag: str, timeout: float, poll: float = 0.05):
        """u2 快查询轮询（~50ms/轮，不 dump 不截图），异常重试。"""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                if fn():
                    return True
            except Exception as e:
                self.log(f"{tag}: 快查询异常重试 {type(e).__name__}")
            time.sleep(poll)
        return False

    def wait_until(self, pred, tag: str, timeout: float, poll_interval: float,
                   pixel: bool = False, *, order_transition=False):
        """deadline 轮询直读帧，先查后睡，无固定 sleep。

        默认走直读帧（原 transition 实验，现为默认）：空帧立即下一轮，
        不触发 dump_hierarchy 的内部重试等待；只保存最后一帧作证据。
        pixel=True 时保留旧 snap 路径（像素验证需要截图）。
        """
        if not pixel:
            return self.wait_frames(pred, tag, timeout, poll_interval)
        deadline = time.monotonic() + timeout
        last = (None, None)
        i = 0
        while time.monotonic() < deadline:
            last = self.snap(f"{tag}_{i}", pixel=pixel)
            if pred(*last):
                return last
            time.sleep(poll_interval)
            i += 1
        return None, last[1]

    def join_pending_tap(self) -> bool:
        """等异步点击完成；失败时记录并返回 False。"""
        thread, self._tap_thread = self._tap_thread, None
        if thread is not None:
            thread.join()
        if self._tap_error is not None:
            self.log(
                f"点击 {self._tap_label} 异步发送失败"
                f"（{type(self._tap_error).__name__}）"
            )
            self._tap_error = None
            return False
        return True

    def tap(self, bounds, label: str, *, target_mono=None, wait=True) -> None:
        """坐标点击。wait=False 时异步发出后立即返回，调用方马上轮询转场，
        不等 shell 命令返回（实测约 62ms）；下一次点击或补点判定前会先
        join 并检查错误。提交点击必须 wait=True（单次且需确认发出）。
        """
        self.join_pending_tap()
        x, y = center(bounds)
        sent = time.monotonic()
        relative = "" if target_mono is None else f"（相对校准时刻 {(sent - target_mono) * 1000:+.0f}ms）"
        self.log(f"点击 {label} ({x},{y}){relative}")

        def dispatch():
            try:
                shell_taps(self.d, [(x, y)])
            except Exception as exc:  # noqa: BLE001 - join 时统一报告
                self._tap_error = exc
            # 复盘埋点：命令发出与返回分开计时
            self.log(
                f"点击返回 {label}（+{(time.monotonic() - sent) * 1000:.0f}ms）"
            )

        if wait:
            dispatch()
            if self._tap_error is not None:
                error, self._tap_error = self._tap_error, None
                raise error
        else:
            self._tap_label = label
            self._tap_thread = threading.Thread(
                target=dispatch, name="dunpiao-tap", daemon=True,
            )
            self._tap_thread.start()

    def tap_point(self, x: int, y: int, label: str, *, wait=True) -> None:
        self.tap([x, y, x, y], label, wait=wait)

    # ---- Phase 2：入口等待（上游 _wait_for_purchase_entry 0.45s@0.03）----
    def wait_for_purchase_entry(self, timeout: float = 0.45):
        """入口探测：先只查票价容器一个信号（最便宜、SKU 页必有的锚点）。

        实测每轮查 3 个 marker 时，面板滑入动画期间单轮阻塞 ~0.9s；
        收敛成 1 个信号后探测本身不再是瓶颈（其余 marker 作兜底）。
        """
        end = time.monotonic() + timeout
        t_start = time.monotonic()
        q_ms: list[float] = []   # 复盘埋点：每次选择器查询耗时（ms）
        while time.monotonic() < end:
            q = time.monotonic()
            hit = bool(self.d(resourceId=FLOWLAYOUT).exists)
            q_ms.append((time.monotonic() - q) * 1000)
            if hit:
                self.log(f"入口探测：第 {len(q_ms)} 次查询命中 FLOWLAYOUT（"
                         f"明细 {[f'{v:.0f}' for v in q_ms]}ms，"
                         f"自探测起 {(time.monotonic() - t_start) * 1000:.0f}ms）")
                return "sku_page"
            q = time.monotonic()
            hit2 = any(self.d(resourceId=rid).exists for rid in SKU_MARKERS[1:])
            q_ms.append((time.monotonic() - q) * 1000)
            if hit2:
                self.log(f"入口探测：第 {len(q_ms)} 次查询命中兑底 marker（"
                         f"明细 {[f'{v:.0f}' for v in q_ms]}ms，"
                         f"自探测起 {(time.monotonic() - t_start) * 1000:.0f}ms）")
                return "sku_page"
            q = time.monotonic()
            ready = confirm_page_ready_u2(self.d)
            q_ms.append((time.monotonic() - q) * 1000)
            if ready:
                self.log(f"入口探测：{len(q_ms)} 次查询命中订单页（"
                         f"明细 {[f'{v:.0f}' for v in q_ms]}ms，"
                         f"自探测起 {(time.monotonic() - t_start) * 1000:.0f}ms）")
                return "order_confirm_page"
            time.sleep(0.03)
        self.log(f"入口探测超时：{len(q_ms)} 次查询共 {sum(q_ms):.0f}ms")
        return None

    def read_transition_frame(self, deadline, *, active, depth=None):
        """单次读取。空树交给阶段轮询处理，避免 dump_hierarchy 内部固定等待。"""
        remaining = deadline - time.monotonic()
        if remaining < POLL_FAST:
            return None
        depth = self.d.settings["max_depth"] if depth is None else depth
        options = (False, depth, True) if active else (False, depth)
        xml = self.d.jsonrpc.dumpWindowHierarchy(
            *options, http_timeout=min(remaining, TRANSITION_READ_TIMEOUT),
        )
        if not xml or not xml.strip():
            return None
        root = ET.fromstring(xml)
        return (xml, root) if len(root) else None

    def wait_frames(self, pred, tag, timeout, poll_interval, *, active=False):
        """直读帧轮询直到 pred(root, rep) 成立或超时。

        超时返回 (None, last_rep)，最后一帧同时记在 self.last_frame
        供点击自愈判定「是否还停在原页面」。
        """
        start = time.monotonic()
        deadline = start + timeout
        last_xml = None
        last_rep = None
        attempts = empty = 0
        result = None
        while time.monotonic() < deadline:
            began = time.monotonic()
            attempts += 1
            try:
                frame = self.read_transition_frame(deadline, active=active)
            except RemoteDisconnected:
                raise
            except Exception as exc:
                self.log(f"{tag}：完整帧读取失败（{type(exc).__name__}）")
                break
            if frame is None:
                empty += 1
            else:
                last_xml, root = frame
                last_rep = probe.analyze(root, "cn.damai")
                self.last_frame = (root, last_rep)
                self.last_frame_at = time.monotonic()
                if pred(root, last_rep):
                    result = root, last_rep
                    break
            delay = min(deadline, began + poll_interval) - time.monotonic()
            if delay > 0:
                time.sleep(delay)
        if last_xml is not None:
            self.defer_xml(f"{tag}_{attempts - 1}.xml", last_xml)
        self.log(f"{tag}：{attempts} 次读取，{empty} 个空帧，"
                 f"{(time.monotonic() - start) * 1000:.0f}ms")
        return result if result is not None else (None, last_rep)

    # 旧名保留：订单字段等待与通用帧等待是同一实现
    wait_order_fields = wait_frames

    def wait_rush_entry(self, timeout=3.0, *, order_only=False, preselect=False):
        """用同一份窗口快照确认转页，并交给票档或订单步骤。

        一律直读单帧（原 transition 实验，现为默认）：空帧立即下一轮，
        不触发 dump_hierarchy 的内部重试等待。最后一帧记在
        self.last_entry_frame，供点击自愈判定是否还停在原页面。
        """
        start = time.monotonic()
        deadline = start + timeout
        label = "订单入口" if order_only else "入口读页"
        active = True
        preview = "order-depth" in self.experiments
        preview_deadline = min(deadline, start + ORDER_PREVIEW_BUDGET)
        attempts = 0
        readings = []
        checked_activity = False
        last_sku = None
        while time.monotonic() < deadline:
            started = time.monotonic()
            attempts += 1
            if preview and preview_deadline - started < POLL_FAST:
                preview = False
            try:
                frame = self.read_transition_frame(
                    preview_deadline if preview else deadline,
                    active=active, depth=ORDER_PREVIEW_DEPTH if preview else None,
                )
                read_ms = (time.monotonic() - started) * 1000
                if preview and read_ms > 80:
                    # 实战浅帧 85-344ms 不比活动帧快，放弃浅读切完整帧
                    preview = False
                window = "浅" if preview else "活动" if active else "完整"
                readings.append(f"{window}{read_ms:.0f}{'空' if frame is None else ''}")
                xml, root = frame if frame is not None else ("", ())
            except RemoteDisconnected:
                raise
            except Exception as exc:
                if preview:
                    preview = False
                    readings.append(f"浅读失败({type(exc).__name__})")
                    continue
                if not active:
                    raise
                active = False
                self.log(f"{label}: 活动窗口读取失败（{type(exc).__name__}），回退完整读取")
                continue
            state = "unknown_or_other"
            if any(n.get("package") == "cn.damai" for n in root):
                rep = probe.analyze(root, "cn.damai")
                state = rep["state"]
                self.last_entry_frame = (root, rep)
                self.last_entry_frame_at = time.monotonic()
                if order_only and not active and state == "unknown_or_other" and (
                    not checked_activity
                ):
                    checked_activity = True
                    # 只用快查，绝不回退 app_current 慢路径（实测 5.5s）
                    foreground = fast_app_current(self.d, allow_slow_fallback=False)
                    if foreground.get("package") == "cn.damai":
                        rep = probe.analyze(root, "cn.damai", foreground.get("activity"))
                        state = rep["state"]
                        self.last_entry_frame = (root, rep)
                if preview and (
                    state in ("order_confirm_page", "login_blocked")
                    or state.startswith("sku")
                ):
                    # 浅读已发现转场，立刻切完整帧取坐标/核对
                    preview = False
                    continue
                if state == "order_confirm_page":
                    if readings:
                        self.log(f"{label}读帧（ms）：{' '.join(readings)}")
                    self.defer_xml("s2_after.xml", xml)
                    elapsed_ms = (time.monotonic() - start) * 1000
                    self.log(f"{label}：{attempts} 帧读到订单页（{elapsed_ms:.0f}ms，复用首帧）")
                    return state, (root, rep)
                if state == "login_blocked":
                    self.log(f"STOP: {label}出现登录提示")
                    return None, None
                session_items = () if order_only else reflow.session_item_bounds(root)
                if not order_only and (state.startswith("sku") or session_items):
                    last_sku = xml, root, rep
                    if preselect and self.preselected_confirm_bounds(root, rep):
                        break
                    price_xy, buy_xy = self.sku_coords(root, self.target_price)
                    if (price_xy and buy_xy) or reservation_panel(root) or (
                        session_items and not rep.get("sku", {}).get("tier_count")
                    ):
                        break
                else:
                    last_sku = None
            else:
                last_sku = None
            if order_only and active and state == "unknown_or_other" and time.monotonic() - start >= 0.35:
                active = False
                preview = False
            nap = min(deadline, started + POLL_HOT) - time.monotonic()
            if nap > 0:
                time.sleep(nap)
        if readings:
            self.log(f"{label}读帧（ms）：{' '.join(readings)}")
        if last_sku is None:
            expected_page = "订单页" if order_only else "票档或订单页"
            self.log(f"{label}超时：{attempts} 帧未读到{expected_page}")
            return None, None
        xml, root, rep = last_sku
        self.defer_xml("s2_sku.xml", xml)
        self.log(f"入口读页：{attempts} 帧读到票档面板（{(time.monotonic()-start)*1000:.0f}ms）")
        return "sku_page", (root, rep)

    def _fresh_entry_frame(self):
        """补点依据帧：必须存在且够新，否则不补点（防转场竞态误点）。"""
        if self.last_entry_frame is None:
            return None
        if time.monotonic() - self.last_entry_frame_at > TAP_RETRY_MAX_FRAME_AGE:
            return None
        return self.last_entry_frame

    def wait_entry_with_cta_retry(self, cta_bounds, *, preselect=False,
                                  target_mono=None):
        """CTA 首击已发出后等待进页；短窗口未进且新帧仍在详情页才补点。

        补点前复核文案护栏与坐标在屏内；帧不够新或页面状态不明时
        不补点，改为继续等满长窗口。返回 (entry, snapshot)。
        """
        for attempt in range(self.tap_retries + 1):
            timeout = self.tap_retry_window if attempt < self.tap_retries else self.tap_final_window
            entry, snapshot = self.wait_rush_entry(
                timeout=timeout, preselect=preselect,
            )
            if entry is not None or attempt >= self.tap_retries:
                return entry, snapshot
            self.join_pending_tap()
            frame = self._fresh_entry_frame()
            if frame is None:
                continue
            root, rep = frame
            if rep["state"] != "detail_page":
                continue
            bounds = rep["cta"].get("container_bounds") or cta_bounds
            if not bounds or not on_screen(bounds, self.w, self.h):
                continue
            allow, _note = cta_text_guard(root, bounds)
            if not allow:
                continue
            self.log(f"s1: CTA 点击未进页且新帧仍在详情页，补点（第 {attempt + 1} 次）")
            self.tap(bounds, "详情页购票 CTA补点", target_mono=target_mono)
        return None, None

    def wait_order_with_confirm_retry(self, *, retries=None, final_window=None):
        """确定首击已发出后等待订单页；短窗口未到且新帧仍在 SKU 页才补点。

        补点坐标取自新帧的确定按钮；帧不够新、状态不明或已离开
        SKU 页时不补点（防订单页已打开时补点落到同位提交按钮）。
        返回订单页 snapshot 或 None。
        """
        retries = self.tap_retries if retries is None else max(0, int(retries))
        final_window = self.tap_final_window if final_window is None else final_window
        for attempt in range(retries + 1):
            timeout = self.tap_retry_window if attempt < retries else final_window
            _entry, snapshot = self.wait_rush_entry(
                timeout=timeout, order_only=True,
            )
            if snapshot is not None or attempt >= retries:
                return snapshot
            self.join_pending_tap()
            frame = self._fresh_entry_frame()
            if frame is None:
                continue
            root, rep = frame
            if rep["state"] != "sku_page" or reservation_panel(root):
                continue
            bounds = (
                self.sku_confirm_bounds(root, require_clickable=True)
                or self.sku_confirm_bounds(root)
            )
            if not bounds or not on_screen(bounds, self.w, self.h):
                continue
            self.log(f"s2: 确定点击未到订单页且新帧仍在票档页，补点（第 {attempt + 1} 次）")
            self.tap(bounds, "当前面板确定补点")
        return None

    def speculative_confirm(self, cta_sent_mono, confirm_xy):
        """投机确定（opt-in）：CTA 后固定时刻点确定坐标，跳过面板检测帧。

        只应在预选已生效、布局已验证时启用：面板未就绪时这一击可能
        落空或点到默认档，订单全字段核对仍是提交闸门。失败返回 None，
        调用方回退正常入口等待 + 确定流程。
        """
        delay = cta_sent_mono + self.speculative_confirm_ms / 1000 - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        self.log(
            f"s2: 投机确定点击 {confirm_xy}"
            f"（CTA 后 {self.speculative_confirm_ms}ms）"
        )
        self.tap_point(*confirm_xy, "投机确定", wait=False)
        self.mark("speculative_confirm_tap")
        return self.wait_order_with_confirm_retry(retries=0, final_window=0.7)

    def read_prewarmed_sale(self, deadline, anchor, cfg):
        """锚点来自近期已核对页面，点击仍由当前帧明确的购票信号决定。"""
        frame = self.read_transition_frame(deadline, active=True, depth=SALE_PREVIEW_DEPTH)
        if frame is None:
            return None
        xml, root = frame
        rep = probe.analyze(root, "cn.damai")
        if rep.get("sale_time_text") or rush_detail_issues(rep, cfg, require_title=True):
            return None
        bounds = rep["cta"]["container_bounds"]
        if bounds != anchor or not on_screen(bounds, self.w, self.h):
            return None
        allowed, note = cta_text_guard(root, bounds)
        positive = any(
            re.fullmatch(S.CTA_READY_PATTERN, item.removeprefix("safe_text:"))
            for item in note.split(",") if item.startswith("safe_text:")
        )
        if not allowed or not (positive or note == "no_text"):
            # 自绘无文案按钮：倒计时节点消失本身就是翻转信号，
            # 锚点坐标未变 + 标题核对通过即可点（王嘉尔实战无文案）
            return None
        return xml, root, rep

    def _timed_cta_return(self, anchor, target_mono, started):
        _bounds, _expires, anchor_root, anchor_rep = anchor
        timed_rep = dict(anchor_rep)
        timed_rep["sale_time_text"] = ""
        timed_rep["timed_cta"] = True
        self.log(
            f"s1: 定时 CTA（提前 {self.cta_lead_ms}ms，"
            f"相对计划时刻 {(started - target_mono) * 1000:+.0f}ms）"
        )
        return anchor_root, timed_rep

    def wait_sale_detail(self, target_mono, *, saw_countdown, cfg=None):
        """前段快查倒计时，最后一个短窗口用详情帧同时判定及核对。"""
        deadline = max(target_mono, time.monotonic()) + 3.0
        detail_start = target_mono - SALE_DETAIL_WINDOW
        polls = 0
        frames = 0
        seen_in_window = False
        last = None
        latest_xml = None
        probe_enabled = saw_countdown
        prewarm_enabled = bool(cfg and saw_countdown and self.sale_prewarm)
        anchor = None
        while time.monotonic() < deadline:
            started = time.monotonic()
            if started < detail_start:
                pending = True
                try:
                    if probe_enabled:
                        polls += 1
                        pending = bool(self.d(resourceId=S.SALE_TIME_ID).exists)
                        seen_in_window = seen_in_window or pending
                except Exception as exc:
                    self.log(f"s1: 开售信号快查异常（{type(exc).__name__}），改用窗口读页")
                    probe_enabled = False
                if pending or not seen_in_window:
                    remaining = min(detail_start, started + POLL_FAST) - time.monotonic()
                    if remaining > 0:
                        time.sleep(remaining)
                    continue
            if anchor is not None:
                bounds, expires, anchor_root, anchor_rep = anchor
                lead_at = target_mono - self.cta_lead_ms / 1000
                if self.cta_lead_ms and started >= lead_at:
                    # 定时 CTA（opt-in）：不等翻转帧，校准时刻提前量到点就点
                    return self._timed_cta_return(anchor, target_mono, started)
                if self.cta_lead_ms and lead_at - started <= POLL_FAST + 0.01:
                    # 临近 lead 时刻不再发可能阻塞的 exists 快查
                    # （任贤齐场快查跨过 T-50ms 窗口导致定时未触发），
                    # 直接睡到 lead 时刻触发
                    time.sleep(max(0.0, lead_at - time.monotonic()))
                    return self._timed_cta_return(
                        anchor, target_mono, time.monotonic()
                    )
                if started < expires:
                    try:
                        polls += 1
                        pending = bool(self.d(resourceId=S.SALE_TIME_ID).exists)
                        if pending:
                            nap = min(
                                deadline, expires, started + POLL_FAST,
                                lead_at if self.cta_lead_ms else deadline,
                            ) - time.monotonic()
                            if nap > 0:
                                time.sleep(nap)
                            continue
                        if self.cta_lead_ms and time.monotonic() >= lead_at:
                            # 倒计时已消失且已过 lead 时刻：直接点锚点，
                            # 不再花一帧确认（任贤齐场确认帧花了约 100ms）
                            return self._timed_cta_return(
                                anchor, target_mono, time.monotonic()
                            )
                        preview = self.read_prewarmed_sale(expires, bounds, cfg)
                    except RemoteDisconnected:
                        raise
                    except Exception as exc:
                        preview = None
                        self.log(f"s1: 预热快速核对失败（{type(exc).__name__}）")
                    if preview is not None:
                        xml, root, rep = preview
                        self.defer_xml("s1_detail.xml", xml)
                        self.log(f"s1: 复用预热锚点，当前帧确认购票"
                                 f"（相对计划时刻 {(time.monotonic() - target_mono) * 1000:+.0f}ms）")
                        return root, rep
                self.log("s1: 预热锚点过期或当前信号不足，使用完整核对")
                anchor = None
                prewarm_enabled = False
            started = time.monotonic()
            latest_xml, root, last, method = self.read_sale_snapshot()
            frames += 1
            done = time.monotonic()
            if method == "空帧":
                # 转场空帧不是页面状态，继续轮询到 deadline，不误判停机
                remaining = min(deadline, started + POLL_FAST) - time.monotonic()
                if remaining > 0:
                    time.sleep(remaining)
                continue
            countdown = bool(last.get("sale_time_text"))
            if last["state"] != "detail_page" or (
                not countdown and (seen_in_window or done >= target_mono)
            ):
                self.defer_xml("s1_detail.xml", latest_xml)
                self.log(f"s1: 取得入口核对帧（快查 {polls} 次，详情帧 {frames} 次，"
                         f"{method} {(done - started) * 1000:.0f}ms，"
                         f"相对计划时刻 {(done - target_mono) * 1000:+.0f}ms）")
                return root, last
            if prewarm_enabled and countdown and not rush_detail_issues(last, cfg, require_title=True):
                bounds = last["cta"]["container_bounds"]
                if bounds and on_screen(bounds, self.w, self.h):
                    anchor = (bounds, min(deadline, done + 1.0), root, last)
                    self.log(
                        "s1: 预热锚点已建立"
                        f"（相对计划时刻 {(done - target_mono) * 1000:+.0f}ms）"
                    )
                else:
                    prewarm_enabled = False
            seen_in_window = seen_in_window or countdown
            wake = min(deadline, started + POLL_FAST) if countdown else min(deadline, target_mono)
            remaining = wake - time.monotonic()
            if remaining > 0:
                time.sleep(remaining)
        if latest_xml is not None:
            self.defer_xml("s1_detail.xml", latest_xml)
        return None, last

    # ---- Phase 3：SKU 单 dump 取票价+确定按钮双坐标（上游 price_selector 同款）----
    # 优先按价格文本匹配（开售后票卡有 ¥380 文本，比索引可靠；实测教训
    # 2026-11-18 sandy：预约态实测坐标开售后面板布局变了，首批点到邻档，
    # 靠重测才回到目标档）；文本匹配不到（预约态价格文本为空）才用 price_index。
    def sku_coords(self, root, target_price=None):
        price_xy = buy_xy = None
        target = str(target_price).strip() if target_price else None
        for node in root.iter("node"):
            rid = node.get("resource-id") or ""
            if buy_xy is None and rid == BTN_BUY:
                b = parse_bounds(node.get("bounds") or "")
                if b and on_screen(b, self.w, self.h):
                    buy_xy = center(b)
            if price_xy is None and rid in (FLOWLAYOUT, "cn.damai:id/layout_price"):
                cards = [
                    c for c in node
                    if c.get("class") == "android.widget.FrameLayout"
                    and c.get("clickable") == "true"
                ]
                if target:
                    for c in cards:
                        texts = " ".join(
                            (k.get("text") or "") for k in c.iter("node")
                        )
                        if re.search(r"[¥￥]\s*" + re.escape(target) + r"(?![\d.])", texts):
                            b = parse_bounds(c.get("bounds") or "")
                            if b and on_screen(b, self.w, self.h):
                                price_xy = center(b)
                                break
                if price_xy is None and 0 <= self.price_index < len(cards):
                    b = parse_bounds(cards[self.price_index].get("bounds") or "")
                    if b and on_screen(b, self.w, self.h):
                        price_xy = center(b)
        return price_xy, buy_xy

    def sku_confirm_bounds(self, root, *, require_clickable=False):
        for node in root.iter("node"):
            if node.get("resource-id") != BTN_BUY or node.get("enabled") != "true":
                continue
            if require_clickable and node.get("clickable") != "true":
                continue
            bounds = parse_bounds(node.get("bounds"))
            if bounds and len(bounds) == 4 and on_screen(bounds, self.w, self.h):
                return bounds
        return None

    def preselected_confirm_bounds(self, root, rep):
        if rep["state"] != "sku_page" or reservation_panel(root):
            return None
        if not any(n.get("resource-id") == S.QUANTITY_CONTAINER_ID and n.get("enabled") == "true"
                   for n in root.iter("node")):
            return None
        return self.sku_confirm_bounds(root, require_clickable=True)

    def tap_sku_confirm(self, root, rep, price_xy, *, preselect):
        """核对票档并发送一次确认点击，由调用方观察转场。"""
        self.tier_unavailable = False   # 每轮重置（回流多轮共用 Runner）
        if not self.rush_sku_ready(root, rep):
            return False
        preselected = preselect and any(
            n.get("resource-id") == S.QUANTITY_CONTAINER_ID for n in root.iter("node")
        )
        if not preselected:
            price_bounds = None
            for panel in root.iter("node"):
                if panel.get("resource-id") not in S.PRICE_PANEL_CONTAINER_IDS:
                    continue
                for card in panel:
                    bounds = parse_bounds(card.get("bounds"))
                    if bounds and card.get("clickable") == "true" and center(bounds) == price_xy:
                        price_bounds = bounds
                        break
                if price_bounds:
                    break
            if not price_bounds:
                self.log("STOP: 当前页面无法核实目标票档范围")
                return False
            if reflow.tier_is_unavailable(root, price_bounds):
                self.tier_unavailable = True   # 独立终止原因（复盘 2026-12-01）
                self.log("STOP: 目标票档当前不可购")
                return False
            self.tap(price_bounds, "当前面板票档")
            root, rep = self.snap("s2_after_select")
            if not self.rush_sku_ready(root, rep):
                return False
        bounds = self.sku_confirm_bounds(root)
        if not bounds:
            self.log("STOP: 当前票档页没有可定位的确定按钮")
            return False
        self.tap(bounds, "当前面板确定", wait=False)
        return True

    def rush_sku_ready(self, root, rep):
        if reservation_panel(root):
            self.log("STOP: 票档面板仍处于预约态")
            return False
        if rep["state"] != "sku_page":
            self.log(f"STOP: 当前票档面板未就绪（{rep['state']}）")
            return False
        return True

    def open_reflow_panel(self, root, cfg, session_index, expected_session, *, from_sku):
        """重新读详情页和票档页，并恢复目标场次。"""
        if from_sku:
            pre = recovery.inspect_transient_failure(root, "cn.damai", "")
            if pre["manual_verification"] or pre["pending_order"] or pre["transient"]:
                self.log("reflow: 刷新前检测到需要处理的页面提示")
                return None
            self.d.shell("input keyevent 4")
            root, rep = self.wait_until(
                lambda rt, p: p["state"] in ("detail_page", "login_blocked", "order_confirm_page"),
                "reflow_detail", timeout=5.0, poll_interval=POLL_FAST,
            )
            if root is None:
                state = (rep or {}).get("state", "未识别")
                self.log(f"reflow: BACK 后 5 秒内未读到详情页（末帧={state}）")
                return None
        else:
            rep = probe.analyze(root, "cn.damai")
        issues = rush_detail_issues(rep, cfg, require_title=True)
        if issues:
            self.log(f"reflow: {issues[0]}")
            return None
        bounds = rep["cta"]["container_bounds"]
        if rep.get("sale_time_text") or not cta_text_guard(root, bounds)[0] or not on_screen(bounds, self.w, self.h):
            self.log("reflow: 当前详情页的购票入口不可用")
            return None
        self.tap(bounds, "回流刷新票档")
        root, rep = self.wait_until(
            lambda rt, p: p["state"].startswith("sku") and reflow.sku_title(rt) == cfg["target_title"],
            "reflow_panel", timeout=3.0, poll_interval=POLL_FAST,
        )
        if root is None:
            state = (rep or {}).get("state", "未识别")
            self.log(f"reflow: 重进后未读到目标票档页（末帧={state}）")
            return None
        if reservation_panel(root):
            self.log("reflow: 重进后读到预约面板")
            return None
        if reflow.session_item_bounds(root) or reflow.enumerate_session_cards(root):
            if not reflow.select_session(
                self.d, root, session_index, self.log, date=expected_session, city=cfg.get("city"),
            ):
                return None
            root, _ = self.wait_until(
                lambda rt, p: reflow.sku_title(rt) == cfg["target_title"]
                and reflow.sku_tier_bounds(rt, self.price_index) is not None,
                "reflow_session", timeout=2.0, poll_interval=POLL_FAST,
            )
            if root is None:
                self.log("reflow: 已点目标场次，票档页未就绪")
        return root

    # ---- Phase 4：shell 批量连点直到确认页（上游 ≤0.9s 循环）----
    # 注：上游原版是 [票价, 确定, 确定] 三连点；本实现改为 [票价, 确定]
    # 两点——尾部确定点击在订单页已打开且触摸就绪时会落在「立即提交」
    # 同位 bar 上（btn_buy_view 与订单提交按钮同位），有绕过提交闸门
    # 的风险；灰按钮竞态由循环重试覆盖。这也是上游 formal 模式禁用本
    # 路径的原因之一，故不盲点第三下。
    def shell_price_and_buy_until_confirm(self, price_xy, buy_xy) -> bool:
        # price_xy=None（--preselect 预选模式）：面板已预选目标档，只点确定。
        # 预选模式下确定候选位 = 开售态固定位优先，预约态缓存位补击：
        # precapture 抓的 (690,2580) 是预约态底栏，开售态固定 (931,2580)
        # （2026-11-25/30 三次实测；2026-11-30 周传雄实战因只用缓存位全落空）
        if price_xy is None and tuple(buy_xy) != SALE_BUY_XY:
            taps = [SALE_BUY_XY, tuple(buy_xy)]
        else:
            taps = [buy_xy] if price_xy is None else [price_xy, buy_xy]
        shell_end = time.monotonic() + 0.9
        while time.monotonic() < shell_end:
            shell_taps(self.d, taps)
            # 0.35s 内未见确认页就补一击：T0 首击可能撞上翻转死帧/慢响应
            # （2026-11-25 实测首击未确认 → 拖 +1.3s 进重测轮）；确认页出现即停
            poll_end = min(shell_end, time.monotonic() + 0.35)
            while time.monotonic() < poll_end:
                if confirm_page_ready_u2(self.d):
                    return True
                time.sleep(0.02)
        return False

    # ---- Phase 4 回退：元素点击（上游 _select_price_with_pipeline /
    #      _click_sku_buy_with_pipeline；本机 HyperOS 可能拒无障碍点击）----
    def element_click_price(self) -> bool:
        try:
            fl = self.d(resourceId=FLOWLAYOUT)
            if not fl.exists:
                return False
            cards = fl.child(className="android.widget.FrameLayout", clickable=True)
            if cards.count > self.price_index:
                cards[self.price_index].click()
                return True
        except Exception:
            pass
        return False

    def element_click_buy(self) -> bool:
        try:
            btn = self.d(resourceId=BTN_BUY)
            if btn.exists:
                btn.click()
                return True
        except Exception:
            pass
        return False

    def prepare_rush_order(self, root, rep, users):
        """在同一页取订单字段和实名勾选状态，需要时补勾一次。"""
        if len(users) != 1:
            self.log("STOP: 当前开售流程需要配置一位目标观演人")
            return None
        user = users[0]

        def ready(rt, report):
            return (
                report["state"] == "order_confirm_page"
                and order_fields_ready(report)
                and any(name == user for name, _ in attendee_boxes(rt))
            )

        congestion_frames = int(order_congestion(root))
        congestion_needed = 2  # 首帧复核两帧防误判；刷新后一帧即可再点

        def ready_or_congested(rt, report):
            nonlocal congestion_frames
            congestion_frames = congestion_frames + 1 if order_congestion(rt) else 0
            return ready(rt, report) or congestion_frames >= congestion_needed

        if congestion_frames:
            self.log("s3: 订单页显示抢票人数过多，正在复核")
        # 提交前拥挤恢复：还没提交、不存在重复下单风险，点「努力刷新」
        # 有界重试，恢复后仍走下面的全字段核对才允许提交。
        refreshes = 0
        while True:
            if not ready(root, rep):
                root, rep = self.wait_until(
                    ready_or_congested, "s3_load", timeout=3.0,
                    poll_interval=POLL_FAST, order_transition=True,
                )
                if root is None:
                    self.log("STOP: 订单字段或目标观演人未就绪")
                    return None
            if not order_congestion(root):
                break
            bounds = order_congestion_refresh_bounds(root)
            if bounds is None or not on_screen(bounds, self.w, self.h):
                self.log("STOP: 订单页拥挤但「努力刷新」按钮不可定位，本次未提交")
                return None
            if refreshes >= self.congestion_refresh_max:
                self.log(
                    f"STOP: 订单页拥挤刷新已达上限 {self.congestion_refresh_max} 次，"
                    "本次未提交（可用 --congestion-refresh-max 调整）"
                )
                return None
            refreshes += 1
            self.log(
                f"s3: 订单页拥挤，点击「努力刷新」"
                f"（第 {refreshes}/{self.congestion_refresh_max} 次）"
            )
            self.tap(bounds, "努力刷新")
            self.mark("congestion_refresh")
            if self.congestion_refresh_interval > 0:
                time.sleep(self.congestion_refresh_interval)
            congestion_frames = 0
            congestion_needed = 1
            root, rep = self.wait_until(
                ready_or_congested, "s3_congestion", timeout=3.0,
                poll_interval=POLL_FAST, order_transition=True,
            )
            if root is None:
                self.log("STOP: 拥挤刷新后订单字段或目标观演人未就绪，本次未提交")
                return None
        if refreshes:
            self.log(f"s3: 拥挤已恢复（刷新 {refreshes} 次），继续核对订单字段")
        self.mark("order_snapshot_ready")
        if rep["order"]["quantity_text"] != "×1张" or attendee_required_count(root, users) != 1:
            self.log("STOP: 订单张数或应选观演人数与单张订单不一致")
            return None

        def checked_only(rows):
            return (
                sum(name == user for name, _ in rows) == 1
                and [name for name, n in rows if n.get("checked") == "true"] == [user]
            )

        rows = attendee_boxes(root)
        matches = [n for name, n in rows if name == user]
        if len(matches) != 1:
            self.log("STOP: 目标观演人行无法唯一定位")
            return None
        if checked_only(rows):
            self.log(f"s3: 观演人 1/{len(rows)} 已勾选（页面快照）")
            return root, rep
        if any(n.get("checked") == "true" for _, n in rows):
            self.log("STOP: 订单页勾选了其他观演人")
            return None
        target = matches[0]
        bounds = parse_bounds(target.get("bounds"))
        if target.get("checked") != "false" or target.get("enabled") != "true" or not (
            bounds and on_screen(bounds, self.w, self.h)
        ):
            self.log("STOP: 目标观演人控件不可用")
            return None
        pre = recovery.inspect_transient_failure(root, "cn.damai", "")
        if pre["manual_verification"] or pre["pending_order"] or pre["transient"] or any(
            n.get("resource-id") == "cn.damai:id/id_boot_action_agree"
            for n in root.iter("node")
        ):
            self.log("STOP: 订单页有需要人工处理的提示")
            return None

        # 勾选自愈：短窗口未确认时，先看最后一帧——仍未勾选才补点；
        # 已勾选只是字段未齐时绝不补点（checkbox 再点会 toggle 取消）。
        for attempt in range(self.tap_retries + 1):
            self.tap(
                bounds,
                "勾选目标观演人" if attempt == 0 else f"勾选目标观演人补点{attempt}",
            )
            if attempt == 0:
                self.mark("attendee_tap")
            timeout = self.tap_retry_window if attempt < self.tap_retries else 2.0
            new_root, new_rep = self.wait_until(
                lambda rt, report: ready(rt, report)
                and checked_only(attendee_boxes(rt)),
                "s3_attendee", timeout=timeout, poll_interval=POLL_FAST,
                order_transition=True,
            )
            if new_root is not None:
                root, rep = new_root, new_rep
                break
            if (
                attempt >= self.tap_retries
                or self.last_frame is None
                or time.monotonic() - self.last_frame_at > TAP_RETRY_MAX_FRAME_AGE
            ):
                root = None
                break
            rt, _report = self.last_frame
            rows = attendee_boxes(rt)
            if checked_only(rows):
                # 已勾选但字段未齐：只等字段，不补点
                root, rep = self.wait_until(
                    lambda r2, report: ready(r2, report)
                    and checked_only(attendee_boxes(r2)),
                    "s3_attendee_fields", timeout=2.0,
                    poll_interval=POLL_FAST, order_transition=True,
                )
                break
            matches = [n for name, n in rows if name == user]
            if (
                len(matches) != 1
                or any(n.get("checked") == "true" for _, n in rows)
                or matches[0].get("checked") != "false"
                or matches[0].get("enabled") != "true"
            ):
                root = None
                break
            bounds = parse_bounds(matches[0].get("bounds"))
            if not (bounds and on_screen(bounds, self.w, self.h)):
                root = None
                break
            self.log("s3: 观演人勾选未确认且新帧仍未勾选，补点一次")
        if root is None:
            self.log("STOP: 未确认目标观演人已勾选")
            return None
        self.log("s3: 已从新页面确认目标观演人勾选成功")
        return root, rep

    # ---- Phase 5 前置：观演人 checkbox 补选（上游 _finish_confirm）----
    def finish_attendees(self, required: int | None = None) -> tuple[int, int, int]:
        """返回 (checkbox 总数, 已勾选数, shell 兜底次数)。只点未勾选的。

        上游 attendee_selector：只补选到 required_count 个（从第一个未勾选开始），
        避免多选导致订单人数/金额错位（多选会被金额闸门拦下，但白跑一轮）。

        订单页刚打开时观演人区块仍在异步加载：count 与 info 之间页面重排
        会抛 UiObjectNotFoundError（2026-11-30 周传雄、12-01 温岚实测裸崩，
        两次都死在链路全通的最后一步）。等元素稳定 + 瞬态失败有界重取，
        不引入新机制。
        """
        deadline = time.monotonic() + 2.0
        while True:
            try:
                boxes = self.d(resourceId=CHECKBOX)
                n = boxes.count
                if n == 0 and required and time.monotonic() < deadline:
                    time.sleep(0.2)   # 实名订单：checkbox 迟到比缺失更常见
                    continue
                shell_fb = 0
                picked = 0
                for i in range(n):
                    el = boxes[i]
                    if el.info.get("checked"):
                        continue
                    if required is not None and picked >= required:
                        break
                    try:
                        el.click()  # 上游元素点击优先
                    except Exception:
                        pass
                    picked += 1
                    if not el.info.get("checked"):
                        # 本机实证：HyperOS 拒 u2 无障碍点击（click 成功但 checked 不变）
                        b = el.info["bounds"]
                        shell_taps(self.d, [center((b["left"], b["top"], b["right"], b["bottom"]))])
                        shell_fb += 1
                checked = sum(
                    1 for i in range(n) if boxes[i].info.get("checked")
                ) if n else 0
                return n, checked, shell_fb
            except Exception:
                # 页面重排/元素瞬时消失：重数重读；超过有界期限才放行异常
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.2)


def attendee_boxes(root):
    """从实名列表的同一行关联姓名与复选框，保留未知行以检出额外勾选。"""
    rows = []
    for parent in root.iter("node"):
        name_node = parent.find("./node[@resource-id='cn.damai:id/text_name']")
        name = (name_node.get("text") or "").strip() if name_node is not None else None
        for node in parent.findall(f"./node[@resource-id='{CHECKBOX}']"):
            if node.get("visible-to-user") != "false":
                rows.append((name, node))
    return rows


def attendee_required_count(root, users) -> int:
    """需要选几位观演人（移植上游 attendee_selector）。

    优先「仅需选择 N 位」提示文本（页面权威）；否则回退 config.users 个数；
    都没有则返回 0（不强制，保持旧行为）。
    """
    for n in root.iter("node"):
        text = n.get("text") or ""
        m = re.search(r"仅需选择\s*(\d+)\s*位", text)
        if m:
            return max(1, int(m.group(1)))
    return len([u for u in (users or []) if isinstance(u, str) and u.strip()])


def order_fields_ready(rep):
    """订单页首帧字段已齐时复用刚取得的快照，避免重复 dump。"""
    order = rep.get("order") or {}
    return bool(
        order.get("submit_button")
        and order.get("quantity_text")
        and order.get("total_price_text")
    )


def order_congestion(root):
    """识别订单页明确的拥挤提示和刷新按钮。"""
    tip = button = False
    for node in root.iter("node"):
        if node.get("visible-to-user") == "false":
            continue
        rid = node.get("resource-id")
        text = (node.get("text") or "").strip()
        if rid == "cn.damai:id/state_view_tip" and "抢票人数太多" in text:
            tip = True
        elif rid == "cn.damai:id/state_view_btn" and text == "努力刷新":
            button = True
    return tip and button


def order_congestion_refresh_bounds(root):
    """拥挤页「努力刷新」按钮 bounds；无拥挤提示或按钮不可用时返回 None。

    必须提示与按钮同帧出现才返回坐标，避免点到其它页面的同名控件。
    """
    if not order_congestion(root):
        return None
    for node in root.iter("node"):
        if node.get("visible-to-user") == "false":
            continue
        if (
            node.get("resource-id") == "cn.damai:id/state_view_btn"
            and (node.get("text") or "").strip() == "努力刷新"
            and node.get("enabled") != "false"
        ):
            bounds = parse_bounds(node.get("bounds"))
            if bounds and len(bounds) == 4:
                return bounds
    return None


def visible_order_labels(root):
    """提取可见的文字与无障碍描述，隐藏子树整体跳过。"""
    if root.get("visible-to-user") == "false":
        return
    for attr in ("text", "content-desc"):
        if (value := (root.get(attr) or "").strip()):
            yield value
    for child in root:
        yield from visible_order_labels(child)


def has_order_payment_signal(labels, activity, payment_activities):
    if "立即提交" in labels or "确认购买" in labels:
        return False
    payment_action = any(marker in labels for marker in ("立即支付", "确认支付", "去支付"))
    cashier_ui = "支付剩余时间" in labels or "收银台" in labels
    known_activity = any(marker in activity for marker in payment_activities)
    return (payment_action and (cashier_ui or known_activity)) or (
        cashier_ui and known_activity
    )


def add_common_args(ap) -> None:
    """两模式共用参数。"""
    ap.add_argument("--serial", default=None, help="设备序列号（单台可省略）")
    ap.add_argument("--expected-total", default="780.00", help="订单应付总额（核对闸门）")
    ap.add_argument("--submit", action="store_true", help="单次授权真实提交（默认关闭，付款永远人工）")
    ap.add_argument("--show-tag", default="libenben_780_20261128", help="提交审计记录的演出标识")
    ap.add_argument(
        "--clear-record", action="store_true",
        help="人工处理完订单后把审计记录标记为 cancelled_by_user（仅整洁审计）",
    )
    ap.add_argument(
        "--force-override-once", action="store_true",
        help="（已废弃）保留参数仅为兼容旧命令",
    )
    ap.add_argument("--cache-key", default=None, help="坐标缓存键（默认用 --show-tag）")
    ap.add_argument("--no-cache", action="store_true", help="本次不读坐标缓存（仍会写回）")
    ap.add_argument(
        "--capture-coords", action="store_true",
        help="测量模式：走到 SKU 页取坐标写缓存即停（不连点不进单）",
    )
    ap.add_argument(
        "--precapture", action="store_true",
        help="采集当前页面坐标后返回详情页，供排查用",
    )
    ap.add_argument(
        "--preselect", dest="preselect", action="store_true", default=None,
        help="允许复用已选票档（抢票默认开，回流默认关）",
    )
    ap.add_argument(
        "--no-preselect", dest="preselect", action="store_false",
        help="关闭预选复用，重新选择目标票档",
    )
    ap.add_argument(
        "--session-index", type=int, default=None,
        help="场次序号（0-based，面板从上到下）：两级面板（场次→票档）必填；"
             "场次项自绘无文本时只能按索引点选",
    )
    ap.add_argument(
        "--expect-session-date", default=None,
        help="订单页场次护栏（如 2026.11.21）：订单页文本不含该日期则 STOP 不提交",
    )
    ap.add_argument(
        "--tap-retries", type=int, default=2,
        help="CTA/确定/观演人点击自愈补点次数（新帧确认仍停在原页面才补点，"
             "0 关闭，默认 2，最大 5）",
    )
    ap.add_argument(
        "--congestion-refresh-max", type=int, default=6,
        help="提交前订单页拥挤时点「努力刷新」的上限次数（0 关闭，默认 6，最大 20）",
    )


def add_rush_args(ap) -> None:
    """抢票（开售）模式参数。"""
    ap.add_argument("--config", type=Path, help="指定本地演出配置文件")
    ap.add_argument(
        "--perf-experiment", action="append", default=[], choices=(*RUSH_EXPERIMENTS, "all"),
        help="大麦性能试验，可重复选用。transition 已是默认行为（保留兼容），"
             "其余仍为实验",
    )
    ap.add_argument(
        "--check-only", action="store_true",
        help="只读核对大麦当前演出和开售时间后退出，不倒计时或点击",
    )
    ap.add_argument(
        "--wait-open", metavar="HH:MM|YYYY-MM-DD HH:MM",
        help="开售等待：观察大麦倒计时变化并核对页面后进入票档",
    )
    ap.add_argument(
        "--countdown-lead-ms", type=int, default=3000,
        help="已读到倒计时的大麦详情页提前观察窗口（0 到 3000 毫秒，默认 3000）",
    )
    ap.add_argument(
        "--ignore-clock-trust", action="store_true",
        help="时钟信任 severe 时仍然继续（默认拒绝）",
    )
    ap.add_argument("--rush", action="store_true", help="（已废弃）上游 rush 方法已成默认行为")
    ap.add_argument(
        "--no-sale-prewarm", action="store_true",
        help="关闭开售预热锚点（默认开：浅读帧确认翻转后直接点 CTA）",
    )
    ap.add_argument(
        "--cta-lead-ms", type=int, default=0,
        help="定时 CTA：校准开售时刻提前 N 毫秒直点已核对锚点，不等翻转帧"
             "（0 关闭，默认关；建议 30-80，演练验证后再开）",
    )
    ap.add_argument(
        "--auto-continue-max", type=int, default=0,
        help="提交后拥挤弹窗自动点「继续尝试」上限（默认 0 人工点；"
             "建议实战 6（~1s 间隔覆盖瞬时拥堵窗口），成功/售罄/缺货登记/验证即停）",
    )
    ap.add_argument(
        "--speculative-confirm-ms", type=int, default=0,
        help="投机确定：预选模式下 CTA 后 N 毫秒直接点确定坐标，跳过面板"
             "检测帧（0 关闭，默认关；建议 300-400，演练验证后再开）",
    )


def add_reflow_args(ap) -> None:
    """回流（蹲守）模式参数。"""
    ap.add_argument("--watch-only", action="store_true",
                    help="刷新票档并等待可购候选，发现后退出，不点票档或提交")
    ap.add_argument(
        "--reflow-interval", type=float, default=2.0,
        help="监听 tick 间隔秒（默认 2.0，每 tick 一次 dump）",
    )
    ap.add_argument(
        "--reflow-refresh", type=float, default=6.0,
        help="相邻两轮刷新从启动到启动的间隔秒数（默认 6，最小 4）",
    )
    ap.add_argument(
        "--reflow-max-minutes", type=float, default=120.0,
        help="监听总时长上限分钟（默认 120，超时停机）",
    )
    ap.add_argument(
        "--reflow-require-text", action="append", default=[],
        help="护栏文本（可多次）：当前页面缺少任何指定文本时停止监听",
    )


def run(args, mode: str = "rush") -> int:
    try:
        return _run(args, mode)
    except RemoteDisconnected:
        print("STOP: 设备连接断开。如已点击提交，请先在 App 查看订单状态。")
        return 1


def _run(args, mode: str) -> int:
    """执行一次完整流程。mode: "rush"（开售抢票）/ "reflow"（回流蹲守）。"""
    args.reflow_watch = (mode == "reflow")
    args.wait_open = getattr(args, "wait_open", None) if mode == "rush" else None
    watch_only = args.reflow_watch and getattr(args, "watch_only", False)
    if watch_only and (args.submit or args.clear_record or args.precapture or args.capture_coords):
        print("STOP: --watch-only 不能与提交、清理记录或采集坐标一起使用")
        return 2
    if args.reflow_watch and not all(
        0 < value < float("inf") for value in (
            args.reflow_interval, args.reflow_refresh, args.reflow_max_minutes,
        )
    ):
        print("STOP: 回流时长和间隔必须是有限的正数")
        return 2
    if args.reflow_watch and args.reflow_refresh < 4.0:
        print("STOP: --reflow-refresh 最小值为 4 秒（物理下限 ~2.5s/轮留余量；"
              "用户已知情选择接受风控风险）")
        return 2
    check_only = mode == "rush" and getattr(args, "check_only", False)
    if check_only and (args.submit or args.clear_record or args.precapture or args.capture_coords):
        print("STOP: --check-only 不能与提交、清理记录或采集坐标一起使用")
        return 2
    if getattr(args, "simulate", False) and args.submit:
        print("STOP: --simulate 不能与 --submit 一起使用")
        return 2
    lead_ms = getattr(args, "countdown_lead_ms", 3000)
    if args.wait_open and not 0 <= lead_ms <= 3000:
        print("STOP: --countdown-lead-ms 需要在 0 到 3000 之间")
        return 2
    if not 0 <= getattr(args, "tap_retries", 2) <= 5:
        print("STOP: --tap-retries 需要在 0 到 5 之间")
        return 2
    if not 0 <= getattr(args, "auto_continue_max", 0) <= 10:
        print("STOP: --auto-continue-max 需要在 0 到 10 之间")
        return 2
    if not 0 <= getattr(args, "cta_lead_ms", 0) <= 500:
        print("STOP: --cta-lead-ms 需要在 0 到 500 之间")
        return 2
    if not 0 <= getattr(args, "speculative_confirm_ms", 0) <= 2000:
        print("STOP: --speculative-confirm-ms 需要在 0 到 2000 之间")
        return 2
    if not 0 <= getattr(args, "congestion_refresh_max", 6) <= 20:
        print("STOP: --congestion-refresh-max 需要在 0 到 20 之间")
        return 2
    if args.preselect is None:
        # 抢票/预约场景默认预选直点；回流场景面板未选档（底部 ¥0），必须显式点票价
        args.preselect = not args.reflow_watch
    args.cache_key = args.cache_key or args.show_tag

    out = ROOT / "logs" / f"e2e_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S')}"

    # ---- 记录闭环：人工取消/处理完后，把闸门记录标记为已处理 ----
    if args.clear_record:
        gate = ROOT / "logs" / "submit_record.json"
        recs = json.loads(gate.read_text(encoding="utf-8")) if gate.exists() else []
        n = 0
        for x in recs:
            if x.get("show_tag") == args.show_tag and x.get("status") != "cancelled_by_user":
                x["status"] = "cancelled_by_user"
                x["resolved_at"] = datetime.datetime.now().isoformat(timespec="seconds")
                n += 1
        gate.write_text(json.dumps(recs, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"已把 {args.show_tag} 的 {n} 条提交记录标记为 cancelled_by_user（仅审计标记，不影响提交）")
        return 0

    config_path = getattr(args, "config", None) or ROOT / "config.local.jsonc"
    try:
        cfg = json.loads(re.sub(r"//[^\n]*", "", config_path.read_text("utf-8")))
    except (OSError, ValueError) as exc:
        print(f"STOP: 无法读取配置文件 {config_path}（{type(exc).__name__}）")
        return 2
    if not isinstance(cfg, dict):
        print("STOP: 演出配置必须是 JSON 对象")
        return 2

    import uiautomator2 as u2
    # 单实例锁（上游 runtime_lock.DeviceInstanceLock）：同一设备只允许一个运行器，
    # 非阻塞——拿不到立即停，避免两个进程互抢 UI（BACK/dump 错乱）
    lock = runtime_lock.DeviceInstanceLock(args.serial or (cfg_serial_hint()))
    if not lock.acquire():
        print("STOP: 该设备已有另一个运行器在跑（单实例锁被占用）——"
              "先停掉它（kill <pid>）再重跑")
        return 1
    d = u2.connect(args.serial)
    foreground = fast_app_current(d)
    package = foreground.get("package")
    if package not in ("cn.damai", MY.PACKAGE):
        print("STOP: 当前前台应用不是大麦或猫眼")
        return 1
    platform = "maoyan" if package == MY.PACKAGE else "damai"
    expected_session = args.expect_session_date or cfg.get("date")
    if args.reflow_watch:
        if platform != "damai" or not cfg.get("target_title") or not reflow.normalize_date(expected_session):
            print("STOP: 回流需要大麦前台、目标演出名称和目标场次日期")
            return 2
        if args.session_index is None:
            args.session_index = cfg.get("session_index")
        if args.session_index is not None and (type(args.session_index) is not int or args.session_index < 0):
            print("STOP: 回流场次序号必须是非负整数")
            return 2
    requested_sale = args.wait_open or (cfg.get("sell_start_time") if check_only else None)
    schedule = None
    if requested_sale:
        try:
            schedule = parse_sale_target(requested_sale, datetime.datetime.now(SALE_TZ))
        except (TypeError, ValueError, AttributeError):
            print(f"STOP: 无法解析开售时刻 {requested_sale!r}（支持 HH:MM 或 YYYY-MM-DD HH:MM）")
            return 2
    if check_only:
        if platform != "damai":
            print("STOP: --check-only 目前仅支持大麦详情页")
            return 1
        root = ET.fromstring(read_hierarchy(d, "check-only", print))
        rep = probe.analyze(root, package, foreground.get("activity"))
        print(f"当前演出：{rep.get('title') or '未识别'}")
        print(f"页面开售：{rep.get('sale_time_text') or '未显示'}")
        if rep["preset_banner"]["present"]:
            print("预选：页面有设置入口，当前快照无法确认预选是否已完成")
        issues = rush_detail_issues(rep, cfg, schedule, require_title=True)
        for issue in issues:
            print(f"STOP: {issue}")
        if not issues:
            print("RESULT: 当前详情页与已填写的演出配置一致")
        return 1 if issues else 0
    if mode == "rush" and platform == "damai" and args.submit and not reflow.normalize_date(expected_session):
        print("STOP: 请确认目标场次日期，填入 config.local.jsonc 的 date 或 --expect-session-date")
        return 2
    # 上游 orchestrator.py:922 —— 关闭 u2 内部等待，避免隐式阻塞
    d.settings["wait_timeout"] = 0
    d.settings["operation_delay"] = (0, 0)
    experiments = getattr(args, "perf_experiment", ()) if mode == "rush" and platform == "damai" else ()
    if args.capture_coords or args.precapture:
        experiments = ()
    if "all" in experiments:
        experiments = RUSH_EXPERIMENTS
    r = Runner(
        d, out, args.expected_total, target_price=cfg.get("price"),
        experiments=experiments,
        tap_retries=getattr(args, "tap_retries", 2),
        congestion_refresh_max=getattr(args, "congestion_refresh_max", 6),
        sale_prewarm=not getattr(args, "no_sale_prewarm", False),
        speculative_confirm_ms=getattr(args, "speculative_confirm_ms", 0),
        cta_lead_ms=getattr(args, "cta_lead_ms", 0),
        auto_continue_max=getattr(args, "auto_continue_max", 0),
    )
    if r.experiments:
        r.log(f"性能实验：{', '.join(sorted(r.experiments))}")
    atexit.register(lambda: print(r.timing_summary()) if r.marks else None)
    if not isinstance(cfg.get("price_index"), int) or isinstance(cfg.get("price_index"), bool):
        r.log("STOP: config.local.jsonc 缺少已确认的 price_index（用向导 capture 后 apply 写入）")
        return 1
    r.price_index = int(cfg["price_index"])
    r.log(f"=== E2E 运行开始（submit={'ON' if args.submit else 'OFF'}，"
          f"expected_total={args.expected_total}，price_index={r.price_index}，"
          f"preselect={'ON' if args.preselect else 'OFF'}，"
          + (f"reflow 监听 interval={args.reflow_interval}s/refresh={args.reflow_refresh}s，"
             if args.reflow_watch else "")
          + f"上游 fast_pipeline 方法）===")
    if platform != "maoyan" and not args.capture_coords and not args.precapture:
        preflight(d, r)

    # ---- 0) 自恢复到详情页（缓存命中时 activity 快查即可，跳过 dump）----
    if platform == "maoyan":
        for i in range(3):
            root_m, _ = r.snap(f"s0_{i}")
            st = MY.page_info(root_m)["state"]
            if st in ("detail_page", "order_confirm"):
                r.log(f"s0: 猫眼 {st}（第 {i} 次判定）")
                break
            r.log(f"s0: 当前 {st}，BACK 返回详情页")
            d.shell("input keyevent 4")
            time.sleep(0.8)
        else:
            r.log("STOP: 未回到猫眼详情页")
            return 1
    cache_ok = False
    immediate_detail = None
    initial_reflow = None
    saw_sale_countdown = False
    if args.reflow_watch and not (args.precapture or args.capture_coords):
        cache = None
        root, rep = r.snap("s0_check")
        if rep["state"].startswith("sku") and reflow.sku_title(root) == cfg["target_title"]:
            if reservation_panel(root) or reflow.sku_tier_bounds(root, r.price_index) is None:
                r.log("STOP: 当前票档页未展开目标场次或仍处于预约态")
                return 1
            if len(reflow.session_item_bounds(root)) > 1 and args.session_index is None:
                r.log("STOP: 多场次演出需填写已确认的 session_index，供刷新后恢复使用")
                return 1
            initial_reflow = root
            r.log("s0: 从当前票档页进入监听，保留手动选中的场次")
        elif rep["state"] == "detail_page" and rep["title"] == cfg["target_title"]:
            if args.session_index is None:
                r.log("STOP: 从详情页启动回流需先确认并填写 session_index")
                return 1
            initial_reflow = r.open_reflow_panel(root, cfg, args.session_index, expected_session, from_sku=False)
        if initial_reflow is None:
            r.log("STOP: 无法确认当前画面属于已配置的回流演出")
            return 1
    elif platform != "maoyan":
        # 大麦 s0：缓存校验 + probe 状态判定 + BACK 阶梯
        cache = None if args.no_cache else coords_cache.load(ROOT, args.cache_key)
        cache_shape_ok = bool(
            cache
            and cache.get("screen") == [r.w, r.h]
            and cache.get("price_index") == r.price_index
            and all(point_on_screen(cache.get(k), r.w, r.h)
                    for k in ("cta_xy", "price_xy", "buy_xy"))
        )
        cache_ok = cache_shape_ok
        if cache and not cache_ok:
            r.log("s0: 坐标缓存校验未过（屏尺寸/price_index/坐标屏内）——走 dump 路径")
        if mode != "rush" and cache_ok and "ProjectDetailActivity" in fast_app_current(d).get("activity", ""):
            r.log("s0: 详情页（activity 快查）+ 缓存校验通过，跳过 dump")
        else:
            cache_ok = False
            root, rep = r.snap("s0_check")
            for i in range(4):
                if rep["state"] == "detail_page":
                    break
                if rep["state"].startswith("sku") or rep["state"] == "order_confirm_page":
                    r.log(f"s0: 当前 {rep['state']}，BACK 返回详情页")
                    d.shell("input keyevent 4")
                    root, rep = r.wait_until(
                        lambda rt, p: p["state"] == "detail_page",
                        f"s0_back_{i}", timeout=3.0, poll_interval=POLL_PAGE,
                    )
                else:
                    break
            if rep.get("state") != "detail_page":
                r.log(f"STOP: 不在详情页（state={rep.get('state')}）——请手动打开目标演出详情页后重跑")
                return 1
            # 恢复页面不能把尺寸、索引或坐标校验失败的缓存重新标成可信。
            cache_ok = cache_shape_ok
        if mode == "rush":
            issues = rush_detail_issues(rep, cfg, schedule, require_title=args.submit or bool(schedule))
            if issues:
                for issue in issues:
                    r.log(f"STOP: {issue}")
                return 1
            r.log(f"s0: 当前演出「{rep['title']}」，页面开售={rep['sale_time_text'] or '未显示'}")
            saw_sale_countdown = bool(rep["sale_time_text"])
            # 开售页和预约页布局不同，抢票模式每次从当前页面重新定位。
            cache_ok = False
            if schedule is None:
                immediate_detail = root, rep

    # ---- 0.4) 采集当前页面坐标，供排查布局差异 ----
    if args.precapture:
        if platform == "maoyan":
            r.log("STOP: --precapture 暂只支持大麦（猫眼每轮文本定位）")
            return 1
        root_p, rep_p = r.snap("pre_cta")
        cta_b = rep_p["cta"].get("container_bounds")
        if not cta_b:
            r.log("STOP: precapture 未找到详情页 CTA 容器")
            return 1
        r.log(f"precapture: CTA {cta_b} → 打开面板")
        r.tap(cta_b, "precapture CTA")
        entry_p = r.wait_for_purchase_entry(1.5)
        if entry_p != "sku_page":
            r.log(f"STOP: precapture 未进入面板（entry={entry_p}）")
            return 1
        price_xy = buy_xy = None
        for attempt in range(3):
            root_p, rep_p = r.snap(f"pre_sku_{attempt}")
            price_xy, buy_xy = r.sku_coords(root_p, r.target_price)
            if price_xy and buy_xy:
                break
            if attempt == 0 and (args.session_index is not None or cfg.get("date")):
                root_p, _tb = reflow.prepare_tiers(
                    d, r.log, r.price_index, args.session_index,
                    date=cfg.get("date"), city=cfg.get("city"),
                    read_root=r.read_root,
                )
            time.sleep(0.3)
        if not price_xy or not buy_xy:
            r.log("STOP: precapture 未测到票价/确定坐标")
            return 1
        cxy = center(cta_b)
        coords_cache.save(ROOT, args.cache_key, {
            "cta_xy": [cxy[0], cxy[1]],
            "price_xy": list(price_xy), "buy_xy": list(buy_xy),
            "screen": [r.w, r.h], "price_index": r.price_index,
        })
        r.log(f"RESULT: ✅ 当前页面坐标已记录 price={price_xy} buy={buy_xy} "
              f"cta={cxy}（key={args.cache_key}）")
        d.adb_device.shell("input keyevent 4")
        time.sleep(0.6)
        return 0

    # ---- 0.5) 开售等待 ----
    sale_target_mono = None
    if schedule:
        obs = clock_sync.sample_clock()
        # anchor 两采样点必须紧邻且在 sample_clock 之后（实测踩坑：晚 1.77s）
        anchor_wall = datetime.datetime.now().astimezone()
        anchor_mono = time.monotonic()
        target = schedule
        if target <= anchor_wall:
            # 开售时刻已过：不再归到明天（2026-11-25 演习踩坑：采样耗时 17s，
            # 10:10 被归到次日 10:10，静默挂 24h）。HH:MM 一律指今天，
            # 已过就立即开跑（晚到就抢，不等明天）
            r.log(f"clock: 开售时刻已过 {(anchor_wall - target).total_seconds():.0f}s——立即开跑")
        dl = clock_sync.build_monotonic_sale_deadline(
            target, anchor_wall, anchor_mono, obs,
        )
        r.log(f"clock: trust={dl.trust_level}({dl.trust_reason}) "
              f"source={obs.source}/{obs.detail} offset={obs.effective_offset_seconds * 1000:+.0f}ms "
              f"开售={target:%Y-%m-%d %H:%M:%S%z}")
        if dl.degrade_to_cta and not args.ignore_clock_trust:
            r.log("STOP: 时钟信任 severe（未同步/偏移过大）——默认拒绝；"
                  "确信无误可用 --ignore-clock-trust")
            return 1
        sale_target_mono = dl.target_monotonic
        lead = lead_ms / 1000 if (
            platform == "damai" and saw_sale_countdown and not args.capture_coords
        ) else 0.0
        while True:
            remaining = dl.remaining_seconds(time.monotonic())
            if remaining <= lead:
                break
            time.sleep(min(0.05, remaining - lead))
        if lead and remaining > 0:
            r.log(f"wait-open: 开始观察详情页（距离计划时刻 {remaining * 1000:.0f}ms）")
        else:
            r.log("wait-open: 到点，重新核对当前页面")

    # ---- 回流票监听模式外层轮次（上游 run_with_retry 轮次模型）----
    # 非回流模式恰好跑一轮；回流模式下本轮提交后售罄（可重试失败）→ 回监听继续蹲；
    # 不可重试失败（验证码/待支付归属不了/结果未知）仍然停机
    reflow_active = args.reflow_watch and not args.capture_coords
    reflow_deadline = time.monotonic() + args.reflow_max_minutes * 60 if reflow_active else None
    reflow_round = 0
    while True:
        if reflow_round:
            if time.monotonic() >= reflow_deadline:
                r.log("STOP: 回流监听已达总时限")
                return 1
            # 二次回流：从售罄页 BACK 回详情页，Phase1 重新进 SKU（重进即刷新库存）
            for _ in range(4):
                act = fast_app_current(d).get("activity", "")
                if "projectdetail" in act.lower():
                    break
                d.shell("input keyevent 4")
                time.sleep(0.5)
            r.log(f"== 回流第 {reflow_round + 1} 轮：重新进入监听 ==")
            root, _ = r.snap("reflow_retry_detail")
            initial_reflow = r.open_reflow_panel(root, cfg, args.session_index, expected_session, from_sku=False)
            if initial_reflow is None:
                r.log("STOP: 回流重入失败")
                return 1
        # ---- 猫眼：同一套阶段，只换定位（文本→最近可点击祖先）----
        if platform == "maoyan":
            root_m, _ = r.snap("s1_maoyan")
            info = MY.page_info(root_m)
            if info["state"] == "order_confirm":
                r.log("s1: 猫眼已在订单页——跳过 CTA/面板，直接核对")
                cta = {"blocked_text": None, "safe_to_click": False, "text": "已在订单页"}
                return _maoyan_order_step(d, r, root_m, info, args)
            cta = info["cta"]
            if not cta:
                r.log("STOP: 猫眼未找到底部购票 CTA")
                return 1
            r.log(f"s1: 猫眼 CTA {cta['text']!r} 可点={cta['safe_to_click']} "
                  f"阻断词={cta['blocked_text']}")
            if not cta["safe_to_click"] and not getattr(args, "simulate", False):
                r.log("STOP: CTA 处于预约/未开售态——默认不点；模拟演练加 --simulate")
                return 1
            r.tap(cta["bounds"], "猫眼购票 CTA")
            r.mark("cta_tap")
            # Phase 2：入口等待（猫眼面板比大麦慢，放宽到 3s；不做 dump 判定）
            tiers = None
            end_wait = time.monotonic() + 3.0
            while time.monotonic() < end_wait:
                root_m, _ = r.snap("s2_maoyan")
                info = MY.page_info(root_m)
                tiers = info["tiers"]
                if tiers:
                    break
                time.sleep(0.1)
            if not tiers:
                r.log("STOP: 猫眼面板未出现票档（入口等待 3s 超时）")
                return 1
            r.mark("entry_sku_page")
            r.log(f"s1: 进入猫眼面板（票档 {len(tiers)} 档）")
            # Phase 3：选档（预选模式跳过，与大麦一致）
            if not args.preselect:
                price_want = str(cfg.get("price") or "")
                target = next((t for t in tiers if t["price"] == price_want), None)
                if target is None:
                    idx = cfg.get("price_index")
                    if isinstance(idx, int) and 0 <= idx < len(tiers):
                        target = tiers[idx]
                if target is None:
                    r.log(f"STOP: 猫眼未匹配到目标票档（price={price_want}）")
                    return 1
                r.log(f"s2: 猫眼票价 {target['name']!r} ¥{target['price']} → 点击")
                r.tap(target["bounds"], f"票档 ¥{target['price']}")
            else:
                r.log("s2: 预选模式——跳过选档（预约已带入目标档）")
            r.mark("coords_ready")
            # Phase 4：确定（开售后是购买按钮；预约态是底部「已预约」）
            conf = MY.extract_confirm(root_m) or MY.bottom_button(root_m)
            if conf is None:
                r.log("STOP: 猫眼底部未找到确定/购买按钮")
                return 1
            r.tap(conf["bounds"], f"确定 {conf.get('hit') or conf.get('text')}")
            r.mark("batch1_done")
            time.sleep(1.2)
            # Phase 5：结果判定（只读）
            root_m, _ = r.snap("s5_maoyan")
            blob = MY.page_info(root_m)["blob"]
            if "日历提醒" in blob:
                r.log("RESULT: ✅ 猫眼预约态终点——弹出日历提醒（开售时间见弹层）")
                r.mark("done_no_confirm")
                return 0
            if not any(k in blob for k in MY.ORDER_MARKERS):
                if cta["blocked_text"]:
                    r.log(f"RESULT: ✅ 猫眼流程完成（预约态：CTA={cta['blocked_text']}，"
                          f"无订单页，开售后才有提交步骤）")
                    r.mark("done_no_confirm")
                    return 0
                r.log("STOP: 猫眼未进入订单页")
                return 1
            return _maoyan_order_step(d, r, root_m, MY.page_info(root_m), args)

        # ---- Phase 1+2：重新检查详情页并等待目标面板 ----
        entered_order = False
        entry = None
        entry_snapshot = None
        use_preselection = mode == "rush" and args.preselect and not args.capture_coords
        fresh_cta = None
        watched_panel = None
        if initial_reflow is not None:
            entry = "sku_page"
            watched_panel, initial_reflow = initial_reflow, None
        elif cache_ok:
            xy = tuple(cache["cta_xy"])
            r.log(f"s1: 缓存 CTA 坐标 {xy} 直点（跳过 dump；入口轮询+订单核对兜底）")
            shell_taps(d, [xy])
            r.mark("cta_tap")
            entry = r.wait_for_purchase_entry(0.45)
            if entry is None:
                r.log("s1: 缓存坐标未进页，双击重试（上游 _open_purchase_panel）")
                shell_taps(d, [xy, xy])
                entry = r.wait_for_purchase_entry(0.45)
            if entry is None:
                r.log("s1: 缓存坐标未进页，回退 dump 路径")
        if entry is None:
            if mode == "rush" and sale_target_mono is not None and not args.capture_coords:
                root, rep = r.wait_sale_detail(
                    sale_target_mono, saw_countdown=saw_sale_countdown, cfg=cfg,
                )
            else:
                root, rep = immediate_detail or r.snap("s1_detail")
            if mode == "rush":
                if root is None or rep.get("sale_time_text"):
                    r.log("STOP: 详情页仍显示开售倒计时或预约时间")
                    return 1
                issues = rush_detail_issues(rep, cfg, require_title=args.submit or bool(schedule))
                if issues:
                    for issue in issues:
                        r.log(f"STOP: {issue}")
                    return 1
                if schedule:
                    pre = recovery.inspect_transient_failure(root, "cn.damai", "")
                    if pre["manual_verification"] or pre["pending_order"] or pre["transient"]:
                        r.log("STOP: 详情页有需要人工处理的提示")
                        return 1
            cta_b = rep["cta"].get("container_bounds")
            if not cta_b or (mode == "rush" and not on_screen(cta_b, r.w, r.h)):
                r.log("STOP: 详情页未找到购票 CTA 容器")
                return 1
            allow, note = cta_text_guard(root, cta_b)
            if rep.get("timed_cta"):
                allow, note = True, "timed_cta"
            if not allow:
                r.log(f"STOP: CTA 文案护栏拦截（{note}）——疑似预约/预售态，不点击")
                return 1
            if note and note != "no_text":
                r.log(f"s1: CTA 文案护栏通过（{note}）")
            cta_sent_mono = time.monotonic()
            r.tap(cta_b, "详情页购票 CTA", target_mono=sale_target_mono, wait=False)
            r.mark("cta_tap")
            fresh_cta = center(cta_b)
            if mode == "rush" and not args.capture_coords:
                if use_preselection and r.speculative_confirm_ms > 0:
                    if cache_shape_ok:
                        confirm_xy = tuple(cache["buy_xy"])
                    else:
                        confirm_xy = (
                            round(SALE_BUY_XY[0] * r.w / 1200),
                            round(SALE_BUY_XY[1] * r.h / 2670),
                        )
                    entry_snapshot = r.speculative_confirm(
                        cta_sent_mono, confirm_xy,
                    )
                    if entry_snapshot is not None:
                        entry = "order_confirm_page"
                    else:
                        r.log("s2: 投机确定未到订单页，回退正常入口流程")
                        entry, entry_snapshot = r.wait_entry_with_cta_retry(
                            cta_b, preselect=use_preselection,
                            target_mono=sale_target_mono,
                        )
                else:
                    entry, entry_snapshot = r.wait_entry_with_cta_retry(
                        cta_b, preselect=use_preselection,
                        target_mono=sale_target_mono,
                    )
            else:
                entry = r.wait_for_purchase_entry(3.0 if mode == "rush" else 0.45)
            if entry is None and mode != "rush":
                # 上游 _open_purchase_panel 回退：shell 双击再等一次
                r.log("s1: 入口等待超时，回退 CTA 双击重试")
                shell_taps(d, [center(cta_b), center(cta_b)])
                entry = r.wait_for_purchase_entry(0.45)
        if entry is None:
            r.log("STOP: CTA 点击后未进入 SKU/订单页")
            return 1
        r.mark(f"entry_{entry}")
        if not getattr(r, "marks_entry", None):
            r.marks_entry = time.monotonic()
        if entry == "order_confirm_page":
            entered_order = True
            r.log("s1: 直达订单确认页（未展开 SKU）")
        else:
            r.log("s1: 进入 SKU 页")
        order_snapshot = entry_snapshot if entered_order else None
        # ---- 回流监听：复用初始页，命中后复用最新票档快照 ----
        watched_tier = None
        if reflow_active:
            if watched_panel is None:
                r.log("STOP: 回流未进入已核对的演出票档页")
                return 1
            res = reflow.watch(
                r.read_root,  # 直读帧，避开 dump_hierarchy 空帧重试等待
                lambda current: r.open_reflow_panel(
                    current, cfg, args.session_index, expected_session, from_sku=True,
                ),
                r.log, initial_root=watched_panel, title=cfg["target_title"],
                price_index=r.price_index,
                interval=args.reflow_interval, refresh_every=args.reflow_refresh,
                require_texts=tuple(args.reflow_require_text),
                deadline_mono=reflow_deadline,
            )
            if res["status"] != "ready":
                reasons = {
                    "page_changed": "当前页面或演出已变",
                    "refresh_failed": "刷新后未能恢复目标票档页",
                    "blocked": "出现验证、拒绝访问或订单提示",
                    "text_mismatch": "护栏文本未命中",
                    "timeout": "监听到时限",
                }
                r.log(f"STOP: 回流{reasons[res['status']]}（{res['tick']} 轮）")
                return 1
            if watch_only:
                r.log("RESULT: 发现可购候选，请在手机上核对并操作")
                return 0
            watched_panel = res["root"]
            watched_tier = res["tier_bounds"]
            r.mark("reflow_ready")

        # ---- Phase 3+4：坐标（缓存 > 单 dump）→ shell 批量连点（含自愈重测）----
        if args.capture_coords and entered_order:
            r.log("RESULT: 直达订单确认页，SKU 坐标无需测量，未写缓存")
            return 0
        if not entered_order:
            price_xy = buy_xy = None
            preset_confirm = None
            if watched_tier is not None:
                root = watched_panel
                rep = probe.analyze(root, "cn.damai")
                price_xy = center(watched_tier)
            if cache_ok and entry == "sku_page":
                price_xy, buy_xy = tuple(cache["price_xy"]), tuple(cache["buy_xy"])
                if args.preselect:
                    r.log(f"s2: 预选模式：跳过选档，缓存确定按钮 {buy_xy}（预约预选已带入面板）")
                else:
                    r.log(f"s2: 缓存坐标 票价{price_xy} 确定{buy_xy}（跳过 SKU dump）")
                # 实测（2026-11-18）：入口确认后 ~1ms 连点被页面吞掉（3/4 失败），
                # dump 路径天然时延 0.35-1.2s 从未失败；补足到「入口后 0.4s」驻留，
                # 入口探测本身已耗时则不再等（避免 0.9s 探测 + 0.4s 驻留叠加）。
                elapsed = time.monotonic() - getattr(r, "marks_entry", 0.0)
                if elapsed < 0.4:
                    time.sleep(0.4 - elapsed)
                r.mark("settle_done")
            if price_xy is None:
                root, rep = entry_snapshot or r.snap("s2_sku")
                if mode == "rush" and reservation_panel(root) and not args.capture_coords:
                    r.log("STOP: 票档面板仍处于预约态")
                    return 1
                if use_preselection:
                    preset_confirm = r.preselected_confirm_bounds(root, rep)
                if preset_confirm is None:
                    price_xy, buy_xy = r.sku_coords(root, r.target_price)
                if preset_confirm is None and price_xy is None:
                    # 上游 price_selector：卡片可能未加载完，0.3s 后重 dump 一次
                    time.sleep(0.3)
                    root, rep = r.snap("s2_sku_retry")
                    if use_preselection:
                        preset_confirm = r.preselected_confirm_bounds(root, rep)
                    if preset_confirm is None:
                        price_xy, buy_xy = r.sku_coords(root, r.target_price)
                if preset_confirm is None and price_xy is None and (
                    args.session_index is not None or cfg.get("date")
                ):
                    # 两级面板（场次→票档）：预约预选未生效时面板先显示场次列表，
                    # 票档根本不在树里。按 --session-index / config.date 点选场次后重测。
                    r.log("s2: 未发现票档容器（疑似两级面板场次层），尝试选场次后重测")
                    root, tb = reflow.prepare_tiers(
                        d, r.log, r.price_index, args.session_index,
                        date=cfg.get("date"), city=cfg.get("city"),
                        read_root=r.read_root,
                    )
                    if tb is not None:
                        price_xy, buy_xy = r.sku_coords(root, r.target_price)
                        rep = probe.analyze(root, "cn.damai")
                        cache_ok = False  # 面板已重选场次，旧缓存坐标不可信
                if preset_confirm is None:
                    if price_xy is None or buy_xy is None:
                        r.log(f"STOP: SKU 坐标缺失（price_index={r.price_index}，"
                              f"price={price_xy}, buy={buy_xy}）——票档序号可能超出实际票卡数")
                        return 1
                    r.log(f"s2: 票价 {price_xy}，确定按钮 {buy_xy}（单 dump 双坐标）")
            if args.capture_coords:
                coords_cache.save(ROOT, args.cache_key, {
                    "cta_xy": list(fresh_cta or cache["cta_xy"]),
                    "price_xy": list(price_xy), "buy_xy": list(buy_xy),
                    "screen": [r.w, r.h], "price_index": r.price_index,
                })
                r.log(f"RESULT: ✅ 坐标已缓存（key={args.cache_key}）——测量模式到此为止，"
                      "未连点未进单")
                return 0
            r.mark("coords_ready")
            if mode == "rush" or reflow_active:
                if preset_confirm is not None:
                    path = "预选面板直点确定"
                    r.tap(preset_confirm, "预选面板确定", wait=False)
                    confirm_sent = True
                else:
                    path = "当前面板单击"
                    confirm_sent = r.tap_sku_confirm(root, rep, price_xy, preselect=use_preselection)
                confirmed = False
                if confirm_sent:
                    # 确定自愈：短窗口未到订单页且新帧仍在票档页才补点，
                    # 抢票与回流共用；订单首帧直接复用给核对阶段
                    order_snapshot = r.wait_order_with_confirm_retry()
                    confirmed = order_snapshot is not None
            else:
                path = "shell批量连点"
                confirmed = r.shell_price_and_buy_until_confirm(
                    None if args.preselect else price_xy, buy_xy
                )
            r.mark("batch1_done")
            if not confirmed and mode != "rush" and not reflow_active and cache_ok and list(price_xy) == cache["price_xy"]:
                # 自愈：入口即连点可能被页面吞掉（实测 ~1/3 概率）——重测坐标；
                # 坐标没变也再连点一轮：此时距入口 ~1.5s，是 dump 路径屡试
                # 不爽的时延区；仍失败才走元素回退
                r.log("s2: 缓存坐标未确认，重测后再连点一轮")
                root, rep = r.snap("s2_remeasure")
                p2, b2 = r.sku_coords(root, r.target_price)
                if p2 and b2:
                    price_xy, buy_xy = p2, b2
                    # 预选模式首轮只点了确定；重测后用文本匹配票价+确定全量连点
                    # （预选万一未生效，开售后价格文本已渲染，文本匹配可靠）
                    if r.shell_price_and_buy_until_confirm(price_xy, buy_xy):
                        confirmed = True
                        path = "shell连点（重测后）"
                    r.mark("batch2_done")
            if not confirmed and mode != "rush" and not reflow_active:
                r.log("s2: shell 路未确认，元素点击回退")
                price_ok = True if args.preselect else r.element_click_price()
                if price_ok and r.element_click_buy():
                    poll_end = time.monotonic() + 0.55   # 上游 _wait_for_confirm_ready
                    while time.monotonic() < poll_end:
                        if confirm_page_ready_u2(d):
                            confirmed = True
                            break
                        time.sleep(0.02)
                if path == "shell批量连点":
                    path = "元素点击回退"
            if not confirmed:
                if getattr(r, "tier_unavailable", False):
                    r.log("STOP: 目标票档不可购（缺货/未放票）——本轮未点票档、确定或提交")
                    return 1
                r.log("STOP: 确认页未出现")
                return 1
            r.mark("order_confirm")
            r.log(f"s2: 到达订单确认页（{path}）")
            # 到单成功且已定位票档 → 刷新实际生效的坐标。
            if not reflow_active and price_xy is not None:
                coords_cache.save(ROOT, args.cache_key, {
                    "cta_xy": list(fresh_cta or cache["cta_xy"]),
                    "price_xy": list(price_xy), "buy_xy": list(buy_xy),
                    "screen": [r.w, r.h], "price_index": r.price_index,
                })
                r.log("s2: 坐标缓存已刷新")

        # ---- Phase 5：观演人 checkbox 补选（上游 _finish_confirm）→ 全字段核对 ----
        root, rep = order_snapshot or r.snap("s2_after")
        r.mark("order_first_snapshot")
        users_cfg = [u.strip() for u in (cfg.get("users") or []) if isinstance(u, str) and u.strip()]
        if mode == "rush":
            prepared = r.prepare_rush_order(root, rep, users_cfg)
            if prepared is None:
                return 1
            root, rep = prepared
            required_attendees = attendee_required_count(root, users_cfg)
            checked = sum(n.get("checked") == "true" for _, n in attendee_boxes(root))
        else:
            if rep["state"] != "order_confirm_page":
                r.log(f"STOP: 确认后状态异常（state={rep['state']}）")
                return 1
            required_attendees = attendee_required_count(root, users_cfg)
            cb_states = [n.get("checked") == "true" for n in root.iter("node")
                         if n.get("resource-id") == CHECKBOX]
            if cb_states and all(cb_states):
                checked = len(cb_states)
                r.log(f"s3: 观演人 checkbox {checked}/{checked} 已勾选（XML 直读）")
            else:
                n_box, checked, shell_fb = r.finish_attendees(required=required_attendees or None)
                r.log(f"s3: 观演人 checkbox {checked}/{n_box} 已勾选"
                      + (f"（元素点击失效 {shell_fb} 个→shell 兜底）" if shell_fb else ""))
        r.mark("attendees_done")
        if not order_fields_ready(rep):
            root, rep = r.wait_until(
                lambda rt, p: order_fields_ready(p),
                "s3_load", timeout=3.0, poll_interval=POLL_FAST,
            )
        if root is None:
            r.log(f"STOP: 订单字段未在有界时间内就绪（order={(rep or {}).get('order')}）")
            return 1
        order = rep["order"]
        m = re.fullmatch(r"¥\s*([\d,]+(?:\.\d{1,2})?)", order.get("total_price_text") or "")
        amount = Decimal(m.group(1).replace(",", "")) if m else None
        users = users_cfg
        if mode == "rush":
            page_names = [name for name, n in attendee_boxes(root) if n.get("checked") == "true"]
        else:
            page_names = [
                (n.get("text") or "").strip()
                for n in root.iter("node") if (n.get("text") or "").strip() in users
            ]
        checks = {
            "submit_button_visible": bool(order.get("submit_button")),
            "quantity": order.get("quantity_text"),
            "amount": str(amount) if amount is not None else None,
            "amount_match": amount == r.expected,
            "attendees_in_page": len(page_names),
            "attendees_match": bool(users) and all(page_names.count(u) == 1 for u in users),
            "attendees_checked": checked,
            "attendees_checked_match": (not users_cfg and not required_attendees)
            or checked >= max(required_attendees, len(users_cfg)),
        }
        if expected_session:
            normalized_session = reflow.normalize_date(expected_session)
            page_dates = {
                reflow.normalize_date(t)
                for n in root.iter("node")
                if (t := (n.get("text") or "").strip())
                and re.fullmatch(r"(?:\d{4}[./-])?\d{1,2}[./-]\d{1,2}\s+\d{1,2}:\d{2}", t)
            }
            checks["session_date"] = expected_session
            checks["session_date_match"] = bool(normalized_session and page_dates == {normalized_session})
        ok = all((checks["submit_button_visible"], checks["quantity"] == "×1张",
                  checks["amount_match"], checks["attendees_match"],
                  checks["attendees_checked_match"],
                  checks.get("session_date_match", True)))
        r.mark("verified")
        r.log("s3: 订单核对 " + json.dumps(checks, ensure_ascii=False))
        if not ok:
            r.snap("s3_final")
            r.log("RESULT: ❌ 到达订单页但核对未全通过——停机，交人工检查")
            return 1
        if not args.submit:
            r.snap("s3_final")
            r.mark("done_no_submit")
            r.log("RESULT: ✅ 端到端（无提交）通过——已到订单页且全字段核对一致，停在提交前")
            return 0

        # ---- 3.5) 提交前 overlay 筛查（上游 _submit_order_fast 同构；复用核对
        # dump 零额外耗时）：验证/待支付弹窗即停不提交；瞬时错误先恢复再提交。
        # 防的是「弹窗已在屏上时盲点提交」（点击会落在弹窗层而非提交按钮）----
        pre = recovery.inspect_transient_failure(root, "cn.damai", "")
        # 授权弹窗（上游 probe_consent_dialog 同构：资源 ID 直查，非文本）
        if any(
            (n.get("resource-id") or "") == "cn.damai:id/id_boot_action_agree"
            for n in root.iter("node")
        ):
            r.log("STOP: 提交前检测到授权弹窗（上游 consent_dialog）——不点击提交，交人工")
            return 1
        if pre["manual_verification"]:
            r.log("STOP: 提交前检测到验证码/人机验证——不点击提交，交人工")
            return 1
        if pre["pending_order"]:
            r.log("STOP: 提交前检测到待支付订单弹窗——无法归属本次运行，不点击提交")
            return 1
        if pre["transient"] and mode == "rush":
            r.log("STOP: 订单页有瞬时错误，请人工核对页面后重新运行")
            return 1
        if pre["transient"]:
            r.log("s4: 提交前页面处于瞬时错误态，先走恢复再提交")
            rec = recovery.recover_transient_failure(
                d, r.log, max_attempts=2, acted_fingerprints=set(),
            )
            if not rec.get("recovered"):
                r.log("STOP: 提交前瞬时错误恢复失败——不点击提交")
                return 1
            root, rep = r.snap("s4_after_recovery")
            if not order_fields_ready(rep):
                r.log("STOP: 恢复后订单字段未就绪——不点击提交")
                return 1
            order = rep["order"]

        # ---- 4) 提交（审计记录，不拦截）：订单是否已处理由用户人工确认，
        # 大麦 App 自身有「已有待支付订单」拦截；记录仅留审计/取证用途 ----
        sb = order.get("submit_button")
        if not sb or not sb.get("bounds") or not on_screen(sb["bounds"], r.w, r.h):
            r.log("STOP: 未定位到当前订单页的提交按钮")
            return 1
        gate = ROOT / "logs" / "submit_record.json"
        records = json.loads(gate.read_text(encoding="utf-8")) if gate.exists() else []
        prior_unpaid = [
            x for x in records
            if x.get("show_tag") == args.show_tag
            and x.get("status") == "awaiting_user_payment"
        ]
        if prior_unpaid:
            r.log(f"⚠️ 注意：此前有一笔待支付提交（{prior_unpaid[-1]['time']}）——"
                  "若未处理，大麦会以「已有待支付订单」拦截本次提交")
        records.append({
            "time": datetime.datetime.now().isoformat(timespec="seconds"),
            "show_tag": args.show_tag,
            "status": "submitted_intent",
            "amount": str(amount),
            "evidence": out.name,
        })
        gate.write_text(json.dumps(records, ensure_ascii=False, indent=1), encoding="utf-8")
        r.log("s4: 点击『立即提交』（提交前核对已全过）——此后不盲重试，到收银台即停")
        r.mark("submit_dispatch")
        r.tap(sb["bounds"], "立即提交")
        r.mark("submit_tap")

        # ---- 5) 提交后结果验证（上游 verify_order_result 同构：只读
        # fail-closed——提交点击后不再发出任何点击，防重复下单）。
        # 实测（2026-11-18 sandy 开售）：提交后大麦可能停在 DmOrderActivity
        # 「提交中」超过 8s，之后才跳收银台；观察窗口放宽到 20s（上游默认 5s）
        sold_out_this_round = False
        deadline = time.monotonic() + 20.0
        act = ""
        # 上游 verify_order_result 词表（逐字移植）
        payment_text_markers = ("立即支付", "去支付", "确认支付", "支付剩余时间", "收银台")
        payment_activities = ("payactivity", "cashier", "alipayclient", "paymentactivity")
        sold_out_markers = ("已售罄", "库存不足", "暂时无票", "缺货登记")
        captcha_markers = ("滑块", "人机验证", "安全验证", "验证码")
        result_observation = "result-observation" in r.experiments
        observed_navigation = False
        manual_continue_prompted = False
        auto_continues = 0
        last_auto_continue_at = 0.0
        manual_transition_seen = False
        no_frame_streak = 0
        last_dump = 0.0
        last_state_log = time.monotonic()
        root5 = None
        while time.monotonic() < deadline:
            foreground = fast_app_current(d, allow_slow_fallback=False)
            act = foreground.get("activity") or ""
            act_key = act.casefold()
            if result_observation and not observed_navigation and act and not act_key.rsplit(".", 1)[-1].startswith("dmorder"):
                r.log("s5: 点击提交后前台页面变化，订单待核实")
                observed_navigation = True
            now = time.monotonic()
            # 只读观察：~0.5s 一次 dump 取全页文本，分类但不点击（上游 0.3s 粒度）
            merged = ""
            if now - last_dump >= 0.5:
                last_dump = now
                try:
                    frame = r.read_transition_frame(
                        min(deadline, time.monotonic() + 1.0), active=False
                    )
                    root5 = frame[1] if frame is not None else None
                    if root5 is not None:
                        merged = " ".join(visible_order_labels(root5))
                except Exception:
                    root5, merged = None, ""
            if any(m in act_key for m in payment_activities):
                if root5 is not None and any("滑块" in t or "安全验证" in t for t in merged.split()):
                    r.log("STOP: 收银台出现验证拦截——红线，交人工")
                    return 1
                records[-1]["status"] = "awaiting_user_payment"
                gate.write_text(json.dumps(records, ensure_ascii=False, indent=1), encoding="utf-8")
                r.mark("cashier")
                r.log("RESULT: ✅ 提交成功到达收银台——待用户支付，流程终止")
                return 0
            if merged:
                submit_state = classify_submit_result(merged)
                if (
                    submit_state == "congestion"
                    and auto_continues < r.auto_continue_max
                ):
                    bounds = continue_attempt_bounds(root5)
                    if bounds is not None and on_screen(bounds, r.w, r.h):
                        # 实测 ~1s/次为服务端响应周期，间隔封底 0.8s
                        wait = last_auto_continue_at + 0.8 - time.monotonic()
                        if wait > 0:
                            time.sleep(wait)
                        last_auto_continue_at = time.monotonic()
                        auto_continues += 1
                        deadline = max(deadline, time.monotonic() + 15.0)
                        r.log(
                            "s5: 提交后拥挤弹窗，自动点「继续尝试」"
                            f"（第 {auto_continues}/{r.auto_continue_max} 次）"
                        )
                        r.tap(bounds, "继续尝试")
                        last_dump = 0.0
                        continue
                if submit_state == "congestion" and not manual_continue_prompted:
                    # 提交后同页拥挤弹窗：不代点「继续尝试」，立刻提示
                    # 人工点击，随后只读观察 15s 记录人工点击后的结果
                    manual_continue_prompted = True
                    deadline = max(deadline, time.monotonic() + 15.0)
                    r.log("STOP: 提交后出现拥挤弹窗（继续尝试）——脚本不代点，"
                          "请立刻手动点「继续尝试」；脚本只读观察 15s 记录结果")
                if submit_state == "success":
                    records[-1]["status"] = "awaiting_user_payment"
                    gate.write_text(json.dumps(records, ensure_ascii=False, indent=1), encoding="utf-8")
                    r.mark("cashier")
                    r.log("RESULT: ✅ 订单创建成功信号——待用户支付，流程终止")
                    return 0
                if any(m in merged for m in sold_out_markers):
                    if reflow_active:
                        records[-1]["status"] = "sold_out"
                        gate.write_text(json.dumps(records, ensure_ascii=False, indent=1), encoding="utf-8")
                        r.log("s5: 本轮提交后售罄（上游 sold_out）——二次回流：回监听继续蹲")
                        sold_out_this_round = True
                        break
                    r.log("STOP: 提交后页面显示票已售罄（上游 sold_out）——停止，交人工")
                    return 1
                if any(m in merged for m in captcha_markers):
                    r.log("STOP: 提交后触发验证码/人机验证（上游 captcha）——红线，交人工")
                    return 1
                if "未支付" in merged and not any(
                    m in merged for m in payment_text_markers
                ):
                    r.log("STOP: 检测到未支付订单但无法归属本次提交（上游 preexisting_order）"
                          "——停止自动操作，请人工核实订单列表")
                    return 1
                payment_text = any(m in merged for m in payment_text_markers)
                if result_observation:
                    payment_text = has_order_payment_signal(merged, act_key, payment_activities)
                if payment_text:
                    records[-1]["status"] = "awaiting_user_payment"
                    gate.write_text(json.dumps(records, ensure_ascii=False, indent=1), encoding="utf-8")
                    r.mark("cashier")
                    r.log("RESULT: ✅ 检测到支付页信号——待用户支付，流程终止")
                    return 0
            if merged:
                no_frame_streak = 0
            else:
                no_frame_streak += 1
            if (
                manual_continue_prompted and not manual_transition_seen
                and no_frame_streak >= 2
            ):
                # 人工点「继续尝试」后连续无帧 = 转场/加载中（卓沅场
                # no_frame×4），延长观察一次等结果落地，不当超时处理
                manual_transition_seen = True
                deadline = max(deadline, time.monotonic() + 10.0)
                r.log("s5: 检测到人工点击后转场（连续无帧），"
                      f"activity 兜底={submit_activity_state(act)}，"
                      "观察窗口延长 10s")
            if now - last_state_log >= 2.0:
                last_state_log = now
                state = (
                    classify_submit_result(merged) if merged
                    else f"transition({submit_activity_state(act)})"
                    if manual_transition_seen else "no_frame"
                )
                r.log(f"s5: 提交后观察中 activity={act.split('.')[-1]} "
                      f"state={state}")
            time.sleep(POLL_PAGE)
        if sold_out_this_round:
            reflow_round += 1
            continue
        # 上游同款 fail-closed：结果未知，绝不二次点击
        records[-1]["status"] = "result_unknown"
        gate.write_text(json.dumps(records, ensure_ascii=False, indent=1), encoding="utf-8")
        r.log(f"STOP: 订单验证超时（activity={act.split('.')[-1]}，上游 timeout）——"
              "结果未知，不二次点击；请在大麦「我的→待付款/订单列表」人工核实")
        return 1
