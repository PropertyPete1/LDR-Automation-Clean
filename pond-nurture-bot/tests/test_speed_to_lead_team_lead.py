"""Speed-to-lead with the team lead in the chain (owner's rule, 2026-12-03).

A lead lands with Peter, he hands it to the team lead (Laila), she keeps it or
hands it to one of her agents. Her hand-off starts the agent's 30/60 clock;
the 30-minute warning and the 60-minute reassignment are real emails to the
holder with Laila CC'd; an agent's miss returns the lead to Laila with a fresh
clock for her, and her own miss returns it to Peter. No network.
"""
from __future__ import annotations

import datetime as dt

import pytest

from fub_automation import assigner

UTC = dt.timezone.utc
NOW = dt.datetime.now(UTC)
PETER, LAILA, STEF = 2, 9, 11
LAILA_ADDR = "laila@example.com"
STEF_ADDR = "stef@example.com"


def _stub(pid, agent, *, routed_by=PETER, updated=None):
    return {
        "id": pid, "firstName": "Jose", "lastName": "Reyes",
        "assignedUserId": agent, "assignedPondId": None, "stage": "Lead",
        "tags": [], "phones": [{"value": "(210) 555-0100"}], "emails": [],
        "source": "Website Form",
        "updated": (updated or NOW).isoformat(),
        "createdVia": "API", "createdById": PETER,
        "created": (NOW - dt.timedelta(days=2)).isoformat(),
        "updatedById": routed_by,
    }


@pytest.fixture()
def team(m, engine, monkeypatch):
    sent = []
    monkeypatch.setattr(engine.email, "send",
                        lambda *a, **k: sent.append((a, k)) or None)
    monkeypatch.setattr(engine, "user_cache_by_id", lambda: {
        LAILA: {"name": "Laila Maria", "email": LAILA_ADDR},
        STEF: {"name": "Stefanie Graham", "email": STEF_ADDR},
    })
    engine.rules.team_lead_name = "Laila"
    engine.rules.team_lead_user_id = None
    engine._team_lead_resolved = False
    engine._team_lead_user = None
    engine.rules.new_lead_timer_mode = "24_7"
    engine.settings.dry_run = False
    engine._sent = sent
    return engine


def _audit(db, action):
    return list(db.recent_audit_rows([action], NOW - dt.timedelta(days=1)))


# ── who arms ─────────────────────────────────────────────────────────────────

def _verdict(person):
    return assigner.resolve_assigner(person, PETER, team_lead_user_ids=[LAILA])


def test_laila_handing_a_lead_to_an_agent_arms():
    v = _verdict(_stub(42, STEF, routed_by=LAILA, updated=NOW))
    assert v.kind == assigner.TEAM_LEAD and v.arms and v.reason is None


def test_laila_editing_a_lead_she_holds_herself_does_not_arm():
    v = _verdict(_stub(42, LAILA, routed_by=LAILA, updated=NOW))
    assert not v.arms


def test_laila_adding_and_assigning_a_lead_arms():
    p = _stub(42, STEF, routed_by=LAILA)
    p.update(createdVia="Manually", createdById=LAILA,
             created=NOW.isoformat(), updated=NOW.isoformat())
    v = _verdict(p)
    assert v.kind == assigner.TEAM_LEAD and v.why == "added_and_assigned_by_team_lead"


def test_another_agent_routing_still_does_not_arm():
    v = _verdict(_stub(42, STEF, routed_by=77, updated=NOW))
    assert not v.arms


def test_peter_routing_still_arms_without_a_team_lead():
    v = assigner.resolve_assigner(_stub(42, STEF, routed_by=PETER), PETER)
    assert v.kind == assigner.PETER and v.arms


def test_team_lead_resolves_by_first_name(team):
    assert team.team_lead_user()["id"] == LAILA
    assert team.speed_to_lead_fallback(STEF)[0] == LAILA, "an agent's miss goes to Laila"
    assert team.speed_to_lead_fallback(LAILA)[0] == PETER, "Laila's own miss goes to Peter"
    assert team.speed_to_lead_cc(STEF) == [LAILA_ADDR]
    assert team.speed_to_lead_cc(LAILA) == [], "she is not CC'd on her own lead"


def test_an_ambiguous_team_lead_falls_back_to_peter(team, monkeypatch):
    monkeypatch.setattr(team, "user_cache_by_id", lambda: {
        LAILA: {"name": "Laila Maria", "email": LAILA_ADDR},
        12: {"name": "Laila Other", "email": "other@example.com"},
    })
    assert team.team_lead_user() is None
    assert team.speed_to_lead_fallback(STEF)[0] == PETER
    assert team.speed_to_lead_cc(STEF) == []


# ── the hand-off restarts the clock ─────────────────────────────────────────

