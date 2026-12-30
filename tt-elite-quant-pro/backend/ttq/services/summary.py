"""Weekly Telegram scorecard for the picks the bot sent.

Every sent pick is kept in app_settings["picks_log"] (90 days). Each pick is graded at its minimum price, the worst
price you would have taken, so the record is conservative: betting at a better Hard Rock price only improves it.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from ttq.core.config import get_settings
from ttq.core.timeutil import utcnow
from ttq.models import AppSetting, Match
from ttq.odds.math import american_to_decimal
from ttq.services.app_settings import get_setting

log = logging.getLogger(__name__)

KEEP_DAYS = 90


def _row(db: Session, key: str):
    return db.get(AppSetting, key)


def _save(db: Session, key: str, value):
    row = _row(db, key)
    if row:
        row.value = value
    else:
        db.add(AppSetting(key=key, value=value))
    db.flush()


def log_picks(db: Session, picks: list[dict], now: datetime | None = None) -> None:
    now = now or utcnow()
    row = _row(db, "picks_log")
    log = dict(row.value) if row else {}
    cutoff = now - timedelta(days=KEEP_DAYS)
    log = {k: v for k, v in log.items() if datetime.fromisoformat(v["sent_at"]) > cutoff}
    for pk in picks:
        entry = {**pk, "sent_at": now.isoformat()}
        m = db.get(Match, int(pk["match_id"]))
        if m is not None and "pick_player_id" not in entry:
            entry["pick_player_id"] = m.player1_id if pk["side"] == "p1" else m.player2_id
        log[str(pk["match_id"])] = entry
    _save(db, "picks_log", log)


def picked_player(m: Match, pk: dict) -> int | None:
    """The picked player's id, or None if that player no longer plays this match (substitute): the pick is void."""
    pid = pk.get("pick_player_id")
    if pid is not None:
        return pid if pid in (m.player1_id, m.player2_id) else None
    return m.player1_id if pk["side"] == "p1" else m.player2_id


def grade(db: Session, since: datetime, until: datetime) -> dict:
    row = _row(db, "picks_log")
    wins = losses = voids = pending = 0
    units = staked = prob_sum = 0.0
    for mid, pk in (row.value if row else {}).items():
        if not (since <= datetime.fromisoformat(pk["sent_at"]) < until):
            continue
        m = db.get(Match, int(mid))
        if m is None or m.status in ("SCHEDULED", "LIVE"):
            pending += 1
            continue
        picked = picked_player(m, pk)
        if m.status in ("CANCELLED", "WALKOVER", "RETIRED") or m.winner_id is None or picked is None:
            voids += 1
            continue
        staked += 1
        prob_sum += float(pk.get("p") or 0)
        if m.winner_id == picked:
            wins += 1
            if pk.get("hr_action") == "bet" and pk.get("hr_price"):      # the price you actually took
                paid = american_to_decimal(pk["hr_price"])
            else:                                                       # Hard Rock's price when sent, else the floor
                paid = pk.get("hr_auto_dec") or american_to_decimal(pk["min_american"])
            units += paid - 1
        else:
            losses += 1
            units -= 1
    n = wins + losses
    hr = _hard_rock(db, since, until)
    return {**hr, "picks": n + voids + pending, "wins": wins, "losses": losses, "voids": voids, "pending": pending,
            "units": round(units, 2), "roi": (units / staked) if staked else None,
            "win_rate": (wins / n) if n else None, "expected_win_rate": (prob_sum / n) if n else None}


def _hard_rock(db: Session, since: datetime, until: datetime) -> dict:
    """Your logged Hard Rock prices: how often the line beat the minimum, and your real bets graded at your price."""
    row = _row(db, "picks_log")
    seen = beat = 0
    bw = bl = 0
    bunits = 0.0
    for mid, pk in (row.value if row else {}).items():
        if not (since <= datetime.fromisoformat(pk["sent_at"]) < until) or not pk.get("hr_action"):
            continue
        if pk["hr_action"] == "skip":
            seen += 1
            continue
        seen += 1
        price = pk.get("hr_price")
        if price is not None and american_to_decimal(price) >= american_to_decimal(pk["min_american"]) - 1e-9:
            beat += 1
        if pk["hr_action"] != "bet" or price is None:
            continue
        m = db.get(Match, int(mid))
        if m is None or m.winner_id is None or m.status != "FINISHED":
            continue
        picked = picked_player(m, pk)
        if picked is None:
            continue
        if m.winner_id == picked:
            bw += 1
            bunits += american_to_decimal(price) - 1
        else:
            bl += 1
            bunits -= 1
    return {"hr_logged": seen, "hr_beat_min": beat, "bets_w": bw, "bets_l": bl, "bets_units": round(bunits, 2)}


