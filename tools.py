"""
tools.py — All ADK tool functions for the task-manager agent.

Every function follows the same contract:
  - First parameter is always tool_context: ToolContext
  - Returns a plain dict (JSON-serialisable)
  - Never raises — errors are returned as {"error": "..."}

Google Calendar integration:
  - A Calendar event is created whenever a task is scheduled (fixed time).
  - The event ID is stored in Firestore so it can be updated or deleted later.
  - Rescheduling a task updates the matching Calendar event in place.
  - Deleting or cancelling a task removes the Calendar event.
"""

import uuid
import datetime
from typing import Optional

from google.cloud import firestore
from google.adk.tools.tool_context import ToolContext

from task_manager.utils import (
    parse_date,
    time_to_minutes,
    minutes_to_time,
    is_conflict,
    suggest_next_slot,
    build_free_slots,
    get_occupied_for_date,
)
from task_manager.gcal import (
    create_calendar_event,
    update_calendar_event,
    delete_calendar_event,
    find_event_by_task_id,
)

db = firestore.Client()


# ─────────────────────────────────────────────
# INTERNAL HELPERS
# ─────────────────────────────────────────────

def _now_iso() -> str:
    return datetime.datetime.utcnow().isoformat() + "Z"


def _make_id() -> str:
    return str(uuid.uuid4())[:8]


def _parse_scheduled(task_dict: dict) -> dict:
    """Extract a user-friendly view of a task dict."""
    out = {
        "task_id":  task_dict.get("id", ""),
        "title":    task_dict.get("title", ""),
        "date":     task_dict.get("date", ""),
        "duration": task_dict.get("duration", 60),
        "status":   task_dict.get("status", "pending"),
    }
    ss = task_dict.get("scheduled_start")
    se = task_dict.get("scheduled_end")
    if ss and se:
        out["start"] = ss.split("T")[1][:5]
        out["end"]   = se.split("T")[1][:5]
    return out


def _sync_to_calendar(task_id: str, title: str, date: str,
                       start_str: str, end_str: str) -> Optional[str]:
    """
    Create or update a Google Calendar event for this task.
    Stores and returns the Google event ID (or None on failure).
    """
    existing_event_id = find_event_by_task_id(task_id)

    if existing_event_id:
        result = update_calendar_event(
            event_id=existing_event_id,
            title=title,
            date=date,
            start_time=start_str,
            end_time=end_str,
            task_id=task_id,
        )
    else:
        result = create_calendar_event(
            title=title,
            date=date,
            start_time=start_str,
            end_time=end_str,
            task_id=task_id,
        )

    if "error" in result:
        # Non-fatal — log but don't block the Firestore write
        print(f"[gcal] Warning: {result['error']}")
        return None

    return result.get("event_id")


# ─────────────────────────────────────────────
# CREATE TASK  (fixed + flexible)
# ─────────────────────────────────────────────

