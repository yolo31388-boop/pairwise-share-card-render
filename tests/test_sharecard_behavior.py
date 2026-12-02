"""Behavioural tests for the six defects.

The original contract test only asserts that each entry point returns
something.  These tests assert the *fix*: no line overflow, no blank avatar,
per-platform sizes, serial deduplication, callback ownership and truthful
analytics.
"""

import threading
import time

import pytest

import mobile.sharecard as m
from mobile._assets import AssetLedger, AssetTicket, AssetTimeoutError
from mobile._callback import CallbackDispatcher, ShareReporter
from mobile._queue import SerialDedupQueue
from mobile._raster import Canvas

LONG_TITLE = "这是一张分享卡片的超长标题，用来验证折行以后不会再溢出画布边缘" * 4
LONG_BODY = "正文内容用来验证垂直空间的分配以及最后一行省略号的处理。" * 24


def make_avatar(size=64, color=(200, 30, 30, 255)):
    return Canvas(size, size, color)


# ---------------------------------------------------------------------------
# 1. text wrapping
# ---------------------------------------------------------------------------


def test_long_title_wraps_inside_canvas_width():
    layout = m.shr_text_wrap(LONG_TITLE, max_width=520, font_size=56, max_lines=6)
    assert layout["line_count"] > 1
    assert layout["fits"] is True
    for line in layout["lines"]:
        assert line["width"] <= 520 + 0.75
        assert line["text"]


def test_explicit_newlines_are_honoured_and_latin_words_not_split():
    layout = m.shr_text_wrap(
        "First paragraph stays whole\nSecond paragraph continues", max_width=400
    )
    assert layout["line_count"] >= 2
    assert "First" in layout["line_texts"][0]


def test_line_budget_truncates_with_ellipsis_at_smallest_size():
    layout = m.shr_text_wrap(
        LONG_TITLE * 6,
        max_width=420,
        font_size=60,
        min_font_size=60,
        max_lines=2,
    )
    assert layout["line_count"] == 2
    assert layout["truncated"] is True
    for line in layout["lines"]:
        assert line["width"] <= 420 + 0.75


# ---------------------------------------------------------------------------
# 2. asset readiness
# ---------------------------------------------------------------------------


def test_asset_waits_for_slow_async_avatar():
    ledger = AssetLedger()
    ticket = ledger.register("avatar:slow", deadline_ms=3000)
    ticket.start()

    def load():
        time.sleep(0.05)
        ticket.resolve(make_avatar())

    thread = threading.Thread(target=load)
    thread.start()
    report = m.shr_asset_ready(ticket, timeout_ms=2000)
    thread.join()
    assert report["ready"] is True
    assert ticket.state == "ready"
    assert report["waited_ms"] >= 20


def test_pending_asset_is_not_reported_ready():
    ticket = AssetTicket("avatar:pending")
    ticket.start()
    report = m.shr_asset_ready(ticket, timeout_ms=20)
    assert report["ready"] is False
    assert report["state"] == "timed_out"
    assert ticket.state == "timed_out"


def test_render_with_async_avatar_has_no_placeholder():
    ledger = AssetLedger()
    ticket = ledger.register("avatar:x", deadline_ms=3000)
    ticket.start()
    timer = threading.Timer(0.03, lambda: ticket.resolve(make_avatar(80)))
    timer.start()
    plan = m.build_sharecard({"title": "异步头像", "author": "李四"})
    plan["_ledger"] = ledger
    plan["asset_ids"] = ["avatar:x"]
    plan["_avatar_ticket"] = ticket
    result = m.render_sharecard(plan)
    timer.join()
    assert result["placeholders"] == []
    assert result["assets"][0]["state"] == "ready"
    assert result["canvas"].width > 0


def test_missing_avatar_uses_explicit_placeholder_not_blank():
    result = m.render_sharecard(
        {"title": "没有头像", "avatar": "/nonexistent/avatar.png"},
        platform="xiaohongshu",
    )
    assert result["placeholders"], "a failed asset must be reported"
    placeholder = m.fallback_sharecard({"title": "没有头像"})
    assert placeholder["valid"] is True
    assert placeholder["png"]


