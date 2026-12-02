"""Per-platform canvas specifications.

A share card used to be rendered at one hard-coded size for every destination,
so portrait feeds (Xiaohongshu, Douyin, Stories) were cropped top and bottom
once the bytes reached the platform.  Every supported destination now defines
its own canvas, safe area and typography budget; the renderer resolves the
spec *before* layout, so the composition is native to the destination.

The spec is a plain serialisable dict.  ``resolve_platform`` is tolerant of
aliases ("xhs", "red", "ig_story", "X", ...) and falls back to a neutral
portrait card for unknown names.
"""

from __future__ import annotations

import math
from collections import OrderedDict
from collections.abc import Mapping

# fmt: off
PLATFORM_SPECS = OrderedDict(
    [
        (
            "generic",
            dict(
                label="通用分享卡", width=1080, height=1440, aspect="3:4",
                orientation="portrait", family="feed",
                safe=dict(left=72, top=72, right=72, bottom=72),
                title_size=68, subtitle_size=40, body_size=34, meta_size=28,
                max_title_lines=3, max_body_lines=4, avatar_size=112,
                radius=32, qr_size=168, footer_height=120,
                max_bytes=10 * 1024 * 1024, format="png",
                background="#FFFFFF", accent="#2563EB",
            ),
        ),
        (
            "wechat_chat",
            dict(
                label="微信聊天", width=1080, height=864, aspect="5:4",
                orientation="landscape", family="chat",
                safe=dict(left=64, top=64, right=64, bottom=56),
                title_size=60, subtitle_size=36, body_size=30, meta_size=26,
                max_title_lines=3, max_body_lines=3, avatar_size=104,
                radius=28, qr_size=148, footer_height=104,
                max_bytes=8 * 1024 * 1024, format="png",
                background="#FFFFFF", accent="#07C160",
            ),
        ),
        (
            "wechat_moments",
            dict(
                label="微信朋友圈", width=1080, height=1440, aspect="3:4",
                orientation="portrait", family="feed",
                safe=dict(left=72, top=72, right=72, bottom=72),
                title_size=64, subtitle_size=38, body_size=32, meta_size=26,
                max_title_lines=3, max_body_lines=4, avatar_size=108,
                radius=30, qr_size=160, footer_height=116,
                max_bytes=8 * 1024 * 1024, format="png",
                background="#FFFFFF", accent="#07C160",
            ),
        ),
        (
            "xiaohongshu",
            dict(
                label="小红书", width=1080, height=1440, aspect="3:4",
                orientation="portrait", family="feed",
                safe=dict(left=80, top=96, right=80, bottom=96),
                title_size=72, subtitle_size=40, body_size=34, meta_size=28,
                max_title_lines=4, max_body_lines=4, avatar_size=112,
                radius=36, qr_size=168, footer_height=128,
                max_bytes=12 * 1024 * 1024, format="png",
                background="#FFFFFF", accent="#FF2442",
            ),
        ),
        (
            "douyin",
            dict(
                label="抖音", width=1080, height=1920, aspect="9:16",
                orientation="portrait", family="story",
                safe=dict(left=96, top=200, right=96, bottom=280),
                title_size=76, subtitle_size=42, body_size=36, meta_size=30,
                max_title_lines=4, max_body_lines=5, avatar_size=120,
                radius=40, qr_size=184, footer_height=150,
                max_bytes=20 * 1024 * 1024, format="png",
                background="#0F1115", accent="#FE2C55",
                dark=True,
            ),
        ),
        (
            "weibo",
            dict(
                label="微博", width=1080, height=1440, aspect="3:4",
                orientation="portrait", family="feed",
                safe=dict(left=72, top=72, right=72, bottom=80),
                title_size=66, subtitle_size=38, body_size=32, meta_size=26,
                max_title_lines=3, max_body_lines=4, avatar_size=108,
                radius=30, qr_size=160, footer_height=120,
                max_bytes=10 * 1024 * 1024, format="png",
                background="#FFFFFF", accent="#E6162D",
            ),
        ),
        (
            "qq",
            dict(
                label="QQ", width=1080, height=1440, aspect="3:4",
                orientation="portrait", family="feed",
                safe=dict(left=72, top=72, right=72, bottom=72),
                title_size=64, subtitle_size=38, body_size=32, meta_size=26,
                max_title_lines=3, max_body_lines=4, avatar_size=108,
                radius=30, qr_size=160, footer_height=120,
                max_bytes=10 * 1024 * 1024, format="png",
                background="#FFFFFF", accent="#12B7F5",
            ),
        ),
        (
            "instagram_feed",
            dict(
                label="Instagram Feed", width=1080, height=1350, aspect="4:5",
                orientation="portrait", family="feed",
                safe=dict(left=72, top=72, right=72, bottom=72),
                title_size=66, subtitle_size=38, body_size=32, meta_size=26,
                max_title_lines=3, max_body_lines=4, avatar_size=108,
                radius=32, qr_size=160, footer_height=120,
                max_bytes=8 * 1024 * 1024, format="png",
                background="#FFFFFF", accent="#E1306C",
            ),
        ),
        (
            "instagram_story",
            dict(
                label="Instagram Story", width=1080, height=1920, aspect="9:16",
                orientation="portrait", family="story",
                safe=dict(left=96, top=220, right=96, bottom=300),
                title_size=76, subtitle_size=44, body_size=36, meta_size=30,
                max_title_lines=4, max_body_lines=5, avatar_size=120,
                radius=40, qr_size=184, footer_height=150,
                max_bytes=20 * 1024 * 1024, format="png",
                background="#101114", accent="#C13584",
                dark=True,
            ),
        ),
        (
            "twitter",
            dict(
                label="X / Twitter", width=1600, height=900, aspect="16:9",
                orientation="landscape", family="timeline",
                safe=dict(left=88, top=64, right=88, bottom=64),
                title_size=72, subtitle_size=40, body_size=34, meta_size=28,
                max_title_lines=2, max_body_lines=2, avatar_size=112,
                radius=32, qr_size=150, footer_height=110,
                max_bytes=5 * 1024 * 1024, format="png",
                background="#FFFFFF", accent="#1D9BF0",
            ),
        ),
        (
            "facebook",
            dict(
                label="Facebook", width=1200, height=630, aspect="1.91:1",
                orientation="landscape", family="timeline",
                safe=dict(left=64, top=48, right=64, bottom=48),
                title_size=58, subtitle_size=34, body_size=28, meta_size=24,
                max_title_lines=2, max_body_lines=2, avatar_size=96,
                radius=26, qr_size=120, footer_height=92,
                max_bytes=5 * 1024 * 1024, format="png",
                background="#FFFFFF", accent="#1877F2",
            ),
        ),
        (
            "linkedin",
            dict(
                label="LinkedIn", width=1200, height=627, aspect="1.91:1",
                orientation="landscape", family="timeline",
                safe=dict(left=64, top=48, right=64, bottom=48),
                title_size=56, subtitle_size=32, body_size=28, meta_size=24,
                max_title_lines=2, max_body_lines=2, avatar_size=96,
                radius=26, qr_size=120, footer_height=92,
                max_bytes=5 * 1024 * 1024, format="png",
                background="#FFFFFF", accent="#0A66C2",
            ),
        ),
        (
            "telegram",
            dict(
                label="Telegram", width=1280, height=720, aspect="16:9",
                orientation="landscape", family="chat",
                safe=dict(left=72, top=56, right=72, bottom=56),
                title_size=62, subtitle_size=36, body_size=30, meta_size=26,
                max_title_lines=2, max_body_lines=2, avatar_size=104,
                radius=28, qr_size=132, footer_height=100,
                max_bytes=8 * 1024 * 1024, format="png",
                background="#FFFFFF", accent="#229ED9",
            ),
        ),
        (
            "square",
            dict(
                label="方形通用", width=1080, height=1080, aspect="1:1",
                orientation="square", family="feed",
                safe=dict(left=72, top=72, right=72, bottom=72),
                title_size=64, subtitle_size=38, body_size=32, meta_size=26,
                max_title_lines=3, max_body_lines=3, avatar_size=104,
                radius=30, qr_size=148, footer_height=112,
                max_bytes=10 * 1024 * 1024, format="png",
                background="#FFFFFF", accent="#2563EB",
            ),
        ),
    ]
)
# fmt: on