def create_task(
    tool_context: ToolContext,
    title: str,
    date: str,
    duration_minutes: int = 60,
    start_time: Optional[str] = None,
) -> dict:
    """
    Create a new task.

    - If `start_time` is given, attempt to schedule it immediately and
      create a matching Google Calendar event with a reminder.
      On conflict the slot is NOT created; a suggested alternative is returned.
    - If no `start_time`, the task is saved as "pending" for auto_schedule later.

    Args:
        title:            Human-readable task title.
        date:             "today" / "tomorrow" / "YYYY-MM-DD".
        duration_minutes: Length of the task in minutes (default 60).
        start_time:       Optional fixed start in "HH:MM" format.

    Returns dict with keys:
        task_id, status, scheduled_time, calendar_event_id  — on success
        status="conflict", message, suggested_time           — on conflict
        error                                                — on validation failure
    """
    try:
        date = parse_date(date)
        duration_minutes = int(duration_minutes)

        if duration_minutes <= 0:
            return {"error": "duration_minutes must be a positive integer."}

        if start_time:
            start = time_to_minutes(start_time)
            end   = start + duration_minutes

            occupied = get_occupied_for_date(db, date)

            if is_conflict(start, end, occupied):
                blockers = []
                for s, e in occupied:
                    if start < e and end > s:
                        blockers.append(
                            f"{minutes_to_time(s)}–{minutes_to_time(e)}"
                        )
                suggestion = suggest_next_slot(duration_minutes, occupied)
                return {
                    "status": "conflict",
                    "message": (
                        f"'{start_time}' conflicts with existing task(s): "
                        + ", ".join(blockers) + "."
                    ),
                    "suggested_time": suggestion,
                    "hint": (
                        f"Try scheduling at {suggestion}."
                        if suggestion else "No free slot found today."
                    ),
                }

            start_str       = minutes_to_time(start)
            end_str         = minutes_to_time(end)
            scheduled_start = f"{date}T{start_str}"
            scheduled_end   = f"{date}T{end_str}"
            status          = "scheduled"
        else:
            start_str       = None
            end_str         = None
            scheduled_start = None
            scheduled_end   = None
            status          = "pending"

        task_id = _make_id()

        # ── Firestore write ────────────────────────────────────────────────
        doc = {
            "id":               task_id,
            "title":            title,
            "date":             date,
            "duration":         duration_minutes,
            "scheduled_start":  scheduled_start,
            "scheduled_end":    scheduled_end,
            "status":           status,
            "created_at":       _now_iso(),
            "calendar_event_id": None,
        }
        db.collection("tasks").document(task_id).set(doc)

        # ── Calendar sync (only when we have a concrete time) ──────────────
        cal_event_id = None
        if status == "scheduled" and start_str and end_str:
            cal_event_id = _sync_to_calendar(task_id, title, date, start_str, end_str)
            if cal_event_id:
                db.collection("tasks").document(task_id).update(
                    {"calendar_event_id": cal_event_id}
                )

        return {
            "task_id":           task_id,
            "title":             title,
            "status":            status,
            "scheduled_time":    scheduled_start,
            "date":              date,
            "calendar_event_id": cal_event_id,
            "calendar_synced":   cal_event_id is not None,
        }

    except ValueError as e:
        return {"error": str(e)}
    except Exception as e:
        return {"error": f"Unexpected error creating task: {e}"}


# ─────────────────────────────────────────────
# AUTO SCHEDULE  — fill pending tasks into free slots
# ─────────────────────────────────────────────

def auto_schedule(tool_context: ToolContext, date: str) -> dict:
    """
    Automatically slot all "pending" tasks for `date` into free time,
    then create Google Calendar events for each one.

    Tasks are scheduled in order of creation (oldest first).
    Already-scheduled tasks are untouched.

    Args:
        date: "today" / "tomorrow" / "YYYY-MM-DD".

    Returns:
        scheduled: list of {task, time, calendar_event_id} that were slotted.
        skipped:   list of task titles that could not fit.
        count:     number successfully scheduled.
    """
    try:
        date = parse_date(date)

        pending_docs = (
            db.collection("tasks")
            .where("date", "==", date)
            .where("status", "==", "pending")
            .stream()
        )
        pending = sorted(
            [d.to_dict() for d in pending_docs],
            key=lambda t: t.get("created_at", ""),
        )

        if not pending:
            return {"scheduled": [], "skipped": [], "count": 0,
                    "message": f"No pending tasks found for {date}."}

        occupied   = get_occupied_for_date(db, date)
        free_slots = build_free_slots(occupied)

        scheduled = []
        skipped   = []

        for task in pending:
            duration = int(task.get("duration", 60))
            placed   = False

            for i, (fs, fe) in enumerate(free_slots):
                if fe - fs >= duration:
                    end       = fs + duration
                    start_str = minutes_to_time(fs)
                    end_str   = minutes_to_time(end)

                    # ── Firestore update ───────────────────────────────────
                    db.collection("tasks").document(task["id"]).update({
                        "scheduled_start": f"{date}T{start_str}",
                        "scheduled_end":   f"{date}T{end_str}",
                        "status":          "scheduled",
                        "updated_at":      _now_iso(),
                    })

                    # ── Calendar sync ──────────────────────────────────────
                    cal_event_id = _sync_to_calendar(
                        task["id"], task["title"], date, start_str, end_str
                    )
                    if cal_event_id:
                        db.collection("tasks").document(task["id"]).update(
                            {"calendar_event_id": cal_event_id}
                        )

                    free_slots[i] = (end, fe)

                    scheduled.append({
                        "task_id":           task["id"],
                        "task":              task["title"],
                        "time":              f"{start_str}–{end_str}",
                        "calendar_event_id": cal_event_id,
                        "calendar_synced":   cal_event_id is not None,
                    })
                    placed = True
                    break

            if not placed:
                skipped.append(task["title"])

        return {
            "scheduled": scheduled,
            "skipped":   skipped,
            "count":     len(scheduled),
            "message": (
                f"Scheduled {len(scheduled)} task(s) and synced to Google Calendar."
                + (f" Could not fit: {', '.join(skipped)}." if skipped else "")
            ),
        }

    except ValueError as e:
        return {"error": str(e)}
    except Exception as e:
        return {"error": f"Unexpected error during auto-schedule: {e}"}