def summary_text(week: dict, all_time: dict, start, end) -> str:
    def line(r):
        if not (r["wins"] + r["losses"]):
            return "no settled picks yet"
        return (f"{r['wins']}-{r['losses']} | {r['units']:+.2f} units | ROI {r['roi']:+.1%} | "
                f"won {r['win_rate']:.0%} (model expected {r['expected_win_rate']:.0%})")
    lines = [f"Week {start:%b} {start.day} - {end:%b} {end.day}: {week['picks']} picks sent",
             f"This week: {line(week)}"]
    extra = [f"{week[k]} {k}" for k in ("voids", "pending") if week[k]]
    if extra:
        lines.append("Not graded: " + ", ".join(extra))
    if week.get("hr_logged"):
        lines.append(f"Hard Rock prices you logged: {week['hr_logged']} | at/above minimum: {week['hr_beat_min']}")
    if week.get("bets_w", 0) + week.get("bets_l", 0):
        n = week["bets_w"] + week["bets_l"]
        lines.append(f"Your real bets: {week['bets_w']}-{week['bets_l']} | {week['bets_units']:+.2f} units "
                     f"| ROI {week['bets_units'] / n:+.1%} (at your prices)")
    lines += [f"Last 90 days: {line(all_time)}", "",
              "Graded at each pick's minimum price (1 unit each). Better Hard Rock prices only improve this.",
              "Small samples swing a lot; judge the bot over hundreds of picks."]
    return "\n".join(lines)


def weekly_summary_job(db: Session, now: datetime | None = None, force: bool = False) -> dict:
    """Send once per week, on the first run from Monday 9 AM local time."""
    now = now or utcnow()
    tz = ZoneInfo(get_setting(db, "display").get("timezone") or get_settings().user_timezone)
    local = now.astimezone(tz)
    week_key = f"{local.isocalendar().year}-W{local.isocalendar().week:02d}"
    last = _row(db, "weekly_summary_last")
    if not force:
        if local.weekday() != 0 or local.hour < 9:
            return {"sent": False, "why": "not Monday 9 AM yet"}
        if last and last.value.get("week") == week_key:
            return {"sent": False, "why": "already sent this week"}
    end_local = local.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=local.weekday())
    start_local = end_local - timedelta(days=7)
    week = grade(db, start_local, end_local)
    all_time = grade(db, now - timedelta(days=KEEP_DAYS), now)
    from ttq.services.alerts import raise_alert
    text = summary_text(week, all_time, start_local, end_local - timedelta(days=1))
    try:
        text += "\n\n" + learned_text(db)
    except Exception:  # noqa  the scorecard must go out even if this part fails
        log.exception("learned_text failed")
    raise_alert(db, "weekly_summary", "TT Elite weekly scorecard", text, f"weekly:{week_key}:{now:%H%M%S}" if force
                else f"weekly:{week_key}", "INFO", False, rate_limited=False)
    _save(db, "weekly_summary_last", {"week": week_key, "at": now.isoformat()})
    return {"sent": True, "week": week, "all_time": all_time}


def recent_results(db: Session, n: int = 12, now: datetime | None = None) -> list[dict]:
    """The last n picks sent, newest first, with the result: for the run log and quick checks."""
    from ttq.odds.math import decimal_to_american
    now = now or utcnow()
    tz = ZoneInfo(get_setting(db, "display").get("timezone") or get_settings().user_timezone)
    row = _row(db, "picks_log")
    items = sorted((row.value if row else {}).items(), key=lambda kv: kv[1].get("sent_at", ""), reverse=True)[:n]
    out = []
    for mid, pk in items:
        m = db.get(Match, int(mid))
        if m is None:
            continue
        picked = picked_player(m, pk)
        if m.status in ("CANCELLED", "WALKOVER", "RETIRED") or picked is None:
            res = "void"
        elif m.winner_id is None:
            res = "pending"
        else:
            res = "WIN" if m.winner_id == picked else "LOSS"
        price = pk.get("hr_auto_dec") or american_to_decimal(pk["min_american"])
        out.append({"sent": datetime.fromisoformat(pk["sent_at"]).astimezone(tz).strftime("%b %d %I:%M %p"),
                    "pick": pk.get("pick_name") or (m.player1.canonical_name if pk["side"] == "p1"
                                                    else m.player2.canonical_name),
                    "vs": m.player2.canonical_name if pk["side"] == "p1" else m.player1.canonical_name,
                    "price": decimal_to_american(price),
                    "score": ((f"{m.sets_p1}-{m.sets_p2}" if pk["side"] == "p1" else f"{m.sets_p2}-{m.sets_p1}")
                              if m.sets_p1 is not None else ""),          # sets from the picked player's side
                    "result": res, "you": pk.get("hr_action")})
    return out


_NOTE = None


