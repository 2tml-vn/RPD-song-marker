import math
import logging

logger = logging.getLogger("JRPD")

# Duration of each sliding window in seconds (12 seconds)
WINDOW_DURATION = 12.0

# Minimum number of windows to generate (ensures at least 2 windows for coverage)
MIN_WINDOWS = 2

def parse_ts(ts):
    """
    Parse a timestamp string into seconds.

    Args:
        ts: Timestamp string in format "M:SS", "H:MM:SS", or numeric seconds

    Returns:
        Total seconds as float, or 0.0 on error
    """
    try:
        if ':' in str(ts):
            parts = list(map(float, ts.split(':')))
            if len(parts) == 2:
                return parts[0] * 60 + parts[1]
            elif len(parts) == 3:
                return parts[0] * 3600 + parts[1] * 60 + parts[2]
            else:
                logger.warning(f"Invalid timestamp format: {ts}")
                return 0.0
        return float(ts)
    except (ValueError, TypeError) as e:
        logger.warning(f"Failed to parse timestamp '{ts}': {e}")
        return 0.0


def format_timestamp_for_youtube(total_seconds):
    """
    Convert seconds to YouTube timestamp format (M:SS or H:MM:SS).

    Args:
        total_seconds: Time in seconds

    Returns:
        Formatted timestamp string
    """
    try:
        m, s = divmod(int(round(float(total_seconds))), 60)
        h, m = divmod(m, 60)
        return f"{h}:{m:02d}:{s:02d}" if h > 0 else f"{m}:{s:02d}"
    except (ValueError, TypeError, OverflowError) as e:
        logger.warning(f"Error formatting timestamp {total_seconds}: {e}")
        return "0:00"


def clean_title(t):
    """
    STRICT MODE: Do not remove anything from the song name.

    Args:
        t: Title string

    Returns:
        Cleaned title string
    """
    if not t:
        return ""
    return t


def get_optimal_sliding_windows(gap_size: float) -> list:
    """
    Calculates sliding windows starting at 0.0.
    Order: Starts at ~10% of total windows, goes to the end, then back to the start.

    Strategy:
    1. Generate evenly-spaced windows that cover the whole gap: one window
       per WINDOW_DURATION (rounded up), so neighbours overlap only by the
       minimum full coverage requires, and by nothing when the gap is an
       exact multiple of WINDOW_DURATION
    2. Prioritize windows starting at 10% through the gap
    3. Fall back to earlier windows if initial attempts fail

    Args:
        gap_size: Duration of the unidentified segment in seconds

    Returns:
        List of (start_offset, duration) tuples in priority order
    """
    windows = []

    try:
        if gap_size <= WINDOW_DURATION:
            windows.append((0.0, float(round(gap_size, 3))))
        else:
            # One window per WINDOW_DURATION of gap, rounded up so the tail of
            # the gap is covered and no part of it is left unsampled. There is
            # no upper cap: the count grows with the gap.
            n = max(MIN_WINDOWS, math.ceil(gap_size / WINDOW_DURATION))

            # Spread them from 0 to the end of the gap. With ceil(gap / dur)
            # windows the spacing is at most WINDOW_DURATION, so neighbours
            # overlap only by the leftover (WINDOW_DURATION * n - gap, shared
            # between neighbours): zero when the gap is an exact multiple of
            # WINDOW_DURATION.
            step = (gap_size - WINDOW_DURATION) / (n - 1) if n > 1 else 0

            for i in range(n):
                start_offset = i * step
                windows.append((round(start_offset, 3), float(WINDOW_DURATION)))

        x = len(windows)
        if x > 1:
            start_idx = int(round(x * 0.1))
            # Ensure start_idx is within bounds
            if start_idx >= x:
                start_idx = x - 1

            forward_part = windows[start_idx:]
            backward_part = windows[:start_idx]
            backward_part.reverse()

            return forward_part + backward_part

        return windows
    except (ValueError, TypeError, OverflowError) as e:
        logger.error(f"Error calculating sliding windows for gap {gap_size}: {e}")
        # Return a safe default
        return [(0.0, float(min(gap_size, WINDOW_DURATION)))]
    except Exception as e:
        logger.error(f"Unexpected error calculating sliding windows for gap {gap_size}: {e}")
        return [(0.0, float(min(gap_size, WINDOW_DURATION)))]