# ─────────────────────────────────────────────
# GET DAY TASKS  — full timeline view
# ─────────────────────────────────────────────

def get_day_tasks(tool_context: ToolContext, date: str) -> dict:
    """
    Return a full timeline for the given date.

    Args:
        date: "today" / "tomorrow" / "YYYY-MM-DD".

    Returns:
        date, timeline (sorted scheduled), pending, completed, cancelled.
    """
    try:
        date = parse_date(date)

        docs  = db.collection("tasks").where("date", "==", date).stream()
        tasks = [d.to_dict() for d in docs]

        timeline  = []
        pending   = []
        completed = []
        cancelled = []

        for t in tasks:
            status = t.get("status", "pending")
            ss = t.get("scheduled_start")
            se = t.get("scheduled_end")

            entry = {
                "task_id":           t.get("id", ""),
                "title":             t.get("title", ""),
                "duration":          t.get("duration", 60),
                "status":            status,
                "calendar_event_id": t.get("calendar_event_id"),
            }

            if ss and se:
                entry["start"] = ss.split("T")[1][:5]
                entry["end"]   = se.split("T")[1][:5]
                timeline.append(entry)
            elif status == "completed":
                completed.append(entry)
            elif status == "cancelled":
                cancelled.append(entry)
            else:
                pending.append(entry)

        timeline.sort(key=lambda x: x.get("start", ""))

        occupied   = [(time_to_minutes(t["start"]), time_to_minutes(t["end"]))
                      for t in timeline]
        free_slots = build_free_slots(occupied)
        free_summary = [
            f"{minutes_to_time(s)}–{minutes_to_time(e)} ({e - s} min)"
            for s, e in free_slots
        ]

        return {
            "date":        date,
            "timeline":    timeline,
            "pending":     pending,
            "completed":   completed,
            "cancelled":   cancelled,
            "free_slots":  free_summary,
            "total_tasks": len(tasks),
        }

    except ValueError as e:
        return {"error": str(e)}
    except Exception as e:
        return {"error": f"Unexpected error fetching tasks: {e}"}


# ─────────────────────────────────────────────
# RESCHEDULE TASK
# ─────────────────────────────────────────────

def reschedule_task(
    tool_context: ToolContext,
    task_id: str,
    new_time: str,
) -> dict:
    """
    Move an existing task to a new start time on the same date,
    and update the matching Google Calendar event.

    Args:
        task_id:  8-char task ID from create_task / get_day_tasks.
        new_time: New start time in "HH:MM" format.

    Returns dict with status="rescheduled" or status="conflict".
    """
    try:
        ref  = db.collection("tasks").document(task_id)
        snap = ref.get()

        if not snap.exists:
            return {"error": f"Task '{task_id}' not found."}

        data     = snap.to_dict()
        date     = data["date"]
        duration = int(data.get("duration", 60))
        title    = data.get("title", task_id)

        start = time_to_minutes(new_time)
        end   = start + duration

        occupied = get_occupied_for_date(db, date, exclude_task_id=task_id)

        if is_conflict(start, end, occupied):
            suggestion = suggest_next_slot(duration, occupied)
            return {
                "status":         "conflict",
                "task_id":        task_id,
                "message":        f"'{new_time}' is not available.",
                "suggested_time": suggestion,
                "hint": (
                    f"Try {suggestion} instead."
                    if suggestion else "No free slot today."
                ),
            }

        start_str = minutes_to_time(start)
        end_str   = minutes_to_time(end)

        # ── Firestore update ───────────────────────────────────────────────
        ref.update({
            "scheduled_start": f"{date}T{start_str}",
            "scheduled_end":   f"{date}T{end_str}",
            "status":          "scheduled",
            "updated_at":      _now_iso(),
        })

        # ── Calendar sync ──────────────────────────────────────────────────
        cal_event_id = _sync_to_calendar(task_id, title, date, start_str, end_str)
        if cal_event_id:
            ref.update({"calendar_event_id": cal_event_id})

        return {
            "status":            "rescheduled",
            "task_id":           task_id,
            "title":             title,
            "date":              date,
            "start":             start_str,
            "end":               end_str,
            "calendar_event_id": cal_event_id,
            "calendar_synced":   cal_event_id is not None,
        }

    except ValueError as e:
        return {"error": str(e)}
    except Exception as e:
        return {"error": f"Unexpected error rescheduling task: {e}"}


