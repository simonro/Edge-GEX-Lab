"""Expected move (2026-12-08, built as "straddle move"): what the 0DTE at-the-money straddle charges for the rest of the day.

Display only. Nothing here touches the recorder, the captures or the studies.

The move is call mid + put mid at the two strikes that bracket spot, interpolated to spot. It is the price of the
day's move (the mean absolute move plus the sellers' premium), not a one standard deviation band. The screen calls
it "Expected move" (the term traders know) and the tooltip says it is not a forecast.

Rules:
- 0DTE only: the nearest expiry that settles at today's close (PM). An AM monthly root (SPX, NDX) on the same
  date is never mixed in. No 0DTE today (most stocks), no number.
- Each of the four legs: bid > 0, ask >= bid, spread at most MAX_SPREAD of mid, quote at most MAX_AGE_S old
  against now. Real-time feeds only (Schwab, Alpaca OPRA); Alpaca's indicative quotes are widened by Alpaca, so
  they stay off until checked against OPRA (config.STRADDLE_INDICATIVE); Cboe's delayed payload never (its quote
  time is the payload's, not the leg's).
- Demo mode prices the legs from the fixture IVs (the fixtures carry no bid or ask) and says so.
- Any failure returns a reason, never zero and never a guess.
"""
from __future__ import annotations

import math
from datetime import date, datetime, time

from gexlab import config
from gexlab.engine import bsm
from collections import Counter

from gexlab.engine.calendar import NY, TradingCalendar, iso_z, ny_today, settlement_dt, time_to_expiry
from gexlab.models import Chain, Contract

MAX_SPREAD = 0.25            # (ask - bid) / mid, per leg
MAX_AGE_S = 180              # per leg, against now; 10:00 legs in the recorder ran up to 142 s (NDX)
REAL_TIME_FEEDS = ("opra", "schwab")

REASONS = {
    "closed": "Market closed: the expected move is for the session in progress.",
    "feed": "Needs a real-time options feed (Schwab or Alpaca OPRA).",
    "stale_chain": "No fresh chain: the last refresh failed.",
    "no_0dte": "No expiry settles at today's close.",
    "no_bracket": "No call and put pair on both sides of spot.",
    "bad_quote": "A leg near the money has no usable bid and ask.",
    "wide_quote": "A leg near the money has a spread wider than 25% of its mid.",
    "stale_quote": "A leg near the money has a quote older than 3 minutes.",
}


def feed_ok(feed: str) -> bool:
    if config.is_demo() or feed == "demo":
        return True
    if feed in REAL_TIME_FEEDS:
        return True
    return feed == "indicative" and config.STRADDLE_INDICATIVE


def zero_dte(chain: Chain, cal: TradingCalendar | None, now: datetime) -> tuple[date | None, list[Contract]]:
    """Today's PM-settled contracts, or (None, []) when no expiry settles at today's close."""
    today = ny_today(now)
    cs = [c for c in chain.contracts if c.expiry == today and c.settlement == "PM"
          and settlement_dt(c.expiry, c.settlement, cal) > now]
    return (today, cs) if cs else (None, [])


def _mid(c: Contract, spot: float, now: datetime, demo: bool,
         cal: TradingCalendar | None = None) -> tuple[float | None, str | None]:
    """(mid, failure reason). Demo: the BSM price from the fixture IV (the fixtures carry no bid or ask)."""
    if demo:
        T = time_to_expiry(now, c.expiry, c.settlement, cal)
        if not c.iv or c.iv <= 0 or T <= 0:
            return None, "bad_quote"
        return bsm.option_price(spot, c.strike, T, 0.0, c.iv, c.type), None
    bid, ask = c.bid, c.ask
    if bid is None or ask is None or bid <= 0 or ask < bid:
        return None, "bad_quote"
    mid = (bid + ask) / 2
    if (ask - bid) / mid > MAX_SPREAD:
        return None, "wide_quote"
    if c.quote_ts is None or (now - c.quote_ts).total_seconds() > MAX_AGE_S:
        return None, "stale_quote"
    return mid, None


def compute(chain: Chain, cal: TradingCalendar | None, now: datetime, *, stale: bool = False) -> dict:
    """The live straddle move. Always returns a dict: `move` is None with a `reason` when it cannot be priced."""
    demo = config.is_demo()
    out = {"move": None, "spot": None, "upper": None, "lower": None, "expiry": None, "strikes": None,
           "straddles": None, "feed": chain.feed, "at": None, "reason": None, "demo": demo}

    def fail(code: str) -> dict:
        out["reason"] = code
        return out

    if not demo and (cal is None or not cal.market_open(now)):
        return fail("closed")
    if not feed_ok(chain.feed):
        return fail("feed")
    if stale and not demo:
        return fail("stale_chain")
    exp, cs = zero_dte(chain, cal, now)
    if exp is None:
        return fail("no_0dte")
    spot = chain.spot.price
    # The bracket comes from every 0DTE strike, so a missing leg fails instead of widening the bracket. Two
    # contracts on one strike and side (an adjusted root next to the standard one): keep the chain's main root.
    main_root = Counter(c.root for c in cs).most_common(1)[0][0]
    legs: dict[float, dict[str, Contract]] = {}
    for c in cs:
        cur = legs.setdefault(c.strike, {}).get(c.type)
        if cur is None or (cur.root != main_root and c.root == main_root):
            legs[c.strike][c.type] = c
    ks = sorted(legs)
    below = [k for k in ks if k <= spot]
    above = [k for k in ks if k >= spot]
    if not below or not above:
        return fail("no_bracket")
    k1, k2 = below[-1], above[0]
    strikes = [k1] if k1 == k2 else [k1, k2]
    vals = []
    for k in strikes:
        if "call" not in legs[k] or "put" not in legs[k]:
            return fail("bad_quote")
        s = 0.0
        for side in ("call", "put"):
            m, why = _mid(legs[k][side], spot, now, demo, cal)
            if m is None:
                return fail(why or "bad_quote")
            s += m
        vals.append(s)
    move = vals[0] if len(vals) == 1 else vals[0] + (vals[1] - vals[0]) * (spot - k1) / (k2 - k1)
    if not math.isfinite(move) or move <= 0:
        return fail("bad_quote")
    move = round(move, 2)
    out.update(move=move, spot=spot, upper=round(spot + move, 2), lower=round(spot - move, 2),
               expiry=exp.isoformat(), strikes=strikes, straddles=[round(v, 2) for v in vals],
               at=iso_z(chain.as_of or now))
    return out


def anchor_due(now: datetime) -> bool:
    """True from 10:00 ET on: the first valid straddle move from then on is the day's anchor."""
    return now.astimezone(NY).time() >= config.STRADDLE_ANCHOR_AT


def anchor_time() -> time:
    return config.STRADDLE_ANCHOR_AT
