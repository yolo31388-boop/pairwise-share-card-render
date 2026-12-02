#!/usr/bin/env python3
"""分享卡片六项修复的端到端行为自检（纯标准库 + 仓库内模块，不依赖 pytest）。

逐条验证题目中的六个症状对应的修复机制，并检查九个生命周期入口：

  1. 文本按折行布局   mobile._text.wrap_text_layout / shr_text_wrap
  2. 资源按就绪等待   mobile._assets.AssetTicket / AssetLedger / shr_asset_ready
  3. 尺寸按平台规格   mobile._platform.PLATFORM_SPECS / shr_platform_spec
  4. 任务按串行去重   mobile._queue.SerialDedupQueue / shr_serial_dedup
  5. 结果按回调归属   mobile._callback.CallbackDispatcher / shr_callback_owner
  6. 上报按真实结果   mobile._callback.ShareReporter / shr_report_truth

运行：
    python3 verify_behaviors.py
    python3 -I verify_behaviors.py   # 隔离模式同样可跑（不依赖第三方库）
"""

from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import mobile.sharecard as mod  # noqa: E402
from mobile import _platform as platform_mod  # noqa: E402
from mobile._assets import AssetLedger, AssetTicket  # noqa: E402
from mobile._callback import CallbackDispatcher, ShareReporter  # noqa: E402
from mobile._queue import SerialDedupQueue  # noqa: E402
from mobile._raster import Canvas  # noqa: E402

failures: list[str] = []
passed = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global passed
    if cond:
        passed += 1
        print(f"[PASS] {name} {detail}")
    else:
        failures.append(name)
        print(f"[FAIL] {name} {detail}")


LONG_TITLE = "这是一张分享卡片的超长标题，用来验证折行以后不会再溢出画布边缘" * 4
LONG_BODY = "正文内容用来验证垂直空间的分配以及最后一行省略号的处理。" * 24


def avatar(size=64, color=(200, 30, 30, 255)):
    return Canvas(size, size, color)


def canvas_region_blank(canvas, x0, y0, x1, y1):
    """True if every sampled pixel in the region equals the corner background."""
    bg = canvas.get_pixel(0, 0)
    for y in range(y0, min(y1, canvas.height), 4):
        for x in range(x0, min(x1, canvas.width), 4):
            if canvas.get_pixel(x, y) != bg:
                return False
    return True


# ---------------------------------------------------------------------------
# 0. 15 个入口 f(1) 全部可用、富语义、带 ok 标记、可 JSON 序列化
# ---------------------------------------------------------------------------
ENTRIES = [
    "shr_text_wrap", "shr_asset_ready", "shr_platform_spec",
    "shr_serial_dedup", "shr_callback_owner", "shr_report_truth",
    "load_sharecard", "build_sharecard", "render_sharecard",
    "validate_sharecard", "metrics_sharecard", "audit_sharecard",
    "fallback_sharecard", "determinism_sharecard", "replay_sharecard",
]
reports = {name: getattr(mod, name)(1) for name in ENTRIES}
for name, report in reports.items():
    check(f"{name}(1) 返回 dict 且 ok=True",
          isinstance(report, dict) and report.get("ok") is True,
          str(report.get("error", ""))[:160])
json.dumps(reports, ensure_ascii=False, default=str)
check("全部 15 份 f(1) 报告可 JSON 序列化（default=str）", True)

# ---------------------------------------------------------------------------
# 1. 文本按折行布局
# ---------------------------------------------------------------------------
layout = mod.shr_text_wrap(LONG_TITLE, max_width=520, font_size=56, max_lines=6)
check("长标题折成多行", layout["line_count"] > 1, f"lines={layout['line_count']}")
check("折行后所有行宽不超过内容宽度",
      layout["fits"] is True
      and all(line["width"] <= 520 + 0.75 for line in layout["lines"]),
      str([(l["text"][:12], l["width"]) for l in layout["lines"]]))
check("每行文本非空", all(line["text"] for line in layout["lines"]))

nl = mod.shr_text_wrap("First paragraph stays whole\nSecond paragraph continues",
                      max_width=400)