# ─────────────────────────────────────────────
# UPDATE TASK STATUS
# ─────────────────────────────────────────────

VALID_STATUSES = {"pending", "scheduled", "in_progress", "completed", "cancelled"}


def update_task_status(
    tool_context: ToolContext,
    task_id: str,
    status: str,
) -> dict:
    """
    Change the status of a task.

    When status is set to "cancelled", the Google Calendar event is deleted.

    Valid statuses: pending, scheduled, in_progress, completed, cancelled.

    Args:
        task_id: 8-char task ID.
        status:  New status string.
    """
    try:
        if status not in VALID_STATUSES:
            return {
                "error": (
                    f"Invalid status '{status}'. "
                    f"Valid options: {', '.join(sorted(VALID_STATUSES))}."
                )
            }

        ref  = db.collection("tasks").document(task_id)
        snap = ref.get()
        if not snap.exists:
            return {"error": f"Task '{task_id}' not found."}

        data = snap.to_dict()
        ref.update({"status": status, "updated_at": _now_iso()})

        # ── Remove Calendar event when cancelled ───────────────────────────
        cal_deleted = False
        if status == "cancelled":
            cal_event_id = data.get("calendar_event_id")
            if cal_event_id:
                result = delete_calendar_event(cal_event_id)
                cal_deleted = result.get("deleted", False)
                if cal_deleted:
                    ref.update({"calendar_event_id": None})

        return {
            "task_id":        task_id,
            "status":         status,
            "updated":        True,
            "calendar_event_deleted": cal_deleted,
        }

    except Exception as e:
        return {"error": f"Unexpected error updating status: {e}"}


# ─────────────────────────────────────────────
# DELETE TASK
# ─────────────────────────────────────────────

def delete_task(tool_context: ToolContext, task_id: str) -> dict:
    """
    Permanently delete a task from Firestore and remove its Calendar event.

    Args:
        task_id: 8-char task ID.
    """
    try:
        ref  = db.collection("tasks").document(task_id)
        snap = ref.get()
        if not snap.exists:
            return {"error": f"Task '{task_id}' not found."}

        data = snap.to_dict()

        # ── Delete Calendar event first ────────────────────────────────────
        cal_deleted = False
        cal_event_id = data.get("calendar_event_id")
        if cal_event_id:
            result      = delete_calendar_event(cal_event_id)
            cal_deleted = result.get("deleted", False)

        ref.delete()

        return {
            "status":                 "deleted",
            "task_id":                task_id,
            "title":                  data.get("title", task_id),
            "calendar_event_deleted": cal_deleted,
        }

    except Exception as e:
        return {"error": f"Unexpected error deleting task: {e}"}


# ─────────────────────────────────────────────
# LIST ALL TASKS  (utility)
# ─────────────────────────────────────────────

def list_tasks(
    tool_context: ToolContext,
    date: Optional[str] = None,
    status: Optional[str] = None,
) -> dict:
    """
    List tasks, optionally filtered by date and/or status.

    Args:
        date:   Optional date filter ("today", "YYYY-MM-DD", …).
        status: Optional status filter.

    Returns:
        tasks: list of task summaries, count.
    """
    try:
        query = db.collection("tasks")

        if date:
            query = query.where("date", "==", parse_date(date))
        if status:
            if status not in VALID_STATUSES:
                return {"error": f"Invalid status filter '{status}'."}
            query = query.where("status", "==", status)

        docs  = query.stream()
        tasks = [_parse_scheduled(d.to_dict()) for d in docs]
        tasks.sort(key=lambda t: (t.get("date", ""), t.get("start", "99:99")))

        return {"tasks": tasks, "count": len(tasks)}

    except ValueError as e:
        return {"error": str(e)}
    except Exception as e:
        return {"error": f"Unexpected error listing tasks: {e}"}