"""Website call times follow the lead onto the right calendar (owner's rule, 2026-12-05).

A visitor who picks a call time on the website's Get Started form gets a FUB
appointment with whoever holds the lead at that moment invited, so it lands on
that person's Google Calendar through FUB's calendar sync. Leads usually go to
Laila first, and she round-robins them to an agent or keeps them; when the lead
moves, the appointment has to move with it.

This runs on EVERY speed-to-lead run, 24/7, before the business-hours gate and
whether or not the 30/60-minute timers are switched on, so a hand-off at 8pm or
a timer switched off can never strand a call on the wrong calendar. It is
stateless against FUB: each run compares the appointment's holder with the
lead's current assignedUserId and fixes any difference, so a missed run is
caught up by the next one, and re-running is harmless.

Contract with the website (lifestyle-website server/callTime.ts):
  - the contact carries the tag WEBSITE_CALL_TAG;
  - the "Call time picked on website" note ends with
    [website-call appt=<id> start=<ISO UTC> user=<FUB user id, 0 if none>]

Nothing here emails or texts anyone: appointment updates go out with
sendInvitation=false.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import re
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional

LOGGER = logging.getLogger("speed_to_lead")
UTC = dt.timezone.utc

WEBSITE_CALL_TAG = "Website Call Time"
SYNC_ACTION = "website_call_appointment"
CALL_LENGTH = dt.timedelta(minutes=30)
# Once every call on a contact is this far in the past, the tag comes off so
# the contact stops being checked.
UNTAG_AFTER = dt.timedelta(hours=2)
_REF = re.compile(r"\[website-call appt=(\d+) start=(\S+?) user=(\d+)\]")


@dataclass(frozen=True)
class CallRef:
    appointment_id: int
    start: dt.datetime
    booked_user_id: int


def _parse_start(raw: str) -> Optional[dt.datetime]:
    try:
        value = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def call_refs(notes: Iterable[dict]) -> List[CallRef]:
    """Every website call reference in the contact's notes, one per appointment."""
    seen: Dict[int, CallRef] = {}
    for note in notes or []:
        for match in _REF.finditer(str(note.get("body") or "")):
            start = _parse_start(match.group(2))
            if start is None:
                continue
            ref = CallRef(int(match.group(1)), start, int(match.group(3)))
            seen.setdefault(ref.appointment_id, ref)
    return sorted(seen.values(), key=lambda r: r.start)


def _last_moved_to(db, since: dt.datetime) -> Dict[int, int]:
    """appointment id -> the user it was last moved to by this sync."""
    out: Dict[int, int] = {}
    try:
        rows = db.recent_audit_rows([SYNC_ACTION], since)  # newest first
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("Call calendar: audit lookup failed: %s", exc)
        return out
    for row in rows:
        if row.get("status") != "moved":
            continue
        try:
            details = json.loads(row.get("details") or "{}")
            appt, to_user = int(details["appointment_id"]), int(details["to_user"])
        except (ValueError, KeyError, TypeError):
            continue
        out.setdefault(appt, to_user)
    return out


def _full_name(person: dict) -> str:
    name = " ".join(str(person.get(k) or "").strip() for k in ("firstName", "lastName")).strip()
    return name or str(person.get("name") or "").strip() or "website lead"


def _central_label(at: dt.datetime) -> str:
    from zoneinfo import ZoneInfo

    local = at.astimezone(ZoneInfo("America/Chicago"))
    hour = local.strftime("%I:%M %p").lstrip("0")
    return f"{local.strftime('%A, %b')} {local.day} at {hour} Central"


def appointment_payload(person: dict, ref: CallRef, holder: int) -> dict:
    return {
        "title": f"Call: {_full_name(person)} (picked on website)",
        "description": f"They picked this time on the website (Get Started). {_central_label(ref.start)}.",
        "start": ref.start.astimezone(UTC).isoformat().replace("+00:00", "Z"),
        "end": (ref.start + CALL_LENGTH).astimezone(UTC).isoformat().replace("+00:00", "Z"),
        "allDay": False,
        "invitees": [{"userId": holder}, {"personId": int(person["id"])}],
    }


def sync_website_call_appointments(fub, db, *, now: Optional[dt.datetime] = None) -> Dict[str, int]:
    """Move each upcoming website call to whoever holds the lead now. Never raises."""
    now = now or dt.datetime.now(UTC)
    summary = {"contacts": 0, "moved": 0, "untagged": 0, "errors": 0}
    try:
        people = fub.get_people(tags=WEBSITE_CALL_TAG)
    except Exception as exc:  # noqa: BLE001
        LOGGER.error("Call calendar: could not list tagged contacts: %s", exc)
        summary["errors"] += 1
        return summary
    moved_to = _last_moved_to(db, now - dt.timedelta(days=14))

    for person in people:
        tags = person.get("tags")
        if not isinstance(tags, list) or WEBSITE_CALL_TAG not in tags:
            continue  # not visibly ours: never touch a contact we can't confirm
        summary["contacts"] += 1
        try:
            pid = int(person["id"])
            refs = call_refs(fub.get_notes(pid, limit=100))
            if not refs:
                # The website tags the contact just before it writes the note:
                # wait for the note rather than dropping the contact.
                continue
            upcoming = [r for r in refs if r.start > now]
            if not upcoming:
                if refs[-1].start + UNTAG_AFTER < now:
                    fub.update_person(pid, {"tags": [t for t in tags if t != WEBSITE_CALL_TAG]})
                    db.log(SYNC_ACTION, "untagged", pid, {"last_call": refs[-1].start.isoformat()})
                    summary["untagged"] += 1
                continue
            holder = int(person.get("assignedUserId") or 0)
            if holder <= 0:
                continue  # in a pond / unassigned: leave the calendar alone
            for ref in upcoming:
                on_calendar_of = moved_to.get(ref.appointment_id, ref.booked_user_id)
                if on_calendar_of == holder:
                    continue
                result = fub.update_appointment(ref.appointment_id, appointment_payload(person, ref, holder))
                status = "dry_run" if isinstance(result, dict) and result.get("dry_run") else "moved"
                db.log(SYNC_ACTION, status, pid, {
                    "appointment_id": ref.appointment_id, "from_user": on_calendar_of,
                    "to_user": holder, "start": ref.start.isoformat(),
                })
                if status == "moved":
                    moved_to[ref.appointment_id] = holder
                    summary["moved"] += 1
                    LOGGER.info("Call calendar: appointment %s moved from user %s to user %s",
                                ref.appointment_id, on_calendar_of, holder)
        except Exception as exc:  # noqa: BLE001 — one contact never stops the rest
            summary["errors"] += 1
            LOGGER.error("Call calendar: contact %s failed: %s", person.get("id"), exc)
    LOGGER.info("Call calendar: %s", summary)
    return summary