ALIASES = {
    "default": "generic",
    "card": "generic",
    "share": "generic",
    "zhihu": "generic",
    "toutiao": "generic",
    "wechat": "wechat_chat",
    "weixin": "wechat_chat",
    "wechat_session": "wechat_chat",
    "wechat_friend": "wechat_moments",
    "moments": "wechat_moments",
    "pyq": "wechat_moments",
    "friends": "wechat_moments",
    "xhs": "xiaohongshu",
    "red": "xiaohongshu",
    "little_red_book": "xiaohongshu",
    "rw": "xiaohongshu",
    "tiktok": "douyin",
    "douyin_video": "douyin",
    "x": "twitter",
    "twitter_x": "twitter",
    "twitter_feed": "twitter",
    "fb": "facebook",
    "facebook_feed": "facebook",
    "ig": "instagram_feed",
    "instagram": "instagram_feed",
    "ig_feed": "instagram_feed",
    "instagram_feed_4x5": "instagram_feed",
    "ig_story": "instagram_story",
    "instagram_stories": "instagram_story",
    "story": "instagram_story",
    "stories": "instagram_story",
    "tg": "telegram",
    "qq_zone": "qq",
    "qzone": "qq",
    "weibo_feed": "weibo",
    "linked_in": "linkedin",
    "square_1080": "square",
    "1:1": "square",
}

