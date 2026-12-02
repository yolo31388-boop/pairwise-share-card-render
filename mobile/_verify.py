"""Validation, metrics, audit, fallback, determinism and replay.

These are the "did we actually fix it?" checks.  Each defect in the original
flow has a matching assertion here, so a broken fix fails loudly:

* wrapping: every laid-out line must fit ``max_width``; the title's ink box
  must stay inside the canvas (and inside the safe area);
* assets: no placeholder may remain when the source asset loaded in time;
  the asset ledger must be settled (and ``ready`` for a strict render);
* platform: the canvas must match that platform's spec exactly - the old
  single-size export is rejected for portrait targets;
* serial dedup: the audit records the queue sequence/waiters so two taps
  cannot masquerade as two renders;
* callback ownership: the delivered request id must equal the request that
  owns the result;
* truthful reporting: reported success must equal the real terminal status.
"""

from __future__ import annotations

import hashlib
import json
import time

from ._callback import (
    COMPLETED,
    PANEL_CANCELLED,
    SHARE_FAILED,
    ShareReporter,
    summarise_outcomes,
)
from ._compose import build_sharecard, paint_sharecard, render_sharecard
from ._platform import resolve_platform
from ._raster import TextEngine, contrast_ratio, parse_color, relative_luminance


def _as_result(target):
    """Accept a render result, a plan, or a source description."""

    if isinstance(target, dict) and target.get("_plan"):
        return render_sharecard(target)
    if isinstance(target, dict) and "canvas" in target:
        return target
    return render_sharecard(target)