def test_lailas_hand_off_gives_the_agent_a_fresh_clock(team, tmp_db, fake_http):
    started = NOW - dt.timedelta(minutes=40)
    tmp_db.upsert_assignment_watch(42, LAILA)
    tmp_db.add_new_lead_timer(42, LAILA, created_at=started.isoformat())
    fake_http.responses = [(200, {"people": [_stub(42, STEF, routed_by=LAILA)]})] * 3

    team.scan_assignment_changes()

    timers = tmp_db.active_new_lead_timers()
    assert len(timers) == 1 and timers[0]["assigned_user_id"] == STEF
    restarted = dt.datetime.fromisoformat(timers[0]["created_at"])
    assert abs((restarted - NOW).total_seconds()) < 120, "the agent's clock starts at the hand-off"
    assert "canceled_handed_off" in [r["status"] for r in _audit(tmp_db, "new_lead_timer")]


# ── the 30-minute warning email ─────────────────────────────────────────────

def test_thirty_minute_warning_emails_the_agent_with_laila_cc(team, tmp_db, fake_http):
    tmp_db.add_new_lead_timer(42, STEF, created_at=(NOW - dt.timedelta(minutes=35)).isoformat())
    fake_http.responses = [
        (200, {"people": [_stub(42, STEF)]}),  # get_person
        (200, {}),                             # touch check: no notes
        (200, {"id": 900}),                    # POST /tasks
        (200, {"id": 901}),                    # POST /notes
    ]

    team.process_new_lead_timers()

    warnings = [(a, k) for a, k in team._sent if "MIN WARNING" in a[1]]
    assert len(warnings) == 1
    args, kwargs = warnings[0]
    assert args[0] == STEF_ADDR
    assert kwargs["cc"] == [LAILA_ADDR]
    assert "Jose Reyes" in args[1]
    assert "reassigned to Laila Maria" in args[2]
    assert [r["status"] for r in _audit(tmp_db, "new_lead_warning_email")] == ["sent"]


# ── the hand-off heads-up (owner's rule, 2026-12-05) ────────────────────────

def test_hand_off_heads_up_names_laila_comes_from_the_team_alias(team):
    team.rules.team_email = "team@example.com"
    team._send_speed_to_lead_agent_alert(_stub(42, STEF), STEF)
    alerts = [(a, k) for a, k in team._sent if "New lead for you" in a[1]]
    assert len(alerts) == 1
    args, kwargs = alerts[0]
    assert args[0] == STEF_ADDR
    assert kwargs["from_email"] == "Lifestyle Design Realty <team@example.com>"
    assert kwargs["cc"] == [LAILA_ADDR], "Laila CC'd, not Peter"
    body = args[2]
    assert "You've got a new lead: Jose Reyes" in body
    # Owner's rule: no clock or reassignment talk at hand-off; that's for the 30/60 emails.
    for word in ("reassign", "minutes", "warning", "clock", "Peter"):
        assert word not in body


def test_timer_emails_come_from_the_team_alias(team, tmp_db, fake_http):
    team.rules.team_email = "team@example.com"
    tmp_db.add_new_lead_timer(42, STEF, created_at=(NOW - dt.timedelta(minutes=35)).isoformat())
    fake_http.responses = [(200, {"people": [_stub(42, STEF)]}), (200, {}), (200, {"id": 900}), (200, {"id": 901})]
    team.process_new_lead_timers()
    warning = [(a, k) for a, k in team._sent if "MIN WARNING" in a[1]][0]
    assert warning[1]["from_email"] == "Lifestyle Design Realty <team@example.com>"


# ── the 60-minute line ──────────────────────────────────────────────────────

def test_an_agents_miss_goes_back_to_laila_with_a_fresh_clock(team, tmp_db, fake_http):
    tmp_db.add_new_lead_timer(42, STEF, created_at=(NOW - dt.timedelta(minutes=65)).isoformat())
    fake_http.responses = [
        (200, {"people": [_stub(42, STEF)]}),  # get_person
        (200, {}),                             # touch check: no notes
        (200, {"id": 901}),                    # POST /notes — late warning
        (200, {}),                             # PUT assignedUserId
        (200, {}),                             # PUT merge tag
        (200, {"id": 902}),                    # POST /notes — reassignment note
    ] + [(200, {})] * 4

    team.process_new_lead_timers()

    puts = [c for c in fake_http.calls if c.method == "PUT"]
    assert puts[0].json == {"assignedUserId": LAILA}, "the lead goes back to Laila, not Peter"
    reassigned = [(a, k) for a, k in team._sent if "LEAD REASSIGNED" in a[1]]
    assert len(reassigned) == 1
    args, kwargs = reassigned[0]
    assert args[0] == STEF_ADDR and kwargs["cc"] == [LAILA_ADDR]
    assert "reassigned to Laila Maria" in args[2]
    assert "clock has restarted" in args[2]
    rows = _audit(tmp_db, "new_lead_reassigned")
    assert [r["status"] for r in rows] == ["completed"]
    timers = tmp_db.active_new_lead_timers()
    assert len(timers) == 1 and timers[0]["assigned_user_id"] == LAILA, \
        "Laila is on the clock now"
    assert "started_returned_to_team_lead" in [r["status"] for r in _audit(tmp_db, "new_lead_timer")]