def _evals_from_notes(reason: str) -> list[dict]:
    """Older market checks kept only text notes, e.g. "DraftKings Predictions p2 -186: model 69% (+6.9%), market fair
    -155 (-6.6%)". Recover venue, side, price, model chance and fair chance from them."""
    import re
    from ttq.odds.math import american_to_decimal as a2d
    global _NOTE
    _NOTE = _NOTE or re.compile(r"(Hard Rock|DraftKings Predictions) (p[12]) ([+-]\d+): model (\d+)% \([^)]*\), "
                                r"market fair ([+-]\d+)")
    out = []
    for v, sd, am, mp, fair in _NOTE.findall(reason or ""):
        out.append({"v": v, "s": sd, "d": a2d(int(am)), "mp": int(mp) / 100, "lo": None, "c": 1 / a2d(int(fair))})
    return out


def edge_audit(db: Session) -> dict:
    """Every price the bot checked (sent or not), scored against the final result at that price. Buckets by how far
    the model is above the venue's fair chance, and by the model+market average EV: shows which edge level actually
    makes money, so the pick rules can be tuned on evidence instead of guesses."""
    r = _row(db, "market_checks")
    items = (r.value or {}).get("items", []) if r else []
    seen, rows = set(), []
    for it in items:
        mid = it.get("match_id")
        if mid is None or mid in seen:
            continue
        m = db.get(Match, int(mid))
        if m is None or m.status != "FINISHED" or m.winner_id is None:
            continue
        evs = it.get("evals") or _evals_from_notes(it.get("reason") or "")
        if not evs:
            continue
        seen.add(mid)
        for e in evs:
            if not (1.40 <= e["d"] <= 3.00):
                continue
            won = m.winner_id == (m.player1_id if e["s"] == "p1" else m.player2_id)
            gap = e["mp"] - e["c"]                      # model chance minus the venue's fair chance
            blend = (e["mp"] + e["c"]) / 2 * e["d"] - 1
            rows.append((gap, blend, e["mp"], won, (e["d"] - 1) if won else -1.0, bool(it.get("sent"))))

    def summ(sel):
        n = len(sel)
        if not n:
            return {"n": 0}
        return {"n": n, "win": round(sum(x[3] for x in sel) / n, 3), "units": round(sum(x[4] for x in sel), 2),
                "roi": round(sum(x[4] for x in sel) / n, 3), "model": round(sum(x[2] for x in sel) / n, 3)}
    gaps = [(-1, 0), (0, 0.03), (0.03, 0.05), (0.05, 0.08), (0.08, 0.12), (0.12, 1)]
    blends = [(-1, -0.03), (-0.03, -0.01), (-0.01, 0.005), (0.005, 0.02), (0.02, 1)]
    return {"matches": len(seen), "sides": len(rows),
            "by_model_minus_fair": {f"{a:+.2f}..{b:+.2f}": summ([x for x in rows if a <= x[0] < b]) for a, b in gaps},
            "by_blend_ev": {f"{a:+.3f}..{b:+.3f}": summ([x for x in rows if a <= x[1] < b]) for a, b in blends},
            "fav_model_58plus_gap_3plus": summ([x for x in rows if x[2] >= 0.58 and x[0] >= 0.03]),
            "sent": summ([x for x in rows if x[5]])}


GROUP_NAMES = {"ratings": "player ratings", "uncertainty": "how much history each player has", "form": "recent form",
               "h2h": "head-to-head record", "sets_points": "set and point records", "opponents": "results vs common "
               "and stronger opponents", "workload": "fatigue and rest", "context": "tournament level",
               "situational": "time of day and 24-hour momentum", "style": "playing style (close sets, first sets, "
               "comebacks)"}


def learned_text(db: Session) -> str:
    """What the bot learned: which kinds of player information the current model found useful (each retrain tests
    them and drops the ones that don't help), and how the edge zones did against real results."""
    from sqlalchemy import select as _select
    from ttq.ml.train import FEATURE_GROUPS
    from ttq.models import ModelVersion
    champ = db.scalars(_select(ModelVersion).where(ModelVersion.status == "CHAMPION", ModelVersion.is_demo.is_(False))
                       .order_by(ModelVersion.trained_at.desc())).first()
    lines = ["What the bot learned"]
    if champ:
        feats = set(champ.features or [])
        used = [GROUP_NAMES.get(g, g) for g, cols in FEATURE_GROUPS.items() if feats & set(cols)]
        dropped = [GROUP_NAMES.get(g, g) for g, cols in FEATURE_GROUPS.items() if not feats & set(cols)]
        lines.append(f"Model {champ.name} ({champ.trained_at:%b %d}) uses: " + ", ".join(used))
        if dropped:
            lines.append("Tested and not helping right now: " + ", ".join(dropped))
    a = edge_audit(db)
    z = a.get("fav_model_58plus_gap_3plus") or {}
    if z.get("n"):
        lines.append(f"Pick zone (58%+ favourite, 3+ pts over fair) on {a['matches']} recent matches: "
                     f"{z['n']} bets, {z['win']:.0%} won, {z['units']:+.1f}u")
    return "\n".join(lines)
