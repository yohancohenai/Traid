"""Price-target digests: for upcoming confident matches, the minimum Hard Rock price at which each side would pass the
model-side research filters. Lets the user check Hard Rock only when a price is worth it. Never places bets.

The market-edge filter (model vs Hard Rock no-vig) needs Hard Rock's own two-way price, so it is applied later, when
the user uploads a screenshot and the normal scanner runs.
"""
from __future__ import annotations

import logging
import math
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from ttq.core.config import get_settings
from ttq.core.timeutil import as_utc, utcnow
from ttq.models import AppSetting, Match
from ttq.odds.math import american_to_decimal

log = logging.getLogger(__name__)
from ttq.services.app_settings import QUALITY_ORDER, get_filters, get_setting
from ttq.services.modeling import latest_prediction


def round_up_american(decimal_odds: float, step: int = 5) -> int:
    """Conservative: the smallest American price on a `step` grid that pays at least `decimal_odds`.
    Computed from the exact value (no intermediate rounding), so the target is never below what's needed."""
    if decimal_odds >= 2.0:
        return int(math.ceil((decimal_odds - 1) * 100 / step - 1e-9) * step)
    exact = -100 / (decimal_odds - 1)            # e.g. 1.6613 -> -151.2; "better" = closer to -100
    am = int(math.ceil(exact / step - 1e-9) * step)
    return am if am < -100 else 100   # -100 and +100 are the same price (even money); show +100


def side_target(p: float, lo: float, F: dict) -> float | None:
    """Smallest decimal price that passes the model-side filters, or None if no plausible price qualifies."""
    if not (0 < p < 1) or not (0 < lo < 1):
        return None
    need = max((1 + F["min_ev"]) / p, (1 + F["min_ev_low"]) / lo, F.get("min_decimal_odds", 1.01))
    if need > F.get("max_decimal_odds", 10.0) or need > (1 + F.get("max_ev", 0.25)) / p:
        return None
    return need


def _short(name: str) -> str:
    return name.split()[-1] if name else name


def build_digest(db: Session, now: datetime | None = None) -> dict | None:
    """Return {"text", "match_ids"} for live matches starting soon, or None if nothing to send."""
    cfg = get_setting(db, "alerts")
    if not cfg.get("price_targets", True):
        return None
    now = now or utcnow()
    F = get_filters(db, False)
    window = cfg.get("price_targets_window_minutes", 75)
    sent_row = db.get(AppSetting, "targets_sent")
    sent = {k: v for k, v in (sent_row.value if sent_row else {}).items()
            if datetime.fromisoformat(v) > now - timedelta(days=1)}
    ms = db.scalars(select(Match).where(Match.is_demo.is_(False), Match.status == "SCHEDULED",
                                        Match.scheduled_at >= now + timedelta(minutes=10),
                                        Match.scheduled_at <= now + timedelta(minutes=window))
                    .order_by(Match.scheduled_at)).all()
    cands = []
    for m in ms:
        if str(m.id) in sent:
            continue
        pred = latest_prediction(db, m.id)
        if not pred:
            continue
        f = pred.features or {}
        n_min = int(min(f.get("_n1") or 0, f.get("_n2") or 0))
        comps = list((pred.component_probs or {}).values()) or [pred.p1_win]
        spread = max(comps) - min(comps)
        if QUALITY_ORDER[pred.data_quality] < QUALITY_ORDER[F["min_data_quality"]] or n_min < F["min_player_matches"] \
                or spread > F["max_model_disagreement"]:
            continue
        sides = []
        for name, p, lo in ((m.player1.canonical_name, pred.p1_win, pred.p1_ci_low),
                            (m.player2.canonical_name, 1 - pred.p1_win, 1 - pred.p1_ci_high)):
            t = side_target(p, lo, F)
            if t:
                sides.append((name, p, round_up_american(t)))
        if sides:
            cands.append((pred.p1_ci_high - pred.p1_ci_low, m, sides))
    if not cands:
        return None
    cands.sort(key=lambda c: (c[0], c[1].scheduled_at))
    chosen = sorted(cands[: cfg.get("price_targets_max", 8)], key=lambda c: c[1].scheduled_at)
    tz = ZoneInfo(get_setting(db, "display").get("timezone") or get_settings().user_timezone)
    lines = ["TT Elite price targets (model estimates, not guarantees)"]
    for _, m, sides in chosen:
        lines.append(f"{as_utc(m.scheduled_at).astimezone(tz).strftime('%I:%M %p').lstrip('0')}  {m.player1.canonical_name} vs {m.player2.canonical_name}")
        for name, p, am in sides:
            lines.append(f"  {_short(name)} {p:.0%} -> only at {am:+d} or better")
    lines.append("Check Hard Rock; upload a screenshot to confirm before deciding. Never more than your limits.")
    for _, m, _s in chosen:
        sent[str(m.id)] = now.isoformat()
    if sent_row:
        sent_row.value = sent
    else:
        db.add(AppSetting(key="targets_sent", value=sent))
    db.flush()
    return {"text": "\n".join(lines), "match_ids": [m.id for _, m, _s in chosen]}