_ASPECT_ALIASES = {
    "portrait": "xiaohongshu",
    "vertical": "xiaohongshu",
    "竖版": "xiaohongshu",
    "landscape": "twitter",
    "horizontal": "twitter",
    "横版": "twitter",
    "story": "instagram_story",
    "stories": "instagram_story",
    "square": "square",
    "feed": "xiaohongshu",
}


def normalize_platform(platform) -> str:
    if platform is None:
        return "generic"
    if isinstance(platform, Mapping):
        for key in ("platform", "channel", "target", "name", "key"):
            if key in platform and platform[key]:
                return normalize_platform(platform[key])
        return "generic"
    text = str(platform).strip().lower()
    if not text:
        return "generic"
    text = text.replace("-", "_").replace(" ", "_")
    if text in PLATFORM_SPECS:
        return text
    if text in ALIASES:
        return ALIASES[text]
    if text in _ASPECT_ALIASES:
        return _ASPECT_ALIASES[text]
    # tolerate "wechat/moments" or "xhs@feed"
    for separator in ("/", "@", ":", "#"):
        if separator in text:
            head = text.split(separator, 1)[0]
            if head in PLATFORM_SPECS or head in ALIASES:
                return normalize_platform(head)
    if text.endswith("_feed") and text[:-5] in PLATFORM_SPECS:
        return text[:-5]
    return "generic"


def platform_for_aspect(aspect: str) -> str:
    """Pick a platform whose canvas has the requested aspect."""

    target = str(aspect or "").strip().lower()
    target = _ASPECT_ALIASES.get(target, target)
    if target in PLATFORM_SPECS:
        return target
    for key, spec in PLATFORM_SPECS.items():
        if spec["aspect"] == aspect:
            return key
    return "generic"


