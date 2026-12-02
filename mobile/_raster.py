"""Deterministic raster helpers for share-card composition.

The module deliberately has no hard third-party dependency.  PNG encoding,
alpha compositing, gradients, rounded rectangles and pixel statistics are all
implemented here with the standard library.  If Pillow happens to be installed
it is used *only* to rasterise glyphs (so CJK text looks like text instead of
placeholder blocks); the layout and the encoded bytes remain deterministic.

Everything in this module is pure and side-effect free apart from
``Canvas.save``.  No wall-clock timestamps are ever written into an image, so
rendering the same layout twice produces byte-identical PNG data.
"""

from __future__ import annotations

import hashlib
import math
import os
import struct
import unicodedata
import zlib
from functools import lru_cache
from pathlib import Path

try:  # pragma: no cover - exercised implicitly when Pillow is present
    from PIL import Image as _PILImage
    from PIL import ImageDraw as _PILDraw
    from PIL import ImageFont as _PILFont

    _HAS_PILLOW = True
except Exception:  # pragma: no cover - fallback path
    _PILImage = _PILDraw = _PILFont = None
    _HAS_PILLOW = False


# ---------------------------------------------------------------------------
# colours
# ---------------------------------------------------------------------------

NAMED_COLORS = {
    "transparent": (0, 0, 0, 0),
    "black": (0, 0, 0, 255),
    "white": (255, 255, 255, 255),
    "red": (220, 53, 69, 255),
    "green": (40, 167, 69, 255),
    "blue": (0, 123, 255, 255),
    "gray": (128, 128, 128, 255),
    "grey": (128, 128, 128, 255),
}


def _clamp_byte(value) -> int:
    try:
        number = int(round(float(value)))
    except (TypeError, ValueError):
        raise ValueError(f"invalid colour component: {value!r}") from None
    return max(0, min(255, number))


def parse_color(value, default=(255, 255, 255, 255)) -> tuple[int, int, int, int]:
    """Normalise ``#rgb``/``#rrggbb(aa)``/``rgb()``/tuples to ``(r,g,b,a)``."""

    if value is None:
        return tuple(default)
    if isinstance(value, (tuple, list)):
        parts = [_clamp_byte(v) for v in value]
        if len(parts) == 3:
            return (parts[0], parts[1], parts[2], 255)
        if len(parts) == 4:
            return tuple(parts)
        raise ValueError(f"invalid colour tuple: {value!r}")
    text = str(value).strip().lower()
    if text in NAMED_COLORS:
        return NAMED_COLORS[text]
    if text.startswith("#"):
        digits = text[1:]
        if len(digits) in (3, 4):
            digits = "".join(ch * 2 for ch in digits)
        if len(digits) == 6:
            return (
                int(digits[0:2], 16),
                int(digits[2:4], 16),
                int(digits[4:6], 16),
                255,
            )
        if len(digits) == 8:
            return (
                int(digits[0:2], 16),
                int(digits[2:4], 16),
                int(digits[4:6], 16),
                int(digits[6:8], 16),
            )
        raise ValueError(f"invalid hex colour: {value!r}")
    for prefix in ("rgba(", "rgb("):
        if text.startswith(prefix):
            body = text[len(prefix) :].rstrip(")")
            parts = [p.strip() for p in body.split(",")]
            if len(parts) in (3, 4):
                converted = []
                for index, part in enumerate(parts):
                    if part.endswith("%"):
                        if index < 3:
                            converted.append(_clamp_byte(float(part[:-1]) * 2.55))
                        else:
                            converted.append(_clamp_byte(float(part[:-1]) * 2.55))
                    else:
                        if index == 3:
                            converted.append(_clamp_byte(float(part) * 255))
                        else:
                            converted.append(_clamp_byte(part))
                if len(converted) == 3:
                    converted.append(255)
                return tuple(converted)
    raise ValueError(f"unsupported colour: {value!r}")


def mix_color(first, second, ratio: float) -> tuple[int, int, int, int]:
    """Linear mix of two colours; ``ratio`` 0 -> first, 1 -> second."""

    ratio = max(0.0, min(1.0, float(ratio)))
    a = parse_color(first)
    b = parse_color(second)
    return tuple(round(a[i] + (b[i] - a[i]) * ratio) for i in range(4))


def relative_luminance(color) -> float:
    r, g, b, _ = parse_color(color)

    def channel(v: int) -> float:
        c = v / 255.0
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4

    return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b)


def contrast_ratio(first, second) -> float:
    l1 = relative_luminance(first)
    l2 = relative_luminance(second)
    high, low = max(l1, l2), min(l1, l2)
    return round((high + 0.05) / (low + 0.05), 3)


# ---------------------------------------------------------------------------
# glyph metrics (portable; used for wrapping before any font is loaded)
# ---------------------------------------------------------------------------

_ZERO_WIDTH = {"​", "‌", "‍", "﻿", "︎", "️"}
_NARROW = set("iljI.,:;'!|`()[]{}")
_HALF = set("fjrt/\\-")
_WIDE = set("mwMW@%&")
_UPPER = set("ABCDEFGHIJKLMNOPQRSTUVWXYZ")
_DIGITS = set("0123456789")
_SPACE = set(" \t            ")