def price_targets_job(db: Session) -> dict:
    from ttq.services.alerts import raise_alert
    d = build_digest(db)
    if not d:
        return {"sent": 0}
    a = raise_alert(db, "price_targets", f"Price targets: {len(d['match_ids'])} upcoming match(es)", d["text"],
                    f"targets:{utcnow():%Y%m%d%H%M}:{','.join(map(str, d['match_ids']))}", "INFO", False)
    return {"sent": len(d["match_ids"]), "channels": a.channels_sent if a else []}


def build_picks(db: Session, now: datetime | None = None, stats: dict | None = None,
                max_minutes: int | None = None, any_match: bool = False) -> list[dict]:
    """Strongest conditional picks for live matches starting soon. One side per match, each match once, capped per
    local day. Returns [{"match", "pred", "side", "p", "min_american"}]."""
    cfg = get_setting(db, "alerts")
    if not cfg.get("conditional_picks", True):
        return []
    now = now or utcnow()
    F = get_filters(db, False)
    lo_min, hi_min = int(cfg.get("picks_min_minutes", 10)), int(max_minutes or cfg.get("picks_max_minutes", 45))
    max_width = 1.0 if any_match else float(cfg.get("picks_max_interval", 0.20))
    # Back-test (Nov 2026, 1,338 out-of-sample matches): the model is well calibrated for favourites at 60%+ but
    # over-confident on near coin-flips, and the HIGH-quality / narrow-range / models-agree filters did not raise the
    # hit rate. So picks are favourites at >= picks_min_prob; only LOW-quality data is excluded.
    min_prob = 0.0 if any_match else float(cfg.get("picks_min_prob", 0.60))
    tz = ZoneInfo(get_setting(db, "display").get("timezone") or get_settings().user_timezone)
    sent_row = db.get(AppSetting, "picks_sent")
    sent = {k: v for k, v in (sent_row.value if sent_row else {}).items()
            if datetime.fromisoformat(v) > now - timedelta(days=2)}
    today = now.astimezone(tz).date()
    sent_today = sum(1 for v in sent.values() if datetime.fromisoformat(v).astimezone(tz).date() == today)
    cap = int(cfg.get("picks_max_per_day", 0) or 0)          # 0 = unlimited: send every pick that passes
    room = (cap - sent_today) if cap > 0 else None
    if room is not None and room <= 0:
        return []
    ms = db.scalars(select(Match).where(Match.is_demo.is_(False), Match.status == "SCHEDULED",
                                        Match.scheduled_at >= now + timedelta(minutes=lo_min),
                                        Match.scheduled_at <= now + timedelta(minutes=hi_min))
                    .order_by(Match.scheduled_at)).all()
    st = stats if stats is not None else {}
    def skip(reason):
        st[reason] = st.get(reason, 0) + 1
    st["in_window"] = len(ms)
    cands = []
    for m in ms:
        if str(m.id) in sent:
            skip("already_sent")
            continue
        pred = latest_prediction(db, m.id)
        if not pred:
            skip("no_prediction")
            continue
        if pred.data_quality == "LOW":
            skip("low_quality")
            continue
        if max(pred.p1_win, 1 - pred.p1_win) < min_prob:
            skip("below_min_prob")
            continue
        width = pred.p1_ci_high - pred.p1_ci_low
        f = pred.features or {}
        if width > max_width:
            skip("too_uncertain")
            st.setdefault("widths", []).append(round(width, 3))
            continue
        if min(f.get("_n1") or 0, f.get("_n2") or 0) < F["min_player_matches"]:
            skip("too_few_player_matches")
            continue
        best = None
        fav = ("p1", pred.p1_win, pred.p1_ci_low) if pred.p1_win >= 0.5 else ("p2", 1 - pred.p1_win, 1 - pred.p1_ci_high)
        if any_match:          # market mode: Hard Rock's price decides; keep the favourite as the default side
            cands.append((width, m, pred, (0, fav[0], fav[1], round_up_american(1 / max(fav[1], 0.01)))))
            continue
        for side, p, lo in (fav,):
            t = side_target(p, lo, F)
            if t is None:
                continue
            premium = t * p            # how far above the model's own fair price the minimum sits
            if best is None or premium < best[0]:
                best = (premium, side, p, round_up_american(t))
        if best:
            cands.append((width, m, pred, best))
        else:
            skip("no_sensible_price")
    cands.sort(key=lambda c: (c[0], c[1].scheduled_at))
    picks = []
    for width, m, pred, (_, side, p, am) in (cands if room is None else cands[:room]):
        picks.append({"match": m, "pred": pred, "side": side, "p": p, "min_american": am})
        sent[str(m.id)] = now.isoformat()
    if picks:
        if sent_row:
            sent_row.value = sent
        else:
            db.add(AppSetting(key="picks_sent", value=sent))
        db.flush()
    return picks