check("显式换行被尊重且拉丁单词不被拆断",
      nl["line_count"] >= 2 and "First" in nl["line_texts"][0],
      str(nl["line_texts"]))

budget = mod.shr_text_wrap(LONG_TITLE * 6, max_width=420, font_size=60,
                           min_font_size=60, max_lines=2)
check("行数预算 + 最小字号下末行省略号截断",
      budget["line_count"] == 2 and budget["truncated"] is True
      and all(line["width"] <= 420 + 0.75 for line in budget["lines"]),
      f"lines={budget['line_count']} truncated={budget['truncated']}")

# 旧实现对照：不折行时单行宽度远超画布
single = mod.shr_text_wrap(LONG_TITLE, max_width=10**9, font_size=56,
                           allow_shrink=False, max_lines=None)
check("对照：不折行的旧行为单行宽度溢出（修复前症状可复现）",
      single["line_count"] == 1 and single["lines"][0]["width"] > 520,
      f"single_width={single['lines'][0]['width']:.0f}")

# ---------------------------------------------------------------------------
# 2. 资源按就绪等待
# ---------------------------------------------------------------------------
ledger = AssetLedger()
ticket = ledger.register("avatar:slow", deadline_ms=3000)
ticket.start()


def slow_load():
    time.sleep(0.05)
    ticket.resolve(avatar())


thread = threading.Thread(target=slow_load)
thread.start()
ready_report = mod.shr_asset_ready(ticket, timeout_ms=2000)
thread.join()
check("慢异步头像：等待到就绪才合成",
      ready_report["ready"] is True and ticket.state == "ready"
      and ready_report["waited_ms"] >= 20,
      f"state={ticket.state} waited={ready_report['waited_ms']}")

pending = AssetTicket("avatar:pending")
pending.start()
timeout_report = mod.shr_asset_ready(pending, timeout_ms=20)
check("仍在加载的资源绝不报 ready，超时落 timed_out",
      timeout_report["ready"] is False
      and timeout_report["state"] == "timed_out"
      and pending.state == "timed_out",
      f"report_state={timeout_report.get('state')} ticket={pending.state}")

ledger2 = AssetLedger()
ticket2 = ledger2.register("avatar:x", deadline_ms=3000)
ticket2.start()
timer = threading.Timer(0.03, lambda: ticket2.resolve(avatar(80)))
timer.start()
plan = mod.build_sharecard({"title": "异步头像", "author": "李四"})
plan["_ledger"] = ledger2
plan["asset_ids"] = ["avatar:x"]
plan["_avatar_ticket"] = ticket2
result = mod.render_sharecard(plan)
timer.join()
check("端到端：异步头像回来后导出无占位、资产 ready、画布有效且头像区非空白",
      result["placeholders"] == []
      and result["assets"][0]["state"] == "ready"
      and result["canvas"].width > 0
      and not canvas_region_blank(result["canvas"], 60, 150, 200, 320),
      f"placeholders={result['placeholders']}")

missing = mod.render_sharecard(
    {"title": "没有头像", "avatar": "/nonexistent/avatar.png"},
    platform="xiaohongshu")
check("头像加载失败：显式上报占位而不是空白",
      bool(missing["placeholders"]), str(missing["placeholders"]))
fb = mod.fallback_sharecard({"title": "没有头像"})
check("兜底卡片始终 valid 且携带 PNG 字节",
      fb["valid"] is True and bool(fb["png"]) and fb["width"] > 0)

# ---------------------------------------------------------------------------
# 3. 尺寸按平台规格
# ---------------------------------------------------------------------------
EXPECTED_SIZES = {
    "xiaohongshu": (1080, 1440),
    "douyin": (1080, 1920),
    "instagram_story": (1080, 1920),
    "twitter": (1600, 900),
    "facebook": (1200, 630),
    "wechat_moments": (1080, 1440),
    "square": (1080, 1080),
}
for platform, size in EXPECTED_SIZES.items():
    r = mod.render_sharecard({"title": "平台规格"}, platform=platform)
    check(f"平台 {platform} 画布 = {size}",
          (r["width"], r["height"]) == size
          and r["spec"]["platform"] == platform,
          f"got={(r['width'], r['height'])}")

