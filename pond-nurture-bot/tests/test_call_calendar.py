"""Website call times follow the lead onto the right calendar (owner's rule, 2026-12-05).

The visitor picks a time, the appointment goes on whoever holds the lead
(usually Laila); she round-robins it or keeps it, and the appointment moves
with the lead. No network: a small FUB stand-in plus the real AuditDB.
"""
from __future__ import annotations

import datetime as dt

from fub_automation.call_calendar import (
    WEBSITE_CALL_TAG,
    call_refs,
    sync_website_call_appointments,
)

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 12, 5, 19, 0, tzinfo=UTC)          # 1 PM Central
CALL = dt.datetime(2026, 12, 5, 22, 0, tzinfo=UTC)         # 4 PM Central
LAILA, STEF, PETER = 35, 11, 2


def _ref(appt=5150, at=CALL, user=LAILA):
    return f"[website-call appt={appt} start={at.isoformat().replace('+00:00', 'Z')} user={user}]"


def _person(pid=777, holder=STEF, tags=None):
    return {"id": pid, "firstName": "Jose", "lastName": "Reyes", "assignedUserId": holder,
            "tags": tags if tags is not None else ["Website Lead", WEBSITE_CALL_TAG]}


class FakeFub:
    def __init__(self, people, notes, dry_run=False):
        self.people, self.notes, self.dry_run = people, notes, dry_run
        self.puts, self.person_updates, self.listed_with = [], [], []

    def get_people(self, **params):
        self.listed_with.append(params)
        return self.people

    def get_notes(self, person_id, limit=100):
        value = self.notes.get(person_id, [])
        if isinstance(value, Exception):
            raise value
        return value

    def update_appointment(self, appointment_id, payload):
        self.puts.append((appointment_id, payload))
        return {"dry_run": True} if self.dry_run else {"id": appointment_id}

    def update_person(self, person_id, payload, merge_tags=False):
        self.person_updates.append((person_id, payload, merge_tags))
        return {}


def _note(*refs):
    return [{"subject": "Call time picked on website", "body": "Picked a call time...\n" + "\n".join(refs)}]


def test_laila_hands_it_to_an_agent_and_the_call_moves_to_the_agent(tmp_db):
    fub = FakeFub([_person(holder=STEF)], {777: _note(_ref(user=LAILA))})
    summary = sync_website_call_appointments(fub, tmp_db, now=NOW)

    assert fub.listed_with == [{"tags": WEBSITE_CALL_TAG}]
    assert summary["moved"] == 1
    appt, payload = fub.puts[0]
    assert appt == 5150
    assert payload["invitees"] == [{"userId": STEF}, {"personId": 777}]
    assert payload["start"] == "2026-12-05T22:00:00Z" and payload["end"] == "2026-12-05T22:30:00Z"
    assert payload["title"] == "Call: Jose Reyes (picked on website)"
    assert "Saturday, Dec 5 at 4:00 PM Central" in payload["description"]


def test_laila_keeps_it_and_nothing_moves(tmp_db):
    fub = FakeFub([_person(holder=LAILA)], {777: _note(_ref(user=LAILA))})
    sync_website_call_appointments(fub, tmp_db, now=NOW)
    assert fub.puts == []


def test_once_moved_it_is_not_moved_again_every_run(tmp_db):
    fub = FakeFub([_person(holder=STEF)], {777: _note(_ref(user=LAILA))})
    sync_website_call_appointments(fub, tmp_db, now=NOW)
    sync_website_call_appointments(fub, tmp_db, now=NOW + dt.timedelta(minutes=5))
    assert len(fub.puts) == 1


def test_agent_misses_lead_returns_to_laila_and_so_does_the_call(tmp_db):
    fub = FakeFub([_person(holder=STEF)], {777: _note(_ref(user=LAILA))})
    sync_website_call_appointments(fub, tmp_db, now=NOW)
    fub.people = [_person(holder=LAILA)]
    sync_website_call_appointments(fub, tmp_db, now=NOW + dt.timedelta(hours=1))
    assert [p["invitees"][0]["userId"] for _, p in fub.puts] == [STEF, LAILA]


def test_unassigned_or_ponded_lead_leaves_the_calendar_alone(tmp_db):
    fub = FakeFub([_person(holder=None)], {777: _note(_ref(user=LAILA))})
    sync_website_call_appointments(fub, tmp_db, now=NOW)
    assert fub.puts == []


def test_after_the_call_the_tag_comes_off_and_other_tags_stay(tmp_db):
    fub = FakeFub([_person(holder=STEF)], {777: _note(_ref(user=LAILA))})
    sync_website_call_appointments(fub, tmp_db, now=CALL + dt.timedelta(hours=3))
    assert fub.puts == [], "a call that already happened is never moved"
    assert fub.person_updates == [(777, {"tags": ["Website Lead"]}, False)]


def test_shortly_after_the_call_the_tag_stays(tmp_db):
    fub = FakeFub([_person(holder=STEF)], {777: _note(_ref(user=LAILA))})
    sync_website_call_appointments(fub, tmp_db, now=CALL + dt.timedelta(minutes=30))
    assert fub.person_updates == []


def test_tagged_before_the_note_lands_waits_instead_of_untagging(tmp_db):
    fub = FakeFub([_person(holder=STEF)], {777: []})
    sync_website_call_appointments(fub, tmp_db, now=NOW)
    assert fub.puts == [] and fub.person_updates == []


def test_a_contact_without_the_tag_is_never_touched(tmp_db):
    fub = FakeFub([_person(holder=STEF, tags=["Website Lead"])], {777: _note(_ref(user=LAILA))})
    sync_website_call_appointments(fub, tmp_db, now=NOW)
    assert fub.puts == [] and fub.person_updates == []


def test_one_broken_contact_does_not_stop_the_rest(tmp_db):
    fub = FakeFub([_person(pid=1, holder=STEF), _person(pid=2, holder=STEF)],
                  {1: RuntimeError("FUB 500"), 2: _note(_ref(appt=9, user=LAILA))})
    summary = sync_website_call_appointments(fub, tmp_db, now=NOW)
    assert summary["errors"] == 1 and [a for a, _ in fub.puts] == [9]


def test_dry_run_moves_nothing_for_real(tmp_db):
    fub = FakeFub([_person(holder=STEF)], {777: _note(_ref(user=LAILA))}, dry_run=True)
    sync_website_call_appointments(fub, tmp_db, now=NOW)
    sync_website_call_appointments(fub, tmp_db, now=NOW)
    assert len(fub.puts) == 2, "a dry run must not record the move as done"


def test_listing_failure_never_raises(tmp_db):
    class Down(FakeFub):
        def get_people(self, **params):
            raise RuntimeError("FUB down")
    assert sync_website_call_appointments(Down([], {}), tmp_db, now=NOW)["errors"] == 1


def test_reads_the_exact_line_the_website_writes():
    # Must match lifestyle-website server/callTime.ts callTimeRefLine().
    refs = call_refs([{"body": "x\n[website-call appt=5150 start=2026-12-05T21:00:00.000Z user=35]"}])
    assert [(r.appointment_id, r.start.isoformat(), r.booked_user_id) for r in refs] == \
        [(5150, "2026-12-05T21:00:00+00:00", 35)]


def test_appointment_update_tells_fub_to_send_no_invitation(m, settings, fake_http):
    settings.dry_run = False
    m.FollowUpBossClient(settings).update_appointment(5150, {"title": "t"})
    call = fake_http.calls[0]
    assert call.method == "PUT" and call.url.endswith("/appointments/5150")
    assert call.params == {"sendInvitation": "false"}
