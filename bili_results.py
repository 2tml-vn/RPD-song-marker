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
MAX_EARLY_SHIFT = 0  # Never rewind a detected timestamp to manufacture spacing.
EARLY_OVERRIDE_END = 10.0
START_LINE = "00:00 start"
CHAPTER_ISSUES_HEADER = "Chapter timing issues:"
MAX_CHAPTERS = 100
MAX_SPAN_CHARS = 5000
ORIGINAL_LINK_PREFIX = "Original Bilibili Video:"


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
    """Return [(original_ts, adjusted_ts), ...] for the derived chapter rows.

    A mark in 0:00-0:09 becomes 0:00; only the first such mark is kept so the
    file never carries duplicate 00:00 rows. Every other timestamp is kept
    exactly as detected: MAX_EARLY_SHIFT is 0, so no mark is ever rewound to
    manufacture >=10s spacing. Chapter-rule violations are reported separately
    by :func:`chapter_issues` instead.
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

    return [(original, format_bilibili_timestamp(adjusted))
            for original, adjusted in rows]


def chapter_issues(mapping, duration=0.0, *, chapter_count=None,
                   span_chars=None) -> list:
    """Return report lines for YouTube chapter-rule violations.

    Chapters need a 00:00 start, >=10s between consecutive marks, >=10s
    between the last mark and the end of the video, at most
    :data:`MAX_CHAPTERS` chapters, and at most :data:`MAX_SPAN_CHARS`
    characters from the original-link line through the last timestamp
    row. Timestamps are never shifted, so violations are listed instead
    of being silently changed. Lines start with GAP/END/COUNT/LENGTH
    (never a timestamp) so parsers cannot mistake them for result rows.

    ``chapter_count`` defaults to the number of mapping rows; the
    derived-file caller passes the rendered row count so a synthetic
    ``00:00 start`` row counts too. ``span_chars`` is None when the
    span cannot be measured, in which case the LENGTH check is skipped.
    """
    times = []
    for _original, ts in mapping:
        try:
            sec = shared_utils.parse_ts(ts)
        except (ValueError, TypeError, OverflowError):
            continue
        times.append((sec, ts))

    issues = []
    for (sec, ts), (next_sec, next_ts) in zip(times, times[1:]):
        gap = next_sec - sec
        if 0 <= gap < MIN_SPACING:
            issues.append(f"GAP {ts} -> {next_ts} ({gap:g}s)")

    if times and duration > 0:
        end_gap = duration - times[-1][0]
        if end_gap < MIN_SPACING:
            detail = (f"{end_gap:g}s before end" if end_gap >= 0
                      else f"{-end_gap:g}s after end")
            issues.append(f"END {times[-1][1]} ({detail})")

    count = len(mapping) if chapter_count is None else chapter_count
    if count > MAX_CHAPTERS:
        issues.append(f"COUNT {count} chapters (limit {MAX_CHAPTERS})")

    if span_chars is not None and span_chars > MAX_SPAN_CHARS:
        issues.append(f"LENGTH {span_chars} chars (limit {MAX_SPAN_CHARS})")
    return issues


def span_chars_from_original_link(text) -> int | None:
    """Chars from the original-link line start through the end of ``text``.

    ``text`` is the derived body (source header + timestamp rows) before
    the chapter-issues block is appended, so the report itself never
    counts toward the length. Returns None when no line starts with
    :data:`ORIGINAL_LINK_PREFIX`.
    """
    offset = 0
    for line in text.splitlines(keepends=True):
        if line.startswith(ORIGINAL_LINK_PREFIX):
            return len(text) - offset
        offset += len(line)
    return None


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
    """Build the complete derived file text (source block + adjusted rows).

    Any chapter-rule violation is appended as a report block so the reader can
    see that the timestamps cannot be pasted as valid YouTube chapters as-is.
    """
    if not meta:
        return ""
    mapping = adjusted_timestamps(results.keys(), duration)
    header = audio_utils.format_bilibili_source_footer(meta)
    rows = format_bilibili_rows(results, flagged_ts, mapping)
    body = header + "".join(rows)
    issues = chapter_issues(
        mapping, duration, chapter_count=len(rows),
        span_chars=span_chars_from_original_link(body))
    if issues:
        body += f"\n{CHAPTER_ISSUES_HEADER}\n" + "".join(
            f"{issue}\n" for issue in issues)
    return body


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