portrait = mod.shr_platform_spec("douyin")
landscape = mod.shr_platform_spec("twitter")
check("竖版/横版规格方向与尺寸不同（不再同一尺寸裁上下）",
      portrait["height"] > portrait["width"]
      and landscape["width"] > landscape["height"]
      and (portrait["width"], portrait["height"]) !=
      (landscape["width"], landscape["height"]))

for platform in mod.resolve_platform.__globals__["PLATFORM_SPECS"]:
    r = mod.render_sharecard(
        {"title": LONG_TITLE, "body": LONG_BODY, "author": "作者"},
        platform=platform)
    report = mod.validate_sharecard(r)
    check(f"全平台 {platform} 长文卡片校验通过且画布匹配规格",
          report["valid"] is True and r["canvas"].width == r["spec"]["width"],
          str(report["errors"])[:200])

# contain/cover 几何：量化旧“同一尺寸到处输出”的裁剪
cover_square_portrait = platform_mod.fit_into_platform(
    1080, 1080, "douyin", mode="cover")
check("cover 几何：方形源进 9:16 竖版 → 左右被裁（旧裁剪可量化）",
      cover_square_portrait["cropped_pixels"]["left"] > 0
      and cover_square_portrait["cropped_pixels"]["right"] > 0
      and cover_square_portrait["cropped_pixels"]["top"] == 0,
      str(cover_square_portrait["cropped_pixels"]))
cover_tall_landscape = platform_mod.fit_into_platform(
    1080, 1920, "twitter", mode="cover")
check("cover 几何：竖长源进横版 → 上下被裁（题目所述上下裁剪方向）",
      cover_tall_landscape["cropped_pixels"]["top"] > 0
      and cover_tall_landscape["cropped_pixels"]["bottom"] > 0,
      str(cover_tall_landscape["cropped_pixels"]))
fit_contain = platform_mod.fit_into_platform(1080, 1080, "douyin", mode="contain")
check("contain 布局零裁剪（修复方向：按平台原生规格出图）",
      all(v == 0 for v in fit_contain["cropped_pixels"].values()))

# ---------------------------------------------------------------------------
# 4. 任务按串行去重
# ---------------------------------------------------------------------------
calls = []


def render_once():
    calls.append(1)
    return "card"


queue = SerialDedupQueue()
first, created_first = queue.submit(render_once)
second, created_second = queue.submit(render_once)
check("相同请求合并到同一个 future，只创建一个任务",
      first is second and created_first is True and created_second is False)
queue.drain()
check("合并任务只执行一次且结果共享",
      first.result() == "card" and len(calls) == 1)

order_queue = SerialDedupQueue()
log = []
futures = [
    order_queue.submit(lambda index=index: log.append(index) or index)[0]
    for index in range(5)
]
order_queue.drain()
check("连续 5 次点击按提交顺序串行执行",
      log == [0, 1, 2, 3, 4]
      and [f.result() for f in futures] == [0, 1, 2, 3, 4]
      and [job["sequence"] for job in order_queue.snapshot()["history"]] == [0, 1, 2, 3, 4],
      str(log))

replace_queue = SerialDedupQueue()
seen = []
replace_queue.submit(lambda: seen.append("first"), key="share")
replace_queue.submit(lambda: seen.append("second"), key="share", replace=True)
replace_queue.drain()
check("同 key 排队中的旧任务被新请求取代（last wins）且计 superseded",
      seen == ["second"]
      and replace_queue.snapshot()["stats"]["superseded"] == 1,
      str(seen))

dedup_report = mod.shr_serial_dedup(
    [{"title": "a"}, {"title": "a"}, {"title": "b"}])
check("shr_serial_dedup 入口：相同载荷去重、不同载荷串行",
      dedup_report["submitted"] == 3
      and dedup_report["unique_jobs"] == 2
      and dedup_report["deduplicated"] is True
      and dedup_report["stats"]["completed"] == 2,
      str(dedup_report["stats"]))

