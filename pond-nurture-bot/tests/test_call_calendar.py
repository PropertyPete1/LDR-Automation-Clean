"""Website call times follow the lead onto the right calendar (owner's rule, 2026-12-05).

The visitor picks a time, the appointment goes on whoever holds the lead
(usually Laila); she round-robins it or keeps it, and the appointment moves
with the lead. FUB is the source of truth: the runner reads the appointment's
real invitees every time. No network: a FUB stand-in that keeps appointments
the way FUB does (PUT replaces the invitee list), plus the real AuditDB.
"""
from __future__ import annotations

import datetime as dt
import sqlite3

from fub_automation.call_calendar import (
    WEBSITE_CALL_TAG,
    call_refs,
    sync_website_call_appointments,
)

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 12, 5, 19, 0, tzinfo=UTC)          # 1 PM Central
CALL = dt.datetime(2026, 12, 5, 22, 0, tzinfo=UTC)         # 4 PM Central
LAILA, STEF, AGENT2, PETER = 35, 11, 12, 2


def z(t):
    return t.isoformat().replace("+00:00", "Z")


def _ref(appt=5150, at=CALL, user=LAILA):
    return f"[website-call appt={appt} start={z(at)} user={user}]"


def _person(pid=777, holder=STEF, tags=None):
    return {"id": pid, "firstName": "Jose", "lastName": "Reyes", "assignedUserId": holder,
            "tags": tags if tags is not None else ["Website Lead", WEBSITE_CALL_TAG]}


def _appt(appt_id=5150, users=(LAILA,), pid=777, start=CALL):
    return {"id": appt_id, "title": "Call: Jose Reyes (picked on website)", "description": "picked on site",
            "start": z(start), "end": z(start + dt.timedelta(minutes=30)), "allDay": False,
            "invitees": [{"userId": u} for u in users] + [{"personId": pid}]}


class FakeFub:
    def __init__(self, people, notes, appts=None, dry_run=False):
        self.people, self.notes, self.dry_run = people, notes, dry_run
        self.appts = {a["id"]: a for a in (appts or [])}
        self.puts, self.person_updates, self.listed_with = [], [], []
        self.fresh_tags = None  # what a fresh get_person returns, if set

    def get_people(self, **params):
        self.listed_with.append(params)
        return self.people

    def get_person(self, person_id):
        base = next(p for p in self.people if p["id"] == person_id)
        return {**base, "tags": self.fresh_tags} if self.fresh_tags is not None else base

    def get_notes(self, person_id, limit=100):
        value = self.notes.get(person_id, [])
        if isinstance(value, Exception):
            raise value
        return value

    def get_appointment(self, appointment_id):
        value = self.appts.get(appointment_id)
        if isinstance(value, Exception):
            raise value
        return value

    def update_appointment(self, appointment_id, payload):
        self.puts.append((appointment_id, payload))
        if self.dry_run:
            return {"dry_run": True}
        self.appts[appointment_id] = {**self.appts[appointment_id], **payload, "id": appointment_id}
        return self.appts[appointment_id]

    def update_person(self, person_id, payload, merge_tags=False):
        self.person_updates.append((person_id, payload, merge_tags))
        return {"dry_run": True} if self.dry_run else {}

    def users_on(self, appt_id):
        return [i["userId"] for i in self.appts[appt_id]["invitees"] if "userId" in i]


def _note(*refs):
    return [{"subject": "Call time picked on website", "body": "Picked a call time...\n" + "\n".join(refs)}]


def _fub(holder=STEF, on=(LAILA,), **kw):
    return FakeFub([_person(holder=holder)], {777: _note(_ref(user=LAILA))}, [_appt(users=on)], **kw)


# ── the moves ────────────────────────────────────────────────────────────────

def test_laila_hands_it_to_an_agent_and_the_call_moves_to_the_agent(tmp_db):
    fub = _fub(holder=STEF)
    summary = sync_website_call_appointments(fub, tmp_db, now=NOW)
    assert fub.listed_with == [{"tags": WEBSITE_CALL_TAG}]
    assert summary["moved"] == 1
    appt, payload = fub.puts[0]
    assert appt == 5150
    assert payload["invitees"] == [{"userId": STEF}, {"personId": 777}]
    assert payload["start"] == z(CALL) and payload["title"] == "Call: Jose Reyes (picked on website)"
    assert fub.users_on(5150) == [STEF]


