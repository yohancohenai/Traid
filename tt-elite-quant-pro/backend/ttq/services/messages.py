"""Human-facing alert texts (Telegram / email / browser)."""
from __future__ import annotations

from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from ttq.core.config import get_settings
from ttq.core.timeutil import as_utc
from ttq.models import Match, ModelVersion, Prediction, Recommendation
from ttq.services.app_settings import get_filters, get_setting

TZ_ABBR = {"America/New_York": "ET", "America/Chicago": "CT", "America/Denver": "MT", "America/Phoenix": "MT",
           "America/Los_Angeles": "PT"}


def recommendation_text(db: Session, r: Recommendation) -> tuple[str, str]:
    """('New Bet Recommendation', body) in the user's preferred layout."""
    m: Match = db.get(Match, r.match_id)
    pred: Prediction | None = db.get(Prediction, r.prediction_id)
    mv: ModelVersion | None = db.get(ModelVersion, pred.model_version_id) if pred and pred.model_version_id else None
    F = get_filters(db, r.is_demo)
    alerts = get_setting(db, "alerts")
    tzname = get_setting(db, "display").get("timezone") or get_settings().user_timezone
    when = as_utc(m.scheduled_at).astimezone(ZoneInfo(tzname))
    side = "HOME" if r.selection == "p1" else "AWAY"
    pick = m.player1.canonical_name if r.selection == "p1" else m.player2.canonical_name
    model = f"{mv.name}_{mv.version}" if mv else "model"
    trained = f" ({mv.trained_at:%Y-%m-%d})" if mv and mv.trained_at else ""
    ruleset_date = (F.get("selected_by") or "default").replace("calib-period grid ", "calib ")
    hour = when.strftime("%I:%M %p").lstrip("0")
    body = "\n".join([
        f"{m.player1.canonical_name} vs {m.player2.canonical_name}",
        f"Pick: {pick} ({side})",
        f"Odds: {r.decimal_odds:.2f} ({'+' if r.decimal_odds >= 2 else ''}{_american(r.decimal_odds)}) | "
        f"Prob: {r.model_prob:.1%} | EV: {r.ev:.1%}",
        f"Units: {float(alerts.get('units_per_bet', 1.0)):.1f}",
        f"Match: {when:%b} {when.day}, {hour} {TZ_ABBR.get(tzname, when.strftime('%Z'))}",
        f"Model: {model}{trained}",
        f"Ruleset: EV>={F['min_ev']:.0%}, edge>={F['min_edge']:.0%}, EV@low>={F['min_ev_low']:.0%} ({ruleset_date})",
        "Hard Rock price verified from your upload; re-check it in the app. Estimated EV is not a guarantee.",
    ])
    return ("[DEMO] " if r.is_demo else "") + "New Bet Recommendation", body


def _american(dec: float) -> int:
    from ttq.odds.math import decimal_to_american
    return decimal_to_american(dec)


def _match_time(db: Session, m: Match) -> str:
    tzname = get_setting(db, "display").get("timezone") or get_settings().user_timezone
    when = as_utc(m.scheduled_at).astimezone(ZoneInfo(tzname))
    hour = when.strftime("%I:%M %p").lstrip("0")
    return f"{when:%b} {when.day}, {hour} {TZ_ABBR.get(tzname, when.strftime('%Z'))}"


def _model_line(db: Session, pred: Prediction) -> str:
    mv = db.get(ModelVersion, pred.model_version_id) if pred and pred.model_version_id else None
    if not mv:
        return "model"
    return f"{mv.name}_{mv.version}" + (f" ({mv.trained_at:%Y-%m-%d})" if mv.trained_at else "")


def conditional_pick_text(db: Session, m: Match, pred: Prediction, side: str, p: float, min_american: int,
                          market: dict | None = None) -> tuple[str, str]:
    """'New Bet Recommendation (conditional)': no Hard Rock price is known, so the pick is only valid at or above
    `min_american`."""
    from ttq.odds.math import american_to_decimal
    F = get_filters(db, False)
    alerts = get_setting(db, "alerts")
    pick = m.player1.canonical_name if side == "p1" else m.player2.canonical_name
    dec = american_to_decimal(min_american)
    ruleset_date = (F.get("selected_by") or "default").replace("calib-period grid ", "calib ")
    market = market or {}
    hr_am, hr_dec = market.get("hr_american"), market.get("hr_decimal")
    venue = market.get("venue") or "Hard Rock"
    if hr_am is not None:      # real price from the live board at the place to bet
        odds_line = f"Odds: {hr_dec:.2f} ({hr_am:+d}) {venue} now | Prob: {p:.1%} | EV: {p * hr_dec - 1:.1%}"
    else:
        odds_line = f"Odds: {dec:.2f} ({min_american:+d}) | Prob: {p:.1%} | EV: {p * dec - 1:.1%}"
    mp, cp = market.get("model_p"), market.get("consensus_p")
    if mp is None:
        mp = pred.p1_win if side == "p1" else 1 - pred.p1_win
    price = hr_dec if hr_am is not None else dec
    hr_imp = f" | {market.get('venue') or 'Hard Rock'} implies {1 / price:.1%}" if hr_am is not None else ""
    split_line = f"Bot model: {mp:.1%}" + (f" | Other books (fair): {cp:.1%}" if cp else "") + hr_imp
    lines = [
        f"{m.player1.canonical_name} vs {m.player2.canonical_name}",
        f"Pick: {pick} ({'HOME' if side == 'p1' else 'AWAY'})",
        odds_line,
        f"Units: {float(market.get('units') or alerts.get('units_per_bet', 1.0)):.1f}",
        f"Match: {_match_time(db, m)}",
        f"Model: {_model_line(db, pred)}",
        "Ruleset: 58%+ favourite 3+ pts over DK fair (or EV>=2% vs other books) or book 1.5%+ over fair; -250..+200",
    ]
    lines.append(split_line)
    if p >= 0.5:      # set handicap: calibrated on real results (see services/set_markets.py)
        from ttq.odds.math import decimal_to_american
        from ttq.services.set_markets import fav_minus_1_5, params
        ph = fav_minus_1_5(p, params(db))
        lines.append(f"Sets: {pick.split()[-1]} -1.5 fair {decimal_to_american(1 / ph):+d} ({ph:.0%}) | "
                     f"to 5 sets fair {decimal_to_american(1 / params(db)['five_sets']):+d}")
    cp = market.get("consensus_p")
    if cp:
        from ttq.odds.math import decimal_to_american
        fair = decimal_to_american(1 / cp)
        mev = market.get("market_ev_at_hr", market.get("market_ev_at_min"))
        lines.append(f"Market fair: {fair:+d} ({cp:.1%}, {market.get('books')} books)"
                     + (f" | Edge vs market: {mev:+.1%}" if mev is not None else ""))
    if market.get("best_other"):
        bk, am = market["best_other"]
        lines.append(f"Best price at other books: {am:+d} ({bk}); fair price uses all {market.get('books')} books")
    if market.get("hr_listed") is False:
        lines.append("Hard Rock: not listed at last check. Open the app and compare with the line below")
    venue = market.get("venue") or "Hard Rock"
    if venue == "DraftKings Predictions":   # contracts pay $1: price in cents = 100 / decimal odds
        lines += ["", f"Bet at: DraftKings Predictions | buy YES on {pick} at {100 / dec:.0f}¢ or less "
                      f"(= {min_american:+d}, {dec:.2f})"]
    else:
        lines += ["", f"Bet only if Hard Rock odds >= {min_american:+d} ({dec:.2f})"]
    body = "\n".join(lines)
    return "New Bet Recommendation", body