# ---------------------------------------------------------------------------
# 5. 结果按回调归属
# ---------------------------------------------------------------------------
dispatcher = CallbackDispatcher()
received = []
old_id, old_gen = dispatcher.mint_request("panel", slot="preview")
dispatcher.register(old_id, lambda value: received.append(("old", value)),
                    owner="panel", generation=old_gen, slot="preview")
new_id, new_gen = dispatcher.mint_request("panel", slot="preview")
dispatcher.register(new_id, lambda value: received.append(("new", value)),
                    owner="panel", generation=new_gen, slot="preview")
old_outcome = dispatcher.deliver(old_id, "old")["outcome"]
new_outcome = dispatcher.deliver(new_id, "new")["outcome"]
check("同槽位旧代结果迟到判 stale，新代正常投递",
      old_outcome == "stale" and new_outcome == "delivered"
      and received == [("new", "new")],
      f"old={old_outcome} new={new_outcome} received={received}")

parallel = CallbackDispatcher()
parallel_received = []
xhs_id, xhs_gen = parallel.mint_request("panel")
dy_id, dy_gen = parallel.mint_request("panel")
parallel.register(xhs_id, lambda v: parallel_received.append(("xhs", v)),
                 owner="panel", generation=xhs_gen)
parallel.register(dy_id, lambda v: parallel_received.append(("douyin", v)),
                  owner="panel", generation=dy_gen)
dy_out = parallel.deliver(dy_id, "douyin")["outcome"]
xhs_out = parallel.deliver(xhs_id, "xhs")["outcome"]
check("不同平台的独立请求即使完成顺序反转也各自投递",
      dy_out == "delivered" and xhs_out == "delivered"
      and parallel_received == [("douyin", "douyin"), ("xhs", "xhs")],
      str(parallel_received))

cancel_disp = CallbackDispatcher()
cancel_received = []
req_id, gen = cancel_disp.mint_request("panel")
cancel_disp.register(req_id, cancel_received.append, owner="panel", generation=gen)
cancel_disp.cancel(req_id)
cancel_out = cancel_disp.deliver(req_id, "late")["outcome"]
other_id, other_gen = cancel_disp.mint_request("panel")
cancel_disp.register(other_id, cancel_received.append,
                     owner="panel", generation=other_gen)
deliver_first = cancel_disp.deliver(other_id, "ok")["outcome"]
deliver_second = cancel_disp.deliver(other_id, "ok")["outcome"]
check("已取消请求的迟到结果丢弃；重复投递只回调一次",
      cancel_out == "cancelled" and cancel_received == ["ok"]
      and deliver_first == "delivered" and deliver_second == "duplicate",
      f"cancel={cancel_out} first={deliver_first} second={deliver_second}")

owner_report = mod.shr_callback_owner(CallbackDispatcher())
check("shr_callback_owner(新 dispatcher) 返回 stats/pending/log",
      isinstance(owner_report, dict) and "stats" in owner_report
      and "pending" in owner_report and "log" in owner_report)

# ---------------------------------------------------------------------------
# 6. 上报按真实结果
# ---------------------------------------------------------------------------
reporter = ShareReporter()
reporter.on_open("req-cancel", platform="wechat")
reporter.on_event("panel_dismissed", "req-cancel", platform="wechat")
claim = reporter.claim_success("req-cancel")
truth = reporter.truth_report()
check("分享面板取消后迟到的成功上报被抑制，报表记 cancelled",
      claim["outcome"] == "suppressed"
      and truth["reported_success"] == 0
      and truth["cancelled"] == 1
      and truth["truthful"] is True,
      str(truth))

ok_reporter = ShareReporter()
ok_reporter.on_open("req-ok", platform="xiaohongshu")
ok_reporter.on_event("platform_returned", "req-ok",
                     payload={"status": "success"}, platform="xiaohongshu")
ok_truth = ok_reporter.truth_report()
check("平台真实返回 success 才上报成功且账实一致",
      ok_truth["reported_success"] == 1
      and ok_truth["actual_success"] == 1
      and ok_truth["truthful"] is True,
      str(ok_truth))

