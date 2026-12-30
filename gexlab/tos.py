"""thinkorswim export (2026-12-01): the day's 0DTE call wall, put wall and gamma flip as a thinkScript study.

thinkScript cannot read a file or a URL, so nothing outside thinkorswim can move a line on its own. What this
module does instead: every chain refresh during market hours logs the 0DTE levels to data/levels/<TICKER>_<date>.jsonl
when one of them changes, and script() writes a study with that whole history built in. Each level steps where it
moved, the first position of the day is blue, every later position takes the level's own color, and a bubble at the
last bar names it. The user pastes it once and re-copies to update. Display only: nothing here touches the map, the
recorder or the studies.

0DTE = the nearest expiry that has not settled, the Live Map's default. The flip is rounded to FLIP_STEP so a flip that
drifts a few cents does not log a new segment every minute.
"""
from __future__ import annotations

import json
import math
from datetime import date, datetime, timezone
from pathlib import Path

from gexlab import config
from gexlab.engine import gex as G
from gexlab.engine.calendar import NY, TradingCalendar, iso_z, ny_today, settlement_dt
from gexlab.models import Chain

UTC = timezone.utc
FLIP_STEP = {"SPX": 5.0, "NDX": 25.0, "SPY": 1.0, "QQQ": 1.0}
LEVELS = (("call_wall", "Call wall", "CW", "Color.GREEN"),
          ("put_wall", "Put wall", "PW", "Color.MAGENTA"),
          ("flip", "Gamma flip", "Flip", "Color.YELLOW"))
FIRST_COLOR = "Color.CYAN"     # thinkScript's Color.BLUE is dark navy and vanishes on a dark chart; CYAN reads as blue
MAX_SEGMENTS = 60              # per level; older moves fold into the first kept one (thinkScript nests ifs)


def flip_step(ticker: str, spot: float) -> float:
    return FLIP_STEP.get(ticker.upper(), 1.0 if spot >= 100 else 0.5)


def _round(x: float | None, step: float) -> float | None:
    return None if x is None else round(math.floor(x / step + 0.5) * step, 4)


def _path(ticker: str, d: date) -> Path:
    return config.ROOT / "data" / "levels" / f"{ticker.upper()}_{d.isoformat()}.jsonl"


def zero_dte_levels(ticker: str, chain: Chain, cal: TradingCalendar | None, now: datetime) -> dict | None:
    """Call wall, put wall and nearest flip of the nearest unsettled expiry, or None."""
    exps = sorted({c.expiry for c in chain.contracts
                   if settlement_dt(c.expiry, c.settlement, cal) > now})
    if not exps:
        return None
    sel = [c for c in chain.contracts if c.expiry == exps[0]]
    spot = chain.spot.price
    lv, _, _ = G.compute_levels(ticker, sel, spot)
    return {"expiry": exps[0].isoformat(), "spot": spot, "call_wall": lv.call_wall, "put_wall": lv.put_wall,
            "flip": _round(lv.nearest_zero_gamma, flip_step(ticker, spot))}


def load(ticker: str, d: date) -> list[dict]:
    p = _path(ticker, d)
    if not p.is_file():
        return []
    out = []
    for line in p.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def record(ticker: str, chain: Chain, cal: TradingCalendar | None, now: datetime | None = None) -> dict | None:
    """Append today's 0DTE levels when any changed. Market hours only. Never raises (display aid)."""
    try:
        now = now or datetime.now(UTC)
        if cal is None or not cal.market_open(now) or config.is_demo():
            return None
        lv = zero_dte_levels(ticker, chain, cal, now)
        if lv is None:
            return None
        d = ny_today(now)
        log = load(ticker, d)
        keys = ("expiry", "call_wall", "put_wall", "flip")
        if log and all(log[-1].get(k) == lv[k] for k in keys):
            return None
        row = {"ts": iso_z(chain.spot.ts or now), **lv}
        p = _path(ticker, d)
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
        return row
    except Exception:  # noqa: BLE001
        return None


def _segments(log: list[dict], key: str) -> list[tuple[int, float]]:
    """(epoch ms, value) at each change of one level, oldest first, at most MAX_SEGMENTS."""
    segs: list[tuple[int, float]] = []
    for r in log:
        v = r.get(key)
        if v is None:
            continue
        t = int(datetime.fromisoformat(r["ts"].replace("Z", "+00:00")).timestamp() * 1000)
        if not segs or segs[-1][1] != v:
            segs.append((t, float(v)))
    if len(segs) > MAX_SEGMENTS:
        segs = [segs[0]] + segs[-(MAX_SEGMENTS - 1):]
    return segs