def resolve_platform(platform=None, width=None, height=None, **overrides) -> dict:
    """Return a complete, serialisable spec for ``platform``.

    ``width``/``height`` overrides are accepted for custom canvases; safe-area
    margins and typography are then rescaled to the new canvas so the content
    box keeps its proportions.
    """

    key = normalize_platform(platform)
    base = PLATFORM_SPECS.get(key, PLATFORM_SPECS["generic"])
    spec = {
        "platform": key,
        "label": base["label"],
        "width": base["width"],
        "height": base["height"],
        "aspect": base["aspect"],
        "orientation": base["orientation"],
        "family": base["family"],
        "safe": dict(base["safe"]),
        "title_size": base["title_size"],
        "subtitle_size": base["subtitle_size"],
        "body_size": base["body_size"],
        "meta_size": base["meta_size"],
        "max_title_lines": base["max_title_lines"],
        "max_body_lines": base["max_body_lines"],
        "avatar_size": base["avatar_size"],
        "radius": base["radius"],
        "qr_size": base["qr_size"],
        "footer_height": base["footer_height"],
        "max_bytes": base["max_bytes"],
        "format": base["format"],
        "background": base.get("background", "#FFFFFF"),
        "accent": base.get("accent", "#2563EB"),
        "dark": bool(base.get("dark", False)),
        "source": "table",
    }
    if width is not None or height is not None:
        original_w = spec["width"]
        original_h = spec["height"]
        spec["width"] = int(width) if width is not None else original_w
        spec["height"] = int(height) if height is not None else original_h
        if spec["width"] <= 0 or spec["height"] <= 0:
            raise ValueError("width/height must be positive")
        scale = min(spec["width"] / original_w, spec["height"] / original_h)
        for side in ("left", "top", "right", "bottom"):
            spec["safe"][side] = int(round(spec["safe"][side] * scale))
        for field in (
            "title_size",
            "subtitle_size",
            "body_size",
            "meta_size",
            "avatar_size",
            "radius",
            "qr_size",
            "footer_height",
        ):
            spec[field] = int(round(spec[field] * scale))
        spec["source"] = "custom"
    orientation = spec["orientation"]
    computed_width = spec["width"] - spec["safe"]["left"] - spec["safe"]["right"]
    computed_height = spec["height"] - spec["safe"]["top"] - spec["safe"]["bottom"]
    if computed_width <= 0 or computed_height <= 0:
        raise ValueError("safe area leaves no content box")
    spec["safe_width"] = computed_width
    spec["safe_height"] = computed_height
    spec["content_box"] = {
        "x": spec["safe"]["left"],
        "y": spec["safe"]["top"],
        "width": computed_width,
        "height": computed_height,
    }
    spec["aspect_ratio"] = round(spec["width"] / spec["height"], 6)
    spec["safe_aspect_ratio"] = round(computed_width / computed_height, 6)
    spec["is_portrait"] = spec["height"] > spec["width"]
    spec["is_landscape"] = spec["width"] > spec["height"]
    spec["is_square"] = spec["width"] == spec["height"]
    spec["pixel_count"] = spec["width"] * spec["height"]
    if orientation not in ("portrait", "landscape", "square"):
        spec["orientation"] = (
            "portrait"
            if spec["height"] > spec["width"]
            else "landscape"
            if spec["width"] > spec["height"]
            else "square"
        )
    for field, value in overrides.items():
        if field in spec:
            spec[field] = value
    return spec


def all_platforms() -> list[str]:
    return list(PLATFORM_SPECS)


def platform_sizes() -> dict[str, list[int]]:
    return {
        key: [spec["width"], spec["height"]] for key, spec in PLATFORM_SPECS.items()
    }


def platform_from_size(width, height, tolerance: int = 0) -> str:
    width = int(width)
    height = int(height)
    for key, spec in PLATFORM_SPECS.items():
        if abs(spec["width"] - width) <= tolerance and abs(spec["height"] - height) <= tolerance:
            return key
    for key, spec in PLATFORM_SPECS.items():
        if spec["width"] * height == spec["height"] * width:
            return key
    return "generic"


