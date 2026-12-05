"""Website call times follow the lead onto the right calendar (owner's rule, 2026-12-05).

A visitor who picks a call time on the website's Get Started form gets a FUB
appointment with whoever holds the lead at that moment invited, so it lands on
that person's Google Calendar through FUB's calendar sync. Leads usually go to
Laila first, and she round-robins them to an agent or keeps them; when the lead
moves, the appointment has to move with it.

This runs on EVERY speed-to-lead run, 24/7, before the business-hours gate and
whether or not the 30/60-minute timers are switched on, so a hand-off at 8pm or
a timer switched off can never strand a call on the wrong calendar.

FUB is the source of truth (review fix, 2026-12-05): each run READS the
appointment's current invitees from FUB and compares them with the lead's
current assignedUserId. The local audit log is a record only, never consulted
to decide, so a lost or reset state DB, a missed run, or a manual change in FUB
can't leave a call on the wrong calendar. If the holder is already invited the
appointment is left alone (so anyone added by hand stays); if not, the users are
replaced by the holder. Time, title and description are taken from FUB's copy,
so a call rescheduled by hand keeps its new time.

Contract with the website (lifestyle-website server/callTime.ts):
  - the contact carries the tag WEBSITE_CALL_TAG;
  - the "Call time picked on website" note ends with
    [website-call appt=<id> start=<ISO UTC> user=<FUB user id, 0 if none>]

Nothing here emails or texts anyone: appointment updates go out with
sendInvitation=false.
"""
from __future__ import annotations

import datetime as dt
import logging
import re
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional

LOGGER = logging.getLogger("speed_to_lead")
UTC = dt.timezone.utc

WEBSITE_CALL_TAG = "Website Call Time"
SYNC_ACTION = "website_call_appointment"
# The tag comes off once every call on the contact is over (per FUB) and the
# newest booked time is over a day old, so the contact stops being checked.
UNTAG_AFTER = dt.timedelta(days=1)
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


def _int(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def invited_users(appt: dict) -> List[int]:
    return [u for u in (_int(i.get("userId")) for i in appt.get("invitees") or []) if u > 0]


def appointment_payload(appt: dict, person_id: int, holder: int) -> dict:
    """FUB's own copy of the appointment with the users replaced by the holder.

    PUT replaces the whole invitee list (verified live 2026-12-05), so the
    contact invitees are carried over, and the contact itself is added if the
    appointment somehow lost it.
    """
    people = [{"personId": _int(i.get("personId"))} for i in appt.get("invitees") or [] if _int(i.get("personId")) > 0]
    if not any(p["personId"] == person_id for p in people):
        people.append({"personId": person_id})
    payload = {
        "title": appt.get("title") or "Call (picked on website)",
        "start": appt["start"],
        "end": appt.get("end") or appt["start"],
        "allDay": bool(appt.get("allDay", False)),
        "invitees": [{"userId": holder}] + people,
    }
    for key in ("description", "location", "typeId"):
        if appt.get(key) not in (None, ""):
            payload[key] = appt[key]
    return payload


def _starts_after(appt: Optional[dict], now: dt.datetime) -> bool:
    start = _parse_start(str((appt or {}).get("start") or ""))
    return start is not None and start > now


def _sync_one(fub, db, pid: int, ref: CallRef, appt: dict, holder: int, summary: Dict[str, int]) -> None:
    """appt is FUB's current copy and is known to start in the future."""
    start = _parse_start(str(appt.get("start") or ""))
    users = invited_users(appt)
    if holder in users:
        return  # already on the holder's calendar (anyone added by hand stays)
    result = fub.update_appointment(ref.appointment_id, appointment_payload(appt, pid, holder))
    status = "dry_run" if isinstance(result, dict) and result.get("dry_run") else "moved"
    db.log(SYNC_ACTION, status, pid, {
        "appointment_id": ref.appointment_id, "from_users": users, "to_user": holder, "start": start.isoformat(),
    })
    if status == "moved":
        summary["moved"] += 1
        LOGGER.info("Call calendar: appointment %s moved from users %s to user %s", ref.appointment_id, users, holder)


def _untag(fub, db, pid: int, known: set, last: CallRef, summary: Dict[str, int]) -> None:
    """Take only our tag off, from FRESH reads of the contact's notes and tags.

    The notes are read again first: if a new booking landed since this run
    listed them, the tag stays. FUB has no remove-one-tag call, so the write
    replaces the list; reading the tags immediately before writing keeps the
    window for clobbering a tag another system adds to a moment, and it happens
    once per contact, a day after the last call.
    """
    if {r.appointment_id for r in call_refs(fub.get_notes(pid, limit=100))} - known:
        return  # a new booking arrived meanwhile: keep tracking
    fresh = fub.get_person(pid) or {}
    tags = fresh.get("tags")
    if not isinstance(tags, list) or WEBSITE_CALL_TAG not in tags:
        return
    result = fub.update_person(pid, {"tags": [t for t in tags if t != WEBSITE_CALL_TAG]})
    status = "dry_run" if isinstance(result, dict) and result.get("dry_run") else "untagged"
    db.log(SYNC_ACTION, status, pid, {"last_call": last.start.isoformat()})
    if status == "untagged":
        summary["untagged"] += 1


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
    for person in people:
        tags = person.get("tags")
        if not isinstance(tags, list) or WEBSITE_CALL_TAG not in tags:
            continue  # not visibly ours: never touch a contact we can't confirm
        summary["contacts"] += 1
        try:
            pid = int(person["id"])
            refs = call_refs(fub.get_notes(pid, limit=100))
            if not refs:
                # The website writes the note before the tag, so this should not
                # happen; if it does, wait rather than drop the contact.
                continue
            holder = _int(person.get("assignedUserId"))
            any_ahead = False
            # The 1-day cleanup clock runs from the latest REAL start (a call
            # rescheduled by hand counts from its new time).
            latest = refs[-1].start
            # Every reference is checked against FUB's own copy, so a call
            # rescheduled by hand is judged by its real time.
            for ref in refs:
                try:
                    appt = fub.get_appointment(ref.appointment_id)
                    real = _parse_start(str((appt or {}).get("start") or ""))
                    if real is not None and real > latest:
                        latest = real
                    if not _starts_after(appt, now):
                        continue  # deleted, started or over: never moved
                    any_ahead = True
                    if holder > 0:  # in a pond / unassigned: leave the calendar alone
                        _sync_one(fub, db, pid, ref, appt, holder, summary)
                except Exception as exc:  # noqa: BLE001 — one appointment never stops the next
                    summary["errors"] += 1
                    any_ahead = True  # unknown: never untag on an error
                    LOGGER.error("Call calendar: appointment %s failed: %s", ref.appointment_id, exc)
            if not any_ahead and latest + UNTAG_AFTER < now:
                _untag(fub, db, pid, {r.appointment_id for r in refs}, refs[-1], summary)
        except Exception as exc:  # noqa: BLE001 — one contact never stops the rest
            summary["errors"] += 1
            LOGGER.error("Call calendar: contact %s failed: %s", person.get("id"), exc)
    LOGGER.info("Call calendar: %s", summary)
    return summary
