"""Text layout: tokenising, wrapping, truncation and fitting.

The old renderer measured a title once and drew it on a single line, so a long
title simply ran off the card.  This module implements the layout stage that
runs *before* any pixels are touched:

* explicit newlines are always honoured;
* words are kept together for space-separated scripts, while CJK text is
  broken between characters;
* small Cyrillic/Latin words and numbers are not split unless they are longer
  than the whole line;
* closing punctuation never starts a line and opening punctuation never ends
  one (kinsoku);
* every line is measured with the real font engine, so the wrap decision and
  the drawn result agree;
* when a caller supplies a fixed line budget, the last line is truncated with
  an ellipsis and, if necessary, the font is shrunk in steps until the text
  fits.  Ink is never allowed to cross the content box.

The layout object is a plain dict so it serialises, hashes and compares well.
"""

from __future__ import annotations

import hashlib
import math
import unicodedata

from ._raster import (
    TextEngine,
    grapheme_clusters,
    is_wide,
    text_advance,
    _NO_LINE_END,
    _NO_LINE_START,
)

DEFAULT_FONT_SIZE = 44.0
DEFAULT_MIN_FONT_SIZE = 20.0
DEFAULT_MAX_LINES = 3
DEFAULT_LINE_HEIGHT_RATIO = 1.34
ELLIPSIS = "…"


# ---------------------------------------------------------------------------
# tokenising
# ---------------------------------------------------------------------------


def _is_space(ch: str) -> bool:
    return ch.isspace()


def tokenize(text: str) -> list[str]:
    """Split into layout tokens.

    Words stay whole; individual CJK/emoji clusters become their own tokens;
    whitespace runs become a single space token.  Explicit ``\\n`` is kept as
    its own token so the wrapper can force a line break.  Apostrophes and
    hyphens *inside* a word ("don't", "state-of-the-art") do not split it.
    """

    tokens: list[str] = []
    buffer: list[str] = []
    text = text or ""

    def flush():
        if buffer:
            tokens.append("".join(buffer))
            buffer.clear()

    pending_joiner = False
    for cluster in grapheme_clusters(text):
        ch = cluster[0]
        if ch == "\n":
            flush()
            pending_joiner = False
            tokens.append("\n")
        elif _is_space(ch):
            flush()
            pending_joiner = False
            tokens.append(" ")
        elif is_wide(ch) or len(cluster) > 1:
            flush()
            pending_joiner = False
            tokens.append(cluster)
        else:
            if pending_joiner:
                # continue the same word through the apostrophe/hyphen
                buffer.append(cluster)
                pending_joiner = False
            elif ch in ("'", "’", "-", "‐", "‑"):
                buffer.append(cluster)
                pending_joiner = True
            else:
                buffer.append(cluster)
    flush()

    # A trailing joiner at end of line stays attached to its word.
    return tokens


def _split_long_token(token: str) -> list[str]:
    """Break a token that cannot fit a line even on its own."""

    pieces: list[str] = []
    current = ""
    for cluster in grapheme_clusters(token):
        current += cluster
        if len(current) >= 1 and current:
            pieces.append(current)
            current = ""
    if current:
        pieces.append(current)
    return pieces or [token]


def _apply_kinsoku(line: list[str], next_token: str | None = None) -> tuple[list[str], list[str]]:
    """Move trailing "no-line-end" characters onto the next line."""

    if not line:
        return line, []
    moved: list[str] = []
    while line and line[-1] and line[-1][0] in _NO_LINE_END:
        moved.insert(0, line.pop())
    return line, moved


# ---------------------------------------------------------------------------
# truncation
# ---------------------------------------------------------------------------


def truncate_to_width(
    text: str, max_width: float, measure, ellipsis: str = ELLIPSIS,
    force: bool = False,
) -> str:
    """Trim ``text`` until ``text + ellipsis`` fits ``max_width``.

    ``force=True`` always appends the ellipsis, even when ``text`` already
    fits - used when additional lines were dropped, so a cut sentence is
    visibly marked as cut rather than silently ending mid-phrase.
    """

    if max_width <= 0:
        return ""
    if measure(text) <= max_width:
        if not force:
            return text
        if measure(text + ellipsis) <= max_width:
            return text.rstrip() + ellipsis
    clusters = grapheme_clusters(text)
    while clusters and measure("".join(clusters) + ellipsis) > max_width:
        clusters.pop()
    result = "".join(clusters).rstrip() + ellipsis
    return result