MARKET_DISAGREE = 0.0     # model and market must agree: at Hard Rock's price the consensus of the other books must not say -EV
HR_OUTLIER = 0.12         # skip if Hard Rock's no-vig chance is 12+ points away from every other book (stale/void line)
PRICE_MIN, PRICE_MAX = 1.40, 3.00   # only -250 to +200: no -500 favourites (one loss wipes out five wins)
# At a venue that is its own only price (DraftKings Predictions): edge audit, Dec 2026, 115 finished matches /
# 222 checked prices: the model's favourite (58%+) priced 3+ points above the venue's no-vig chance won 71% (+21%
# ROI, n=21); smaller gaps and coin-flips lost money. So there: favourite + 3-point gap + not -EV at the price.
SELF_REF_MIN_GAP = 0.03
HR_MIN_EDGE = 0.015       # Hard Rock must pay 1.5%+ above the fair (no-vig) price of the sharper books
MODEL_MAX_AGAINST = -0.03 # and our model must not say the bet is clearly -EV
MARKET_MAX_AGAINST = -0.05  # a model-edge pick is allowed unless the other books say it's clearly -EV
INTEGRITY_MOVE = 0.08      # fair chance dropping 8+ points before the start: skip (fixing/injury signal)
BET_VENUES = [("draftkings-predictions", "DraftKings Predictions")]   # besides Hard Rock (OddsPapi slugs)
MODEL_PICK_MIN_P = 0.58     # model-edge picks only where the model is close to its proven-calibrated zone (60%+)
MODEL_EDGE_MIN_EV = 0.02    # model-edge picks need 2%+ EV at Hard Rock's price (loosened from 3% for more picks)
MAX_FAV_TO_CHECK = 0.80   # don't spend a credit on huge favourites: their price can't land in the band


def _sides(pred, p_fav: float, fav_side: str) -> list[tuple[str, float, float]]:
    """Both sides of a calibrated match (favourite at 60%+ means the underdog is in the calibrated 20-40% zone):
    (side, model chance, low end of the model's range)."""
    p1, lo1, hi1 = pred.p1_win, pred.p1_ci_low, pred.p1_ci_high
    return [("p1", p1, lo1), ("p2", 1 - p1, 1 - hi1)]