def _fmt(x: float) -> str:
    return f"{x:.2f}".rstrip("0").rstrip(".")


def script(ticker: str, d: date, log: list[dict], *, label: str, ratio: float = 1.0, basis: float = 0.0,
           tick: float | None = None, generated: datetime | None = None, note: str = "",
           straddle: dict | None = None) -> str:
    """The thinkScript study. ratio/basis/tick convert each level (ETF or index -> futures); defaults keep it as is."""
    conv = (lambda v: round(math.floor((v * ratio + basis) / tick + 0.5) * tick, 2)) if tick else (lambda v: v)
    gen = (generated or datetime.now(UTC)).astimezone(NY)
    ymd = d.strftime("%Y%m%d")
    lines = [f"# Edge GEX Lab: {ticker} 0DTE call wall, put wall and gamma flip for {d:%b %d, %Y}, as {label}.",
             f"# Generated {gen:%H:%M} ET from the levels GEX Lab logged today. thinkScript cannot read outside data:",
             "# copy it again from GEX Lab to update. First position of each level: cyan. After it moves: the level's",
             "# own color (call wall green, put wall magenta, flip yellow). Not financial advice."]
    if note:
        lines.append(f"# {note}")
    lines += ["declare upper;", f"def today = GetYYYYMMDD() == {ymd};", "def t = GetTime();",
              "def isLast = !IsNaN(close) and IsNaN(close[-1]);", ""]
    for key, name, short, color in LEVELS:
        segs = [(t, conv(v)) for t, v in _segments(log, key)]
        ident = "".join(w.capitalize() for w in name.split())
        if not segs:
            lines.append(f"# {name}: no value logged yet today.")
            continue
        val = "Double.NaN"
        idx = "-1"
        for i, (t, v) in enumerate(segs):
            val = f"if t >= {t} then {_fmt(v)} else {val}"
            idx = f"if t >= {t} then {i} else {idx}"
        lines += [f"def {ident}V = if !today then Double.NaN else {val};",
                  f"def {ident}N = {idx};",
                  f"plot {ident} = {ident}V;",
                  f"{ident}.SetPaintingStrategy(PaintingStrategy.HORIZONTAL);",
                  f"{ident}.SetLineWeight(2);",
                  f"{ident}.AssignValueColor(if {ident}N <= 0 then {FIRST_COLOR} else {color});",
                  f"AddChartBubble(today and isLast and !IsNaN({ident}V), {ident}V, \"{short} \" + AsText({ident}V), "
                  f"if {ident}N <= 0 then {FIRST_COLOR} else {color}, yes);", ""]
    if straddle and straddle.get("upper") is not None and straddle.get("lower") is not None:
        lines += _straddle_lines(straddle, conv, ratio if tick else 1.0)
    return "\n".join(lines)


SM_COLOR = "Color.LIGHT_GRAY"


def _ms(iso: str) -> int:
    return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp() * 1000)


def _straddle_lines(band: dict, conv, ratio: float = 1.0) -> list[str]:
    """The day's expected move band (gexlab/straddle.py, the 0DTE straddle): two dashed gray lines from the anchor time on."""
    at = band.get("anchored_at")
    start = f"t >= {_ms(at)} and " if at else ""
    when = (f"anchored at {datetime.fromisoformat(at.replace('Z', '+00:00')).astimezone(NY):%H:%M} ET" if at
            else "live, before the 10:00 anchor (copy again after 10:00)")
    lines = [f"# Expected move: the 0DTE at-the-money straddle, +/-{_fmt(round(float(band['move']) * ratio, 2))} around "
             f"{_fmt(conv(float(band['spot'])))}, {when}. What the market charges for the day's move, not a forecast."]
    for ident, val, short in (("ExpMoveUp", float(band["upper"]), "EM+"), ("ExpMoveDn", float(band["lower"]), "EM-")):
        lines += [f"def {ident}V = if {start}today then {_fmt(conv(val))} else Double.NaN;",
                  f"plot {ident} = {ident}V;",
                  f"{ident}.SetPaintingStrategy(PaintingStrategy.HORIZONTAL);",
                  f"{ident}.SetStyle(Curve.MEDIUM_DASH);",
                  f"{ident}.SetLineWeight(1);",
                  f"{ident}.SetDefaultColor({SM_COLOR});",
                  f"AddChartBubble(today and isLast and !IsNaN({ident}V), {ident}V, \"{short} \" + AsText({ident}V), "
                  f"{SM_COLOR}, yes);", ""]
    return lines