# ---------------------------------------------------------------------------
# 3. platform-specific canvas sizes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "platform,size",
    [
        ("xiaohongshu", (1080, 1440)),
        ("douyin", (1080, 1920)),
        ("instagram_story", (1080, 1920)),
        ("twitter", (1600, 900)),
        ("facebook", (1200, 630)),
        ("wechat_moments", (1080, 1440)),
        ("square", (1080, 1080)),
    ],
)
def test_platform_canvas_matches_spec(platform, size):
    result = m.render_sharecard({"title": "平台规格"}, platform=platform)
    assert (result["width"], result["height"]) == size
    assert result["spec"]["platform"] == platform


def test_portrait_targets_are_not_cropped_to_one_size():
    portrait = m.shr_platform_spec("douyin")
    landscape = m.shr_platform_spec("twitter")
    assert portrait["height"] > portrait["width"]
    assert landscape["width"] > landscape["height"]
    assert (portrait["width"], portrait["height"]) != (
        landscape["width"],
        landscape["height"],
    )


def test_all_platforms_validate_cleanly():
    for platform in m.resolve_platform.__globals__["PLATFORM_SPECS"]:
        result = m.render_sharecard(
            {"title": LONG_TITLE, "body": LONG_BODY, "author": "作者"},
            platform=platform,
        )
        report = m.validate_sharecard(result)
        assert report["valid"], (platform, report["errors"])
        assert result["canvas"].width == result["spec"]["width"]


# ---------------------------------------------------------------------------
# 4. serial + deduplicated generation
# ---------------------------------------------------------------------------


def test_identical_requests_coalesce_into_one_render():
    calls = []

    def render():
        calls.append(1)
        return "card"

    queue = SerialDedupQueue()
    first, created_first = queue.submit(render)
    second, created_second = queue.submit(render)
    assert first is second
    assert created_first is True and created_second is False
    queue.drain()
    assert first.result() == "card"
    assert len(calls) == 1


def test_rapid_taps_execute_serially_in_submission_order():
    queue = SerialDedupQueue()
    log = []
    futures = [
        queue.submit(lambda index=index: log.append(index) or index)[0]
        for index in range(5)
    ]
    queue.drain()
    assert log == [0, 1, 2, 3, 4]
    assert [future.result() for future in futures] == [0, 1, 2, 3, 4]
    assert [job["sequence"] for job in queue.snapshot()["history"]] == [0, 1, 2, 3, 4]


def test_last_request_wins_when_replacing_a_queued_job():
    queue = SerialDedupQueue()
    seen = []
    queue.submit(lambda: seen.append("first"), key="share")
    queue.submit(lambda: seen.append("second"), key="share", replace=True)
    queue.drain()
    assert seen == ["second"]
    assert queue.snapshot()["stats"]["superseded"] == 1


# ---------------------------------------------------------------------------
# 5. callback ownership
# ---------------------------------------------------------------------------


def test_stale_result_never_reaches_newer_callback():
    """Same preview slot: the newer generation wins even if the old finishes late."""

    dispatcher = CallbackDispatcher()
    received = []
    old_id, old_gen = dispatcher.mint_request("panel", slot="preview")
    dispatcher.register(
        old_id, lambda value: received.append(("old", value)),
        owner="panel", generation=old_gen, slot="preview",
    )
    new_id, new_gen = dispatcher.mint_request("panel", slot="preview")
    dispatcher.register(
        new_id, lambda value: received.append(("new", value)),
        owner="panel", generation=new_gen, slot="preview",
    )
    assert dispatcher.deliver(old_id, "old")["outcome"] == "stale"
    assert dispatcher.deliver(new_id, "new")["outcome"] == "delivered"
    assert received == [("new", "new")]


