"""Card data normalisation and the composition renderer.

``load_sharecard`` turns whatever the caller has (a dict, JSON text, a JSON
file, a bare title string, or raw image bytes) into one canonical card model.
``build_sharecard`` resolves the platform spec, lays every text block out with
:mod:`mobile._text`, registers the assets it needs, and produces a serialisable
plan.  ``render_sharecard`` passes the asset gate first, then paints the plan.
Because the plan records the exact geometry, the same plan can be replayed and
byte-compared.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from pathlib import Path

from ._assets import (
    AssetGate,
    AssetLedger,
    AssetTicket,
    decode_asset_value,
)
from ._platform import resolve_platform
from ._raster import (
    Canvas,
    TextEngine,
    contrast_ratio,
    draw_avatar_placeholder,
    draw_qr,
    mix_color,
    parse_color,
    relative_luminance,
)
from ._text import fit_text_into_box, wrap_text_layout, wrap_summary

TITLE_KEYS = ("title", "headline", "text", "caption", "name")
SUBTITLE_KEYS = ("subtitle", "subhead", "tagline", "kicker", "tag")
BODY_KEYS = ("body", "description", "desc", "content", "summary", "excerpt")
AUTHOR_KEYS = ("author", "user", "nickname", "display_name", "displayName", "username")
HANDLE_KEYS = ("handle", "user_id", "userId", "uid", "account", "author_handle")
AVATAR_KEYS = (
    "avatar",
    "avatar_url",
    "avatarUrl",
    "avatar_path",
    "avatarPath",
    "avatar_bytes",
    "avatarBytes",
    "avatar_image",
    "avatar_image_url",
)
PLATFORM_KEYS = ("platform", "channel", "target", "destination", "network", "app")
META_KEYS = ("meta", "timestamp", "date", "created_at", "createdAt", "time")
BRAND_KEYS = ("brand", "footer", "watermark", "source", "app_name", "appName")
QR_KEYS = ("qr", "qr_url", "qrUrl", "url", "link")
ID_KEYS = ("id", "request_id", "requestId", "card_id", "cardId")
BIO_KEYS = ("bio", "signature", "description_line")

MAX_TITLE = 240
MAX_BODY = 1200


def _first(mapping, keys, default=None):
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return default


def _coerce_text(value, limit=None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        value = value.decode("utf-8", "replace")
    if not isinstance(value, str):
        value = str(value)
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    value = re.sub(r"[ \t ]+", " ", value)
    value = re.sub(r"\n{3,}", "\n\n", value).strip()
    if limit is not None and len(value) > limit:
        value = value[:limit].rstrip()
    return value


def _coerce_platform(value):
    if isinstance(value, dict):
        return _first(value, PLATFORM_KEYS, "generic")
    return value


def _looks_like_json(text: str) -> bool:
    stripped = text.strip()
    return stripped.startswith("{") and stripped.endswith("}")


def load_sharecard(source=None, platform=None, **defaults):
    """Normalise any accepted card source into a canonical dict."""

    warnings = []
    raw = {}
    avatar_value = None
    if isinstance(source, dict):
        raw = dict(source)
    elif isinstance(source, (bytes, bytearray, memoryview)):
        data = bytes(source)
        if data[:8] == b"\x89PNG\r\n\x1a\n" or data[:2] == b"\xff\xd8":
            avatar_value = data
            warnings.append("binary source treated as avatar")
        else:
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                warnings.append("binary source is not text or a supported image")
                text = ""
            if text and _looks_like_json(text):
                try:
                    raw = json.loads(text)
                except json.JSONDecodeError as exc:
                    warnings.append(f"invalid JSON: {exc}")
                    raw = {"title": text}
            elif text:
                raw = {"title": text}
    elif isinstance(source, (str, Path)):
        text = str(source)
        path = Path(text)
        if len(text) < 4096 and path.is_file() and path.suffix.lower() == ".json":
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(raw, dict):
                    raw = {"title": text}
            except (OSError, json.JSONDecodeError) as exc:
                warnings.append(f"could not read JSON file: {exc}")
                raw = {"title": path.stem}
        elif len(text) < 4096 and path.is_file() and path.suffix.lower() in (
            ".png",
            ".jpg",
            ".jpeg",
            ".webp",
            ".gif",
            ".bmp",
        ):
            avatar_value = path
            warnings.append("image path treated as avatar")
        elif text and _looks_like_json(text):
            try:
                raw = json.loads(text)
                if not isinstance(raw, dict):
                    raw = {"title": text}
            except json.JSONDecodeError as exc:
                warnings.append(f"invalid JSON: {exc}")
                raw = {"title": text}
        else:
            raw = {"title": text}
    elif source is None:
        raw = {}
    elif isinstance(source, (list, tuple)):
        if source and all(isinstance(item, dict) for item in source):
            raw = dict(source[0])
            warnings.append("list source: using the first record")
        elif source:
            raw = {"title": " ".join(_coerce_text(item) for item in source)}
    else:
        raw = {"title": _coerce_text(source)}

    card = {}
    card["title"] = _coerce_text(_first(raw, TITLE_KEYS, ""), MAX_TITLE)
    card["subtitle"] = _coerce_text(_first(raw, SUBTITLE_KEYS, ""), 120)
    card["body"] = _coerce_text(_first(raw, BODY_KEYS, ""), MAX_BODY)
    card["author"] = _coerce_text(_first(raw, AUTHOR_KEYS, ""), 80)
    card["handle"] = _coerce_text(_first(raw, HANDLE_KEYS, ""), 80)
    card["bio"] = _coerce_text(_first(raw, BIO_KEYS, ""), 120)
    card["meta"] = _coerce_text(_first(raw, META_KEYS, ""), 80)
    card["brand"] = _coerce_text(_first(raw, BRAND_KEYS, ""), 60)
    card["qr"] = _coerce_text(_first(raw, QR_KEYS, ""), 512)
    card["id"] = _coerce_text(_first(raw, ID_KEYS, ""), 120)
    card["platform"] = _coerce_platform(
        platform or _first(raw, PLATFORM_KEYS, None) or defaults.get("platform")
    )
    if avatar_value is None:
        avatar_value = _first(raw, AVATAR_KEYS, None)
    card["avatar"] = avatar_value
    card["accent"] = _coerce_text(_first(raw, ("accent", "accent_color", "brand_color"), ""), 32) or None
    card["background"] = _coerce_text(
        _first(raw, ("background", "bg", "theme_background"), ""), 32
    ) or None
    card["timestamp"] = _coerce_text(
        _first(raw, ("timestamp", "date", "created_at", "createdAt"), ""), 80
    )
    for key, value in defaults.items():
        if key in card and card[key] in (None, "", 0):
            card[key] = value
    if card["author"] and not card["handle"]:
        slug = re.sub(r"[^0-9A-Za-z_]+", "_", card["author"]).strip("_").lower()
        if slug:
            card["handle"] = f"@{slug}"
    if card["author"] and not card["bio"]:
        card["bio"] = ""
    if not card["id"]:
        basis = "|".join(
            [card["title"], card["author"], card["body"], str(card["platform"] or "")]
        )
        card["id"] = "card-" + hashlib.sha256(basis.encode("utf-8")).hexdigest()[:10]
    card["warnings"] = warnings
    card["title_chars"] = len(card["title"])
    card["body_chars"] = len(card["body"])
    card["word_count"] = len(re.findall(r"\S+", (card["title"] + " " + card["body"])))
    if not card["title"] and not card["body"]:
        card["warnings"].append("card has no title or body text")
    return card


def _serialisable_card(card):
    safe = {}
    for key, value in card.items():
        if key == "avatar":
            safe["avatar_present"] = value is not None
            if isinstance(value, (bytes, bytearray, memoryview)):
                safe["avatar_hash"] = hashlib.sha256(bytes(value)).hexdigest()[:16]
            elif isinstance(value, (str, Path)):
                safe["avatar_ref"] = str(value)[:200]
            elif isinstance(value, AssetTicket):
                safe["avatar_hash"] = f"ticket:{value.asset_id}"
            else:
                safe["avatar_hash"] = "object"
        else:
            safe[key] = value
    return safe


def _asset_ticket_for(ledger, slug, value, deadline_ms):
    """Convert any avatar representation into a settled or pending ticket."""

    if value is None:
        return None
    if isinstance(value, AssetTicket):
        ledger.adopt(value)
        return value
    asset_id = f"avatar:{slug}"
    ticket = ledger.register(asset_id, kind="image", deadline_ms=deadline_ms)
    ticket.start()
    decoded = decode_asset_value(value)
    if isinstance(decoded, AssetTicket):
        return decoded
    if decoded is None:
        ticket.fail("could not decode avatar")
    else:
        ticket.resolve(decoded)
    return ticket


def build_sharecard(source=None, platform=None, engine=None, platform_spec=None,
                    deadline_ms=1500, avatar_override=None, max_title_lines=None,
                    max_body_lines=None, **card_defaults):
    """Resolve spec + layout + assets into a replayable plan."""

    if isinstance(source, dict) and source.get("_plan"):
        return source
    card = load_sharecard(source, platform=platform, **card_defaults)
    if avatar_override is not None:
        card["avatar"] = avatar_override
    effective_platform = platform or card.get("platform")
    spec = platform_spec if isinstance(platform_spec, dict) else resolve_platform(
        effective_platform
    )
    if platform_spec is not None and not isinstance(platform_spec, dict):
        spec = resolve_platform(platform_spec)
    engine = engine or TextEngine()
    deadline = deadline_ms if deadline_ms is not None else None

    title_lines = max_title_lines or spec["max_title_lines"]
    body_lines = max_body_lines or spec["max_body_lines"]
    box = spec["content_box"]
    content_width = float(box["width"])
    footer_h = spec["footer_height"]
    header_h = spec["avatar_size"] + 12
    title_top_gap = 30
    rule_gap = 20
    rule_height = 6
    body_gap = 24
    footer_gap = 20

    title = card["title"] or card["subtitle"] or card["body"][:40] or "分享卡片"
    title_layout = fit_text_into_box(
        title,
        box_width=content_width,
        box_height=max(
            spec["height"] * 0.30,
            spec["title_size"] * 1.34 * title_lines,
        ),
        font_size=spec["title_size"],
        min_font_size=max(12, spec["meta_size"] * 1.15),
        engine=engine,
        weight="bold",
        max_lines=title_lines,
    )
    subtitle_layout = None
    if card["subtitle"]:
        subtitle_layout = fit_text_into_box(
            card["subtitle"],
            box_width=content_width,
            box_height=spec["subtitle_size"] * 1.34 * 2,
            font_size=spec["subtitle_size"],
            min_font_size=max(10, spec["meta_size"]),
            engine=engine,
            max_lines=2,
        )
    header_bottom = box["y"] + header_h
    title_y = header_bottom + title_top_gap
    title_bottom = title_y + title_layout["height"]
    subtitle_y = title_bottom + (6 if subtitle_layout else 0)
    subtitle_bottom = (
        subtitle_y + subtitle_layout["height"] if subtitle_layout else title_bottom
    )
    rule_y = subtitle_bottom + rule_gap
    body_y = rule_y + rule_height + body_gap

    footer_y = box["y"] + box["height"] - footer_h
    body_bottom_limit = footer_y - footer_gap
    # Distribute spare vertical room instead of stacking everything at the
    # top: short cards look composed, tall Story canvases stop looking empty.
    # The footer itself never moves.
    fixed_stack = (
        title_layout["height"]
        + (subtitle_layout["height"] + 6 if subtitle_layout else 0)
        + rule_height
    )
    if card["body"]:
        estimated_body = min(
            body_lines * engine.line_height(spec["body_size"]),
            max(0.0, body_bottom_limit - body_y),
        )
    else:
        estimated_body = 0.0
    spare = (
        body_bottom_limit
        - (header_bottom + title_top_gap + rule_gap + body_gap)
        - fixed_stack
        - estimated_body
    )
    if spare > 0:
        # Four breathing gaps share the spare room; the body gap gets a larger
        # share so the text block does not glue itself to the rule.
        title_top_gap += spare * 0.22
        rule_gap += spare * 0.14
        body_gap += spare * 0.20
        # anything left over becomes a gap below the body, before the footer
        title_y = header_bottom + title_top_gap
        title_bottom = title_y + title_layout["height"]
        subtitle_y = title_bottom + (6 if subtitle_layout else 0)
        subtitle_bottom = (
            subtitle_y + subtitle_layout["height"] if subtitle_layout else title_bottom
        )
        rule_y = subtitle_bottom + rule_gap
        body_y = rule_y + rule_height + body_gap

    body_height = max(0.0, body_bottom_limit - body_y)
    body_layout = None
    if card["body"] and body_height > spec["body_size"]:
        body_layout = fit_text_into_box(
            card["body"],
            box_width=content_width,
            box_height=body_height,
            font_size=spec["body_size"],
            min_font_size=max(10, spec["meta_size"] * 0.9),
            engine=engine,
            max_lines=body_lines,
        )

    ledger = AssetLedger()
    slug = hashlib.sha256(
        (card["id"] + "|" + str(card.get("avatar")))[:400].encode("utf-8")
    ).hexdigest()[:8]
    avatar_ticket = _asset_ticket_for(ledger, slug, card.get("avatar"), deadline)
    avatar_box = {
        "x": box["x"],
        "y": box["y"],
        "size": spec["avatar_size"],
        "circle": True,
    }

    dark = bool(spec.get("dark"))
    fg = "#F8FAFC" if dark else "#0F172A"
    muted = "#CBD5E1" if dark else "#475569"
    subtle = "#94A3B8" if dark else "#64748B"
    accent = card.get("accent") or spec["accent"]
    background = card.get("background") or spec["background"]

    positions = {
        "avatar": avatar_box,
        "title": {"x": box["x"], "y": title_y, "width": content_width},
        "subtitle": {
            "x": box["x"],
            "y": subtitle_y,
            "width": content_width,
        }
        if subtitle_layout
        else None,
        "rule": {"x": box["x"], "y": rule_y, "width": min(content_width, 148), "height": rule_height},
        "body": {"x": box["x"], "y": body_y, "width": content_width, "height": body_height},
        "footer": {"x": box["x"], "y": footer_y, "width": content_width, "height": footer_h},
        "qr": {
            "x": box["x"] + content_width - spec["qr_size"],
            "y": footer_y + max(0, (footer_h - spec["qr_size"])) // 2,
            "size": spec["qr_size"],
        },
    }

    plan = {
        "_plan": True,
        "version": 1,
        "platform": spec["platform"],
        "spec": spec,
        "card": _serialisable_card(card),
        "title_layout": title_layout,
        "subtitle_layout": subtitle_layout,
        "body_layout": body_layout,
        "positions": positions,
        "palette": {
            "foreground": fg,
            "muted": muted,
            "subtle": subtle,
            "accent": accent,
            "background": background,
            "dark": dark,
        },
        "assets": [ticket.to_dict() for ticket in ledger.entries()],
        "asset_ids": [ticket.asset_id for ticket in ledger.entries()],
        "warnings": list(card.get("warnings", [])),
        "title_summary": wrap_summary(title_layout),
        "engine": engine.name,
    }
    plan["_ledger"] = ledger
    plan["_engine"] = engine
    plan["_avatar_ticket"] = avatar_ticket
    plan["plan_hash"] = _plan_hash(plan)
    return plan


def _plan_hash(plan) -> str:
    payload = {
        "platform": plan["platform"],
        "spec": {
            key: plan["spec"][key]
            for key in (
                "width",
                "height",
                "safe",
                "title_size",
                "subtitle_size",
                "body_size",
                "meta_size",
                "max_title_lines",
                "max_body_lines",
                "avatar_size",
                "qr_size",
                "footer_height",
            )
        },
        "card": plan["card"],
        "title": plan["title_summary"],
        "positions": plan.get("positions"),
        "palette": plan.get("palette"),
    }
    raw = json.dumps(payload, sort_keys=True, default=repr, ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# painting
# ---------------------------------------------------------------------------


def _draw_background(canvas, palette, width, height, accent):
    background = parse_color(palette["background"])
    if palette.get("dark"):
        top = mix_color(background, accent, 0.16)
        middle = mix_color(background, "#1E293B", 0.35)
        bottom = mix_color(background, "#020617", 0.45)
    else:
        top = mix_color(background, accent, 0.07)
        middle = background
        bottom = mix_color(background, "#E2E8F0", 0.35)
    canvas.gradient_stops([(0.0, top), (0.22, middle), (1.0, bottom)])
    # accent edge bar
    canvas.fill_rect(0, 0, width, max(6, height // 240), accent)
    # thin footer rule in the accent colour, kept off the safe-area text
    canvas.fill_rect(0, height - max(3, height // 420), width, max(3, height // 420), accent, 0.35)


def _draw_header(canvas, plan, engine, avatar_canvas, placeholder_text, drawn=None):
    spec = plan["spec"]
    palette = plan["palette"]
    card = plan["card"]
    avatar = plan["positions"]["avatar"]
    size = avatar["size"]
    if avatar_canvas is not None:
        scaled = avatar_canvas.scaled(size, size)
        canvas.blit(scaled, avatar["x"], avatar["y"], circular=True)
    else:
        draw_avatar_placeholder(
            canvas,
            avatar["x"],
            avatar["y"],
            size,
            placeholder_text,
            ring_color=palette["accent"],
            background=(
                mix_color(palette["background"], palette["accent"], 0.35),
                mix_color(palette["background"], palette["accent"], 0.15),
            ),
            engine=engine,
        )
    ring_radius = size / 2 - max(1, size * 0.02)
    canvas.draw_ring(
        avatar["x"] + size / 2,
        avatar["y"] + size / 2,
        ring_radius,
        max(2, size * 0.03),
        palette["accent"],
    )
    text_x = avatar["x"] + size + max(14, size * 0.16)
    text_width = spec["width"] - spec["safe"]["right"] - text_x
    author = card.get("author") or card.get("brand") or "分享者"
    name_size = max(12, int(spec["subtitle_size"] * 0.86))
    name_info = engine.draw(
        canvas,
        author,
        text_x,
        avatar["y"] + size * 0.16,
        name_size,
        palette["foreground"],
        weight="bold",
        max_width=max(10, text_width),
        min_size=max(10, name_size * 0.6),
    )
    if drawn is not None:
        drawn.append((name_info["x"], name_info["y"],
                      name_info["x"] + name_info["width"],
                      name_info["y"] + name_info["size"] * 1.05))
    handle = card.get("handle") or ""
    if handle:
        handle_info = engine.draw(
            canvas,
            handle,
            text_x,
            avatar["y"] + size * 0.16 + name_size * 1.40,
            max(10, int(spec["meta_size"] * 0.92)),
            palette["subtle"],
            max_width=max(10, text_width),
        )
        if drawn is not None:
            drawn.append((handle_info["x"], handle_info["y"],
                          handle_info["x"] + handle_info["width"],
                          handle_info["y"] + handle_info["size"] * 1.05))
    return avatar


def _draw_footer(canvas, plan, engine, drawn=None):
    spec = plan["spec"]
    palette = plan["palette"]
    card = plan["card"]
    footer = plan["positions"]["footer"]
    qr = plan["positions"]["qr"]
    qr_payload = card.get("qr") or ""
    if qr_payload:
        draw_qr(
            canvas,
            qr["x"],
            qr["y"],
            qr["size"],
            qr_payload,
            fg=palette["foreground"],
            bg="#FFFFFF",
        )
        caption = "长按识别二维码"
    else:
        # decorative brand tile keeps the footer weight stable
        canvas.fill_rounded_rect(
            qr["x"], qr["y"], qr["size"], qr["size"], max(8, qr["size"] // 8), palette["accent"], 0.16
        )
        canvas.draw_ring(
            qr["x"] + qr["size"] / 2,
            qr["y"] + qr["size"] / 2,
            qr["size"] * 0.30,
            max(2, qr["size"] * 0.035),
            palette["accent"],
        )
        caption = card.get("brand") or plan["spec"]["label"]

    meta_size = spec["meta_size"]
    brand = card.get("brand") or plan["spec"]["label"]
    brand_info = engine.draw(
        canvas,
        brand,
        footer["x"],
        footer["y"] + (footer["height"] - qr["size"]) / 2,
        max(10, int(meta_size * 1.05)),
        palette["foreground"],
        weight="bold",
        max_width=max(10, footer["width"] - qr["size"] - 32),
    )
    if drawn is not None:
        drawn.append((brand_info["x"], brand_info["y"],
                      brand_info["x"] + brand_info["width"],
                      brand_info["y"] + brand_info["size"] * 1.05))
    meta_line = card.get("meta") or card.get("timestamp") or ""
    if not meta_line:
        meta_line = "由 %s 分享" % brand
    meta_info = engine.draw(
        canvas,
        meta_line,
        footer["x"],
        footer["y"] + (footer["height"] - qr["size"]) / 2 + meta_size * 1.55,
        meta_size,
        palette["subtle"],
        max_width=max(10, footer["width"] - qr["size"] - 32),
    )
    if drawn is not None:
        drawn.append((meta_info["x"], meta_info["y"],
                      meta_info["x"] + meta_info["width"],
                      meta_info["y"] + meta_info["size"] * 1.05))
    if caption and caption != brand:
        caption_info = engine.draw(
            canvas,
            caption,
            footer["x"],
            footer["y"] + footer["height"] - meta_size * 1.6,
            max(9, int(meta_size * 0.88)),
            palette["subtle"],
            max_width=max(10, footer["width"] - qr["size"] - 32),
        )
        if drawn is not None:
            drawn.append((caption_info["x"], caption_info["y"],
                          caption_info["x"] + caption_info["width"],
                          caption_info["y"] + caption_info["size"] * 1.05))
    # accent underline for the footer
    canvas.fill_rounded_rect(
        footer["x"],
        footer["y"] + footer["height"] - max(4, spec["height"] // 320),
        min(footer["width"], 96),
        max(4, spec["height"] // 360),
        max(2, spec["height"] // 720),
        palette["accent"],
    )


def _draw_text_block(canvas, layout, position, engine, color, weight="regular",
                     drawn=None):
    if not layout:
        return
    for line in layout["lines"]:
        if not line["text"]:
            continue
        x0 = position["x"] + line["x"]
        y0 = position["y"] + line["y"]
        info = engine.draw(
            canvas,
            line["text"],
            x0,
            y0,
            layout["font_size"],
            color,
            weight=weight,
            max_width=layout["max_width"],
        )
        if drawn is not None:
            drawn.append(
                (
                    x0,
                    y0,
                    x0 + info["width"],
                    y0 + info["size"] * 1.05,
                )
            )


def paint_sharecard(plan, engine=None):
    """Paint ``plan`` onto a fresh canvas (assets must already be settled)."""

    spec = plan["spec"]
    palette = plan["palette"]
    card = plan["card"]
    engine = engine or plan.get("_engine") or TextEngine()
    canvas = Canvas(spec["width"], spec["height"], palette["background"])
    _draw_background(canvas, palette, spec["width"], spec["height"], palette["accent"])

    avatar_ticket = plan.get("_avatar_ticket")
    avatar_canvas = None
    if avatar_ticket is not None and avatar_ticket.is_ready:
        avatar_canvas = decode_asset_value(avatar_ticket.data)
    placeholder_text = card.get("author") or card.get("brand") or "?"

    title_pos = plan["positions"]["title"]
    drawn_text = []
    _draw_header(canvas, plan, engine, avatar_canvas, placeholder_text, drawn_text)
    _draw_text_block(
        canvas, plan["title_layout"], title_pos, engine, palette["foreground"], "bold",
        drawn=drawn_text,
    )
    if plan["subtitle_layout"] and plan["positions"]["subtitle"]:
        subtitle_color = mix_color(palette["foreground"], palette["accent"], 0.45)
        _draw_text_block(
            canvas,
            plan["subtitle_layout"],
            plan["positions"]["subtitle"],
            engine,
            subtitle_color,
            "bold",
            drawn=drawn_text,
        )
    rule = plan["positions"]["rule"]
    canvas.fill_rounded_rect(
        rule["x"],
        rule["y"],
        rule["width"],
        rule["height"],
        rule["height"] / 2,
        palette["accent"],
    )
    body_pos = plan["positions"]["body"]
    if plan["body_layout"] and body_pos["height"] > 0:
        _draw_text_block(
            canvas, plan["body_layout"], body_pos, engine, palette["muted"],
            drawn=drawn_text,
        )
    _draw_footer(canvas, plan, engine, drawn_text)
    canvas.text_bbox = _union_box(drawn_text)
    return canvas


def _union_box(boxes):
    """Union of drawn text boxes, rounded outwards; ``None`` when empty."""

    if not boxes:
        return None
    return [
        int(math.floor(min(box[0] for box in boxes))),
        int(math.floor(min(box[1] for box in boxes))),
        int(math.ceil(max(box[2] for box in boxes))),
        int(math.ceil(max(box[3] for box in boxes))),
    ]


def render_sharecard(source=None, platform=None, engine=None, strict=False,
                     timeout_ms=1500, deadline_ms=None, wait=True,
                     avatar_override=None, **card_defaults):
    """Build (if needed), gate on assets, paint, encode.

    Returns a result dict.  ``strict=True`` raises when an asset never becomes
    ready; the default is lenient: a late asset is settled as ``timed_out``
    and rendered as an explicit placeholder, and the fact is reported in
    ``assets``/``placeholders`` instead of silently exporting a blank avatar.
    """

    plan = source if isinstance(source, dict) and source.get("_plan") else build_sharecard(
        source,
        platform=platform,
        engine=engine,
        deadline_ms=deadline_ms,
        avatar_override=avatar_override,
        **card_defaults,
    )
    plan_engine = engine or plan.get("_engine") or TextEngine()
    ledger = plan.get("_ledger")
    if ledger is None:
        ledger = AssetLedger()
        for item in plan.get("asset_ids", []):
            ledger.register(item)
        plan["_ledger"] = ledger
    gate = AssetGate(ledger=ledger, strict=strict, timeout_ms=timeout_ms)
    gate_report = gate.open() if wait else {"opened": True, "placeholders": []}
    start = _perf_counter()
    canvas = paint_sharecard(plan, engine=plan_engine)
    png = canvas.to_png()
    elapsed_ms = round((_perf_counter() - start) * 1000, 2)
    ledger_snapshot = [ticket.to_dict() for ticket in ledger.entries()]
    placeholders = sorted(
        set(gate_report.get("placeholders", []))
        | {ticket.asset_id for ticket in ledger.entries() if ticket.placeholders}
    )
    result = {
        "canvas": canvas,
        "image": canvas,
        "png": png,
        "png_bytes": png,
        "sha256": hashlib.sha256(png).hexdigest(),
        "pixel_sha256": canvas.sha256(),
        "width": canvas.width,
        "height": canvas.height,
        "platform": plan["platform"],
        "spec": plan["spec"],
        "plan": plan,
        "card": plan["card"],
        "title_layout": plan["title_layout"],
        "body_layout": plan["body_layout"],
        "positions": plan["positions"],
        "assets": ledger_snapshot,
        "asset_report": gate_report,
        "placeholders": placeholders,
        "ready": not placeholders,
        "render_ms": elapsed_ms,
        "warnings": list(plan.get("warnings", [])),
        "engine": plan_engine.name,
    }
    plan["recorded_sha256"] = result["sha256"]
    return result


def _perf_counter():
    import time

    return time.perf_counter()