def decide_with_market(side: str, p: float, min_american: int, mk: dict | None, pred=None,
                       F: dict | None = None, allow_no_hr: bool = True, model_min_p: float | None = None) -> tuple[bool, dict]:
    """A pick is sent only when the live market confirms a mispriced Hard Rock line:
    Hard Rock's price is in the -250..+200 band, the model has >= min_ev at that price (and >= min_ev_low at the low
    end of its range), and the consensus of the other books also says +EV. Either side of the match can qualify;
    the side with the biggest edge vs the market wins. No market data -> no pick."""
    info: dict = {"market": (mk or {}).get("status", "not checked")}
    if not mk or mk.get("status") != "ok":
        info["reason"] = "no live market data, so no pick"
        return False, info
    info["books"] = mk.get("books")
    cons_p1 = mk.get("consensus_p1")
    hr = mk.get("hard_rock")
    if cons_p1 is None:
        info["reason"] = "too few books for a fair price"
        return False, info
    F = F or {"min_ev": 0.03, "min_ev_low": 0.0}
    from ttq.odds.math import decimal_to_american
    refs = mk.get("refs") or {}
    venues = []                                   # places the user can actually bet, with their two prices
    if hr:
        hr_novig_p1 = (1 / hr[0]) / (1 / hr[0] + 1 / hr[1])
        if abs(hr_novig_p1 - cons_p1) > HR_OUTLIER:
            info["hr_outlier"] = (f"Hard Rock's line ({hr_novig_p1:.0%}) is far from every other book ({cons_p1:.0%}); "
                                  "possible stale or void line")
        else:
            venues.append(("Hard Rock", tuple(hr)))
    for slug, label in BET_VENUES:
        if refs.get(slug):
            venues.append((label, tuple(refs[slug])))
    if not venues:
        if info.get("hr_outlier"):
            info["reason"] = info["hr_outlier"]
            return False, info
        import os
        if allow_no_hr and os.environ.get("ODDSPAPI_NO_HR_PICKS", "0") == "1":
            return _decide_without_hr(p, side, pred, cons_p1, mk, F, info, model_min_p)
        info["reason"] = "Hard Rock hasn't listed it yet"
        info["hr_missing"] = True
        return False, info
    sides = _sides(pred, p, side) if pred is not None else [(side, p, p)]
    best, notes = None, []
    for venue, prices in venues:
        for sd, mp, lo in sides:
            dec = prices[0] if sd == "p1" else prices[1]
            cons = cons_p1 if sd == "p1" else 1 - cons_p1
            pb = (mp + cons) / 2
            row = {"side": sd, "venue": venue, "p": round(pb, 4), "model_p": round(mp, 4),
                   "hr_american": decimal_to_american(dec), "hr_decimal": round(dec, 3), "consensus_p": round(cons, 4),
                   "model_ev_at_hr": round(mp * dec - 1, 4), "blend_ev_at_hr": round(pb * dec - 1, 4),
                   "market_ev_at_hr": round(cons * dec - 1, 4)}
            # every side checked is kept (compact) so the edge audit can score rejected prices against results
            info.setdefault("evals", []).append({"v": venue, "s": sd, "d": round(dec, 3), "mp": round(mp, 4),
                                                 "lo": round(lo, 4), "c": round(cons, 4)})
            if not (PRICE_MIN <= dec <= PRICE_MAX):
                notes.append(f"{venue} {sd} {row['hr_american']:+d} outside -250..+200")
                continue
            # Two ways to qualify (both need the -250..+200 band):
            #  A. misplaced line: the venue pays 1.5%+ over the other books' fair price, model doesn't object;
            #  B. model edge: the model sees 2%+ EV at the venue's price, still +EV at the cautious end of its range,
            #     and the market isn't clearly against it.
            mk_line = row["market_ev_at_hr"] >= HR_MIN_EDGE and row["blend_ev_at_hr"] >= HR_MIN_EDGE \
                and row["model_ev_at_hr"] >= MODEL_MAX_AGAINST
            # When the only market price is the venue's own, "the market" at that price is always about minus its
            # margin (~-6.5% at DraftKings Predictions), so that test would block every pick there. Instead the
            # average of model and market must still clear the edge: the model has to outweigh the market.
            slug = dict((lbl, sl) for sl, lbl in BET_VENUES).get(venue)
            self_ref = slug is not None and set(refs) <= {slug}
            if self_ref:
                model_edge = mp >= (model_min_p or MODEL_PICK_MIN_P) and mp - cons >= SELF_REF_MIN_GAP \
                    and row["model_ev_at_hr"] >= 0
            else:
                model_edge = mp >= (model_min_p or MODEL_PICK_MIN_P) and row["model_ev_at_hr"] >= MODEL_EDGE_MIN_EV \
                    and lo * dec - 1 >= F["min_ev_low"] and row["market_ev_at_hr"] >= MARKET_MAX_AGAINST
            if not (mk_line or model_edge):
                notes.append(f"{venue} {sd} {row['hr_american']:+d}: model {mp:.0%} ({row['model_ev_at_hr']:+.1%}), "
                             f"market fair {decimal_to_american(1 / cons):+d} ({row['market_ev_at_hr']:+.1%})")
                continue
            row["why"] = "both" if (mk_line and model_edge) else ("misplaced line" if mk_line else "model edge")
            if best is None or row["blend_ev_at_hr"] > best["blend_ev_at_hr"]:
                best = row
    if best is None:
        info["reason"] = "; ".join(notes) or "no side passes"
        venue, prices = venues[0]
        sd, mp, _ = sides[0] if (pred is None or sides[0][1] >= 0.5) else sides[1]
        dec = prices[0] if sd == "p1" else prices[1]
        info.update({"side": sd, "venue": venue, "hr_american": decimal_to_american(dec), "hr_decimal": round(dec, 3),
                     "consensus_p": round(cons_p1 if sd == "p1" else 1 - cons_p1, 4),
                     "market_ev_at_hr": round((cons_p1 if sd == "p1" else 1 - cons_p1) * dec - 1, 4)})
        return False, info
    info.update(best)
    others = {k: v for k, v in refs.items() if k not in dict(BET_VENUES)}
    if others:        # the best price anywhere else, for context
        bk, pr = max(((k, v[0] if best["side"] == "p1" else v[1]) for k, v in others.items()), key=lambda x: x[1])
        info["best_other"] = [bk, decimal_to_american(pr)]
    v = best["venue"]
    info["reason"] = {"both": f"model edge AND misplaced line at {v}",
                      "misplaced line": f"misplaced line: {v} pays more than the other books' fair price",
                      "model edge": f"model edge at {v}'s price (market not against it)"}[best["why"]]
    return True, info