# ---------------------------------------------------------------------------
# the ladder / line builder
# ---------------------------------------------------------------------------


def wrap_text_layout(
    text,
    max_width=None,
    font_size=None,
    min_font_size=None,
    max_lines=None,
    line_height=None,
    engine=None,
    weight: str = "regular",
    allow_shrink: bool = True,
    align: str = "left",
    ellipsis: str = ELLIPSIS,
    letter_spacing: float = 0.0,
):
    """Lay ``text`` out inside ``max_width``.

    ``max_width`` defaults to 720 px (Pillow's default font size is used when
    ``font_size`` is omitted, so the generic contract ``shr_text_wrap(1)``
    still lays out deterministically).
    """

    if isinstance(text, bytes):
        text = text.decode("utf-8", "replace")
    text = "" if text is None else str(text)
    # Explicit \n inside a string argument must survive as real newlines.
    if "\\n" in text:
        text = text.replace("\\n", "\n")
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\t", " ")

    engine = engine or TextEngine()
    max_width = float(max_width) if max_width is not None else 720.0
    if max_width <= 0:
        raise ValueError("max_width must be positive")
    base_size = float(font_size) if font_size is not None else float(DEFAULT_FONT_SIZE)
    if base_size <= 0:
        raise ValueError("font_size must be positive")
    min_size = float(min_font_size) if min_font_size is not None else max(
        DEFAULT_MIN_FONT_SIZE, base_size * 0.45
    )
    min_size = max(4.0, min(min_size, base_size))
    line_limit = max_lines if max_lines and max_lines > 0 else None
    height_ratio = (
        float(line_height) / base_size
        if line_height is not None and base_size
        else DEFAULT_LINE_HEIGHT_RATIO
    )

    size = base_size
    ladder = [base_size]
    if allow_shrink:
        while size > min_size + 0.5:
            size = max(min_size, round(size * 0.92, 2))
            ladder.append(size)
    # With an explicit line budget, a shrunk-to-minimum layout usually still
    # needs a cut; draw that tail with an ellipsis so the card never shows a
    # sentence that silently stops mid-way.
    budget_limited = line_limit is not None

    last_result = None
    for step_index, current_size in enumerate(ladder):
        result = _layout_once(
            text=text,
            max_width=max_width,
            size=current_size,
            min_size=min_size,
            line_limit=line_limit,
            height_ratio=height_ratio,
            engine=engine,
            weight=weight,
            allowed_truncation=budget_limited,
            ellipsis=ellipsis,
            letter_spacing=letter_spacing,
            align=align,
        )
        last_result = result
        final_step = step_index == len(ladder) - 1
        # Accept only a layout that neither overflows nor silently drops
        # content: a line budget exceeded without an ellipsis means the ladder
        # should still try a smaller size first.
        within_budget = line_limit is None or result["line_count"] <= line_limit
        complete = (
            not result["overflow"]
            and result["dropped_lines"] == 0
            and within_budget
        )
        if complete or not allow_shrink or final_step:
            result["shrink_steps"] = step_index
            result["font_size"] = current_size
            result["requested_font_size"] = base_size
            if not complete:
                result["truncated"] = True
            return result
    return last_result  # pragma: no cover - ladder always returns