def test_independent_parallel_requests_both_deliver():
    """Different platforms rendered in parallel must not cancel each other."""

    dispatcher = CallbackDispatcher()
    received = []
    xhs_id, xhs_gen = dispatcher.mint_request("panel")
    dy_id, dy_gen = dispatcher.mint_request("panel")
    dispatcher.register(
        xhs_id, lambda value: received.append(("xhs", value)),
        owner="panel", generation=xhs_gen,
    )
    dispatcher.register(
        dy_id, lambda value: received.append(("douyin", value)),
        owner="panel", generation=dy_gen,
    )
    # completion order is reversed, but both are independent requests
    assert dispatcher.deliver(dy_id, "douyin")["outcome"] == "delivered"
    assert dispatcher.deliver(xhs_id, "xhs")["outcome"] == "delivered"
    assert received == [("douyin", "douyin"), ("xhs", "xhs")]


def test_cancelled_request_result_is_dropped_and_duplicate_delivered_once():
    dispatcher = CallbackDispatcher()
    received = []
    request_id, generation = dispatcher.mint_request("panel")
    dispatcher.register(
        request_id, received.append, owner="panel", generation=generation
    )
    dispatcher.cancel(request_id)
    assert dispatcher.deliver(request_id, "late")["outcome"] == "cancelled"
    assert received == []

    other_id, other_gen = dispatcher.mint_request("panel")
    dispatcher.register(other_id, received.append, owner="panel", generation=other_gen)
    assert dispatcher.deliver(other_id, "ok")["outcome"] == "delivered"
    assert dispatcher.deliver(other_id, "ok")["outcome"] == "duplicate"
    assert received == ["ok"]


# ---------------------------------------------------------------------------
# 6. truthful reporting
# ---------------------------------------------------------------------------


def test_cancelled_panel_is_reported_as_cancel_not_success():
    reporter = ShareReporter()
    reporter.on_open("req-cancel", platform="wechat")
    reporter.on_event("panel_dismissed", "req-cancel", platform="wechat")
    claim = reporter.claim_success("req-cancel")
    report = reporter.truth_report()
    assert claim["outcome"] == "suppressed"
    assert report["reported_success"] == 0
    assert report["cancelled"] == 1
    assert report["truthful"] is True


def test_completed_share_is_reported_as_success():
    reporter = ShareReporter()
    reporter.on_open("req-ok", platform="xiaohongshu")
    reporter.on_event(
        "platform_returned", "req-ok", payload={"status": "success"},
        platform="xiaohongshu",
    )
    report = reporter.truth_report()
    assert report["reported_success"] == 1
    assert report["actual_success"] == 1
    assert report["truthful"] is True


def test_platform_return_without_status_is_not_success():
    reporter = ShareReporter()
    reporter.on_open("req-back")
    reporter.on_event("platform_returned", "req-back")
    report = reporter.truth_report()
    assert report["reported_success"] == 0
    assert report["truthful"] is True


# ---------------------------------------------------------------------------
# end-to-end: determinism, replay, audit
# ---------------------------------------------------------------------------


def test_render_is_deterministic_and_replayable():
    result = m.render_sharecard(
        {"title": LONG_TITLE, "body": LONG_BODY, "author": "作者"},
        platform="xiaohongshu",
    )
    replay = m.replay_sharecard(result)
    assert replay["matches"] is True
    repeated = m.determinism_sharecard(
        {"title": LONG_TITLE, "body": LONG_BODY, "author": "作者"},
        platform="xiaohongshu",
        runs=2,
    )
    assert repeated["deterministic"] is True


def test_audit_reports_no_placeholders_and_valid_checks():
    reporter = ShareReporter()
    reporter.on_open("req-audit", platform="douyin")
    reporter.on_event(
        "platform_returned", "req-audit", payload={"status": "completed"}
    )
    result = m.render_sharecard(
        {"title": LONG_TITLE, "body": LONG_BODY, "author": "作者"},
        platform="douyin",
    )
    audit = m.audit_sharecard(result, reporter=reporter)
    assert audit["ok"] is True
    assert audit["validation"]["valid"] is True
    assert audit["reporting"]["truthful"] is True
    assert audit["platform"] == "douyin"


