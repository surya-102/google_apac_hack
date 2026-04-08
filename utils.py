"""
utils.py — Date/time helpers and conflict detection.

No work-hour restrictions — tasks can be scheduled at any time of day.
"""

from datetime import datetime, timedelta
import re


# ─── Constants ───────────────────────────────────────────────────────────────

DAY_START = 0      #  00:00
DAY_END   = 1440   #  24:00 (midnight)


# ─── Date helpers ─────────────────────────────────────────────────────────────

def parse_date(text: str) -> str:
    """
    Convert natural language or ISO dates to YYYY-MM-DD.

    Accepts: "today", "tomorrow", "yesterday", "+N" (N days ahead),
             "YYYY-MM-DD", "DD/MM/YYYY", "DD-MM-YYYY".
    """
    text = text.strip().lower()
    today = datetime.now().date()

    if text in ("today", "now"):
        return today.strftime("%Y-%m-%d")
    if text == "tomorrow":
        return (today + timedelta(days=1)).strftime("%Y-%m-%d")
    if text == "yesterday":
        return (today - timedelta(days=1)).strftime("%Y-%m-%d")

    m = re.match(r"^\+(\d+)$", text)
    if m:
        return (today + timedelta(days=int(m.group(1)))).strftime("%Y-%m-%d")

    if re.match(r"^\d{4}-\d{2}-\d{2}$", text):
        return text

    m = re.match(r"^(\d{1,2})[/-](\d{1,2})[/-](\d{4})$", text)
    if m:
        d, mo, y = m.groups()
        return f"{y}-{int(mo):02d}-{int(d):02d}"

    raise ValueError(
        f"Cannot parse date '{text}'. "
        "Use 'today', 'tomorrow', 'YYYY-MM-DD', or 'DD/MM/YYYY'."
    )


# ─── Time helpers ─────────────────────────────────────────────────────────────

def time_to_minutes(t: str) -> int:
    """'09:30' → 570.  Accepts HH:MM and H:MM."""
    t = t.strip()
    if not re.match(r"^\d{1,2}:\d{2}$", t):
        raise ValueError(f"Invalid time format '{t}'. Expected HH:MM.")
    h, m = map(int, t.split(":"))
    if not (0 <= h <= 23 and 0 <= m <= 59):
        raise ValueError(f"Time out of range: {t}")
    return h * 60 + m


def minutes_to_time(mins: int) -> str:
    """570 → '09:30'"""
    mins = int(mins)
    return f"{mins // 60:02d}:{mins % 60:02d}"


# ─── Conflict detection ───────────────────────────────────────────────────────

def is_conflict(start: int, end: int, occupied: list[tuple[int, int]]) -> bool:
    """
    Return True if [start, end) overlaps any interval in `occupied`.
    Touching edges are NOT conflicts.
    """
    for s, e in occupied:
        if start < e and end > s:
            return True
    return False


def suggest_next_slot(duration: int, occupied: list[tuple[int, int]]) -> str | None:
    """
    Find the earliest free slot of `duration` minutes within the full day.
    Returns HH:MM string or None if no slot exists.
    """
    current = DAY_START

    for s, e in occupied:
        if s - current >= duration:
            return minutes_to_time(current)
        current = max(current, e)

    if DAY_END - current >= duration:
        return minutes_to_time(current)

    return None


def build_free_slots(
    occupied: list[tuple[int, int]]
) -> list[tuple[int, int]]:
    """
    Return a list of free (start, end) intervals across the full 24-hour day,
    merging any overlapping occupied intervals first.
    """
    if not occupied:
        return [(DAY_START, DAY_END)]

    merged: list[tuple[int, int]] = []
    for s, e in sorted(occupied):
        if merged and s <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))

    free: list[tuple[int, int]] = []
    cursor = DAY_START
    for s, e in merged:
        if cursor < s:
            free.append((cursor, s))
        cursor = max(cursor, e)

    if cursor < DAY_END:
        free.append((cursor, DAY_END))

    return free


def get_occupied_for_date(
    db,
    date: str,
    exclude_task_id: str | None = None,
) -> list[tuple[int, int]]:
    """
    Query Firestore for all scheduled tasks on `date` and return sorted
    list of (start_mins, end_mins) tuples, optionally excluding one task.
    """
    occupied: list[tuple[int, int]] = []
    tasks = db.collection("tasks").where("date", "==", date).stream()

    for t in tasks:
        d = t.to_dict()
        if exclude_task_id and d.get("id") == exclude_task_id:
            continue
        if d.get("scheduled_start") and d.get("scheduled_end"):
            try:
                s = time_to_minutes(d["scheduled_start"].split("T")[1][:5])
                e = time_to_minutes(d["scheduled_end"].split("T")[1][:5])
                occupied.append((s, e))
            except (ValueError, IndexError):
                pass

    return sorted(occupied)