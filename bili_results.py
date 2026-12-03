"""Derived Bilibili results file.

All Bilibili-only formatting lives in ``bilibili_results.txt`` next to the
raw ``results.txt``. Raw results (including the original marked timestamps)
are never modified by this module.
"""
from contextlib import nullcontext
from pathlib import Path
import logging

import audio_utils
import shared_utils

logger = logging.getLogger("JRPD")

BILI_RESULTS_NAME = "bilibili_results.txt"
BILI_EMPTY_MARKER = "-"
MIN_SPACING = 10.0
MAX_EARLY_SHIFT = 5.0
EARLY_OVERRIDE_END = 10.0
START_LINE = "00:00 start"


def format_bilibili_timestamp(total_seconds) -> str:
    """Format a Bilibili row timestamp with two-digit hour/minute fields.

    The derived file always pads hour and minute: ``00:00``, ``09:30``,
    ``01:01:01``. Raw ``results.txt`` uses ``format_timestamp_for_youtube``
    instead and keeps its unpadded shape.
    """
    try:
        m, s = divmod(int(round(float(total_seconds))), 60)
        h, m = divmod(m, 60)
        return f"{h:02d}:{m:02d}:{s:02d}" if h > 0 else f"{m:02d}:{s:02d}"
    except (ValueError, TypeError, OverflowError) as e:
        logger.warning(f"Error formatting Bilibili timestamp {total_seconds}: {e}")
        return "00:00"


def adjusted_timestamps(keys, duration=0.0) -> list:
    """Return [(original_ts, adjusted_ts), ...] after the spacing rules.

    A mark in 0:00-0:09 becomes 0:00 (overrides the 5s cap); only the first
    such mark is kept. Other marks may only move earlier, at most 5s each,
    cascading backwards until neighbours are >=10s apart. The last mark must
    also leave >=10s before the end of the video.
    """
    rows = []
    seen_zero = False
    for ts in sorted(keys, key=shared_utils.parse_ts):
        sec = shared_utils.parse_ts(ts)
        if sec < EARLY_OVERRIDE_END:
            if seen_zero:
                continue  # keep one 0:00 row; do not emit duplicate timestamps
            seen_zero = True
            rows.append([ts, 0.0])
        else:
            rows.append([ts, sec])

    if rows and duration > 0:
        last = rows[-1]
        deficit = MIN_SPACING - (duration - last[1])
        if deficit > 0:
            last[1] = max(0.0, last[1] - min(deficit, MAX_EARLY_SHIFT))

    for i in range(len(rows) - 1, 0, -1):
        prev, cur = rows[i - 1], rows[i]
        gap = cur[1] - prev[1]
        if gap < MIN_SPACING:
            shift = min(MIN_SPACING - gap, MAX_EARLY_SHIFT)
            prev[1] = max(0.0, prev[1] - shift)

    return [(original, format_bilibili_timestamp(adjusted))
            for original, adjusted in rows]


def format_bilibili_rows(results, flagged_ts, mapping) -> list:
    """Render the adjusted rows, with '-' for every empty value."""
    flagged_ts = flagged_ts or set()
    lines = []
    for original_ts, new_ts in mapping:
        value = results[original_ts]
        if value is None or value == "Unidentified" or value == "":
            value = BILI_EMPTY_MARKER
        if original_ts in flagged_ts:
            value = f"{value} 🚩" if value else "🚩"
        lines.append(f"{new_ts} {value}\n")
    if mapping and shared_utils.parse_ts(mapping[0][1]) >= MIN_SPACING:
        lines.insert(0, f"{START_LINE}\n")
    return lines


def derive_bilibili_text(results, flagged_ts, meta, duration=0.0) -> str:
    """Build the complete derived file text (source block + adjusted rows)."""
    if not meta:
        return ""
    mapping = adjusted_timestamps(results.keys(), duration)
    header = audio_utils.format_bilibili_source_footer(meta)
    return header + "".join(format_bilibili_rows(results, flagged_ts, mapping))


def write_bilibili_results(results_path, video_id, results, flagged_ts,
                           duration=0.0, meta=None, lock=None) -> dict:
    """Write the derived file; never touches the raw results.txt.

    Returns {"ok": bool, "msg": str, "path": str}.
    """
    path = Path(results_path).parent / BILI_RESULTS_NAME
    if not audio_utils.is_bilibili_video_id(video_id):
        return {"ok": False, "msg": "not a Bilibili video", "path": str(path)}
    if meta is None:
        meta = audio_utils.get_bilibili_video_meta(video_id)
    text = derive_bilibili_text(results, flagged_ts, meta, duration)
    if not text:
        return {"ok": False, "msg": "Bilibili metadata unavailable",
                "path": str(path)}
    try:
        with lock or nullcontext():
            with path.open("w", encoding="utf-8", newline='') as f:
                f.write(text)
    except OSError as e:
        return {"ok": False, "msg": f"cannot write {path.name}: {e}",
                "path": str(path)}
    return {"ok": True, "msg": "written", "path": str(path)}