back_reporter = ShareReporter()
back_reporter.on_open("req-back")
back_reporter.on_event("platform_returned", "req-back")
back_truth = back_reporter.truth_report()
check("仅回到 App（无 status）不算成功",
      back_truth["reported_success"] == 0 and back_truth["truthful"] is True,
      str(back_truth))

truth_entry = mod.shr_report_truth(
    events=[("panel_opened", "r1"), ("panel_dismissed", "r1")])
check("shr_report_truth 事件脚本入口得到真实取消结论",
      truth_entry["cancelled"] == 1 and truth_entry["reported_success"] == 0
      and truth_entry["truthful"] is True, str(truth_entry))

truth_entry_pos = mod.shr_report_truth(
    [("panel_opened", "r2"), ("panel_dismissed", "r2")])
check("shr_report_truth 位置参数传事件脚本同样成立",
      truth_entry_pos["cancelled"] == 1
      and truth_entry_pos["reported_success"] == 0,
      str(truth_entry_pos))

# ---------------------------------------------------------------------------
# 7. 端到端：确定性 / 回放 / 审计
# ---------------------------------------------------------------------------
e2e = mod.render_sharecard(
    {"title": LONG_TITLE, "body": LONG_BODY, "author": "作者"},
    platform="xiaohongshu")
replay = mod.replay_sharecard(e2e)
check("渲染结果可按记录的 plan 逐字节回放", replay["matches"] is True,
      f"recorded={replay['recorded_sha256'][:12]} replay={replay['sha256'][:12]}")

det = mod.determinism_sharecard(
    {"title": LONG_TITLE, "body": LONG_BODY, "author": "作者"},
    platform="xiaohongshu", runs=2)
check("两次构建渲染哈希一致（确定性）",
      det["deterministic"] is True
      and len(set(det["signatures"])) == 1
      and det["sha256"] == det["signatures"][0] and len(det["sha256"]) == 64)

audit_reporter = ShareReporter()
audit_reporter.on_open("req-audit", platform="douyin")
audit_reporter.on_event("platform_returned", "req-audit",
                        payload={"status": "completed"})
audit = mod.audit_sharecard(
    mod.render_sharecard(
        {"title": LONG_TITLE, "body": LONG_BODY, "author": "作者"},
        platform="douyin"),
    reporter=audit_reporter)
check("audit 端到端：ok、校验通过、上报真实、平台归属正确",
      audit["ok"] is True
      and audit["validation"]["valid"] is True
      and audit["reporting"]["truthful"] is True
      and audit["platform"] == "douyin"
      and audit["placeholders"] == [],
      f"ok={audit['ok']} errors={audit['validation']['errors']}")

# 垃圾输入探针：任意乱入输入都不得抛结构化之外的异常
garbage_probes = [None, 1, "不是JSON的标题", {"title": None},
                  {"title": "x" * 5000, "avatar": "http://invalid.example/a.png"},
                  {"platform": "不存在的平台", "title": "t"},
                  [{"title": "a"}, {"title": "b"}], b"\x00\x01\x02binary",
                  {"title": 12345, "body": ["a", "b"], "author": object()},
                  {"avatar": 12345}, {"platform": {"weird": True}},
                  {"title": "换行\n\r\n混合\t制表"}, {"title": "😀🎉 emoji 标题"}]
safe = 0
for probe in garbage_probes:
    try:
        r = mod.fallback_sharecard(probe)
        if isinstance(r, dict) and r.get("png"):
            safe += 1
    except Exception as exc:  # noqa: BLE001
        print(f"[FAIL] 垃圾探针抛出 {type(exc).__name__}: {exc}")
        failures.append(f"garbage:{probe!r:.60}")
check(f"{len(garbage_probes)} 个垃圾输入探针全部安全产出 PNG（{safe}）",
      safe == len(garbage_probes), f"safe={safe}/{len(garbage_probes)}")

# ---------------------------------------------------------------------------
print()
print(f"passed={passed} failed={len(failures)}")
if failures:
    print("SOME FAILED:")
    for name in failures:
        print(" -", name)
    sys.exit(1)
print("ALL PASS")
sys.exit(0)
