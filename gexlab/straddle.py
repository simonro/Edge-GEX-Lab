"""The day's straddle move band for the live map, the Futures view and the thinkorswim export. Display only.

A live straddle shrinks toward zero by the close and its band slides with spot, so the map shows one band per
session: the first valid straddle move at or after 10:00 ET (engine/straddle_move.py), frozen with its spot and
time in data/levels/<TICKER>_<date>_straddle.json. Before 10:00 the live band shows instead, labeled as such.
After the anchor the live straddle stays visible as a number ("left"). The file lives beside the thinkorswim level
log, so the public edition (no recorder) anchors the same way. Nothing here writes to the recorder database.
"""
from __future__ import annotations

import json
import os
import threading
from datetime import date, datetime
from pathlib import Path

from gexlab import config
from gexlab.engine import straddle_move as SM
from gexlab.engine.calendar import TradingCalendar, iso_z, ny_today
from gexlab.models import Chain

_LOCK = threading.Lock()
_KEEP = ("move", "spot", "upper", "lower", "expiry", "strikes", "straddles", "feed")


def _path(ticker: str, d: date) -> Path:
    return config.ROOT / "data" / "levels" / f"{ticker.upper()}_{d.isoformat()}_straddle.json"


def load_anchor(ticker: str, d: date) -> dict | None:
    p = _path(ticker, d)
    try:
        a = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(a, dict) or not all(isinstance(a.get(k), (int, float)) for k in ("move", "spot", "upper", "lower")):
        return None
    if a["move"] <= 0 or not isinstance(a.get("anchored_at"), str):
        return None
    return a


def _save_anchor(ticker: str, d: date, a: dict) -> dict | None:
    """Write once per session; the first writer (request or process) wins. The file is written whole to a temp
    file, then hard-linked into place (atomic, and it fails if the anchor exists), so no reader ever sees a half
    file. None when the anchor cannot be stored or read back: the map then says pending, never a live band
    labelled as the day's anchor."""
    with _LOCK:
        cur = load_anchor(ticker, d)
        if cur is not None:
            return cur
        p = _path(ticker, d)
        tmp = p.with_name(f"{p.stem}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(a, sort_keys=True), encoding="utf-8")
            try:
                os.link(tmp, p)
            except FileExistsError:
                pass
        except OSError:
            return None
        finally:
            tmp.unlink(missing_ok=True)
        return load_anchor(ticker, d)


def payload(ticker: str, chain: Chain, cal: TradingCalendar | None, now: datetime, *, stale: bool = False) -> dict:
    """GET /api/map `straddle_move`. Never raises."""
    try:
        return _payload(ticker, chain, cal, now, stale)
    except Exception as ex:  # noqa: BLE001  (a display aid never takes the map down)
        return {"phase": "none", "band": None, "live": None, "reason": "error", "reason_text": str(ex)[:200]}


def _payload(ticker: str, chain: Chain, cal: TradingCalendar | None, now: datetime, stale: bool) -> dict:
    live = SM.compute(chain, cal, now, stale=stale)
    demo = config.is_demo()
    market_open = demo or (cal is not None and cal.market_open(now))
    d = ny_today(now)
    anchor = None
    if demo:
        if live["move"] is not None:
            anchor = {**{k: live[k] for k in _KEEP}, "anchored_at": iso_z(chain.as_of)}
    else:
        anchor = load_anchor(ticker, d)
        # The chain's own time decides, not the request's: a chain cached from 09:59 is not the 10:00 anchor.
        if anchor is None and live["move"] is not None and market_open and SM.anchor_due(chain.as_of):
            anchor = _save_anchor(ticker, d, {**{k: live[k] for k in _KEEP}, "anchored_at": iso_z(chain.as_of)})
    if anchor is not None:
        phase, band = "anchored", anchor
    elif market_open and not SM.anchor_due(chain.as_of) and live["move"] is not None:
        phase, band = "pre_anchor", {**{k: live[k] for k in _KEEP}, "anchored_at": None}
    elif market_open:
        phase, band = "pending", None
    else:
        phase, band = "none", None
    reason = live["reason"]
    return {"phase": phase, "band": band,
            "live": {"move": live["move"], "at": live["at"], "reason": reason},
            "reason": reason, "reason_text": SM.REASONS.get(reason) if reason else None,
            "demo": demo}