# ---------------------------------------------------------------------------
# Additional regression checks added during integration hardening
# ---------------------------------------------------------------------------

ALL_ENTRIES = [
    "shr_text_wrap", "shr_asset_ready", "shr_platform_spec",
    "shr_serial_dedup", "shr_callback_owner", "shr_report_truth",
    "load_sharecard", "build_sharecard", "render_sharecard",
    "validate_sharecard", "metrics_sharecard", "audit_sharecard",
    "fallback_sharecard", "determinism_sharecard", "replay_sharecard",
]


@pytest.mark.parametrize("fn_name", ALL_ENTRIES)
def test_contract_call_with_one_is_rich_ok_report(fn_name):
    report = getattr(m, fn_name)(1)
    assert isinstance(report, dict)
    assert report.get("ok") is True


def test_garbage_inputs_always_fallback_to_png():
    probes = [
        None, 1, "不是JSON的标题", {"title": None},
        {"title": "x" * 5000, "avatar": "http://invalid.example/a.png"},
        {"platform": "不存在的平台", "title": "t"},
        [{"title": "a"}, {"title": "b"}], b"\x00\x01\x02binary",
        {"title": 12345, "body": ["a", "b"], "author": object()},
        {"avatar": 12345},  # regression: UnboundLocalError on Path
        {"platform": {"weird": True}},
        {"title": "换行\n\r\n混合\t制表"}, {"title": "😀🎉 emoji 标题"},
    ]
    for probe in probes:
        result = m.fallback_sharecard(probe)
        assert isinstance(result, dict)
        assert result["valid"] is True
        assert result["png"][:8] == b"\x89PNG\r\n\x1a\n"


def test_numeric_avatar_is_settled_as_placeholder_not_crash():
    result = m.render_sharecard({"title": "数字头像", "avatar": 12345})
    assert result["placeholders"]
    assert result["canvas"].width > 0


def test_report_truth_accepts_event_script_positionally():
    report = m.shr_report_truth(
        [("panel_opened", "r2"), ("panel_dismissed", "r2")]
    )
    assert report["cancelled"] == 1
    assert report["reported_success"] == 0
    assert report["truthful"] is True


def test_crop_geometry_quantifies_orientation_mismatch():
    from mobile import _platform as platform_mod

    square_to_portrait = platform_mod.fit_into_platform(
        1080, 1080, "douyin", mode="cover")
    assert square_to_portrait["cropped_pixels"]["left"] > 0
    assert square_to_portrait["cropped_pixels"]["right"] > 0

    tall_to_landscape = platform_mod.fit_into_platform(
        1080, 1920, "twitter", mode="cover")
    assert tall_to_landscape["cropped_pixels"]["top"] > 0
    assert tall_to_landscape["cropped_pixels"]["bottom"] > 0

    contained = platform_mod.fit_into_platform(
        1080, 1080, "douyin", mode="contain")
    assert all(v == 0 for v in contained["cropped_pixels"].values())


def test_jpeg_avatar_decodes_through_pil_from_pil():
    pytest.importorskip("PIL")
    import io
    from PIL import Image
    from mobile._raster import decode_image

    image = Image.new("RGB", (48, 32), (12, 34, 56))
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=95)
    canvas = decode_image(buffer.getvalue())
    assert canvas is not None
    assert (canvas.width, canvas.height) == (48, 32)
    # JPEG is lossy: allow a small per-channel deviation.
    pixel = canvas.get_pixel(24, 16)[:3]
    assert all(abs(got - want) <= 4 for got, want in zip(pixel, (12, 34, 56))), pixel

    # PNG round-trip is exact.
    png_buffer = io.BytesIO()
    image.save(png_buffer, format="PNG")
    png_canvas = decode_image(png_buffer.getvalue())
    assert png_canvas.get_pixel(24, 16)[:3] == (12, 34, 56)

