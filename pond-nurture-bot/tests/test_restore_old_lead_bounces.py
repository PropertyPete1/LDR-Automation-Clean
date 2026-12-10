"""restore_old_lead_bounces: old leads bounced by speed-to-lead go back to the
agent the team lead handed them to; new-lead bounces and hand re-routes stand."""
from __future__ import annotations

import datetime as dt
import importlib

import pytest

UTC = dt.timezone.utc
NOW = dt.datetime.now(UTC)
PETER, LEAD, AGENT, OTHER = 2, 9, 11, 12


class FakeFub:
    def __init__(self, people):
        self.people = people
        self.updates, self.notes = [], []

    def get_person(self, pid):
        return self.people.get(pid)

    def update_person(self, pid, payload, **_):
        self.updates.append((pid, payload))

    def add_note(self, pid, subject, body):
        self.notes.append((pid, subject, body))


def _person(pid, holder, days_old, tags=()):
    return {"id": pid, "assignedUserId": holder, "tags": list(tags),
            "created": (NOW - dt.timedelta(days=days_old)).isoformat()}


@pytest.fixture()
def mod():
    return importlib.import_module("restore_old_lead_bounces")


@pytest.fixture()
def eng(engine, monkeypatch):
    monkeypatch.setattr(engine, "team_lead_user_ids", lambda: [LEAD])
    engine.rules.peter_user_id = PETER
    engine.rules.new_lead_max_age_days = 3
    return engine


def _bounce(db, pid, missed_by):
    db.log("new_lead_reassigned", "completed", pid,
           {"assignedUserId": LEAD, "to": "team_lead", "missed_by_user_id": missed_by})


def test_plan_restores_only_old_leads_still_with_the_lead_or_owner(mod, eng, tmp_db):
    since = NOW - dt.timedelta(hours=6)
    _bounce(tmp_db, 1, AGENT)            # old, sits with the team lead → restore
    _bounce(tmp_db, 2, AGENT)            # new lead → the bounce stands
    _bounce(tmp_db, 3, AGENT)            # old, re-routed by hand → left alone
    _bounce(tmp_db, 4, AGENT); _bounce(tmp_db, 4, LEAD)   # bounced on to the owner
    fub = FakeFub({1: _person(1, LEAD, 20), 2: _person(2, LEAD, 1),
                   3: _person(3, OTHER, 20), 4: _person(4, PETER, 20)})

    plans = {p["person_id"]: p for p in mod.plan_restores(eng, tmp_db, fub, since, NOW)}

    assert (plans[1]["decision"], plans[1]["target"]) == ("restore", AGENT)
    assert (plans[2]["decision"], plans[2]["why"]) == ("skip", "new_lead_bounce_stands")
    assert (plans[3]["decision"], plans[3]["why"]) == ("skip", "rerouted_by_hand")
    assert (plans[4]["decision"], plans[4]["target"]) == ("restore", AGENT)


def test_apply_restore_gives_it_back_strips_the_tag_and_is_not_repeated(mod, eng, tmp_db):
    since = NOW - dt.timedelta(hours=6)
    _bounce(tmp_db, 1, AGENT)
    tmp_db.add_new_lead_timer(1, LEAD)
    fub = FakeFub({1: _person(1, LEAD, 20, tags=["Buyer", mod.REPAIR_TAG])})
    plan = mod.plan_restores(eng, tmp_db, fub, since, NOW)[0]

    mod.apply_restore(tmp_db, fub, plan, "Agent Name")

    assert fub.updates == [(1, {"assignedUserId": AGENT}), (1, {"tags": ["Buyer"]})]
    assert tmp_db.active_new_lead_timers() == []
    assert tmp_db.get_assignment_watch(1)["assigned_user_id"] == AGENT
    assert len(fub.notes) == 1
    again = mod.plan_restores(eng, tmp_db, fub, since, NOW)[0]
    assert (again["decision"], again["why"]) == ("skip", "already_restored")