_ASCII_FACTORS = {
    " ": 0.30,
    "i": 0.28,
    "l": 0.28,
    "j": 0.29,
    "I": 0.33,
    ".": 0.28,
    ",": 0.28,
    ":": 0.30,
    ";": 0.30,
    "'": 0.22,
    "!": 0.30,
    "|": 0.26,
    "`": 0.35,
    "(": 0.35,
    ")": 0.35,
    "[": 0.35,
    "]": 0.35,
    "{": 0.36,
    "}": 0.36,
    "f": 0.35,
    "t": 0.37,
    "r": 0.39,
    "/": 0.42,
    "\\": 0.42,
    "-": 0.38,
    '"': 0.42,
    "m": 0.86,
    "w": 0.80,
    "M": 0.88,
    "W": 0.94,
    "@": 0.98,
    "%": 0.86,
    "&": 0.82,
    "0": 0.57,
    "1": 0.44,
    "2": 0.54,
    "3": 0.54,
    "4": 0.58,
    "5": 0.54,
    "6": 0.56,
    "7": 0.52,
    "8": 0.57,
    "9": 0.56,
}

# Punctuation that may not start a line (kinsoku shori).
_NO_LINE_START = set(
    "，。、；：！？）】」』〉》〕｝’”…—·,.;:!?)]}>%‰℃”’"
)
# Punctuation that may not end a line.
_NO_LINE_END = set("（【「『〈《〔｛‘“([{<")


def char_advance(ch: str, font_size: float) -> float:
    """Approximate advance width of one character in pixels."""

    if not ch or ch in _ZERO_WIDTH:
        return 0.0
    if unicodedata.combining(ch):
        return 0.0
    if ch in _SPACE:
        return font_size * 0.30
    if ch in _ASCII_FACTORS:
        return font_size * _ASCII_FACTORS[ch]
    code = ord(ch)
    if 0x1F000 <= code <= 0x1FAFF or 0x2600 <= code <= 0x27BF:
        return font_size * 1.0  # emoji
    width_class = unicodedata.east_asian_width(ch)
    if width_class in ("W", "F"):
        return font_size * 1.0
    if width_class == "A":
        return font_size * 0.78
    if ch in _NARROW:
        return font_size * 0.30
    if ch in _HALF:
        return font_size * 0.40
    if ch in _WIDE:
        return font_size * 0.86
    if ch in _UPPER:
        return font_size * 0.64
    if ch in _DIGITS:
        return font_size * 0.56
    return font_size * 0.52


def text_advance(text: str, font_size: float, letter_spacing: float = 0.0) -> float:
    total = 0.0
    clusters = grapheme_clusters(text)
    for index, cluster in enumerate(clusters):
        total += char_advance(cluster[0], font_size)
        # combining marks / ZWJ sequences do not add advance per cluster
        if letter_spacing and index < len(clusters) - 1:
            total += letter_spacing
    return total


def grapheme_clusters(text: str) -> list[str]:
    """Small grapheme splitter: base char + combining marks / ZWJ chains."""

    clusters: list[str] = []
    current = ""
    join_next = False
    for ch in text:
        if not current:
            current = ch
            join_next = False
            continue
        if (
            unicodedata.combining(ch)
            or ch in _ZERO_WIDTH
            or ch in ("⃣",)
            or (0x1F3FB <= ord(ch) <= 0x1F3FF)
            or join_next
            or (current.endswith("‍"))
        ):
            current += ch
            join_next = ch == "‍"
            continue
        clusters.append(current)
        current = ch
        join_next = ch == "‍"
    if current:
        clusters.append(current)
    return clusters


def is_wide(ch: str) -> bool:
    if not ch:
        return False
    return unicodedata.east_asian_width(ch) in ("W", "F") or 0x1F000 <= ord(ch) <= 0x1FAFF


# ---------------------------------------------------------------------------
# canvas
# ---------------------------------------------------------------------------