def test_laila_keeps_it_and_nothing_moves(tmp_db):
    fub = _fub(holder=LAILA)
    sync_website_call_appointments(fub, tmp_db, now=NOW)
    assert fub.puts == []


def test_once_moved_it_is_not_moved_again_every_run(tmp_db):
    fub = _fub(holder=STEF)
    for minutes in (0, 5, 10):
        sync_website_call_appointments(fub, tmp_db, now=NOW + dt.timedelta(minutes=minutes))
    assert len(fub.puts) == 1


def test_agent_misses_back_to_laila_then_a_second_agent(tmp_db):
    fub = _fub(holder=STEF)
    sync_website_call_appointments(fub, tmp_db, now=NOW)
    fub.people = [_person(holder=LAILA)]
    sync_website_call_appointments(fub, tmp_db, now=NOW + dt.timedelta(hours=1))
    fub.people = [_person(holder=AGENT2)]
    sync_website_call_appointments(fub, tmp_db, now=NOW + dt.timedelta(hours=1, minutes=10))
    assert [p["invitees"][0]["userId"] for _, p in fub.puts] == [STEF, LAILA, AGENT2]
    assert fub.users_on(5150) == [AGENT2]


def test_a_lost_state_db_cannot_strand_the_call(tmp_db, tmp_path, m):
    """ChatGPT's repro: booked on Laila, moved to agent, DB reset, lead back to
    Laila. The runner reads FUB, sees the agent, and moves it back."""
    fub = _fub(holder=STEF)
    sync_website_call_appointments(fub, tmp_db, now=NOW)
    fresh_db = m.AuditDB(str(tmp_path / "fresh.sqlite3"))
    fub.people = [_person(holder=LAILA)]
    summary = sync_website_call_appointments(fub, fresh_db, now=NOW + dt.timedelta(hours=1))
    assert summary["moved"] == 1 and fub.users_on(5150) == [LAILA]


def test_a_manual_change_in_fub_is_respected_or_corrected(tmp_db):
    # Someone moved it by hand to the wrong person: corrected to the holder.
    fub = _fub(holder=STEF, on=(PETER,))
    sync_website_call_appointments(fub, tmp_db, now=NOW)
    assert fub.users_on(5150) == [STEF]
    # Someone added a co-agent by hand alongside the holder: left alone.
    fub2 = _fub(holder=STEF, on=(STEF, PETER))
    sync_website_call_appointments(fub2, tmp_db, now=NOW)
    assert fub2.puts == []


def test_a_call_rescheduled_by_hand_keeps_its_new_time_when_moved(tmp_db):
    later = CALL + dt.timedelta(hours=1)
    fub = FakeFub([_person(holder=STEF)], {777: _note(_ref(user=LAILA))}, [_appt(users=(LAILA,), start=later)])
    sync_website_call_appointments(fub, tmp_db, now=NOW)
    assert fub.puts[0][1]["start"] == z(later)


def test_hand_off_at_9pm_moves_it_for_a_10am_call(tmp_db):
    nine_pm = dt.datetime(2026, 12, 6, 3, 0, tzinfo=UTC)
    ten_am = dt.datetime(2026, 12, 6, 16, 0, tzinfo=UTC)
    fub = FakeFub([_person(holder=STEF)], {777: _note(_ref(at=ten_am))}, [_appt(users=(LAILA,), start=ten_am)])
    sync_website_call_appointments(fub, tmp_db, now=nine_pm)
    assert fub.users_on(5150) == [STEF]


def test_unassigned_or_ponded_lead_leaves_the_calendar_alone(tmp_db):
    fub = _fub(holder=None)
    sync_website_call_appointments(fub, tmp_db, now=NOW)
    assert fub.puts == []


def test_a_call_already_started_is_never_moved(tmp_db):
    fub = _fub(holder=STEF)
    sync_website_call_appointments(fub, tmp_db, now=CALL + dt.timedelta(minutes=5))
    assert fub.puts == []