def _layout_once(
    text,
    max_width,
    size,
    min_size,
    line_limit,
    height_ratio,
    engine,
    weight,
    allowed_truncation,
    ellipsis,
    letter_spacing,
    align,
):
    def measure(candidate: str) -> float:
        if letter_spacing and candidate:
            return engine.measure(candidate, size, weight) + letter_spacing * max(
                0, len(candidate) - 1
            )
        return engine.measure(candidate, size, weight)

    # The floor of the ladder must not silently drop content: a cut there is
    # marked with an ellipsis.  Earlier steps are allowed to be "incomplete"
    # so the loop moves on to the next (smaller) size.
    final_attempt = size <= min_size + 0.01
    effective_limit = line_limit if (final_attempt or not allowed_truncation) else None

    lines: list[dict] = []
    current: list[str] = []
    overflow = False
    truncated = False
    dropped = 0

    def width_of(parts) -> float:
        return measure("".join(parts).rstrip())

    def emit(parts):
        content = "".join(parts)
        lines.append(
            {
                "text": content,
                "width": round(width_of(parts), 2),
                "x": 0.0,
                "y": 0.0,
            }
        )

    paragraphs = []
    for raw_line in text.split("\n"):
        paragraphs.append(raw_line)

    for p_index, paragraph in enumerate(paragraphs):
        if p_index > 0:
            # explicit newline: finish the current visual line first
            if current:
                emit(current)
                current = []
        tokens = tokenize(paragraph)
        # normalise the whitespace tokens: only one space between words
        cleaned: list[str] = []
        for token in tokens:
            if token == " " and (not cleaned or cleaned[-1] == " "):
                continue
            cleaned.append(token)
        while cleaned and cleaned[0] == " ":
            cleaned.pop(0)
        while cleaned and cleaned[-1] == " ":
            cleaned.pop()

        index = 0
        while index < len(cleaned):
            token = cleaned[index]
            candidate = current + ([token] if current else [token])
            if not current and token != " " and width_of([token]) > max_width:
                # A single token wider than the line: break it by cluster.
                pieces = _split_long_token(token)
                for piece in pieces:
                    if width_of(current + [piece]) <= max_width or not current:
                        current.append(piece)
                    else:
                        emit(current)
                        current = [piece]
                index += 1
                continue
            if width_of(candidate) <= max_width:
                current.append(token)
                index += 1
                continue
            # The token does not fit.  Apply kinsoku: a closing mark may not
            # start a line, so pull the word before it down as a pair; an
            # opening mark may not end a line, so move it down too.
            if current and token not in (" ",):
                nxt = cleaned[index + 1] if index + 1 < len(cleaned) else None
                if nxt is not None and nxt == " " and index + 2 < len(cleaned):
                    nxt = cleaned[index + 2]
                if token[0] in _NO_LINE_START:
                    while current and current[-1] == " ":
                        current.pop()
                    if len(current) > 1:
                        popped = current.pop()
                        emit(current)
                        current = [popped, token]
                        index += 1
                        continue
                    emit(current)
                    current = [token]
                    index += 1
                    continue
                if current[-1][0] in _NO_LINE_END:
                    # The previous character may not end a line: carry it over.
                    carried = current.pop()
                    while current and current[-1] == " ":
                        current.pop()
                    if current:
                        emit(current)
                    current = [carried, token]
                    index += 1
                    continue
                if nxt is not None and nxt[0] in _NO_LINE_START:
                    # Start a fresh line so the token stays with its mark.
                    emit(current)
                    current = []
                    continue
            if current:
                while current and current[-1] == " ":
                    current.pop()
                emit(current)
                current = []
                continue
            # Empty line and the word still does not fit: breaking a word is
            # the very last resort (CJK tokens are single clusters and never
            # reach here; long Latin identifiers do).
            pieces = _split_long_token(token)
            for piece in pieces:
                if width_of(current + [piece]) <= max_width or not current:
                    current.append(piece)
                else:
                    emit(current)
                    current = [piece]
            index += 1

    if current:
        while current and current[-1] == " ":
            current.pop()
        if current:
            emit(current)

    if not lines:
        lines = [{"text": "", "width": 0.0, "x": 0.0, "y": 0.0}]

    # -- line budget / truncation ---------------------------------------
    if effective_limit is not None and len(lines) > effective_limit:
        dropped = len(lines) - effective_limit
        lines = lines[:effective_limit]
        tail = lines[-1]["text"].rstrip()
        lines[-1]["text"] = truncate_to_width(
            tail, max_width, measure, ellipsis, force=dropped > 0
        )
        lines[-1]["width"] = round(measure(lines[-1]["text"]), 2)
        truncated = True
        overflow = True
    elif not line_limit and allowed_truncation:
        # If the font ladder is used, truncate only on the last attempt: the
        # caller decides via line_limit.  A single over-long line still gets
        # trimmed here as a safety net.
        for line in lines:
            if line["width"] > max_width + 0.5:
                line["text"] = truncate_to_width(line["text"], max_width, measure, ellipsis)
                line["width"] = round(measure(line["text"]), 2)
                truncated = True
                overflow = True

    line_height_px = round(size * height_ratio, 2)
    total_height = round(line_height_px * len(lines), 2)
    widest = max((line["width"] for line in lines), default=0.0)
    for position, line in enumerate(lines):
        line["y"] = round(position * line_height_px, 2)
        if align == "center":
            line["x"] = round((max_width - line["width"]) / 2, 2)
        elif align == "right":
            line["x"] = round(max_width - line["width"], 2)
        else:
            line["x"] = 0.0
        line["height"] = line_height_px
        line["baseline"] = round(position * line_height_px + size * 0.82, 2)

    all_text = "".join(line["text"] for line in lines)
    return {
        "text": text,
        "lines": lines,
        "line_texts": [line["text"] for line in lines],
        "font_size": size,
        "line_height": line_height_px,
        "height": total_height,
        "width": round(widest, 2),
        "max_width": max_width,
        "max_lines": line_limit,
        "line_budget_enforced": effective_limit is not None,
        "line_count": len(lines),
        "truncated": truncated,
        "overflow": overflow,
        "dropped_lines": dropped,
        # ``fits`` is about ink escaping the content width; ``truncated``/``overflow``
        # say whether content had to be cut to achieve that.
        "fits": widest <= max_width + 0.5,
        "complete": not truncated and not overflow,
        "align": align,
        "engine": getattr(engine, "name", "custom"),
        "letter_spacing": letter_spacing,
        "text_hash": hashlib.sha256(all_text.encode("utf-8")).hexdigest()[:16],
    }