class Canvas:
    """An RGBA pixel buffer with deterministic compositing primitives."""

    __slots__ = ("width", "height", "pixels", "text_bbox")

    def __init__(self, width: int, height: int, fill=(0, 0, 0, 255)):
        width = int(width)
        height = int(height)
        if width <= 0 or height <= 0:
            raise ValueError("canvas dimensions must be positive")
        if width * height > 80_000_000:
            raise ValueError("canvas is unreasonably large")
        self.width = width
        self.height = height
        self.text_bbox = None
        r, g, b, a = parse_color(fill, (0, 0, 0, 255))
        self.pixels = bytearray(bytes((r, g, b, a)) * (width * height))

    def mark_text_box(self, x0, y0, x1, y1) -> None:
        """Grow the union of every text block's drawn geometry."""

        x0, y0 = int(math.floor(x0)), int(math.floor(y0))
        x1, y1 = int(math.ceil(x1)), int(math.ceil(y1))
        if self.text_bbox is None:
            self.text_bbox = [x0, y0, x1, y1]
        else:
            box = self.text_bbox
            box[0] = min(box[0], x0)
            box[1] = min(box[1], y0)
            box[2] = max(box[2], x1)
            box[3] = max(box[3], y1)

    # -- basic access ----------------------------------------------------
    def copy(self) -> "Canvas":
        clone = Canvas.__new__(Canvas)
        clone.width = self.width
        clone.height = self.height
        clone.pixels = bytearray(self.pixels)
        clone.text_bbox = list(self.text_bbox) if self.text_bbox else None
        return clone

    @classmethod
    def from_pil(cls, image) -> "Canvas":
        """Build a canvas from a Pillow image (used by the image decoder)."""

        rgba = image.convert("RGBA")
        canvas = cls(rgba.width, rgba.height, (0, 0, 0, 0))
        canvas.pixels[:] = bytearray(rgba.tobytes())
        return canvas

    def get_pixel(self, x: int, y: int) -> tuple[int, int, int, int]:
        if x < 0 or y < 0 or x >= self.width or y >= self.height:
            return (0, 0, 0, 0)
        index = (y * self.width + x) * 4
        data = self.pixels
        return (data[index], data[index + 1], data[index + 2], data[index + 3])

    def _blend_span(self, y: int, x_start: int, x_end: int, color, alpha: float) -> None:
        if y < 0 or y >= self.height:
            return
        x_start = max(0, int(math.floor(x_start)))
        x_end = min(self.width, int(math.ceil(x_end)))
        if x_end <= x_start:
            return
        r, g, b, a = parse_color(color)
        alpha = max(0.0, min(1.0, alpha))
        src_a = (a / 255.0) * alpha
        if src_a <= 0:
            return
        if src_a >= 0.999:
            start = (y * self.width + x_start) * 4
            span = bytes((r, g, b, 255)) * (x_end - x_start)
            self.pixels[start : start + len(span)] = span
            return
        data = self.pixels
        inv = 1.0 - src_a
        for x in range(x_start, x_end):
            index = (y * self.width + x) * 4
            dst_a = data[index + 3] / 255.0
            out_a = src_a + dst_a * inv
            if out_a <= 0.0:
                data[index : index + 4] = b"\x00\x00\x00\x00"
                continue
            data[index] = round((r * src_a + data[index] * dst_a * inv) / out_a)
            data[index + 1] = round(
                (g * src_a + data[index + 1] * dst_a * inv) / out_a
            )
            data[index + 2] = round(
                (b * src_a + data[index + 2] * dst_a * inv) / out_a
            )
            data[index + 3] = round(out_a * 255)

    def put_pixel(self, x: int, y: int, color, alpha: float = 1.0) -> None:
        self._blend_span(y, x, x + 1, color, alpha)

    # -- shapes ----------------------------------------------------------
    def fill_rect(self, x: int, y: int, width: int, height: int, color, alpha=1.0):
        x0 = max(0, int(x))
        y0 = max(0, int(y))
        x1 = min(self.width, int(x) + int(width))
        y1 = min(self.height, int(y) + int(height))
        r, g, b, a = parse_color(color)
        alpha = max(0.0, min(1.0, alpha))
        src_a = (a / 255.0) * alpha
        if src_a >= 0.999:
            span = bytes((r, g, b, 255)) * (x1 - x0)
            for row in range(y0, y1):
                start = (row * self.width + x0) * 4
                self.pixels[start : start + len(span)] = span
        elif src_a > 0:
            for row in range(y0, y1):
                self._blend_span(row, x0, x1, color, alpha)
        return self

    def fill_rounded_rect(
        self,
        x: int,
        y: int,
        width: int,
        height: int,
        radius: float,
        color,
        alpha: float = 1.0,
    ):
        x0, y0 = int(x), int(y)
        x1, y1 = x0 + int(width), y0 + int(height)
        radius = max(0.0, min(float(radius), min(width, height) / 2.0))
        if radius <= 0.5:
            return self.fill_rect(x0, y0, width, height, color, alpha)
        r = radius
        top = y0 + r
        bottom = y1 - r
        left = x0 + r
        right = x1 - r
        row_start = max(0, y0)
        row_end = min(self.height, y1)
        for row in range(row_start, row_end):
            yc = row + 0.5
            if top <= yc <= bottom:
                xa, xb = x0, x1
            elif yc < top:
                dy = top - yc
                if dy > r:
                    continue
                dx = math.sqrt(max(0.0, r * r - dy * dy))
                xa, xb = left - dx, right + dx
            else:
                dy = yc - bottom
                if dy > r:
                    continue
                dx = math.sqrt(max(0.0, r * r - dy * dy))
                xa, xb = left - dx, right + dx
            self._blend_coverage(row, xa, xb, color, alpha)
        return self

    def _blend_coverage(self, row: int, xa: float, xb: float, color, alpha: float):
        """Paint ``[xa, xb)`` on one row with horizontal anti-aliasing only."""

        xa = max(0.0, xa)
        xb = min(float(self.width), xb)
        if xb <= xa:
            return
        first = int(math.floor(xa))
        last = int(math.ceil(xb))
        if last <= first:
            return
        if last - 1 == first:
            self._blend_span(row, first, last, color, alpha * (xb - xa))
            return
        self._blend_span(row, first, first + 1, color, alpha * min(1.0, first + 1 - xa))
        if last - 1 > first + 1:
            self._blend_span(row, first + 1, last - 1, color, alpha)
        self._blend_span(row, last - 1, last, color, alpha * min(1.0, xb - (last - 1)))

    def fill_circle(self, cx: float, cy: float, radius: float, color, alpha=1.0):
        radius = max(0.0, float(radius))
        if radius <= 0:
            return self
        if alpha < 0.02:
            # A barely visible decorative disc cannot affect the rendered
            # bytes at 8 bits per channel; skip the expensive per-pixel pass.
            return self
        y_start = max(0, int(math.floor(cy - radius)))
        y_end = min(self.height, int(math.ceil(cy + radius)) + 1)
        for row in range(y_start, y_end):
            yc = row + 0.5
            dy = yc - cy
            if abs(dy) > radius:
                continue
            dx = math.sqrt(max(0.0, radius * radius - dy * dy))
            self._blend_coverage(row, cx - dx, cx + dx, color, alpha)
        return self

    def draw_ring(
        self,
        cx: float,
        cy: float,
        radius: float,
        thickness: float,
        color,
        alpha=1.0,
    ):
        outer = max(0, int(math.ceil(radius + thickness / 2)))
        inner = max(0.0, radius - thickness / 2)
        outer_radius = radius + thickness / 2
        for dy in range(-outer, outer + 1):
            for dx in range(-outer, outer + 1):
                distance = math.hypot(dx, dy)
                if inner <= distance <= outer_radius:
                    self.put_pixel(
                        int(cx) + dx, int(cy) + dy, color, alpha
                    )
        return self

    def linear_gradient(self, first, second, horizontal: bool = False, gamma=1.0):
        a = parse_color(first)
        b = parse_color(second)
        span = max(1, (self.width if horizontal else self.height) - 1)
        for index in range(span + 1):
            ratio = (index / span) ** max(0.01, float(gamma))
            color = tuple(round(a[i] + (b[i] - a[i]) * ratio) for i in range(4))
            if horizontal:
                start = index * 4
                for row in range(self.height):
                    offset = (row * self.width) * 4 + start
                    self.pixels[offset : offset + 4] = bytes(color)
            else:
                start = (index * self.width) * 4
                self.pixels[start : start + self.width * 4] = bytes(color) * self.width
        return self

    def gradient_stops(self, stops, horizontal: bool = False):
        """Paint a multi-stop gradient (list of ``(ratio, colour)``)."""

        if not stops:
            return self
        normalised = sorted(
            ((max(0.0, min(1.0, float(pos))), parse_color(color)) for pos, color in stops),
            key=lambda item: item[0],
        )
        length = self.width if horizontal else self.height
        for index in range(length):
            ratio = index / max(1, length - 1)
            color = normalised[-1][1]
            for stop_index in range(len(normalised) - 1):
                left_pos, left_color = normalised[stop_index]
                right_pos, right_color = normalised[stop_index + 1]
                if left_pos <= ratio <= right_pos:
                    local = 0.0 if right_pos == left_pos else (ratio - left_pos) / (
                        right_pos - left_pos
                    )
                    color = tuple(
                        round(left_color[i] + (right_color[i] - left_color[i]) * local)
                        for i in range(4)
                    )
                    break
            if ratio < normalised[0][0]:
                color = normalised[0][1]
            if horizontal:
                for row in range(self.height):
                    offset = (row * self.width + index) * 4
                    self.pixels[offset : offset + 4] = bytes(color)
            else:
                start = index * self.width * 4
                self.pixels[start : start + self.width * 4] = bytes(color) * self.width
        return self

    # -- image composition ----------------------------------------------
    def blit(
        self,
        source: "Canvas",
        x: int,
        y: int,
        alpha: float = 1.0,
        circular: bool = False,
    ):
        x, y = int(x), int(y)
        alpha = max(0.0, min(1.0, alpha))
        for sy in range(source.height):
            ty = y + sy
            if ty < 0 or ty >= self.height:
                continue
            for sx in range(source.width):
                tx = x + sx
                if tx < 0 or tx >= self.width:
                    continue
                if circular:
                    dx = sx + 0.5 - source.width / 2
                    dy = sy + 0.5 - source.height / 2
                    if math.hypot(dx, dy) > min(source.width, source.height) / 2:
                        continue
                si = (sy * source.width + sx) * 4
                sr = source.pixels[si]
                sg = source.pixels[si + 1]
                sb = source.pixels[si + 2]
                sa = source.pixels[si + 3] / 255.0 * alpha
                if sa <= 0:
                    continue
                di = (ty * self.width + tx) * 4
                data = self.pixels
                da = data[di + 3] / 255.0
                out_a = sa + da * (1 - sa)
                if out_a <= 0:
                    data[di : di + 4] = b"\x00\x00\x00\x00"
                    continue
                data[di] = round((sr * sa + data[di] * da * (1 - sa)) / out_a)
                data[di + 1] = round((sg * sa + data[di + 1] * da * (1 - sa)) / out_a)
                data[di + 2] = round((sb * sa + data[di + 2] * da * (1 - sa)) / out_a)
                data[di + 3] = round(out_a * 255)
        return self

    def scaled(self, width: int, height: int) -> "Canvas":
        """Bilinear resize (deterministic, adequate for avatars)."""

        width = max(1, int(width))
        height = max(1, int(height))
        if width == self.width and height == self.height:
            return self.copy()
        target = Canvas(width, height, (0, 0, 0, 0))
        src = self.pixels
        sw, sh = self.width, self.height
        for ty in range(height):
            src_y = (ty + 0.5) * sh / height - 0.5
            y0 = max(0, min(sh - 1, int(math.floor(src_y))))
            y1 = min(sh - 1, y0 + 1)
            fy = max(0.0, min(1.0, src_y - y0))
            for tx in range(width):
                src_x = (tx + 0.5) * sw / width - 0.5
                x0 = max(0, min(sw - 1, int(math.floor(src_x))))
                x1 = min(sw - 1, x0 + 1)
                fx = max(0.0, min(1.0, src_x - x0))
                out = [0.0, 0.0, 0.0, 0.0]
                for weight, px, py in (
                    ((1 - fx) * (1 - fy), x0, y0),
                    (fx * (1 - fy), x1, y0),
                    ((1 - fx) * fy, x0, y1),
                    (fx * fy, x1, y1),
                ):
                    index = (py * sw + px) * 4
                    for channel in range(4):
                        out[channel] += src[index + channel] * weight
                index = (ty * width + tx) * 4
                target.pixels[index : index + 4] = bytes(
                    max(0, min(255, round(v))) for v in out
                )
        return target

    # -- output ----------------------------------------------------------
    def to_png(self) -> bytes:
        return encode_png(self)

    def save(self, path) -> str:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(self.to_png())
        return str(target)

    def sha256(self) -> str:
        return hashlib.sha256(self.pixels).hexdigest()

    def pixel_sha256(self) -> str:
        return self.sha256()

    def ink_stats(self, step: int = 2, background=None) -> dict:
        """Coverage statistics sampled every ``step`` pixels."""

        step = max(1, int(step))
        if background is None:
            background = self.get_pixel(0, 0)
        br, bg, bb, ba = parse_color(background)
        total = 0
        ink = 0
        alpha_pixels = 0
        min_x, min_y = self.width, self.height
        max_x = max_y = -1
        sum_r = sum_g = sum_b = 0
        colors: dict[tuple[int, int, int], int] = {}
        for y in range(0, self.height, step):
            for x in range(0, self.width, step):
                index = (y * self.width + x) * 4
                r = self.pixels[index]
                g = self.pixels[index + 1]
                b = self.pixels[index + 2]
                a = self.pixels[index + 3]
                total += 1
                sum_r += r
                sum_g += g
                sum_b += b
                if a > 0:
                    alpha_pixels += 1
                if abs(r - br) + abs(g - bg) + abs(b - bb) > 24 or abs(a - ba) > 8:
                    ink += 1
                    if x < min_x:
                        min_x = x
                    if x > max_x:
                        max_x = x
                    if y < min_y:
                        min_y = y
                    if y > max_y:
                        max_y = y
                key = (r // 16, g // 16, b // 16)
                colors[key] = colors.get(key, 0) + 1
        top = sorted(colors.items(), key=lambda item: (-item[1], item[0]))[:8]
        return {
            "sampled_pixels": total,
            "ink_pixels": ink,
            "ink_ratio": round(ink / total, 6) if total else 0.0,
            "opaque_ratio": round(alpha_pixels / total, 6) if total else 0.0,
            "mean_rgb": [
                round(sum_r / total, 2) if total else 0.0,
                round(sum_g / total, 2) if total else 0.0,
                round(sum_b / total, 2) if total else 0.0,
            ],
            "ink_bbox": (
                [min_x, min_y, max_x + 1, max_y + 1] if max_x >= 0 else None
            ),
            "color_buckets": len(colors),
            "dominant_buckets": [
                {"rgb": [key[0] * 16 + 8, key[1] * 16 + 8, key[2] * 16 + 8], "count": count}
                for key, count in top
            ],
            "background": [br, bg, bb, ba],
        }

    def to_rgb_preview(self, max_width: int = 48, max_height: int = 24) -> list[str]:
        """Tiny ASCII preview (useful for debugging / audits)."""

        max_width = max(1, int(max_width))
        max_height = max(1, int(max_height))
        out: list[str] = []
        ramp = " .:-=+*#%@"
        for row in range(max_height):
            y = min(self.height - 1, int(row * self.height / max_height))
            line = []
            for col in range(max_width):
                x = min(self.width - 1, int(col * self.width / max_width))
                r, g, b, a = self.get_pixel(x, y)
                luminance = (0.2126 * r + 0.7152 * g + 0.0722 * b) / 255
                line.append(ramp[min(len(ramp) - 1, int(luminance * len(ramp)))])
            out.append("".join(line))
        return out


# ---------------------------------------------------------------------------
# PNG encoding / decoding
# ---------------------------------------------------------------------------


def _png_chunk(kind: bytes, payload: bytes) -> bytes:
    crc = zlib.crc32(kind + payload) & 0xFFFFFFFF
    return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", crc)


def encode_png(canvas: Canvas, level: int = 6) -> bytes:
    if not isinstance(canvas, Canvas):
        raise TypeError("encode_png expects a Canvas")
    if _HAS_PILLOW:
        encoded = _encode_png_pillow(canvas, level)
        if encoded is not None:
            return encoded
    raw = bytearray()
    stride = canvas.width * 4
    data = canvas.pixels
    for row in range(canvas.height):
        raw.append(0)  # filter: none -> deterministic and fast
        start = row * stride
        raw += data[start : start + stride]
    header = struct.pack(">IIBBBBB", canvas.width, canvas.height, 8, 6, 0, 0, 0)
    compressed = zlib.compress(bytes(raw), level)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", header)
        + _png_chunk(b"IDAT", compressed)
        + _png_chunk(b"IEND", b"")
    )