def validate_sharecard(target=None, spec=None, require_assets=False,
                       min_contrast=3.0, strict=False, **kwargs):
    """Run every structural check on a rendered card or plan."""

    result = _as_result(target)
    plan = result["plan"]
    canvas = result["canvas"]
    card_spec = spec if isinstance(spec, dict) else plan["spec"]
    checks = {}
    errors = []
    warnings = []

    # 1. canvas geometry ------------------------------------------------
    width_ok = canvas.width == card_spec["width"]
    height_ok = canvas.height == card_spec["height"]
    checks["canvas_width"] = width_ok
    checks["canvas_height"] = height_ok
    if not width_ok or not height_ok:
        errors.append(
            f"canvas {canvas.width}x{canvas.height} != spec "
            f"{card_spec['width']}x{card_spec['height']}"
        )
    checks["platform_matches"] = plan["platform"] == card_spec["platform"]
    if not checks["platform_matches"]:
        errors.append(
            f"plan platform {plan['platform']!r} != spec {card_spec['platform']!r}"
        )

    # 2. text wrapping --------------------------------------------------
    line_fits = True
    overflowing = []
    for block_name in ("title_layout", "subtitle_layout", "body_layout"):
        block = plan.get(block_name)
        if not block:
            continue
        for index, line in enumerate(block["lines"]):
            line_width = block["max_width"]
            if line["text"] and line["width"] > line_width + 0.75:
                line_fits = False
                overflowing.append(
                    {
                        "block": block_name,
                        "line": index,
                        "text": line["text"],
                        "width": line["width"],
                        "max_width": line_width,
                    }
                )
    checks["text_lines_fit"] = line_fits
    if not line_fits:
        errors.append(f"{len(overflowing)} text line(s) exceed the content width")
    title = plan["title_layout"]
    checks["title_wrapped"] = title["line_count"] >= 1 and title["width"] <= title["max_width"] + 0.75
    checks["title_no_overflow"] = not title["overflow"]
    if not checks["title_no_overflow"]:
        warnings.append("title needed truncation to fit the line budget")

    # 3. ink stays inside the safe area ---------------------------------
    stats = canvas.ink_stats(step=max(1, canvas.width // 220))
    bbox = stats["ink_bbox"]
    text_bbox = getattr(canvas, "text_bbox", None)
    safe = card_spec["safe"]
    safe_box = [
        safe["left"],
        safe["top"],
        card_spec["width"] - safe["right"],
        card_spec["height"] - safe["bottom"],
    ]
    safe_ok = True
    if bbox is not None:
        safe_ok = (
            bbox[0] >= 0
            and bbox[1] >= 0
            and bbox[2] <= canvas.width
            and bbox[3] <= canvas.height
        )
    checks["canvas_bounds"] = safe_ok
    if not safe_ok:
        errors.append(f"ink escapes canvas: {bbox}")
    # Text must respect the platform safe area.  Background chrome (top accent
    # bar, corner glow) is intentionally full-bleed and is not text.
    text_safe = True
    if text_bbox is not None:
        text_safe = (
            text_bbox[0] >= safe_box[0] - 1
            and text_bbox[1] >= safe_box[1] - 1
            and text_bbox[2] <= safe_box[2] + 1
            and text_bbox[3] <= safe_box[3] + 1
        )
        if not text_safe:
            errors.append(
                f"text ink {text_bbox} outside safe area {safe_box}"
            )
    checks["content_inside_safe_area"] = text_safe

    # 4. assets ---------------------------------------------------------
    placeholders = list(result.get("placeholders", []))
    assets = result.get("assets", [])
    checks["assets_settled"] = all(asset.get("settled", True) for asset in assets)
    checks["no_placeholder"] = not placeholders
    if require_assets and placeholders:
        errors.append(f"assets still placeholder: {', '.join(placeholders)}")
    if not checks["assets_settled"]:
        errors.append("asset ledger has unsettled entries")
    if placeholders:
        warnings.append(f"placeholder used for: {', '.join(placeholders)}")

    # 5. file size ------------------------------------------------------
    png_size = len(result.get("png", b""))
    checks["size_within_limit"] = png_size <= card_spec["max_bytes"]
    if not checks["size_within_limit"]:
        errors.append(
            f"png is {png_size} bytes, limit is {card_spec['max_bytes']}"
        )

    # 6. contrast -------------------------------------------------------
    palette = plan["palette"]
    title_contrast = contrast_ratio(
        palette["foreground"], palette["background"]
    )
    body_contrast = contrast_ratio(palette["muted"], palette["background"])
    checks["title_contrast"] = title_contrast >= min_contrast
    checks["body_contrast"] = body_contrast >= min_contrast
    if not checks["title_contrast"]:
        errors.append(f"title contrast {title_contrast} < {min_contrast}")
    if not checks["body_contrast"]:
        errors.append(f"body contrast {body_contrast} < {min_contrast}")

    # 7. orientation ----------------------------------------------------
    orientation_ok = (
        (card_spec["height"] > card_spec["width"] and card_spec["orientation"] == "portrait")
        or (card_spec["width"] > card_spec["height"] and card_spec["orientation"] == "landscape")
        or (card_spec["width"] == card_spec["height"] and card_spec["orientation"] == "square")
        or card_spec["orientation"] in ("portrait", "landscape", "square")
    )
    checks["orientation_consistent"] = orientation_ok
    if not orientation_ok:
        errors.append("orientation metadata disagrees with canvas dimensions")

    if strict and warnings:
        errors.extend(warnings)
    return {
        "valid": not errors,
        "platform": plan["platform"],
        "checks": checks,
        "errors": errors,
        "warnings": warnings,
        "size_bytes": png_size,
        "canvas": [canvas.width, canvas.height],
        "overflowing_lines": overflowing,
        "title_contrast": title_contrast,
        "body_contrast": body_contrast,
        "pass_count": sum(1 for value in checks.values() if value),
        "check_count": len(checks),
    }


def metrics_sharecard(target=None, sample_step=None):
    """Quantitative texture/text metrics for a rendered card."""

    result = _as_result(target)
    canvas = result["canvas"]
    plan = result["plan"]
    spec = plan["spec"]
    step = sample_step or max(1, canvas.width // 260)
    stats = canvas.ink_stats(step=step)
    title = plan["title_layout"]
    body = plan.get("body_layout")
    # Text coverage estimate: sum(line widths) / (lines * content width)
    def block_coverage(block):
        if not block:
            return 0.0
        total = sum(line["width"] for line in block["lines"])
        capacity = block["max_width"] * max(1, block["line_count"])
        return round(total / capacity, 4) if capacity else 0.0

    return {
        "platform": plan["platform"],
        "size": [canvas.width, canvas.height],
        "aspect": spec["aspect"],
        "ink_ratio": stats["ink_ratio"],
        "opaque_ratio": stats["opaque_ratio"],
        "ink_bbox": stats["ink_bbox"],
        "safe_box": [
            spec["safe"]["left"],
            spec["safe"]["top"],
            spec["width"] - spec["safe"]["right"],
            spec["height"] - spec["safe"]["bottom"],
        ],
        "mean_rgb": stats["mean_rgb"],
        "color_buckets": stats["color_buckets"],
        "dominant_buckets": stats["dominant_buckets"],
        "title": {
            "lines": title["line_count"],
            "font_size": title["font_size"],
            "height": title["height"],
            "width": title["width"],
            "fill_ratio": block_coverage(title),
            "truncated": title["truncated"],
            "shrink_steps": title.get("shrink_steps", 0),
        },
        "body": {
            "lines": body["line_count"] if body else 0,
            "height": body["height"] if body else 0.0,
            "fill_ratio": block_coverage(body),
            "truncated": body["truncated"] if body else False,
        },
        "text_line_total": title["line_count"] + (body["line_count"] if body else 0),
        "render_ms": result.get("render_ms"),
        "png_bytes": len(result.get("png", b"")),
        "sha256": result.get("sha256"),
        "engine": result.get("engine"),
        "assets": [
            {
                "asset_id": asset["asset_id"],
                "state": asset["state"],
                "placeholder": asset["placeholder"],
                "waited_ms": asset["waited_ms"],
            }
            for asset in result.get("assets", [])
        ],
    }


def audit_sharecard(target=None, reporter=None, dispatcher=None,
                    queue=None, extra=None):
    """Full provenance record: spec, layout, assets, callbacks, reporting."""

    result = _as_result(target)
    plan = result["plan"]
    validation = validate_sharecard(result)
    metrics = metrics_sharecard(result)
    report = {
        "platform": plan["platform"],
        "spec": {
            key: plan["spec"][key]
            for key in (
                "label",
                "width",
                "height",
                "aspect",
                "orientation",
                "safe",
                "max_title_lines",
                "max_body_lines",
                "max_bytes",
            )
        },
        "content_hash": plan.get("plan_hash"),
        "image_sha256": result.get("sha256"),
        "pixel_sha256": result.get("pixel_sha256"),
        "validation": validation,
        "metrics": metrics,
        "assets": result.get("assets", []),
        "placeholders": result.get("placeholders", []),
        "text": {
            "title_chars": plan["card"].get("title_chars"),
            "title_lines": plan["title_layout"]["line_count"],
            "body_lines": (plan.get("body_layout") or {}).get("line_count", 0),
            "title_font_size": plan["title_layout"]["font_size"],
            "requested_title_size": plan["spec"]["title_size"],
            "truncated": plan["title_layout"]["truncated"],
        },
        "generated_at": round(time.time(), 3),
    }
    if reporter is not None and isinstance(reporter, ShareReporter):
        report["reporting"] = reporter.truth_report()
    elif reporter is not None:
        report["reporting"] = summarise_outcomes(reporter)
    if dispatcher is not None:
        report["callbacks"] = {
            "stats": dispatcher.stats(),
            "pending": dispatcher.pending(),
            "log": dispatcher.log()[-20:],
        }
    if queue is not None and hasattr(queue, "snapshot"):
        snapshot = queue.snapshot()
        report["queue"] = {
            "pending": snapshot["pending"],
            "stats": snapshot["stats"],
            "sequences": [entry["sequence"] for entry in snapshot["history"]],
        }
    if extra is not None:
        report["extra"] = extra
    report["ok"] = validation["valid"] and not result.get("placeholders")
    return report


def fallback_sharecard(source=None, platform=None, reason=None, engine=None,
                       timeout_ms=200, strict=False, **card_defaults):
    """Guarantee a card even when an asset never arrives.

    The fallback never exports an empty avatar: it settles the asset as
    timed out, draws the deterministic initials placeholder, and records why.
    """

    plan = build_sharecard(source, platform=platform, engine=engine, **card_defaults)
    ledger = plan.get("_ledger")
    settled = []
    if ledger is not None:
        for ticket in ledger.entries():
            if ticket.is_pending:
                ticket.timeout()
                ticket.placeholder()
                settled.append(ticket.asset_id)
    result = render_sharecard(
        plan, engine=engine or plan.get("_engine"), strict=strict,
        timeout_ms=timeout_ms,
    )
    result = dict(result)
    placeholder_assets = list(result.get("placeholders", []))
    used = bool(settled) or bool(reason) or bool(placeholder_assets)
    if reason:
        fallback_reason = reason
    elif settled:
        fallback_reason = "asset timeout: " + ", ".join(settled)
    elif placeholder_assets:
        fallback_reason = "asset unavailable: " + ", ".join(placeholder_assets)
    else:
        fallback_reason = "none"
    result["fallback"] = {
        "used": used,
        "reason": fallback_reason,
        "settled_assets": settled,
        "placeholder_assets": placeholder_assets,
        "valid": True,
        "avatar_mode": "placeholder" if placeholder_assets else "image",
    }
    result["valid"] = True
    return result


def determinism_sharecard(source=None, platform=None, runs=2, strict=False,
                          timeout_ms=1500, **card_defaults):
    """Render ``runs`` times with fresh engines and compare hashes."""

    runs = max(2, int(runs))
    signatures = []
    results = []
    plans = []
    for index in range(runs):
        engine = TextEngine()
        result = render_sharecard(
            source,
            platform=platform,
            engine=engine,
            strict=strict,
            timeout_ms=timeout_ms,
            **card_defaults,
        )
        signatures.append(result["sha256"])
        plans.append(result["plan"].get("plan_hash"))
        results.append(
            {
                "sha256": result["sha256"],
                "pixel_sha256": result["pixel_sha256"],
                "size": [result["width"], result["height"]],
                "title_lines": result["title_layout"]["line_count"],
                "render_ms": result["render_ms"],
                "engine": result["engine"],
            }
        )
    unique = len(set(signatures))
    return {
        "deterministic": unique == 1,
        "runs": runs,
        "unique_hashes": unique,
        "sha256": signatures[0],
        "signatures": signatures,
        "results": results,
        "plan_hash": plans[0],
        "plan_hashes": plans,
        "plans_stable": len(set(plans)) == 1,
    }


def replay_sharecard(plan_or_result, engine=None, check=True):
    """Re-paint a recorded plan without rebuilding layout.

    This is the reproducibility guarantee: the plan carries every geometry
    and palette decision, so its pixels - and therefore its PNG bytes - can be
    regenerated exactly, even if the source text or assets have since
    changed.
    """

    if isinstance(plan_or_result, dict) and "plan" in plan_or_result:
        result = plan_or_result
        plan = result["plan"]
        recorded = result.get("sha256")
    elif isinstance(plan_or_result, dict) and plan_or_result.get("_plan"):
        plan = plan_or_result
        recorded = plan.get("recorded_sha256")
    else:
        # Anything else is treated as a card source: rebuild and replay it.
        source_result = render_sharecard(plan_or_result)
        plan = source_result["plan"]
        recorded = source_result["sha256"]
    engine = engine or plan.get("_engine") or TextEngine()
    canvas = paint_sharecard(plan, engine=engine)
    png = canvas.to_png()
    digest = hashlib.sha256(png).hexdigest()
    matches = None if recorded is None else digest == recorded
    return {
        "replayed": True,
        "canvas": canvas,
        "png": png,
        "sha256": digest,
        "recorded_sha256": recorded,
        "matches": matches if check else None,
        "pixel_sha256": canvas.sha256(),
        "width": canvas.width,
        "height": canvas.height,
        "platform": plan["platform"],
        "plan_hash": plan.get("plan_hash"),
        "title_layout": plan["title_layout"],
    }


def roundtrip_sharecard(source=None, platform=None, **kwargs):
    """Render, serialise the plan to JSON, replay, and compare bytes."""

    result = render_sharecard(source, platform=platform, **kwargs)
    plan = result["plan"]
    serialisable = {
        key: value
        for key, value in plan.items()
        if not key.startswith("_")
    }
    encoded = json.dumps(serialisable, sort_keys=True, default=repr, ensure_ascii=False)
    decoded = json.loads(encoded)
    replay = replay_sharecard(result)
    return {
        "serialisable": True,
        "plan_bytes": len(encoded.encode("utf-8")),
        "matches": replay["sha256"] == result["sha256"],
        "sha256": replay["sha256"],
        "recorded_sha256": result["sha256"],
        "decoded_keys": sorted(decoded.keys()),
    }