REACH = 1.10          # Hard Rock lags the market; ask at most 10% above what the other books pay
BLEND_MIN_EV = 0.02   # edge required at the minimum price, vs the model/market blend


def _decide_without_hr(p: float, side: str, pred, cons_p1: float, mk: dict, F: dict, info: dict,
                       model_min_p: float | None = None) -> tuple[bool, dict]:
    """No Hard Rock price at the last sweep. Pick the side both the model and the market make the favourite (model
    60%+ is checked upstream), estimate its chance as the average of model and market (markets are usually the
    better single estimate, the model adds its own information), and send the minimum Hard Rock price that gives
    >= BLEND_MIN_EV at that chance, inside -250..+200 and within REACH of what the other books pay. Hard Rock often
    lags the market, so this is a 'misplaced line' alert: bet only if Hard Rock is at or above it."""
    from ttq.odds.math import decimal_to_american
    refs = mk.get("refs") or {}
    sides = _sides(pred, p, side) if pred is not None else [(side, p, p)]
    best, notes = None, []
    for sd, mp, lo in sides:
        cons = cons_p1 if sd == "p1" else 1 - cons_p1
        if mp < 0.5 or cons < 0.5:
            continue                       # only a favourite that model and market agree on
        offered = max([(a if sd == "p1" else b) for a, b in refs.values()] or [0])
        pb = (mp + cons) / 2
        need_d = max((1 + BLEND_MIN_EV) / pb, PRICE_MIN)
        if mp >= (model_min_p or MODEL_PICK_MIN_P):         # model-edge route: the model's own minimum, if the market isn't against it
            t = side_target(mp, lo, {**F, "min_ev": MODEL_EDGE_MIN_EV})
            if t:
                need_d = min(need_d, max(t, (1 + MARKET_MAX_AGAINST) / cons, PRICE_MIN))
        am = round_up_american(need_d)
        need = american_to_decimal(am)
        if need > PRICE_MAX:
            notes.append(f"{sd}: would need {am:+d}, outside -250..+200")
            continue
        if not offered or need > offered * REACH:
            notes.append(f"{sd}: needs {am:+d}, other books only pay {decimal_to_american(offered) if offered else 0:+d}")
            continue
        best = {"side": sd, "p": round(pb, 4), "model_p": round(mp, 4), "consensus_p": round(cons, 4),
                "min_american": am, "min_decimal": round(need, 3), "ref_decimal": round(offered, 3),
                "market_ev_at_min": round(cons * need - 1, 4), "hr_listed": False}
    if best is None:
        info["reason"] = "Hard Rock not listed yet; " + ("; ".join(notes) or "model and market favour different players")
        return False, info
    info.update(best)
    info["reason"] = "model and market agree; bet only if Hard Rock is at or above the minimum (misplaced line)"
    return True, info


