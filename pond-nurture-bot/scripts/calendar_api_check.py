#!/usr/bin/env python3
"""One-off live check of FUB's appointment API (2026-12-05), run from Actions.

Answers what the docs don't, before a real website lead depends on it:
  1. Does POST /appointments accept the numeric userId invitee shape?
  2. Does PUT /appointments/{id} REPLACE the invitee list (the move takes the
     call off the old holder's calendar) or ADD to it?
  3. How do existing appointments represent person invitees (read-only)?
  4. Which users show a calendar connection in /users?

Writes touch only Peter's own user (id 2): one test appointment at 6 AM
Central two days out, deleted at the end. sendInvitation=false on every
write: nobody is emailed or texted. Prints ids and field names only.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import sys
from zoneinfo import ZoneInfo

import requests

BASE = "https://api.followupboss.com/v1"
KEY = os.environ.get("FUB_API_KEY", "")
OWNER = 2
SECOND = 35  # used only to test removal: added then removed within seconds
S = requests.Session()
S.auth = (KEY, "")
S.headers.update({"Accept": "application/json", "Content-Type": "application/json",
                  "User-Agent": "LDR-Automation/calendar-check"})


def call(method, path, **kw):
    r = S.request(method, BASE + path, timeout=60, **kw)
    text = r.text.strip()
    body = r.json() if text.startswith(("{", "[")) else text[:300]
    return r.status_code, body


def inv(appt):
    out = []
    for i in (appt or {}).get("invitees") or []:
        out.append({k: i.get(k) for k in ("userId", "personId") if i.get(k) is not None})
    return out


def main() -> int:
    if not KEY:
        print("FUB_API_KEY missing")
        return 1

    code, data = call("GET", "/users", params={"limit": 100})
    users = data.get("users", []) if isinstance(data, dict) else []
    print(f"GET /users -> {code}; fields: {sorted(users[0].keys()) if users else []}")
    for u in users:
        cal = {k: v for k, v in u.items() if any(w in k.lower() for w in ("calendar", "sync", "google", "outlook"))}
        print(f"  user {u.get('id')} role={u.get('role')} status={u.get('status')} calendar-fields={cal}")

    code, lst = call("GET", "/appointments", params={"limit": 10})
    appts = lst.get("appointments", []) if isinstance(lst, dict) else []
    print(f"GET /appointments -> {code}; {len(appts)} existing")
    if appts:
        print("  appointment fields:", sorted(appts[0].keys()))
    for a in appts:
        print("  existing invitee shapes:", [{k: type(v).__name__ for k, v in i.items()} for i in inv(a)])

    ct = ZoneInfo("America/Chicago")
    day = (dt.datetime.now(ct) + dt.timedelta(days=2)).date()
    start = dt.datetime(day.year, day.month, day.day, 6, 0, tzinfo=ct).astimezone(dt.timezone.utc)
    iso = lambda t: t.isoformat().replace("+00:00", "Z")  # noqa: E731
    base = {"title": "TEST calendar check (auto-deleted)", "description": "Automated API check. Safe to ignore.",
            "start": iso(start), "end": iso(start + dt.timedelta(minutes=30)), "allDay": False}
    q = {"sendInvitation": "false"}

    code, created = call("POST", "/appointments", params=q, json={**base, "invitees": [{"userId": OWNER}, {"userId": SECOND}]})
    print(f"POST -> {code}")
    if code >= 300 or not isinstance(created, dict) or not created.get("id"):
        print("POST failed:", created)
        return 1
    appt_id = int(created["id"])
    print(f"  id={appt_id} createdById={created.get('createdById')} invitees={inv(created)}")

    verdict = {"post_numeric_user_ok": True}
    try:
        # Move: only OWNER left. Does SECOND come off?
        code, _ = call("PUT", f"/appointments/{appt_id}", params=q, json={**base, "invitees": [{"userId": OWNER}]})
        code2, got = call("GET", f"/appointments/{appt_id}")
        after = inv(got)
        print(f"PUT (second user removed) -> {code}; GET -> {code2} invitees={after}")
        verdict["put_replaces_invitees"] = not any(i.get("userId") == SECOND for i in after)
        verdict["owner_still_on"] = any(i.get("userId") == OWNER for i in after)
    finally:
        code, _ = call("DELETE", f"/appointments/{appt_id}")
        code2, _ = call("GET", f"/appointments/{appt_id}")
        print(f"DELETE -> {code}; GET after delete -> {code2}")
        verdict["deleted"] = code < 300

    print("VERDICT", json.dumps(verdict, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
