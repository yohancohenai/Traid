"""Read Hard Rock Bet table-tennis list screenshots with free local OCR (Tesseract).

Nothing read here is saved automatically: the API returns *proposals* that the user confirms or fixes, then the
confirmed prices go through the normal manual-quote path (timestamped, validated, freshness-checked).

Layout assumptions (generic sportsbook list, to be tuned on real screenshots):
- each player is a text row: name, then optional Spread / Total cells, then Moneyline (rightmost American odds);
- two consecutive player rows form one match.
"""
from __future__ import annotations

import io
import re
import shutil
from dataclasses import dataclass, field

ODDS_RE = re.compile(r"^[+\-−–]\d{3,5}$")
EVEN_RE = re.compile(r"^(EVEN|EV)$", re.I)
LINE_RE = re.compile(r"^[+\-−–]?\d{1,3}(\.\d)?$|^[OU]$|^[OU]\d")
NAME_RE = re.compile(r"^[A-Za-zÀ-žŁłŚśŻżŹźĆćŃńÓóĄąĘę.'\-]+$")
JUNK = {"MORE", "BETS", "SPREAD", "TOTAL", "MONEY", "MONEYLINE", "LIVE", "TODAY", "TOMORROW", "AM", "PM", "TT",
        "ELITE", "SERIES", "TABLE", "TENNIS", "POLAND", "BET", "SGP", "SETS", "SET", "MATCH",
        # labels seen on the real Hard Rock list
        "EST", "WAGERS", "WAGER", "MOST", "POPULAR", "BOOST", "BOOSTED", "PARLAY", "SAME", "GAME", "PROMO", "ODDS",
        "MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN", "JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG",
        "SEP", "OCT", "NOV", "DEC", "ET", "CT", "PT", "MT"}


class OcrUnavailable(RuntimeError):
    pass


@dataclass
class Row:
    words: list[tuple[str, float, int]]  # (text, confidence 0-100, left x)
    top: int = 0                         # y of the line (for the block layout parser)

    @property
    def conf(self) -> float:
        return min((c for _, c, _ in self.words), default=0)


@dataclass
class PlayerLine:
    name: str
    american: int | None
    conf: float
    notes: list[str] = field(default_factory=list)


def norm_odds(tok: str) -> int | None:
    t = tok.replace("−", "-").replace("–", "-").replace("—", "-").strip()
    t = re.sub(r"^[“”\"'~_‘’=]+(?=\d{3,4}$)", "-", t)     # OCR often reads the thin minus as a quote mark
    if EVEN_RE.match(t):
        return 100
    if ODDS_RE.match(t):
        v = int(t)
        return v if v <= -100 or v >= 100 else None
    return None


def _row_tokens(r: Row) -> tuple[str, list[int]]:
    name_parts, odds = [], []
    for text, conf, left in sorted(r.words, key=lambda w: w[2]):
        o = norm_odds(text)
        if o is not None:
            odds.append(o)
            continue
        if LINE_RE.match(text.replace("−", "-")) or re.match(r"^\d{1,2}:\d{2}$", text):
            continue
        if NAME_RE.match(text) and text.upper().strip(".") not in JUNK:
            name_parts.append(text)
    return " ".join(name_parts).strip(), odds


def parse_rows(rows: list[Row]) -> list[PlayerLine]:
    """OCR rows -> player lines (name + moneyline).

    Only rows that carry a price become player lines, so headers and labels ("EST wagers", promos) can never shift
    the pairing. If a priced row holds just one name token and the adjacent row is a name-only line (surname wrapped
    onto its own line), the two are merged."""
    items = []
    for r in rows:
        name, odds = _row_tokens(r)
        if len(name.replace(".", "")) < 2:
            continue
        items.append({"name": name, "odds": odds, "conf": r.conf, "used": False})
    out = []
    for i, it in enumerate(items):
        if not it["odds"]:
            continue
        name, notes = it["name"], []
        if len(name.split()) == 1:
            for j in (i + 1, i - 1):
                if 0 <= j < len(items) and not items[j]["odds"] and not items[j]["used"]:
                    other = items[j]["name"]
                    name = f"{name} {other}" if j > i else f"{other} {name}"
                    items[j]["used"] = True
                    notes.append("name joined from two lines")
                    break
        if len(it["odds"]) > 1:
            notes.append("several prices on the row; took the rightmost as moneyline")
        out.append(PlayerLine(name, it["odds"][-1], it["conf"], notes))
    return out