def fit_text_into_box(
    text,
    box_width,
    box_height,
    font_size=None,
    min_font_size=None,
    engine=None,
    weight: str = "regular",
    max_lines=None,
    height_ratio: float = DEFAULT_LINE_HEIGHT_RATIO,
    align: str = "left",
):
    """Lay text out so that both width *and* height stay inside the box."""

    engine = engine or TextEngine()
    box_width = float(box_width)
    box_height = float(box_height)
    base = float(font_size) if font_size is not None else DEFAULT_FONT_SIZE
    floor = float(min_font_size) if min_font_size is not None else max(10.0, base * 0.4)
    limit = max_lines
    if limit is None:
        limit = max(1, int(box_height // max(1.0, base * height_ratio)))
        limit = max(1, min(limit, 12))
    size = base
    attempts = 0
    while True:
        layout = wrap_text_layout(
            text,
            max_width=box_width,
            font_size=size,
            min_font_size=size,
            max_lines=limit,
            line_height=round(size * height_ratio, 2),
            engine=engine,
            weight=weight,
            allow_shrink=False,
            align=align,
        )
        if layout["height"] <= box_height + 0.5 or size <= floor + 0.5:
            layout["box"] = [0.0, 0.0, box_width, box_height]
            layout["fits_box"] = (
                layout["height"] <= box_height + 0.5 and layout["width"] <= box_width + 0.5
            )
            layout["attempts"] = attempts + 1
            return layout
        size = max(floor, round(size * 0.93, 2))
        attempts += 1


def ellipsize_line(text: str, max_width: float, measure, ellipsis: str = ELLIPSIS) -> str:
    return truncate_to_width(text, max_width, measure, ellipsis)


def wrap_summary(layout) -> dict:
    """Strip position detail - useful for tests and logs."""

    return {
        "line_texts": list(layout["line_texts"]),
        "line_count": layout["line_count"],
        "font_size": layout["font_size"],
        "line_height": layout["line_height"],
        "height": layout["height"],
        "width": layout["width"],
        "max_width": layout["max_width"],
        "truncated": layout["truncated"],
        "overflow": layout["overflow"],
        "fits": layout["fits"],
        "engine": layout["engine"],
    }