def test_lailas_own_miss_goes_to_peter_and_nobody_is_cc_d(team, tmp_db, fake_http):
    tmp_db.add_new_lead_timer(42, LAILA, created_at=(NOW - dt.timedelta(minutes=65)).isoformat())
    fake_http.responses = [
        (200, {"people": [_stub(42, LAILA)]}),
        (200, {}),
        (200, {"id": 901}),
        (200, {}),
        (200, {}),
        (200, {"id": 902}),
    ] + [(200, {})] * 4

    team.process_new_lead_timers()

    puts = [c for c in fake_http.calls if c.method == "PUT"]
    assert puts[0].json == {"assignedUserId": PETER}
    reassigned = [(a, k) for a, k in team._sent if "LEAD REASSIGNED" in a[1]]
    assert len(reassigned) == 1
    args, kwargs = reassigned[0]
    assert args[0] == LAILA_ADDR and kwargs["cc"] == []
    assert tmp_db.active_new_lead_timers() == [], "Peter's own leads are not on a clock"


# ── only NEW leads are on the clock (owner's rule, 2026-12-10) ──────────────
# An agent left and the team lead handed that agent's leads to two others.
# Every one got a 30/60 clock and bounced back, although none was a new lead.

def _old(pid, agent, **kw):
    stub = _stub(pid, agent, **kw)
    stub["created"] = (NOW - dt.timedelta(days=20)).isoformat()
    return stub


def test_handing_over_an_old_lead_starts_no_clock_and_pages_nobody(team, tmp_db, fake_http):
    tmp_db.upsert_assignment_watch(42, 77)  # it sat with the agent who left
    fake_http.responses = [(200, {"people": [_old(42, STEF, routed_by=LAILA)]})] * 3

    team.scan_assignment_changes()

    assert tmp_db.active_new_lead_timers() == []
    assert team._sent == [], "no hand-off email for a lead that is not new"
    skipped = [r for r in _audit(tmp_db, "assignment_change") if r["status"] == "skipped"]
    assert len(skipped) == 1 and "not_a_new_lead" in skipped[0]["details"]


def test_a_clock_never_follows_an_old_lead_to_its_new_holder(team, tmp_db, fake_http):
    # It bounced to Laila (her clock is running) and she hands it out again.
    tmp_db.upsert_assignment_watch(42, LAILA)
    tmp_db.add_new_lead_timer(42, LAILA, created_at=(NOW - dt.timedelta(minutes=58)).isoformat())
    fake_http.responses = [(200, {"people": [_old(42, STEF, routed_by=LAILA)]})] * 3

    team.scan_assignment_changes()

    assert tmp_db.active_new_lead_timers() == []
    assert "canceled_not_a_new_lead" in [r["status"] for r in _audit(tmp_db, "new_lead_timer")]


def test_a_running_clock_on_an_old_lead_ends_without_a_bounce(team, tmp_db, fake_http):
    tmp_db.add_new_lead_timer(42, STEF, created_at=(NOW - dt.timedelta(minutes=65)).isoformat())
    fake_http.responses = [(200, {"people": [_old(42, STEF)]})] * 3

    team.process_new_lead_timers()

    assert [c for c in fake_http.calls if c.method in ("PUT", "POST")] == [], "nothing written to FUB"
    assert team._sent == [], "no warning and no reassigned email"
    assert tmp_db.active_new_lead_timers() == []
    assert "canceled_not_a_new_lead" in [r["status"] for r in _audit(tmp_db, "new_lead_timer")]


def test_a_new_lead_handed_over_still_gets_its_clock(team, tmp_db, fake_http):
    tmp_db.upsert_assignment_watch(42, LAILA)
    fake_http.responses = [(200, {"people": [_stub(42, STEF, routed_by=LAILA)]})] * 3

    team.scan_assignment_changes()

    timers = tmp_db.active_new_lead_timers()
    assert len(timers) == 1 and timers[0]["assigned_user_id"] == STEF


def test_the_rule_can_be_turned_off(team, tmp_db, fake_http):
    team.rules.new_lead_max_age_days = 0
    tmp_db.upsert_assignment_watch(42, LAILA)
    fake_http.responses = [(200, {"people": [_old(42, STEF, routed_by=LAILA)]})] * 3

    team.scan_assignment_changes()

    assert len(tmp_db.active_new_lead_timers()) == 1