def qualifying_floor(info: dict, pred, F: dict, model_min_p: float | None = None) -> float:
    """Lowest decimal price at which a real-Hard-Rock pick still passes ITS OWN route (every threshold of it),
    never below the -200 band. Used for the 'Bet only if Hard Rock odds >=' line."""
    cons, mp = info["consensus_p"], info.get("model_p", info["p"])
    pb = (mp + cons) / 2
    floors = []
    if info.get("why") in ("misplaced line", "both"):
        floors.append(max((1 + HR_MIN_EDGE) / cons, (1 + HR_MIN_EDGE) / pb, (1 + MODEL_MAX_AGAINST) / mp, PRICE_MIN))
    if info.get("why") in ("model edge", "both") and pred is not None:
        lo = pred.p1_ci_low if info["side"] == "p1" else 1 - pred.p1_ci_high
        t = max((1 + MODEL_EDGE_MIN_EV) / mp, (1 + F["min_ev_low"]) / max(lo, 1e-6))
        floors.append(max(t, (1 + MARKET_MAX_AGAINST) / cons, PRICE_MIN))
    f = min(floors) if floors else info["hr_decimal"]
    return min(f, info["hr_decimal"]) if info.get("hr_decimal") else f


def clv_record(db: Session) -> tuple[int, float | None]:
    row = db.get(AppSetting, "picks_log")
    vals = [v["clv"] for v in (row.value if row else {}).values() if v.get("clv") is not None]
    return len(vals), (sum(vals) / len(vals) if vals else None)


def suggested_units(db: Session, edge_vs_market: float | None, dec: float | None) -> float:
    """Flat 1 unit until the closing-line record proves an edge (100+ closes, average CLV > 0); then
    quarter-Kelly on the edge vs the market, capped to 0.5-2 units."""
    n, avg = clv_record(db)
    if n < 100 or avg is None or avg <= 0 or edge_vs_market is None or not dec or edge_vs_market <= 0:
        return 1.0
    kelly = edge_vs_market / (dec - 1)
    return round(min(2.0, max(0.5, 0.25 * kelly * 100 / 2)), 1)   # 1 unit ~ 2% of bankroll


def closing_lines(db: Session, now: datetime | None = None) -> dict:
    """Closing price for sent picks, read 1-8 minutes before start (1 credit each, only with credits to spare)."""
    import os
    from ttq.providers.oddspapi import board_by_fixture, caps, usage
    now = now or utcnow()
    if os.environ.get("ODDSPAPI_CLOSING", "0") != "1":   # off on the free plan: sweeps need every credit
        return {"closed": 0, "why": "closing reads off"}
    row = db.get(AppSetting, "picks_log")
    if not row:
        return {"closed": 0}
    log = dict(row.value)
    done = 0
    for mid, pk in log.items():
        if pk.get("close_checked") or not pk.get("fixture_id"):
            continue
        m = db.get(Match, int(mid))
        if m is None:
            continue
        mins = (as_utc(m.scheduled_at) - now).total_seconds() / 60
        if not (1 <= mins <= 8):
            continue
        u, (d_cap, _) = usage(db, now), caps()
        if u["today"] >= d_cap - 1:        # always keep one credit for a new pick
            continue
        b = board_by_fixture(db, pk["fixture_id"], bool(pk.get("flipped")), now)
        pk = dict(pk)
        pk["close_checked"] = True
        if b and b.get("status") == "ok":
            side_p = lambda p1: None if p1 is None else (p1 if pk["side"] == "p1" else 1 - p1)
            cp = side_p(b.get("consensus_p1"))
            hr = b.get("hard_rock")
            pk["close_consensus_p"] = round(cp, 4) if cp else None
            pk["close_hr"] = (hr[0] if pk["side"] == "p1" else hr[1]) if hr else None
            taken = pk.get("hr_auto_dec") or american_to_decimal(pk["min_american"])
            if cp:
                pk["clv"] = round(taken * cp - 1, 4)     # price taken vs the fair closing price
        log[mid] = pk
        done += 1
    if done:
        row.value = log
        db.flush()
    return {"closed": done}