def test_deleted_appointment_is_skipped(tmp_db):
    fub = FakeFub([_person(holder=STEF)], {777: _note(_ref())}, [])
    assert sync_website_call_appointments(fub, tmp_db, now=NOW)["errors"] == 0
    assert fub.puts == []


def test_two_bookings_both_follow_the_lead(tmp_db):
    fub = FakeFub([_person(holder=STEF)], {777: _note(_ref(appt=1), _ref(appt=2, at=CALL + dt.timedelta(hours=1)))},
                  [_appt(1), _appt(2, start=CALL + dt.timedelta(hours=1))])
    sync_website_call_appointments(fub, tmp_db, now=NOW)
    assert fub.users_on(1) == [STEF] and fub.users_on(2) == [STEF]


def test_an_old_booking_rescheduled_by_hand_follows_even_with_a_newer_booking(tmp_db):
    """ChatGPT re-review repro: appointment 1 booked two days ago but moved by
    hand to today 4 PM, appointment 2 booked for today. Both must follow."""
    two_days_ago = CALL - dt.timedelta(days=2)
    fub = FakeFub([_person(holder=AGENT2)], {777: _note(_ref(appt=1, at=two_days_ago), _ref(appt=2))},
                  [_appt(1, users=(STEF,), start=CALL), _appt(2, users=(STEF,))])
    sync_website_call_appointments(fub, tmp_db, now=NOW)
    assert fub.users_on(1) == [AGENT2] and fub.users_on(2) == [AGENT2]


def test_a_new_booking_landing_mid_run_keeps_the_tag(tmp_db):
    """ChatGPT re-review repro: the runner read only the old booking, then the
    website added a new one before the runner reached the untag step."""
    old = CALL - dt.timedelta(days=3)
    notes_first = _note(_ref(appt=1, at=old))
    notes_later = _note(_ref(appt=1, at=old), _ref(appt=2))

    class MidRun(FakeFub):
        reads = 0

        def get_notes(self, person_id, limit=100):
            self.reads += 1
            return notes_first if self.reads == 1 else notes_later
    fub = MidRun([_person(holder=STEF)], {}, [_appt(1, start=old), _appt(2)])
    sync_website_call_appointments(fub, tmp_db, now=NOW)
    assert fub.person_updates == [], "the new booking's tag must stay"


def test_an_error_reading_an_appointment_never_untags(tmp_db):
    old = CALL - dt.timedelta(days=3)
    fub = FakeFub([_person(holder=STEF)], {777: _note(_ref(appt=1, at=old))}, [])
    fub.appts[1] = RuntimeError("FUB 500")
    sync_website_call_appointments(fub, tmp_db, now=NOW)
    assert fub.person_updates == []


# ── the tag ──────────────────────────────────────────────────────────────────

def test_a_day_after_the_call_the_tag_comes_off_from_a_fresh_read(tmp_db):
    fub = _fub(holder=STEF)
    fub.fresh_tags = ["Website Lead", WEBSITE_CALL_TAG, "New Buyer"]  # added since the listing
    sync_website_call_appointments(fub, tmp_db, now=CALL + dt.timedelta(days=1, hours=1))
    assert fub.puts == []
    assert fub.person_updates == [(777, {"tags": ["Website Lead", "New Buyer"]}, False)], \
        "a tag added after the listing must survive"


def test_the_tag_stays_while_a_call_moved_later_by_hand_is_still_ahead(tmp_db):
    moved_to = CALL + dt.timedelta(days=3)
    fub = FakeFub([_person(holder=STEF)], {777: _note(_ref(user=LAILA))}, [_appt(users=(LAILA,), start=moved_to)])
    sync_website_call_appointments(fub, tmp_db, now=CALL + dt.timedelta(days=1, hours=1))
    assert fub.person_updates == []
    assert fub.users_on(5150) == [STEF], "and it still follows the lead"


def test_a_call_rescheduled_by_hand_counts_its_day_from_the_new_time(tmp_db):
    """ChatGPT round 3 repro: booked Monday, moved by hand to Thursday; the tag
    must not come off at Thursday 4:05 PM."""
    monday = CALL - dt.timedelta(days=3)
    fub = FakeFub([_person(holder=STEF)], {777: _note(_ref(at=monday))}, [_appt(users=(STEF,), start=CALL)])
    sync_website_call_appointments(fub, tmp_db, now=CALL + dt.timedelta(minutes=5))
    assert fub.person_updates == []
    sync_website_call_appointments(fub, tmp_db, now=CALL + dt.timedelta(days=1, minutes=5))
    assert len(fub.person_updates) == 1


