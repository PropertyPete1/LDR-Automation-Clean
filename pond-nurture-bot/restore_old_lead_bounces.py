#!/usr/bin/env python3
"""Give back the OLD leads speed-to-lead bounced off an agent.

Owner's rule (2026-12-10): speed-to-lead is for new leads only. Before that
rule existed, an agent left, the team lead handed that agent's leads to two
others, and every one got a 30/60 clock and was auto-returned although none
was a new lead. This puts each of those leads back with the agent the team
lead gave it to.

A lead is restored only when ALL of these hold:
  - speed-to-lead auto-reassigned it at/after --since;
  - it is not a new lead (RuleEngine.is_new_lead says no);
  - it still sits with the owner or the team lead (a hand re-route since the
    bounce is a human decision and is never overwritten);
  - it has not been restored already.
The target is the last agent it was bounced OFF who is neither the owner nor
the team lead: the agent it was handed to.

DRY-RUN by default: writes nothing. --commit restores the agent, strips the
auto-reassigned tag, cancels any clock, leaves an explaining note, and writes
a speed_to_lead_repair row (which also suppresses re-arming for 24h).

The report (--report) holds FUB ids and counts only, never lead names: it is
committed to a public repository.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
from pathlib import Path
from typing import Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

UTC = dt.timezone.utc
REPAIR_TAG = "auto-reassigned-speed-to-lead"
REPAIR_ACTION = "speed_to_lead_repair"
RESTORED_STATUS = "old_lead_restored"


def _p(line: str) -> None:
    print(line, flush=True)


def plan_restores(engine, db, fub, since: dt.datetime, now: dt.datetime) -> List[dict]:
    """One entry per bounced lead, with the decision and why."""
    from fub_automation.main import parse_dt

    peter = int(engine.rules.peter_user_id or 0)
    holders_ok = {peter, *[int(u) for u in engine.team_lead_user_ids()]}

    already = set()
    for row in db.recent_audit_rows([REPAIR_ACTION], since - dt.timedelta(days=1)):
        if row.get("status") == RESTORED_STATUS and row.get("person_id"):
            already.add(int(row["person_id"]))

    bounced_off: Dict[int, List[dict]] = {}
    rows = sorted(db.recent_audit_rows(["new_lead_reassigned"], since),
                  key=lambda r: str(r.get("created_at") or ""))
    for row in rows:
        ts = parse_dt(row.get("created_at") or "")
        if not row.get("person_id") or ts is None or ts < since:
            continue
        try:
            details = json.loads(row.get("details") or "{}")
        except ValueError:
            details = {}
        missed = details.get("missed_by_user_id")
        bounced_off.setdefault(int(row["person_id"]), []).append(
            {"at": ts, "missed_by": int(missed) if missed else None})

    plans: List[dict] = []
    for person_id in sorted(bounced_off):
        targets = [b["missed_by"] for b in bounced_off[person_id]
                   if b["missed_by"] and b["missed_by"] not in holders_ok]
        plan = {"person_id": person_id, "bounces": len(bounced_off[person_id]),
                "target": targets[-1] if targets else None, "decision": "skip", "why": ""}
        plans.append(plan)
        if person_id in already:
            plan["why"] = "already_restored"
            continue
        if plan["target"] is None:
            plan["why"] = "no_agent_recorded"
            continue
        try:
            person = fub.get_person(person_id)
        except Exception as exc:  # noqa: BLE001
            plan["why"] = f"unreadable: {type(exc).__name__}"
            continue
        if not person:
            plan["why"] = "person_gone"
            continue
        plan["person"] = person
        if engine.is_new_lead(person, now):
            plan["why"] = "new_lead_bounce_stands"
            continue
        current = int(person.get("assignedUserId") or 0)
        plan["current"] = current
        if current == plan["target"]:
            plan["why"] = "already_with_agent"
            continue
        if current not in holders_ok:
            plan["why"] = "rerouted_by_hand"
            continue
        plan["decision"] = "restore"
        plan["why"] = "old_lead_bounced"
    return plans


def apply_restore(db, fub, plan: dict, agent_name: str) -> None:
    person_id, target, person = plan["person_id"], plan["target"], plan["person"]
    fub.update_person(person_id, {"assignedUserId": target})
    db.upsert_assignment_watch(person_id, target)
    names: List[str] = []
    for tag in person.get("tags") or []:
        name = tag.get("name") if isinstance(tag, dict) else tag
        if name:
            names.append(str(name))
    kept = [n for n in names if n.strip().lower() != REPAIR_TAG.lower()]
    if len(kept) != len(names):
        fub.update_person(person_id, {"tags": kept})
    db.cancel_timer(person_id)
    fub.add_note(
        person_id, "Automation: speed-to-lead repair",
        f"This lead was handed to {agent_name or f'agent {target}'} and then auto-returned "
        "by the speed-to-lead timer. It is not a new lead, so the timer should never have "
        "started. It has been given back, and no timer is running on it.")
    db.log(REPAIR_ACTION, RESTORED_STATUS, person_id, {
        "agent_id": target, "restored": True, "from_user_id": plan.get("current")})


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--since", required=True, help="ISO instant; bounces at/after it.")
    parser.add_argument("--commit", action="store_true")
    parser.add_argument("--report", default="", help="Write an id-only JSON report here.")
    parser.add_argument("--reset-timers-before", default="",
                        help="ISO instant. Also cancel every active speed-to-lead timer armed "
                             "before it: after an outage in which runs could not save state, "
                             "the stored clocks are stale and would fire the moment the "
                             "5-minute check is switched back on.")
    args = parser.parse_args(argv)

    since = dt.datetime.fromisoformat(args.since)
    if since.tzinfo is None:
        since = since.replace(tzinfo=UTC)
    os.environ.setdefault("FUB_DISABLE_SCHEDULER", "true")
    if not args.commit:
        os.environ["DRY_RUN"] = "true"

    from fub_automation.main import AuditDB, FollowUpBossClient, RuleEngine, Rules, Settings

    settings = Settings.from_env()
    if not settings.fub_api_key:
        _p("FUB_API_KEY missing — nothing to do.")
        return 2
    if args.commit and settings.dry_run:
        _p("--commit with DRY_RUN=true is contradictory — refusing.")
        return 2
    rules = Rules.load(settings.rules_path)
    db = AuditDB(settings.database_path)
    fub = FollowUpBossClient(settings)
    engine = RuleEngine(settings, rules, fub, db)
    users = engine.user_cache_by_id()

    def _uname(uid) -> str:
        return (users.get(int(uid), {}) or {}).get("name") or f"user {uid}" if uid else "?"

    now = dt.datetime.now(UTC)
    plans = plan_restores(engine, db, fub, since, now)
    mode = "COMMIT" if args.commit else "DRY-RUN"
    _p(f"=== Old-lead bounce restore since {since.isoformat()} — {mode} ===")
    restored, failed = 0, 0
    for plan in plans:
        _p(f"  lead {plan['person_id']}: {plan['decision']} ({plan['why']}) → "
           f"{_uname(plan['target'])}; bounces={plan['bounces']}")
        if plan["decision"] != "restore" or not args.commit:
            continue
        try:
            apply_restore(db, fub, plan, _uname(plan["target"]))
            plan["done"] = True
            restored += 1
        except Exception as exc:  # noqa: BLE001
            plan["error"] = type(exc).__name__
            failed += 1
            _p(f"    FAILED: {type(exc).__name__}")

    stale_timers: List[int] = []
    if args.reset_timers_before:
        from fub_automation.main import parse_dt
        cutoff = dt.datetime.fromisoformat(args.reset_timers_before)
        if cutoff.tzinfo is None:
            cutoff = cutoff.replace(tzinfo=UTC)
        for timer in db.active_new_lead_timers():
            armed = parse_dt(timer.get("created_at") or "")
            if armed is not None and armed < cutoff:
                stale_timers.append(int(timer["person_id"]))
        stale_timers = sorted(set(stale_timers))
        _p(f"  {len(stale_timers)} active timer(s) armed before {cutoff.isoformat()}")
        if args.commit:
            for person_id in stale_timers:
                db.cancel_timer(person_id)
                db.log("new_lead_timer", "canceled_outage_reset", person_id,
                       {"armed_before": cutoff.isoformat()})

    by_agent: Dict[str, int] = {}
    by_why: Dict[str, int] = {}
    for plan in plans:
        by_why[plan["why"]] = by_why.get(plan["why"], 0) + 1
        if plan["decision"] == "restore":
            key = _uname(plan["target"])
            by_agent[key] = by_agent.get(key, 0) + 1
    summary = {
        "mode": mode, "since": since.isoformat(), "ran_at": now.isoformat(),
        "bounced_leads": len(plans), "to_restore_by_agent": by_agent,
        "by_reason": by_why, "restored": restored, "failed": failed,
        "stale_timers": len(stale_timers), "stale_timers_cancelled": bool(args.commit and stale_timers),
        "leads": [{"person_id": p["person_id"], "decision": p["decision"], "why": p["why"],
                   "target_user_id": p["target"], "done": bool(p.get("done"))} for p in plans],
    }
    _p(json.dumps({k: v for k, v in summary.items() if k != "leads"}, indent=2))
    if args.report:
        Path(args.report).parent.mkdir(parents=True, exist_ok=True)
        Path(args.report).write_text(json.dumps(summary, indent=2) + "\n")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