def aspect_of(width, height) -> str:
    width = int(width)
    height = int(height)
    divisor = math.gcd(width, height) or 1
    w, h = width // divisor, height // divisor
    if w > 50 or h > 50:
        ratio = width / height
        known = {
            16 / 9: "16:9",
            1.91: "1.91:1",
            9 / 16: "9:16",
            4 / 5: "4:5",
            1: "1:1",
            5 / 4: "5:4",
            3 / 4: "3:4",
            4 / 3: "4:3",
        }
        for value, label in known.items():
            if abs(ratio - value) < 0.02:
                return label
        return f"{round(width / height, 3)}:1"
    return f"{w}:{h}"


def fit_into_platform(source_width, source_height, platform, mode: str = "contain"):
    """Geometry needed to place a canvas on ``platform`` without cropping.

    ``contain`` returns the scale and offsets that letterbox the source fully
    inside the target; ``cover`` (crop) is returned separately so callers can
    see exactly how much would be clipped - which is the number the old
    one-size renderer silently threw away.
    """

    spec = resolve_platform(platform)
    sw, sh = float(source_width), float(source_height)
    if sw <= 0 or sh <= 0:
        raise ValueError("source dimensions must be positive")
    tw, th = float(spec["width"]), float(spec["height"])
    contain_scale = min(tw / sw, th / sh)
    cover_scale = max(tw / sw, th / sh)
    chosen = contain_scale if mode == "contain" else cover_scale
    drawn_w, drawn_h = sw * chosen, sh * chosen
    return {
        "platform": spec["platform"],
        "target": [int(tw), int(th)],
        "source": [int(sw), int(sh)],
        "mode": mode,
        "scale": round(chosen, 6),
        "drawn": [round(drawn_w, 2), round(drawn_h, 2)],
        "offset": [round((tw - drawn_w) / 2, 2), round((th - drawn_h) / 2, 2)],
        "cropped_pixels": {
            "left": 0,
            "top": 0,
            "right": 0,
            "bottom": 0,
        }
        if mode == "contain"
        else {
            "left": round(max(0.0, (drawn_w - tw) / 2 / chosen), 2),
            "right": round(max(0.0, (drawn_w - tw) / 2 / chosen), 2),
            "top": round(max(0.0, (drawn_h - th) / 2 / chosen), 2),
            "bottom": round(max(0.0, (drawn_h - th) / 2 / chosen), 2),
        },
    }


def platform_spec(platform=None, **kwargs):
    """Public, tuple-tolerant entry point used by ``shr_platform_spec``."""

    if isinstance(platform, Mapping):
        overrides = {
            key: platform.get(key)
            for key in ("width", "height")
            if platform.get(key)
        }
        merged = dict(overrides)
        merged.update(kwargs)
        key = platform.get("platform") or platform.get("channel") or platform.get("name")
        spec = resolve_platform(key, **merged)
        for field, value in platform.items():
            if field in spec and field not in ("safe", "content_box"):
                spec[field] = value
        if "safe" in platform and isinstance(platform["safe"], Mapping):
            spec["safe"] = dict(spec["safe"], **platform["safe"])
            spec["safe_width"] = spec["width"] - spec["safe"]["left"] - spec["safe"]["right"]
            spec["safe_height"] = spec["height"] - spec["safe"]["top"] - spec["safe"]["bottom"]
            spec["content_box"] = {
                "x": spec["safe"]["left"],
                "y": spec["safe"]["top"],
                "width": spec["safe_width"],
                "height": spec["safe_height"],
            }
        return spec
    if platform is None or isinstance(platform, (int, float)) or isinstance(platform, (bytes, bytearray)):
        return resolve_platform("generic", **kwargs)
    return resolve_platform(platform, **kwargs)