def _log_market_check(db: Session, row: dict) -> None:
    r = db.get(AppSetting, "market_checks")
    items = (list(r.value.get("items", [])) if r else [])[-1999:] + [row]
    if r:
        r.value = {"items": items}
    else:
        db.add(AppSetting(key="market_checks", value={"items": items}))
    db.flush()


SWEEP_WINDOW_MIN = 90
MARKET_WINDOW_MIN = 45    # Hard Rock lists TT Elite late: matches are checked from 45 min before start
import os as _os
VERIFY_HR = _os.environ.get("ODDSPAPI_VERIFY_HR", "1") == "1"
VERIFY_LEAD_MIN = int(_os.environ.get("ODDSPAPI_VERIFY_LEAD_MINUTES", "25"))


def picks_job(db: Session) -> dict:
    from ttq.providers.oddspapi import from_sweep, latest_sweep, sweep, sweep_fresh_minutes
    from ttq.services.alerts import raise_alert
    from ttq.services.messages import conditional_pick_text
    from ttq.services.summary import log_picks
    out, logged, stats, skipped, unmark = [], [], {}, [], []
    resweep_tried = False
    try:
        swept = sweep(db)                       # background sweep (normally off: sweeps are taken when needed)
    except Exception as e:  # noqa
        swept = {"swept": False, "why": f"error {e.__class__.__name__}"}
    now = utcnow()
    min_p = max(MODEL_PICK_MIN_P, float(get_setting(db, "alerts").get("picks_min_prob", 0.60)) - 0.02)
    def _one_pick(pk):
        nonlocal swept, resweep_tried
        m = pk["match"]
        names = (m.player1.canonical_name, m.player2.canonical_name, m.scheduled_at)
        try:
            mk = from_sweep(db, *names)
            if mk.get("status") != "ok" and not resweep_tried:
                resweep_tried = True            # fresh Hard Rock + DraftKings boards for everything starting soon
                r = sweep(db, need=True)
                if r.get("swept"):
                    swept = r
                    mk = from_sweep(db, *names)
        except Exception:  # noqa
            mk = {"status": "error"}
        send, info = decide_with_market(pk["side"], pk["p"], pk["min_american"], mk, pk["pred"], get_filters(db, False),
                                        model_min_p=min_p)
        mins_left = (as_utc(m.scheduled_at) - now).total_seconds() / 60
        if (info.get("market") in ("no fresh sweep", "not in sweep", "error") or info.get("hr_missing")) and mins_left > 12:
            unmark.append(m.id)             # nothing decided yet: look again on a later run / sweep
            return
        if send and info.get("hr_listed") is False and VERIFY_HR:
            # Pre-qualified on DraftKings. Confirm with Hard Rock's real price (1 credit, all books) shortly before
            # start, and send only if Hard Rock itself is mispriced: every pick carries the real Hard Rock line.
            if mins_left > VERIFY_LEAD_MIN:
                unmark.append(m.id)
                return
            from ttq.providers.oddspapi import market_check
            try:
                mk = market_check(db, *names) or {"status": "error"}
            except Exception:  # noqa
                mk = {"status": "error"}
            if mk.get("status") in ("no_budget", "error", "no_fixture") and mins_left > 12:
                unmark.append(m.id)
                return
            pre_cons = info.get("consensus_p")          # fair chance of our side at the earlier screen (DraftKings)
            pre_side = info.get("side")
            dk_now = (mk.get("refs") or {}).get("draftkings")
            send, info = decide_with_market(pk["side"], pk["p"], pk["min_american"], mk, pk["pred"],
                                            get_filters(db, False), allow_no_hr=False, model_min_p=min_p)
            info["verified"] = True
            # Integrity guard: a sharp move against our side since the screen (e.g. +8 points the other way) is the
            # classic match-fixing / injury signal in these leagues. Skip it.
            if pre_cons is not None and pre_side:
                if dk_now:                               # same book as the screen: apples to apples
                    a, b = dk_now
                    now_p1 = (1 / a) / (1 / a + 1 / b)
                else:
                    now_p1 = mk.get("consensus_p1")
                if now_p1 is not None:
                    now_side = now_p1 if pre_side == "p1" else 1 - now_p1
                    if pre_cons - now_side > INTEGRITY_MOVE:
                        send = False
                        info["reason"] = (f"line moved sharply against {pre_side} ({pre_cons:.0%} -> {now_side:.0%}); "
                                          "possible integrity issue, skipped")
            if info.get("hr_missing"):
                info["reason"] = "Hard Rock isn't offering this match (checked live), so no pick"
        if send and info.get("hr_listed") is False:
            pk = {**pk, "side": info["side"], "p": info["p"], "min_american": info["min_american"]}
        elif send:          # real Hard Rock line: the floor is the lowest price at which the pick still qualifies
            pk = {**pk, "side": info["side"], "p": info["p"],
                  "min_american": round_up_american(qualifying_floor(info, pk["pred"], get_filters(db, False), min_p))}
        info["units"] = suggested_units(db, info.get("market_ev_at_hr"), info.get("hr_decimal"))
        name = m.player1.canonical_name if pk["side"] == "p1" else m.player2.canonical_name
        _log_market_check(db, {"at": utcnow().isoformat(), "match_id": m.id, "match": f"{m.player1.canonical_name} vs "
                               f"{m.player2.canonical_name}", "pick": name, "p": round(pk["p"], 4),
                               "min_american": pk["min_american"], "sent": send, **info})
        if not send:
            skipped.append({"match_id": m.id, "reason": info.get("reason")})
            return
        title, body = conditional_pick_text(db, m, pk["pred"], pk["side"], pk["p"], pk["min_american"], info)
        a = raise_alert(db, "pick", title, body, f"pick:{m.id}", "INFO", False, rate_limited=False)
        out.append({"match_id": m.id, "side": pk["side"], "min": pk["min_american"], "market": info.get("market"),
                    "channels": a.channels_sent if a else []})
        logged.append({"match_id": m.id, "side": pk["side"], "p": round(pk["p"], 4), "min_american": pk["min_american"],
                       "tg_msg": getattr(a, "telegram_message_id", None) if a else None, "pick_name": name,
                       "hr_auto": info.get("hr_american"), "hr_auto_dec": info.get("hr_decimal"),
                       "consensus_p": info.get("consensus_p"), "books": info.get("books"), "units": info["units"],
                       "fixture_id": (mk or {}).get("fixture_id"), "flipped": (mk or {}).get("flipped")})

    for pk in build_picks(db, stats=stats, max_minutes=MARKET_WINDOW_MIN, any_match=True):
        try:
            _one_pick(pk)
        except Exception as e:  # noqa  one bad match must never roll back the run (re-sent picks, lost credit counts)
            log.exception("pick evaluation failed")
            skipped.append({"match_id": pk["match"].id, "reason": f"error {e.__class__.__name__}"})
            unmark.append(pk["match"].id)
    if logged:
        log_picks(db, logged)
    if unmark:
        row = db.get(AppSetting, "picks_sent")
        if row:
            row.value = {k: v for k, v in row.value.items() if int(k) not in unmark}
            db.flush()
    try:
        closes = closing_lines(db)
    except Exception:  # noqa
        closes = {"closed": "error"}
    return {"sent": len(out), "picks": out, "skipped_by_market": skipped, "checked": stats, "closing": closes,
            "sweep": swept}