def pair_matches(lines: list[PlayerLine]) -> list[tuple[PlayerLine, PlayerLine]]:
    return [(lines[i], lines[i + 1]) for i in range(0, len(lines) - 1, 2)]


SEPARATOR_RE = re.compile(r"\b(today|tomorrow|streaming)\b|\d{1,2}:\d{2}\s*(am|pm)?", re.I)
WORD_RE = re.compile(r"^[A-Za-zÀ-žŁłŚśŻżŹźĆćŃńÓóĄąĘę.'\-]+,?$")


def _flip(name: str) -> str:
    """'Malcher, Krzysztof' -> 'Krzysztof Malcher' (Hard Rock lists some players surname first)."""
    if "," in name:
        sur, first = name.split(",", 1)
        return f"{first.strip()} {sur.strip()}".strip()
    return name.strip()


def parse_blocks(rows: list[Row]) -> list[tuple[PlayerLine, PlayerLine]]:
    """Hard Rock list layout: two player rows (name left, moneyline box right), then a 'Today, 7:20pm EST' line.
    Names may wrap onto a second line and may be 'Surname, First'. Each match block ends at its date line; every
    name line is attached to the price closest to it vertically."""
    pairs, block = [], []
    def close(block):
        odds = [(r.top, o, r.conf) for r in block for o in [_odds_in(r)] if o is not None]
        if len(odds) != 2:
            return
        gap = max(abs(odds[1][0] - odds[0][0]), 1)
        names: dict[int, list[str]] = {0: [], 1: []}
        for r in block:
            words = [w for w, _, _ in sorted(r.words, key=lambda w: w[2])
                     if WORD_RE.match(w) and w.upper().strip(".,") not in JUNK and len(w.strip(".,")) > 1]
            if not words:
                continue
            d = [abs(r.top - o[0]) for o in odds]
            k = 0 if d[0] <= d[1] else 1
            if d[k] <= gap * 0.75:
                names[k].append(" ".join(words))
        if names[0] and names[1]:
            pairs.append((PlayerLine(_flip(" ".join(names[0])), odds[0][1], odds[0][2]),
                          PlayerLine(_flip(" ".join(names[1])), odds[1][1], odds[1][2])))
    for r in sorted(rows, key=lambda r: r.top):
        text = " ".join(w for w, _, _ in r.words)
        if SEPARATOR_RE.search(text):
            close(block)
            block = []
        else:
            block.append(r)
    close(block)
    return pairs


def _odds_in(r: Row) -> int | None:
    vals = [norm_odds(w) for w, _, _ in sorted(r.words, key=lambda w: w[2])]
    vals = [v for v in vals if v is not None]
    return vals[-1] if vals else None


def read_pairs(rows: list[Row]) -> list[tuple[PlayerLine, PlayerLine]]:
    """Block layout first (the real Hard Rock list); fall back to simple row pairing."""
    return parse_blocks(rows) or pair_matches(parse_rows(rows))


def ocr_rows(image_bytes: bytes) -> tuple[list[Row], str]:
    if not shutil.which("tesseract"):
        raise OcrUnavailable("Tesseract is not installed. On Mac: `brew install tesseract`; Docker images include it.")
    import pytesseract
    from PIL import Image, ImageOps, ImageStat
    img = Image.open(io.BytesIO(image_bytes))
    img = ImageOps.exif_transpose(img).convert("L")
    if ImageStat.Stat(img).mean[0] < 128:          # dark app theme -> dark text on light background
        img = ImageOps.invert(img)
    img = ImageOps.autocontrast(img)
    if img.width < 1600:
        img = img.resize((img.width * 2, img.height * 2))
    d = pytesseract.image_to_data(img, config="--psm 6", output_type=pytesseract.Output.DICT)
    groups: dict[tuple, list] = {}
    for i, txt in enumerate(d["text"]):
        txt = (txt or "").strip()
        if not txt:
            continue
        key = (d["block_num"][i], d["par_num"][i], d["line_num"][i])
        groups.setdefault(key, []).append((txt, float(d["conf"][i]), int(d["left"][i]), int(d["top"][i])))
    rows = [Row([(t, c, l) for t, c, l, _ in ws], min(w[3] for w in ws))
            for _, ws in sorted(groups.items(), key=lambda kv: min(w[3] for w in kv[1]))]
    text = "\n".join(" ".join(w[0] for w in r.words) for r in rows)
    return rows, text


