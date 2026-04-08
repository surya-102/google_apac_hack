"""
gcal.py — Google Calendar integration helpers.

Handles creating, updating, and deleting Calendar events that mirror
tasks stored in Firestore. Each task gets a Calendar event with a
popup notification so the user is reminded before it starts.
"""

import datetime
from typing import Optional
from zoneinfo import ZoneInfo

from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
import google.auth
# ─── Configuration ────────────────────────────────────────────────────────────

# Path to your service-account JSON key (set via env or direct path)
import os
SERVICE_ACCOUNT_FILE = os.getenv(
    "GOOGLE_SERVICE_ACCOUNT_FILE",
    "service_account.json",          # default: file in project root
)

# The Google account / calendar that events are written TO.
# For a personal calendar this is the user's Gmail address.
# The service account must be granted "Make changes to events" permission
# on this calendar (see setup instructions).
CALENDAR_ID = os.getenv("GOOGLE_CALENDAR_ID", "primary")

# IANA timezone for the user — change to match your locale.
USER_TIMEZONE = os.getenv("USER_TIMEZONE", "Asia/Kolkata")

# Minutes before the event starts to send a popup notification.
REMINDER_MINUTES = int(os.getenv("CALENDAR_REMINDER_MINUTES", "10"))

SCOPES = ["https://www.googleapis.com/auth/calendar"]


# ─── Client factory ───────────────────────────────────────────────────────────

def _get_service():
    """Build and return an authenticated Calendar API service object.
    credentials = service_account.Credentials.from_service_account_file(
        SERVICE_ACCOUNT_FILE, scopes=SCOPES
    )"""
    credentials, _ = google.auth.default(scopes=SCOPES)
    # If using domain-wide delegation, uncomment and set the user to impersonate:
    # credentials = credentials.with_subject("user@yourdomain.com")
    return build( "calendar", "v3", credentials=credentials)


# ─── Event helpers ────────────────────────────────────────────────────────────

def _make_event_body(
    title: str,
    date: str,
    start_time: str,
    end_time: str,
    task_id: str,
    description: str = "",
) -> dict:
    """
    Build a Calendar event resource dict.

    Args:
        title:      Event summary / title.
        date:       YYYY-MM-DD date string.
        start_time: HH:MM start time.
        end_time:   HH:MM end time.
        task_id:    Stored in extendedProperties so we can look it up later.
        description: Optional body text.
    """
    tz = USER_TIMEZONE
    return {
        "summary": title,
        "description": description or f"Task ID: {task_id}",
        "start": {
            "dateTime": f"{date}T{start_time}:00",
            "timeZone": tz,
        },
        "end": {
            "dateTime": f"{date}T{end_time}:00",
            "timeZone": tz,
        },
        "reminders": {
            "useDefault": False,
            "overrides": [
                {"method": "popup", "minutes": REMINDER_MINUTES},
                {"method": "email", "minutes": REMINDER_MINUTES},
            ],
        },
        # Store our internal task_id so we can update/delete by it later
        "extendedProperties": {
            "private": {"task_manager_task_id": task_id}
        },
    }


# ─── Public API ───────────────────────────────────────────────────────────────

def create_calendar_event(
    title: str,
    date: str,
    start_time: str,
    end_time: str,
    task_id: str,
    description: str = "",
) -> dict:
    """
    Create a new Google Calendar event.

    Returns:
        {"event_id": "...", "html_link": "..."} on success.
        {"error": "..."} on failure.
    """
    try:
        service = _get_service()
        body = _make_event_body(title, date, start_time, end_time, task_id, description)
        event = (
            service.events()
            .insert(calendarId=CALENDAR_ID, body=body)
            .execute()
        )
        return {
            "event_id":  event["id"],
            "html_link": event.get("htmlLink", ""),
        }
    except HttpError as e:
        return {"error": f"Calendar API error: {e}"}
    except Exception as e:
        return {"error": f"Unexpected error creating calendar event: {e}"}


def update_calendar_event(
    event_id: str,
    title: str,
    date: str,
    start_time: str,
    end_time: str,
    task_id: str,
    description: str = "",
) -> dict:
    """
    Update an existing Calendar event's time / title.

    Returns:
        {"event_id": "...", "html_link": "..."} on success.
        {"error": "..."} on failure.
    """
    try:
        service = _get_service()
        body = _make_event_body(title, date, start_time, end_time, task_id, description)
        event = (
            service.events()
            .update(calendarId=CALENDAR_ID, eventId=event_id, body=body)
            .execute()
        )
        return {
            "event_id":  event["id"],
            "html_link": event.get("htmlLink", ""),
        }
    except HttpError as e:
        return {"error": f"Calendar API error updating event: {e}"}
    except Exception as e:
        return {"error": f"Unexpected error updating calendar event: {e}"}


def delete_calendar_event(event_id: str) -> dict:
    """
    Delete a Calendar event by its Google event ID.

    Returns:
        {"deleted": True} on success.
        {"error": "..."} on failure.
    """
    try:
        service = _get_service()
        service.events().delete(calendarId=CALENDAR_ID, eventId=event_id).execute()
        return {"deleted": True}
    except HttpError as e:
        return {"error": f"Calendar API error deleting event: {e}"}
    except Exception as e:
        return {"error": f"Unexpected error deleting calendar event: {e}"}


def find_event_by_task_id(task_id: str) -> Optional[str]:
    """
    Search the calendar for an event whose extendedProperties contain `task_id`.

    Returns the Google event ID string, or None if not found.
    """
    try:
        service = _get_service()
        # Search a wide window — adjust if needed
        now = datetime.datetime.now(ZoneInfo(USER_TIMEZONE))
        time_min = (now - datetime.timedelta(days=1)).isoformat()
        time_max = (now + datetime.timedelta(days=30)).isoformat()

        result = (
            service.events()
            .list(
                calendarId=CALENDAR_ID,
                privateExtendedProperty=f"task_manager_task_id={task_id}",
                timeMin=time_min,
                timeMax=time_max,
                singleEvents=True,
            )
            .execute()
        )
        items = result.get("items", [])
        return items[0]["id"] if items else None
    except Exception:
        return None