def test_shortly_after_the_call_the_tag_stays(tmp_db):
    fub = _fub(holder=STEF)
    sync_website_call_appointments(fub, tmp_db, now=CALL + dt.timedelta(hours=3))
    assert fub.person_updates == []


def test_tagged_without_a_note_waits_instead_of_untagging(tmp_db):
    fub = FakeFub([_person(holder=STEF)], {777: []}, [])
    sync_website_call_appointments(fub, tmp_db, now=NOW)
    assert fub.puts == [] and fub.person_updates == []


def test_a_contact_without_the_tag_is_never_touched(tmp_db):
    fub = FakeFub([_person(holder=STEF, tags=["Website Lead"])], {777: _note(_ref())}, [_appt()])
    sync_website_call_appointments(fub, tmp_db, now=NOW)
    assert fub.puts == [] and fub.person_updates == []


# ── failure handling ─────────────────────────────────────────────────────────

def test_one_broken_contact_does_not_stop_the_rest(tmp_db):
    fub = FakeFub([_person(pid=1, holder=STEF), _person(pid=2, holder=STEF)],
                  {1: RuntimeError("FUB 500"), 2: _note(_ref(appt=9))}, [_appt(9, pid=2)])
    summary = sync_website_call_appointments(fub, tmp_db, now=NOW)
    assert summary["errors"] == 1 and [a for a, _ in fub.puts] == [9]


def test_one_broken_appointment_does_not_stop_the_next_on_the_same_contact(tmp_db):
    fub = FakeFub([_person(holder=STEF)], {777: _note(_ref(appt=1), _ref(appt=2, at=CALL + dt.timedelta(hours=1)))},
                  [_appt(2, start=CALL + dt.timedelta(hours=1))])
    fub.appts[1] = RuntimeError("FUB 500")
    summary = sync_website_call_appointments(fub, tmp_db, now=NOW)
    assert summary["errors"] == 1 and fub.users_on(2) == [STEF]


def test_fub_down_one_run_then_caught_up_next_run(tmp_db):
    class Flaky(FakeFub):
        down = True

        def get_people(self, **params):
            if self.down:
                raise RuntimeError("FUB down")
            return super().get_people(**params)
    fub = Flaky([_person(holder=STEF)], {777: _note(_ref())}, [_appt()])
    assert sync_website_call_appointments(fub, tmp_db, now=NOW)["errors"] == 1
    fub.down = False
    sync_website_call_appointments(fub, tmp_db, now=NOW + dt.timedelta(minutes=5))
    assert fub.users_on(5150) == [STEF]


def test_dry_run_moves_and_untags_nothing_for_real(tmp_db):
    fub = _fub(holder=STEF, dry_run=True)
    s1 = sync_website_call_appointments(fub, tmp_db, now=NOW)
    assert s1["moved"] == 0 and len(fub.puts) == 1
    s2 = sync_website_call_appointments(fub, tmp_db, now=CALL + dt.timedelta(days=2))
    assert s2["untagged"] == 0


def test_reads_the_exact_line_the_website_writes():
    # Must match lifestyle-website server/callTime.ts callTimeRefLine().
    refs = call_refs([{"body": "x\n[website-call appt=5150 start=2026-12-05T21:00:00.000Z user=35]"}])
    assert [(r.appointment_id, r.start.isoformat(), r.booked_user_id) for r in refs] == \
        [(5150, "2026-12-05T21:00:00+00:00", 35)]


def test_client_update_sends_no_invitation_and_get_treats_404_as_deleted(m, settings, fake_http):
    settings.dry_run = False
    client = m.FollowUpBossClient(settings)
    client.update_appointment(5150, {"title": "t"})
    call = fake_http.calls[0]
    assert call.method == "PUT" and call.url.endswith("/appointments/5150")
    assert call.params == {"sendInvitation": "false"}
    fake_http.responses = [(404, {"errorMessage": "not found"})]
    assert client.get_appointment(5150) is None