def _encode_png_pillow(canvas: Canvas, level: int):  # pragma: no cover - optional
    """Fast path; Pillow emits no timestamps, so output stays deterministic."""

    try:
        import io

        image = _PILImage.frombytes(
            "RGBA", (canvas.width, canvas.height), bytes(canvas.pixels)
        )
        buffer = io.BytesIO()
        image.save(
            buffer,
            format="PNG",
            compress_level=max(0, min(9, int(level))),
            optimize=False,
        )
        return buffer.getvalue()
    except Exception:
        return None


def _paeth(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def decode_png(data: bytes) -> Canvas | None:
    """Decode non-interlaced 8-bit RGB/RGBA PNGs (best effort)."""

    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        return None
    pos = 8
    width = height = None
    bit_depth = color_type = interlace = None
    compressed = bytearray()
    try:
        while pos + 8 <= len(data):
            length = struct.unpack(">I", data[pos : pos + 4])[0]
            kind = data[pos + 4 : pos + 8]
            payload = data[pos + 8 : pos + 8 + length]
            pos += 12 + length
            if kind == b"IHDR":
                width, height, bit_depth, color_type, _, _, interlace = struct.unpack(
                    ">IIBBBBB", payload
                )
            elif kind == b"IDAT":
                compressed += payload
            elif kind == b"IEND":
                break
        if width is None or bit_depth != 8 or interlace != 0:
            return None
        channels = {0: 1, 2: 3, 4: 2, 6: 4}.get(color_type)
        if channels is None:
            return None
        raw = zlib.decompress(bytes(compressed))
        stride = width * channels
        expected = (stride + 1) * height
        if len(raw) < expected:
            return None
        canvas = Canvas(width, height, (0, 0, 0, 0))
        previous = bytearray(stride)
        offset = 0
        for row in range(height):
            filter_type = raw[offset]
            offset += 1
            line = bytearray(raw[offset : offset + stride])
            offset += stride
            if filter_type == 1:
                for i in range(channels, stride):
                    line[i] = (line[i] + line[i - channels]) & 0xFF
            elif filter_type == 2:
                for i in range(stride):
                    line[i] = (line[i] + previous[i]) & 0xFF
            elif filter_type == 3:
                for i in range(stride):
                    left = line[i - channels] if i >= channels else 0
                    line[i] = (line[i] + ((left + previous[i]) >> 1)) & 0xFF
            elif filter_type == 4:
                for i in range(stride):
                    left = line[i - channels] if i >= channels else 0
                    up_left = previous[i - channels] if i >= channels else 0
                    line[i] = (line[i] + _paeth(left, previous[i], up_left)) & 0xFF
            elif filter_type != 0:
                return None
            previous = line
            base = row * width * 4
            if channels == 4:
                canvas.pixels[base : base + width * 4] = bytes(line)
            else:
                for x in range(width):
                    src = x * channels
                    dst = base + x * 4
                    if channels == 3:
                        canvas.pixels[dst : dst + 3] = line[src : src + 3]
                        canvas.pixels[dst + 3] = 255
                    elif channels == 2:
                        grey = line[src]
                        canvas.pixels[dst : dst + 3] = bytes((grey, grey, grey))
                        canvas.pixels[dst + 3] = line[src + 1]
                    else:
                        grey = line[src]
                        canvas.pixels[dst : dst + 3] = bytes((grey, grey, grey))
                        canvas.pixels[dst + 3] = 255
        return canvas
    except Exception:
        return None


def decode_image(data) -> Canvas | None:
    """Decode bytes/path into a Canvas; uses Pillow for non-PNG formats."""

    if isinstance(data, Canvas):
        return data
    if isinstance(data, (str, os.PathLike)):
        path = Path(data)
        if not path.is_file():
            return None
        try:
            raw = path.read_bytes()
        except OSError:
            return None
    elif isinstance(data, (bytes, bytearray, memoryview)):
        raw = bytes(data)
    else:
        return None
    canvas = decode_png(raw)
    if canvas is not None:
        return canvas
    if _HAS_PILLOW:
        try:  # pragma: no cover - depends on Pillow
            with _PILImage.open(_io_bytes(raw)) as image:
                image = image.convert("RGBA")
                return Canvas.from_pil(image)
        except Exception:
            return None
    return None


def _io_bytes(raw: bytes):
    import io

    return io.BytesIO(raw)


# ---------------------------------------------------------------------------
# text rasterisation
# ---------------------------------------------------------------------------


_PROBE_CHAR = "\U0010fffd"  # private-use code point, almost never mapped


@lru_cache(maxsize=64)
def _font_has_glyph(path: str, ch: str, size: int = 32) -> bool:
    """Cheap coverage probe: compare the rendered glyph with .notdef."""

    try:  # pragma: no cover - depends on Pillow
        font = _PILFont.truetype(path, size)
        box = size + 16

        def signature(sample):
            image = _PILImage.new("L", (box, box), 0)
            _PILDraw.Draw(image).text((4, 4), sample, font=font, fill=255)
            return bytes(image.tobytes())  # pragma: no cover

        fallback = signature(_PROBE_CHAR)
        return signature(ch) != fallback
    except Exception:
        return False


def _font_candidates() -> tuple[list[str], list[str], list[str]]:
    regular = []
    bold = []
    emoji = []
    env_font = os.environ.get("SHARECARD_FONT")
    if env_font:
        regular.append(env_font)
        bold.append(env_font)
    regular += [
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJKsc-Regular.otf",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansSC-Regular.ttf",
        "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
        "/usr/share/fonts/truetype/arphic/uming.ttc",
        "/mnt/c/Windows/Fonts/Deng.ttf",
        "/mnt/c/Windows/Fonts/msyh.ttc",
        "/mnt/c/Windows/Fonts/simhei.ttf",
        "/mnt/c/Windows/Fonts/NotoSansSC-VF.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ]
    bold += [
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJKsc-Bold.otf",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansSC-Bold.ttf",
        "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
        "/mnt/c/Windows/Fonts/Dengb.ttf",
        "/mnt/c/Windows/Fonts/msyhbd.ttc",
        "/mnt/c/Windows/Fonts/simhei.ttf",
        "/mnt/c/Windows/Fonts/NotoSansSC-VF.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    ]
    emoji += [
        "/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf",
        "/usr/share/fonts/truetype/noto-emoji/NotoColorEmoji.ttf",
        "/mnt/c/Windows/Fonts/seguiemj.ttf",
    ]
    deduped = lambda items: [item for index, item in enumerate(items) if item not in items[:index]]
    return deduped(regular), deduped(bold), deduped(emoji)


def _pick_cjk_font_path() -> str | None:
    """Best available CJK-capable regular font (probed once per process)."""

    regular_candidates, _bold, _emoji = _font_candidates()
    existing = [path for path in regular_candidates if Path(path).is_file()]
    for path in existing:
        if _font_has_glyph(path, "中"):
            return path
    return None


_cjk_font_path = None
_cjk_font_probed = False


def _cjk_font() -> str | None:
    global _cjk_font_path, _cjk_font_probed
    if not _cjk_font_probed:
        _cjk_font_path = _pick_cjk_font_path()
        _cjk_font_probed = True
    return _cjk_font_path


class TextEngine:
    """Draw text; Pillow when available, deterministic pseudo-glyphs otherwise."""

    def __init__(self, regular_font=None, bold_font=None, emoji_font=None,
                 enable_pillow=True):
        self._regular_path = regular_font
        self._bold_path = bold_font
        self._emoji_path = emoji_font
        self._font_cache: dict[tuple[str, int], object] = {}
        self._resolved = None
        self._cjk_hint = None
        self._emoji = None
        self._coverage: dict[str, bool] = {}
        self._pillow_ok = bool(enable_pillow and _HAS_PILLOW)
        if self._pillow_ok:
            try:  # pragma: no cover - depends on Pillow/fonts
                self._resolve_fonts()
            except Exception:
                self._pillow_ok = False
        self.name = "pillow" if self._pillow_ok else "builtin"

    # -- construction ----------------------------------------------------
    def _resolve_fonts(self):
        if self._resolved is not None:
            return self._resolved
        regular_candidates, bold_candidates, emoji_candidates = _font_candidates()

        def pick(explicit, candidates, require_char):
            if explicit and Path(explicit).is_file():
                return explicit
            existing = [path for path in candidates if Path(path).is_file()]
            if not existing:
                return None
            # Prefer a font that actually covers the script we are about to
            # draw; this is what stops CJK titles rendering as tofu.
            for path in existing:
                if self._covers(path, require_char):
                    self._cjk_hint = path
                    return path
            return existing[0]

        regular = pick(self._regular_path, regular_candidates, "中")
        if not regular:
            raise RuntimeError("no usable font found")
        bold = pick(self._bold_path, bold_candidates, "中") or regular
        emoji = self._first_emoji_font(emoji_candidates)
        self._resolved = (regular, bold)
        self._emoji = emoji
        return self._resolved

    def _first_emoji_font(self, emoji_candidates):
        explicit = self._emoji_path
        if explicit and Path(explicit).is_file():
            return explicit
        for path in emoji_candidates:
            if Path(path).is_file() and self._covers(path, "\U0001F600"):
                return path
        return None

    def _covers(self, path: str, ch: str) -> bool:
        key = f"{path}|{ch}"
        if key not in self._coverage:
            self._coverage[key] = _font_has_glyph(path, ch)
        return self._coverage[key]

    def _font(self, size: int, weight: str):
        regular, bold = self._resolve_fonts()
        path = bold if weight == "bold" else regular
        key = (path, int(max(6, size)))
        if key not in self._font_cache:
            self._font_cache[key] = _PILFont.truetype(path, key[1])
        return self._font_cache[key]

    def _has_cjk_font(self) -> bool:
        regular, bold = self._resolve_fonts()
        return self._covers(regular, "中")

    # -- measurement -----------------------------------------------------
    def measure(self, text: str, size: float, weight: str = "regular") -> float:
        text = text or ""
        if not text:
            return 0.0
        if not self._pillow_ok:
            return text_advance(text, size)
        try:  # pragma: no cover - depends on Pillow
            font = self._font(round(size), weight)
            width = float(font.getlength(text))
            if width > 0:
                return width
        except Exception:
            pass
        return text_advance(text, size)

    def line_height(self, size: float) -> float:
        return round(size * 1.34, 2)

    def fits(self, text: str, size: float, max_width: float, weight="regular") -> bool:
        return self.measure(text, size, weight) <= max_width + 0.5

    # -- drawing ---------------------------------------------------------
    def draw(
        self,
        canvas: Canvas,
        text: str,
        x: float,
        y: float,
        size: float,
        color,
        weight: str = "regular",
        max_width: float | None = None,
        align: str = "left",
        min_size: float = 8.0,
        alpha: float = 1.0,
    ) -> dict:
        text = text or ""
        requested = max(min_size, float(size))
        final_size = requested
        width = self.measure(text, final_size, weight)
        shrunk = False
        if max_width is not None and max_width > 0:
            while width > max_width and final_size > min_size:
                ratio = max_width / width
                final_size = max(min_size, round(final_size * ratio * 0.985, 2))
                width = self.measure(text, final_size, weight)
                shrunk = True
            if width > max_width and text:
                # Last resort: trim the string (never let ink escape the card).
                trimmed = text
                while trimmed and self.measure(trimmed, final_size, weight) > max_width:
                    trimmed = trimmed[:-1]
                text = trimmed
                width = self.measure(text, final_size, weight)
                shrunk = True
        if align == "center":
            draw_x = x + max(0.0, ((max_width or width) - width) / 2)
        elif align == "right":
            draw_x = x + max(0.0, ((max_width or width) - width))
        else:
            draw_x = x
        if text:
            if self._pillow_ok:
                self._draw_pillow(
                    canvas, text, draw_x, y, final_size, color, weight, alpha
                )
            else:
                self._draw_builtin(
                    canvas, text, draw_x, y, final_size, color, alpha
                )
            canvas.mark_text_box(
                draw_x, y, draw_x + width, y + final_size * 1.05
            )
        return {
            "text": text,
            "size": final_size,
            "requested_size": requested,
            "width": round(width, 2),
            "height": round(final_size * 0.74, 2),
            "shrunk": shrunk,
            "align": align,
            "x": round(draw_x, 2),
            "y": round(float(y), 2),
            "engine": self.name,
        }

    # -- backends --------------------------------------------------------
    def _segments(self, text):
        """Split text into ``(kind, run)`` where kind is 'emoji' or 'text'."""

        runs = []
        current_kind = None
        current = []
        for cluster in grapheme_clusters(text):
            code = ord(cluster[0])
            kind = (
                "emoji"
                if 0x1F000 <= code <= 0x1FAFF
                or 0x2600 <= code <= 0x27BF
                or 0x1F1E6 <= code <= 0x1F1FF
                else "text"
            )
            if kind != current_kind and current:
                runs.append((current_kind, "".join(current)))
                current = []
            current_kind = kind
            current.append(cluster)
        if current:
            runs.append((current_kind, "".join(current)))
        return runs

    def _draw_pillow(self, canvas, text, x, y, size, color, weight, alpha):  # pragma: no cover
        image = _PILImage.frombytes("RGBA", (canvas.width, canvas.height), bytes(canvas.pixels))
        overlay = _PILImage.new("RGBA", image.size, (0, 0, 0, 0))
        draw = _PILDraw.Draw(overlay)
        r, g, b, a = parse_color(color)
        fill = (r, g, b, max(0, min(255, round(a * alpha))))
        cursor = x
        emoji_used = False
        for kind, run in self._segments(text):
            if kind == "emoji" and self._emoji and self._covers(self._emoji, run[0]):
                emoji_font = self._emoji_font(round(size))
                if emoji_font is not None:
                    draw.text((round(cursor), round(y)), run, font=emoji_font,
                              fill=fill, anchor="lt")
                    cursor += float(emoji_font.getlength(run))
                    emoji_used = True
                    continue
            # A CJK run with no CJK-capable font would render as tofu; use the
            # deterministic block fallback for that run instead.
            first = next((ch for ch in run if not ch.isspace()), "")
            if first and 0x2E80 <= ord(first) <= 0x9FFF and not self._covers(
                self._resolve_fonts()[0], first
            ):
                self._draw_builtin(canvas, run, cursor, y, size, color, alpha)
                cursor += text_advance(run, size)
                continue
            font = self._font(round(size), weight)
            draw.text((round(cursor), round(y)), run, font=font, fill=fill, anchor="lt")
            cursor += float(font.getlength(run))
        image = _PILImage.alpha_composite(image, overlay)
        canvas.pixels[:] = image.tobytes()

    def _emoji_font(self, size: int):
        if not self._emoji:
            return None
        key = (self._emoji, int(max(6, size)))
        if key not in self._font_cache:
            try:
                self._font_cache[key] = _PILFont.truetype(self._emoji, key[1])
            except Exception:
                return None
        return self._font_cache[key]

    def _draw_builtin(self, canvas, text, x, y, size, color, alpha):
        r, g, b, _a = parse_color(color)
        color_with_alpha = (r, g, b, 255)
        cap = size * 0.66
        top = y + size * 0.12
        cursor = x
        for cluster in grapheme_clusters(text):
            advance = char_advance(cluster[0], size)
            if cluster[0].isspace():
                cursor += advance
                continue
            width = max(2.0, advance * 0.80)
            canvas.fill_rounded_rect(
                int(round(cursor)), int(round(top)), int(round(width)),
                int(round(cap)), max(1.0, size * 0.10), color_with_alpha, alpha,
            )
            # deterministic inner strokes derived from the code point
            seed = sum(ord(ch) for ch in cluster) or 1
            inset = width * 0.18
            stroke = max(1.0, size * 0.055)
            if seed % 3 != 0:
                canvas.fill_rect(
                    int(round(cursor + inset)),
                    int(round(top + cap * 0.32)),
                    int(round(width - 2 * inset)),
                    int(round(stroke)),
                    (max(0, r - 90), max(0, g - 90), max(0, b - 90), 255),
                    alpha,
                )
            if seed % 2 == 0:
                canvas.fill_rect(
                    int(round(cursor + width * 0.44)),
                    int(round(top + cap * 0.20)),
                    int(round(stroke)),
                    int(round(cap * 0.60)),
                    (max(0, r - 90), max(0, g - 90), max(0, b - 90), 255),
                    alpha,
                )
            cursor += advance


# ---------------------------------------------------------------------------
# misc drawing helpers
# ---------------------------------------------------------------------------


def draw_qr(canvas: Canvas, x, y, size, seed: str, fg="#101828", bg="#FFFFFF", margin=8):
    """Draw a deterministic QR-looking module grid.

    This is a visual placeholder only - it is not a scannable QR code.  It is
    used when a real QR payload is not supplied so the footer keeps its
    expected weight and geometry.
    """

    x, y, size = int(x), int(y), int(size)
    canvas.fill_rounded_rect(x, y, size, size, max(2, size // 18), bg)
    digest = hashlib.sha256(str(seed).encode("utf-8")).digest() * 4
    modules = 25
    inner = size - 2 * margin
    cell = inner / modules
    fg_color = parse_color(fg)
    bits = []
    for byte in digest:
        for bit in range(8):
            bits.append((byte >> bit) & 1)
    for row in range(modules):
        for col in range(modules):
            if row < 7 and col < 7:
                if row in (0, 6) or col in (0, 6) or (2 <= row <= 4 and 2 <= col <= 4):
                    on = True
                else:
                    on = False
            elif row < 7 and col >= modules - 7:
                on = row in (0, 6) or col in (modules - 7, modules - 1) or (
                    2 <= row <= 4 and modules - 5 <= col <= modules - 3
                )
            elif row >= modules - 7 and col < 7:
                on = row in (modules - 7, modules - 1) or col in (0, 6) or (
                    modules - 5 <= row <= modules - 3 and 2 <= col <= 4
                )
            else:
                on = bits[(row * modules + col) % len(bits)] == 1
            if on:
                canvas.fill_rect(
                    int(round(x + margin + col * cell)),
                    int(round(y + margin + row * cell)),
                    max(1, int(round(cell))),
                    max(1, int(round(cell))),
                    fg_color,
                )


def draw_avatar_placeholder(
    canvas: Canvas,
    x,
    y,
    size,
    text: str,
    ring_color=None,
    background=("#334155", "#64748B"),
    text_color="#FFFFFF",
    engine: TextEngine | None = None,
):
    x, y, size = int(x), int(y), int(size)
    canvas.fill_rounded_rect(x, y, size, size, size / 2, background[0])
    if ring_color is not None:
        canvas.draw_ring(x + size / 2, y + size / 2, size / 2 - 2, max(2, size * 0.03), ring_color)
    initial = ""
    for ch in (text or "").strip():
        if ch.strip():
            initial = ch.upper()
            break
    if initial:
        engine = engine or TextEngine()
        engine.draw(
            canvas,
            initial,
            x,
            y + (size - size * 0.62) / 2 - size * 0.04,
            size * 0.62,
            text_color,
            weight="bold",
            max_width=size * 0.86,
            align="center",
        )
