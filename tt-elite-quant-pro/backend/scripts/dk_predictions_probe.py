"""One-off: does OddsPapi carry DraftKings Predictions prices for TT Elite? (1 credit)"""
import json
import os
from datetime import datetime, timezone

import requests

KEY = os.environ["ODDSPAPI_KEY"]
r = requests.get("https://api.oddspapi.io/v4/odds-by-tournaments",
                 params={"apiKey": KEY, "tournamentIds": "36377", "bookmaker": "draftkings-predictions"}, timeout=30)
print("status", r.status_code)
try:
    data = r.json()
except Exception:
    print(r.text[:500]); raise SystemExit
if not isinstance(data, list):
    print(json.dumps(data)[:800]); raise SystemExit
now = datetime.now(timezone.utc)
print("fixtures returned:", len(data))
leads = []
for f in data:
    try:
        st = datetime.fromisoformat(f["startTime"].replace("Z", "+00:00"))
        leads.append((round((st - now).total_seconds() / 60), f.get("statusId")))
    except Exception:
        pass
print("minutes-to-start / status:", sorted(leads)[:60])
for f in data[:2]:
    bo = (f.get("bookmakerOdds") or {}).get("draftkings-predictions", {})
    print("fixture", f.get("fixtureId"), "keys", list(bo.keys())[:10])
    print(json.dumps(bo)[:1500])
