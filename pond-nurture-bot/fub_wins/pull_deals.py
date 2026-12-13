"""Read-only pull of Follow Up Boss deals for the company page's win posts.

Every FUB call is a GET. Nothing in FUB changes.

This repository is public, so its Actions logs are public too. The log only
prints counts (by pipeline and stage). The full deal rows (addresses, client
names, agents) go into an encrypted file that only the holder of the private
key can open; the matching public key is FUB_WINS_PUBLIC_KEY in the workflow.
"""
from __future__ import annotations

import collections
import datetime as dt
import json
import os
import sys
import time

import requests

BASE = "https://api.followupboss.com/v1"


def _get(session: requests.Session, url: str, params: dict | None = None) -> dict:
    for attempt in range(5):
        resp = session.get(url, params=params, timeout=60)
        if resp.status_code == 429:
            time.sleep(int(resp.headers.get("Retry-After", "10")) + attempt * 5)
            continue
        resp.raise_for_status()
        return resp.json()
    resp.raise_for_status()
    return {}


def main() -> int:
    key = os.environ.get("FUB_API_KEY", "")
    if not key:
        print("FUB_API_KEY missing")
        return 1
    days = int(os.environ.get("WINS_LOOKBACK_DAYS", "45"))
    out_path = os.environ.get("WINS_OUT", "wins.json")

    session = requests.Session()
    session.auth = (key, "")
    session.headers["Accept"] = "application/json"
    if os.environ.get("FUB_SYSTEM_NAME") and os.environ.get("FUB_SYSTEM_KEY"):
        session.headers["X-System"] = os.environ["FUB_SYSTEM_NAME"]
        session.headers["X-System-Key"] = os.environ["FUB_SYSTEM_KEY"]

    pipelines = _get(session, f"{BASE}/pipelines", {"limit": 100}).get("pipelines", [])

    deals: list[dict] = []
    params: dict | None = {"limit": 100, "offset": 0}
    url = f"{BASE}/deals"
    while True:
        data = _get(session, url, params)
        batch = data.get("deals", [])
        deals.extend(batch)
        meta = data.get("_metadata", {}) or {}
        nxt = meta.get("nextLink")
        if nxt:
            url, params = nxt, None
        elif len(batch) == 100 and params is not None:
            params = dict(params, offset=params["offset"] + 100)
        else:
            break
        if len(deals) > 20000:
            break

    now = dt.datetime.now(dt.timezone.utc)
    cutoff = now - dt.timedelta(days=days)

    def ts(value: str | None) -> dt.datetime | None:
        if not value:
            return None
        try:
            return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None

    def recent(deal: dict) -> bool:
        for field in ("createdAt", "updatedAt", "enteredStageAt", "created", "updated"):
            t = ts(deal.get(field))
            if t and t.tzinfo is None:
                t = t.replace(tzinfo=dt.timezone.utc)
            if t and t >= cutoff:
                return True
        return False

    recent_deals = [d for d in deals if recent(d)]

    by_stage = collections.Counter(
        f"{d.get('pipelineName') or '?'} / {d.get('stageName') or '?'}" for d in deals
    )
    by_stage_recent = collections.Counter(
        f"{d.get('pipelineName') or '?'} / {d.get('stageName') or '?'}" for d in recent_deals
    )
    # Counts only: safe for a public log.
    print(f"deals in FUB: {len(deals)}; touched in last {days} days: {len(recent_deals)}")
    print("all deals by pipeline / stage:")
    for k, v in sorted(by_stage.items()):
        print(f"  {v:4d}  {k}")
    print(f"last {days} days by pipeline / stage:")
    for k, v in sorted(by_stage_recent.items()):
        print(f"  {v:4d}  {k}")
    print("deal fields seen:", sorted({k for d in deals for k in d.keys()}))

    with open(out_path, "w") as fh:
        json.dump(
            {
                "pulled_at": now.isoformat(),
                "lookback_days": days,
                "pipelines": pipelines,
                "recent_deals": recent_deals,
                "all_deal_index": [
                    {
                        "id": d.get("id"),
                        "pipelineName": d.get("pipelineName"),
                        "stageName": d.get("stageName"),
                        "createdAt": d.get("createdAt"),
                        "updatedAt": d.get("updatedAt"),
                        "enteredStageAt": d.get("enteredStageAt"),
                    }
                    for d in deals
                ],
            },
            fh,
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