# ---------------------------------------------------------------- matching to the official schedule
def name_score(raw: str, canonical: str) -> float:
    """How well an OCR'd name matches an official 'First Last' name. Single tokens (Hard Rock often shows only a first
    name or a surname) score below a full match, and a pair still needs BOTH players to fit the same official match."""
    from ttq.identity.names import normalize_name, similarity, strip_diacritics, surname_initial_key
    s = similarity(raw, canonical)
    abbr = surname_initial_key(raw)
    if abbr:
        sur, ini = abbr.split("|")
        toks = normalize_name(canonical).split()
        if sur in toks and any(t.startswith(ini) for t in toks if t != sur):
            s = max(s, 0.92)
    raw_toks = strip_diacritics(raw).lower().replace(".", "").split()
    canon = strip_diacritics(canonical).lower().split()
    if len(raw_toks) == 1 and canon:
        if raw_toks[0] == canon[-1]:
            s = max(s, 0.85)          # surname only
        elif raw_toks[0] == canon[0]:
            s = max(s, 0.80)          # first name only
    return s


def propose(db, pairs: list[tuple[PlayerLine, PlayerLine]], is_demo: bool, now=None, horizon_hours: int = 36) -> list[dict]:
    """Match each OCR'd pair to an upcoming scheduled match. Returns proposals for user confirmation (never saved)."""
    from datetime import timedelta
    from sqlalchemy import select
    from ttq.core.timeutil import utcnow
    from ttq.models import Match
    from ttq.odds.math import american_to_decimal, overround
    now = now or utcnow()
    ups = db.scalars(select(Match).where(Match.is_demo == is_demo, Match.status == "SCHEDULED",
                                         Match.scheduled_at > now - timedelta(minutes=5),
                                         Match.scheduled_at <= now + timedelta(hours=horizon_hours))
                     .order_by(Match.scheduled_at)).all()
    out = []
    for a, b in pairs:
        scored = []
        for m in ups:
            n1, n2 = m.player1.canonical_name, m.player2.canonical_name
            def pair_score(x, y):
                sx, sy = name_score(a.name, x), name_score(b.name, y)
                return (sx + sy) / 2 if min(sx, sy) >= 0.7 else 0.0   # both players must fit on their own
            straight, flipped = pair_score(n1, n2), pair_score(n2, n1)
            scored.append((max(straight, flipped), flipped > straight, m))
        scored.sort(key=lambda x: (-x[0], x[2].scheduled_at))
        reasons = list(a.notes + b.notes)
        best = scored[0] if scored and scored[0][0] >= 0.75 else None
        if best is None:
            reasons.append("no upcoming official match found for these names")
        elif len(scored) > 1 and scored[1][0] >= best[0] - 0.05 and \
                {scored[1][2].player1_id, scored[1][2].player2_id} != {best[2].player1_id, best[2].player2_id}:
            reasons.append("names match more than one upcoming match; check the selection")
        elif len(scored) > 1 and {scored[1][2].player1_id, scored[1][2].player2_id} == {best[2].player1_id, best[2].player2_id}:
            reasons.append("same pairing scheduled more than once; picked the earliest")
        p1_odds, p2_odds = (a.american, b.american)
        if best and best[1]:            # screenshot order is reversed relative to the official listing
            p1_odds, p2_odds = p2_odds, p1_odds
        if a.american is None or b.american is None:
            reasons.append("missing a price")
        else:
            ov = overround([american_to_decimal(a.american), american_to_decimal(b.american)])
            if not (0.0 <= ov <= 0.15):
                reasons.append(f"overround {ov:.1%} looks implausible (misread price?)")
        if min(a.conf, b.conf) < 50:
            reasons.append("low OCR confidence")
        m = best[2] if best else None
        out.append({
            "read": {"p1": a.name, "p1_american": a.american, "p2": b.name, "p2_american": b.american},
            "match_id": m.id if m else None,
            "match": ({"player1": m.player1.canonical_name, "player2": m.player2.canonical_name,
                       "scheduled_at": m.scheduled_at.isoformat()} if m else None),
            "p1_american": p1_odds, "p2_american": p2_odds, "name_score": round(best[0], 3) if best else None,
            "ocr_confidence": round(min(a.conf, b.conf), 1), "needs_review": bool(reasons), "reasons": reasons,
            "alternatives": [{"match_id": x[2].id, "label": f"{x[2].player1.canonical_name} vs {x[2].player2.canonical_name}",
                              "scheduled_at": x[2].scheduled_at.isoformat(), "score": round(x[0], 3)} for x in scored[:5]],
        })
    return out
