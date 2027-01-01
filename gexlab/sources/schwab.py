"""Schwab option chains (optional source for the live map), built on schwabdev (https://github.com/tylerebowers/Schwabdev, MIT).

What it adds: real-time option chains (quotes, IV and open interest) for SPX, NDX, SPY, QQQ and any optionable stock,
for anyone with a Schwab brokerage account and a Schwab developer app. Without keys and a sign-in nothing changes:
the map keeps its Alpaca and Cboe sources.
The recorder and the studies never call this module.

Keys: SCHWAB_APP_KEY, SCHWAB_APP_SECRET and SCHWAB_CALLBACK_URL from the environment or this project's .env, else the
file named by SCHWAB_ENV_FILE (for example Edge Trader for Schwab's .env).

Sign-in file: keys from SCHWAB_ENV_FILE share that app's sign-in in ~/.schwabdev/tokens.db (schwabdev's default,
which Edge Trader uses), so one weekly sign-in serves both. Keys set in this project get a file of their own,
~/.schwabdev/edge-gex-lab.db: schwabdev keeps one sign-in per file, and a second Schwab app signing in to a shared file
would replace the first app's sign-in. SCHWAB_TOKENS_DB overrides the file: for own keys from the environment
or this .env, for shared keys from the environment or the shared .env (never mixed, see load_credentials).

Rules: REST only, never the streamer (Schwab allows one stream per user and a scanner may hold it). A server never
starts an interactive login: two hours before the 7-day sign-in runs out the source steps aside, and the Data sources
panel asks the user to sign in again. Any Schwab error makes the map fall back, with a cooldown that doubles while the
errors continue.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import threading
import time as _time
import urllib.parse
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dotenv import dotenv_values

from gexlab import config
from gexlab.engine.calendar import NY, UTC, TradingCalendar, ny_today, valuation_time
from gexlab.engine.gex import iv_ok
from gexlab.models import Chain, Contract, Spot, parse_occ
from gexlab.sources.base import SourceError

log = logging.getLogger("gexlab.schwab")

SIGN_IN_HINT = "Open Data sources and click Sign in to Schwab."
PROJECT_ENV = config.ROOT / ".env"
_STATE: dict = {"client": None, "client_key": None, "last_error": None, "last_ok": None}
# Failures and cooldowns per request kind ("SPX", "NDX", "SPX FUTURES"...), so one failing index never pushes the
# others off Schwab and a success on one never resets another's backoff.
_FAILS: dict[str, dict] = {}
_LOCK = threading.Lock()


class AuthRequired(SourceError):
    """The Schwab sign-in is missing, expired or about to expire."""


@dataclass
class SchwabCreds:
    key: str
    secret: str
    callback: str
    shared: bool = False              # the keys came from SCHWAB_ENV_FILE (another app's .env)
    tokens_db: str | None = None      # SCHWAB_TOKENS_DB from the environment, this .env or the shared .env

    def __repr__(self) -> str:          # never leak keys through a repr or a log line
        return f"SchwabCreds(callback={self.callback!r}, shared={self.shared}, key=<hidden>)"


# ---------------------------------------------------------------- keys and sign-in state

def installed() -> bool:
    try:
        import schwabdev  # noqa: F401
    except ImportError:
        return False
    return True


def load_credentials() -> SchwabCreds | None:
    """Own keys (environment, then this project's .env) or, when neither sets a key, the shared app's .env
    (SCHWAB_ENV_FILE). Never a mix: own keys never take the shared app's callback or sign-in file (they would sign
    this app into the other app's file), and shared keys take the shared app's callback and sign-in file, not the
    one this project's .env was copied with (an unregistered callback makes every sign-in fail)."""
    want = ("SCHWAB_APP_KEY", "SCHWAB_APP_SECRET", "SCHWAB_CALLBACK_URL", "SCHWAB_TOKENS_DB")
    env = {k: (os.getenv(k) or "").strip() for k in want}
    own = dotenv_values(PROJECT_ENV) if PROJECT_ENV.is_file() else {}   # read into a dict; never into os.environ
    own = {k: str(own.get(k) or "").strip() for k in (*want, "SCHWAB_ENV_FILE")}
    if env["SCHWAB_APP_KEY"] or own["SCHWAB_APP_KEY"]:
        vals = {k: env[k] or own[k] for k in want}
        shared = False
    else:
        shared_path = os.getenv("SCHWAB_ENV_FILE") or own["SCHWAB_ENV_FILE"]
        if not (shared_path and Path(os.path.expanduser(shared_path)).is_file()):
            return None
        other = dotenv_values(os.path.expanduser(shared_path))
        other = {k: str(other.get(k) or "").strip() for k in want}
        vals = {"SCHWAB_APP_KEY": other["SCHWAB_APP_KEY"], "SCHWAB_APP_SECRET": other["SCHWAB_APP_SECRET"],
                "SCHWAB_CALLBACK_URL": env["SCHWAB_CALLBACK_URL"] or other["SCHWAB_CALLBACK_URL"],
                "SCHWAB_TOKENS_DB": env["SCHWAB_TOKENS_DB"] or other["SCHWAB_TOKENS_DB"]}
        shared = True
    if not (vals["SCHWAB_APP_KEY"] and vals["SCHWAB_APP_SECRET"]):
        return None
    return SchwabCreds(vals["SCHWAB_APP_KEY"], vals["SCHWAB_APP_SECRET"],
                       vals["SCHWAB_CALLBACK_URL"] or "https://127.0.0.1", shared=shared,
                       tokens_db=vals["SCHWAB_TOKENS_DB"] or None)


def tokens_path(creds: SchwabCreds | None = None) -> Path:
    creds = creds if creds is not None else load_credentials()
    if creds is not None and creds.tokens_db:
        p = creds.tokens_db
    elif creds is not None and creds.shared:
        p = config.SCHWAB_SHARED_TOKENS_DB
    else:
        p = config.SCHWAB_OWN_TOKENS_DB
    return Path(os.path.expanduser(p))


def hours_left(db: Path | None = None, now: datetime | None = None) -> float | None:
    """Hours until the 7-day sign-in runs out, from the issue time schwabdev stores. None when never signed in."""
    db = db or tokens_path()
    if not db.is_file():
        return None
    try:
        con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, timeout=5)
        try:
            row = con.execute("select refresh_token_issued from schwabdev").fetchone()
        finally:
            con.close()
    except sqlite3.Error:
        return None
    if not row or not row[0]:
        return None
    try:
        issued = datetime.fromisoformat(str(row[0]))
    except ValueError:
        return None
    if issued.tzinfo is None:
        issued = issued.replace(tzinfo=timezone.utc)
    now = now or datetime.now(timezone.utc)
    return config.SCHWAB_REFRESH_TOKEN_DAYS * 24 - (now - issued).total_seconds() / 3600


def status(now: datetime | None = None) -> dict:
    """State for the Data sources panel. Never calls Schwab."""
    tickers = ["SPX", "NDX", "SPY", "QQQ", "stocks"] if config.SCHWAB_ALL else sorted(config.SCHWAB_TICKERS)
    base = {"id": "schwab", "name": "Schwab", "tickers": tickers, "hours_left": None,
            "last_error": _STATE["last_error"], "last_ok": _STATE["last_ok"]}
    if config.SCHWAB_DISABLED:
        return {**base, "state": "off", "detail": "Turned off (GEXLAB_SCHWAB=0)."}
    if not installed():
        return {**base, "state": "not_installed", "detail": "The schwabdev package is missing: run setup again."}
    creds = load_credentials()
    if creds is None:
        return {**base, "state": "no_keys",
                "detail": "Optional. Add SCHWAB_APP_KEY and SCHWAB_APP_SECRET to .env to unlock real-time option "
                          "chains (SPX, NDX, SPY, QQQ and stocks)."}
    left = hours_left(tokens_path(creds), now=now)
    if left is None or left < config.SCHWAB_SAFETY_HOURS:
        return {**base, "hours_left": None if left is None else round(max(left, 0.0), 1), "state": "signed_out",
                "detail": "Signed out: Schwab asks for a browser sign-in every 7 days."}
    state = "expiring" if left < config.SCHWAB_WARN_HOURS else "connected"
    # Only the pinned tickers and the Futures view mark the whole source as failing: one typed stock Schwab cannot
    # serve says so on its own map, not on the Data sources badge.
    watched = {*config.PINNED_TICKERS, *(f"{t} FUTURES" for t in config.INDEX_TICKERS)}
    failing = [f"{s}: {str(last_error(s) or 'failed').rstrip('.')}" for s in sorted(dict(_FAILS))
               if s in watched and cooling_down(s)]
    if failing:
        state = "error"
    return {**base, "hours_left": round(left, 1), "state": state,
            "detail": f"{'; '.join(failing)}. Using the fallback source there for now." if state == "error" else
            f"Signed in, {_days_text(left)} left before Schwab asks for a new sign-in."}


def _days_text(hours: float) -> str:
    if hours >= 48:
        return f"{int(hours // 24)} days"
    return f"{int(hours)} hours"


def connected() -> bool:
    """True when Schwab is set up and signed in with time left. A recent failure is per ticker: cooling_down(t)."""
    return status()["state"] in ("connected", "expiring", "error")


def cooldown_s(scope: str) -> float:
    n = max((_FAILS.get(scope.upper()) or {}).get("fails", 0), 1)
    return min(config.SCHWAB_FAIL_COOLDOWN_S * 2 ** (n - 1), config.SCHWAB_FAIL_COOLDOWN_MAX_S)


def cooling_down(scope: str | None = None, now: float | None = None) -> bool:
    """Is this ticker (or, with no scope, any of them) inside its cooldown after a failure?"""
    now = _time.time() if now is None else now
    fails = dict(_FAILS)                    # one snapshot: a success on another thread may drop a scope meanwhile
    scopes = [scope.upper()] if scope else list(fails)
    return any((st := fails.get(s)) and st["failed_at"] and now - st["failed_at"] < cooldown_s(s) for s in scopes)


def last_error(scope: str) -> str | None:
    return (_FAILS.get(scope.upper()) or {}).get("last_error")


def _fail(scope: str, msg: str) -> None:
    st = _FAILS.setdefault(scope.upper(), {"failed_at": 0.0, "fails": 0, "last_error": None})
    st["failed_at"], st["last_error"] = _time.time(), msg
    st["fails"] += 1
    _STATE["last_error"] = f"{scope.upper()}: {msg}"


def _ok(scope: str, as_of: datetime) -> None:
    _FAILS.pop(scope.upper(), None)
    _STATE["last_ok"] = as_of.isoformat()
    if not cooling_down():
        _STATE["last_error"] = None


# ---------------------------------------------------------------- client

def _no_prompt(*_a, **_k):
    raise AuthRequired(f"Schwab needs a new sign-in. {SIGN_IN_HINT}")


def _client(creds: SchwabCreds):
    """One schwabdev client per process, rebuilt when the keys change. Retries off: a failed call falls back."""
    db = tokens_path(creds)
    left = hours_left(db)
    if left is None or left < config.SCHWAB_SAFETY_HOURS:
        raise AuthRequired(f"Schwab sign-in expired or missing. {SIGN_IN_HINT}")
    key = (creds.key, creds.callback, str(db))
    with _LOCK:
        if _STATE["client"] is not None and _STATE["client_key"] == key:
            return _STATE["client"]
        import schwabdev
        from requests.adapters import HTTPAdapter
        from urllib3.util.retry import Retry
        c = schwabdev.Client(app_key=creds.key, app_secret=creds.secret, callback_url=creds.callback,
                             tokens_db=str(db), timeout=config.SCHWAB_TIMEOUT_S,
                             call_on_auth=_no_prompt, open_browser_for_auth=False)
        c._session.mount("https://", HTTPAdapter(max_retries=Retry(total=0, raise_on_status=False)))
        _STATE["client"], _STATE["client_key"] = c, key
        return c


def _drop_client() -> None:
    with _LOCK:
        _STATE["client"] = _STATE["client_key"] = None


def reset_client() -> None:
    _drop_client()
    _FAILS.clear()
    _STATE["last_error"] = None


def market_symbol(ticker: str) -> str:
    """Schwab spells indexes with a $ ($SPX, $NDX); a bare SPX returns 400 on /chains. Class shares take a slash:
    BRK.B is BRK/B there (BRK.B answers 400, checked 2026-12-21)."""
    t = ticker.upper()
    return f"${t}" if t in config.INDEX_TICKERS else t.replace(".", "/")


def _retry_after_seconds(header_val: str | None, default: float = 2.0, cap: float = 5.0) -> float:
    """Parse Retry-After (integer seconds or HTTP-date) and clamp so a huge value cannot stall the map."""
    if not header_val:
        return default
    val = header_val.strip()
    try:
        secs = float(val)
    except ValueError:
        try:
            from email.utils import parsedate_to_datetime
            dt = parsedate_to_datetime(val)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            secs = (dt - datetime.now(timezone.utc)).total_seconds()
        except Exception:
            return default
    return min(max(secs, 0.0), cap)

def _chunk_incomplete(chunk: dict) -> bool:
    calls = chunk.get("callExpDateMap") or {}
    puts = chunk.get("putExpDateMap") or {}
    return chunk.get("status") != "SUCCESS" or (not calls and not puts)

def fetch_raw(ticker: str, as_of: datetime, dates: tuple | None = None) -> bytes:
    """The chain from Schwab: single call on default 0-7d windows, chunked + paced on wide windows."""
    creds = load_credentials()
    if creds is None:
        raise AuthRequired("Schwab keys are not set")
    client = _client(creds)
    today = ny_today(as_of)
    lo, hi = dates or (today, today + timedelta(days=config.WINDOW_DAYS))
    sym = market_symbol(ticker)
    wide_window = (hi - lo).days > 7

    step = timedelta(days=60 if sym.startswith("$") else 90)
    merged_data = None
    cur_lo = lo
    requests_count = 0
    bad_statuses: list[str] = []
    empty_chunks = 0

    while cur_lo <= hi:
        if requests_count > 0:
            _time.sleep(0.35)

        cur_hi = min(cur_lo + step, hi)
        kwargs = dict(
            contractType="ALL",
            includeUnderlyingQuote=True,
            fromDate=cur_lo.isoformat(),
            toDate=cur_hi.isoformat(),
        )
        if wide_window:
            kwargs["strikeCount"] = 100

        r = client.option_chains(sym, **kwargs)
        requests_count += 1
        if r.status_code == 429:
            _time.sleep(_retry_after_seconds(r.headers.get("Retry-After")))
            r = client.option_chains(sym, **kwargs)
            requests_count += 1

        if r.status_code == 401:
            _drop_client()
            raise AuthRequired(f"Schwab rejected the sign-in (401). {SIGN_IN_HINT}", status=401)
        if r.status_code != 200:
            raise SourceError(f"Schwab answered {r.status_code}", status=r.status_code)

        chunk = json.loads(r.content)
        if wide_window and merged_data is not None and _chunk_incomplete(chunk):
            _time.sleep(0.35)
            r2 = client.option_chains(sym, **kwargs)
            requests_count += 1
            if r2.status_code == 200:
                chunk = json.loads(r2.content)

        calls = chunk.get("callExpDateMap") or {}
        puts = chunk.get("putExpDateMap") or {}
        if merged_data is None:
            merged_data = chunk
        else:
            status = chunk.get("status")
            if status != "SUCCESS":
                bad_statuses.append(str(status))
            elif not calls and not puts:
                empty_chunks += 1
            merged_data.setdefault("callExpDateMap", {}).update(calls)
            merged_data.setdefault("putExpDateMap", {}).update(puts)

        cur_lo = cur_hi + timedelta(days=1)

    if merged_data is not None and (wide_window or bad_statuses or empty_chunks):
        merged_data["_gexlab_meta"] = {
            "strike_capped": wide_window,
            "bad_statuses": bad_statuses,
            "empty_chunks": empty_chunks,
            "requests": requests_count,
        }

    return json.dumps(merged_data).encode("utf-8")


def _creds_or_raise() -> SchwabCreds:
    creds = load_credentials()
    if creds is None:
        raise AuthRequired("Schwab keys are not set")
    return creds


def minute_bars(ticker: str, day) -> list[dict]:
    """Today's 1 minute candles (regular session) from Schwab price history: [{t (UTC datetime), o, h, l, c}].
    Indexes use their $ symbol. Raises SourceError or AuthRequired like the chain call."""
    creds = load_credentials()
    if creds is None:
        raise AuthRequired("Schwab keys are not set")
    client = _client(creds)
    start = datetime.combine(day, datetime.min.time(), tzinfo=NY)
    r = client.price_history(market_symbol(ticker), periodType="day", frequencyType="minute", frequency=1,
                             startDate=start, endDate=start + timedelta(days=1), needExtendedHoursData=False)
    if r.status_code == 401:
        _drop_client()
        raise AuthRequired(f"Schwab rejected the sign-in (401). {SIGN_IN_HINT}", status=401)
    if r.status_code != 200:
        raise SourceError(f"Schwab price history answered {r.status_code}", status=r.status_code)
    try:
        rows = (r.json() or {}).get("candles") or []
    except ValueError:
        raise SourceError("Schwab price history returned something other than JSON") from None
    out = []
    for b in rows:
        t = _ms(b.get("datetime"))
        vals = [_num(b.get(k)) for k in ("open", "high", "low", "close")]
        if t is None or any(v is None or v <= 0 for v in vals):
            continue
        out.append({"t": t, "o": vals[0], "h": vals[1], "l": vals[2], "c": vals[3]})
    return out


# ---------------------------------------------------------------- parsing

def _ms(v) -> datetime | None:
    try:
        v = int(v or 0)
    except (TypeError, ValueError):
        return None
    return datetime.fromtimestamp(v / 1000, UTC) if v > 0 else None


def _num(v) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if f != f or f <= -999 else f


def _vol(v) -> int | None:
    """Schwab's totalVolume: today's traded contracts (0 before the first trade)."""
    n = _num(v)
    return int(n) if n is not None and n >= 0 else None


def _settlement(ticker: str, root: str, raw: str | None) -> str | None:
    """AM or PM. Index roots follow the spec table (SPX and NDX monthlies AM, SPXW and NDXP PM); Schwab's own
    settlementType (A or P) is used only for roots outside it. ETFs and stocks settle at the close (PM)."""
    roots = config.CBOE_ROOTS.get(ticker)
    if roots is not None:
        return roots.get(root)
    if root != ticker.replace(".", "").replace("/", ""):   # BRK.B's options trade under the root BRKB
        return None                              # adjusted or non-standard roots are skipped
    return "AM" if raw == "A" else "PM"


def parse_chain(ticker: str, body: bytes, as_of: datetime, cal: TradingCalendar | None,
                close_price: float | None = None) -> Chain:
    """close_price: the regular-session close of an ETF or stock while the market is closed (fetch_chain reads it from
    the minute bars). Schwab's last there can be an after-hours print, which the closed-market spot rule excludes."""
    from gexlab.sources.cboe import _fmt_day, _solve_from_mid, infer_oi_date

    ticker = ticker.upper()
    try:
        j = json.loads(body)
    except ValueError:
        raise SourceError("Schwab returned something other than JSON") from None
    if j.get("status") != "SUCCESS":
        raise SourceError(f"Schwab chain status {j.get('status')!r}")
    u = j.get("underlying") or {}
    price = _num(u.get("last")) or _num(j.get("underlyingPrice")) or _num(u.get("mark"))
    if not price or price <= 0:
        raise SourceError("Schwab chain has no underlying price")
    spot_ts = max([t for t in (_ms(u.get("tradeTime")), _ms(u.get("quoteTime"))) if t is not None], default=None)
    t_ref = valuation_time(cal, as_of)
    spot = Spot(price, spot_ts or as_of, "schwab", basis="last_trade")
    if cal is not None and not cal.market_open(as_of):
        try:
            close = cal.last_close(as_of)
        except ValueError:
            close = None
        if ticker in config.INDEX_TICKERS:
            if close is not None:
                spot = Spot(price, close, "schwab", basis="regular_close")   # indexes have no extended hours
        elif close is not None and close_price is not None and close_price > 0:
            price = close_price                  # never an after-hours print (the Alpaca path's rule too)
            spot = Spot(price, close, "schwab", basis="regular_close")
        else:
            raise SourceError(f"No regular-session close for {ticker} from Schwab while the market is closed")
    today = ny_today(as_of)
    last = today + timedelta(days=config.WINDOW_DAYS)
    lo, hi = price * (1 - config.FETCH_STRIKE_BAND), price * (1 + config.FETCH_STRIKE_BAND)
    oi_date = infer_oi_date(cal, None, as_of)
    contracts: list[Contract] = []
    newest: datetime | None = None
    for side in ("callExpDateMap", "putExpDateMap"):
        for strikes in (j.get(side) or {}).values():
            for rows in strikes.values():
                for o in rows:
                    if o.get("nonStandard") or o.get("mini"):
                        continue
                    sym = str(o.get("symbol") or "").replace(" ", "")
                    try:
                        occ = parse_occ(sym)
                    except ValueError:
                        continue
                    settle = _settlement(ticker, occ.root, o.get("settlementType"))
                    if settle is None or not (today <= occ.expiry <= last) or not (lo <= occ.strike <= hi):
                        continue
                    qts = _ms(o.get("quoteTimeInLong"))
                    if qts is not None and (newest is None or qts > newest):
                        newest = qts
                    oi = o.get("openInterest")
                    c = Contract(symbol=sym, root=occ.root, expiry=occ.expiry, settlement=settle, strike=occ.strike,
                                 type=occ.type, multiplier=int(_num(o.get("multiplier")) or 100),
                                 oi=int(oi) if oi is not None else None, oi_date=oi_date,
                                 oi_basis="reported" if oi is not None else None, oi_source="schwab",
                                 bid=_num(o.get("bid")), ask=_num(o.get("ask")), quote_ts=qts,
                                 volume=_vol(o.get("totalVolume")))
                    # Same IV policy as the OPRA path: solve from the mid; Schwab's own IV only when the mid is not
                    # usable (it reports volatility x 100, and -999 when it has none).
                    _solve_from_mid(c, price, t_ref, cal)
                    if c.iv is None:
                        v = _num(o.get("volatility"))
                        if v is not None and iv_ok(v / 100.0):
                            c.iv, c.iv_source, c.invalid_reason = v / 100.0, "schwab", None
                    c.iv_own, c.iv_own_source = c.iv, c.iv_source
                    c.iv_ts = qts if c.iv is not None else None
                    contracts.append(c)
    if not contracts:
        raise SourceError(f"Schwab returned no {ticker} contracts in the 0 to {config.WINDOW_DAYS} day window")
    meta = j.get("_gexlab_meta") or {}
    warnings: list[str] = []
    if meta.get("strike_capped"):
        warnings.append("Wide window: Schwab requests are capped at 100 strikes near the money per chunk, "
                        "so far out-of-the-money strikes may be omitted.")
    bad_statuses = meta.get("bad_statuses") or []
    if bad_statuses:
        shown = ", ".join(dict.fromkeys(bad_statuses))
        warnings.append(f"Wide window: one or more Schwab date chunks returned status {shown}, "
                        "so some expirations may be missing.")
    if meta.get("empty_chunks"):
        warnings.append("Wide window: one or more Schwab date chunks returned empty, "
                        "so later expirations may be missing.")
    n_oi = sum(1 for c in contracts if c.oi is not None)
    return Chain(ticker=ticker, as_of=as_of, spot=spot, feed="schwab", contracts=contracts, oi_date=oi_date,
                 source_ts=newest, complete=not warnings,
                 raw_hash=hashlib.sha256(len(body).to_bytes(8, "big") + body).hexdigest(), warnings=warnings,
                 requests=int(meta.get("requests") or 1),
                 valuation_ts=t_ref, oi_source="schwab",
                 oi_info={"source": "schwab", "basis": "inferred",
                          "label": f"OI: Schwab ({_fmt_day(oi_date)}, prior session)", "oi_date": oi_date,
                          "alpaca_oi_date": None, "fallback_reason": None, "matched": n_oi,
                          "total": len(contracts), "differ_frac": None, "payload_ts": as_of.isoformat()})


_CLOSES: dict[tuple[str, str], float] = {}


def quote_close(ticker: str, day) -> float | None:
    """Schwab's regularMarketLastPrice when its trade time falls on `day`: the official regular-session close. Checked
    2026-12-21 after hours against Alpaca's daily bars (the closing auction): SPY 731.48, QQQ 677.99, TSLA 391.54,
    AAPL 342.01, NVDA 141.44 and BRK/B 577.74, all equal, while Schwab's lastPrice held after-hours prints."""
    client = _client(_creds_or_raise())
    sym = market_symbol(ticker)
    r = client.quotes(sym, fields="regular")
    if r.status_code == 401:
        _drop_client()
        raise AuthRequired(f"Schwab rejected the sign-in (401). {SIGN_IN_HINT}", status=401)
    if r.status_code != 200:
        raise SourceError(f"Schwab quotes answered {r.status_code}", status=r.status_code)
    try:
        reg = ((r.json() or {}).get(sym) or {}).get("regular") or {}
    except ValueError:
        raise SourceError("Schwab quotes returned something other than JSON") from None
    px, t = _num(reg.get("regularMarketLastPrice")), _ms(reg.get("regularMarketTradeTime"))
    if px and px > 0 and t is not None and t.astimezone(NY).date() == day:
        return px
    return None


def daily_close(ticker: str, day) -> float | None:
    """Schwab's daily candle close for `day` (regular session). The second choice after quote_close: on 2026-12-21 it
    matched the closing auction for SPY, TSLA and AAPL but read NVDA at 141.4681 against an official 141.44.
    None when Schwab has no candle for that day yet."""
    client = _client(_creds_or_raise())
    start = datetime.combine(day, datetime.min.time(), tzinfo=NY)
    r = client.price_history(market_symbol(ticker), periodType="month", frequencyType="daily", frequency=1,
                             startDate=start - timedelta(days=5), endDate=start + timedelta(days=1),
                             needExtendedHoursData=False)
    if r.status_code == 401:
        _drop_client()
        raise AuthRequired(f"Schwab rejected the sign-in (401). {SIGN_IN_HINT}", status=401)
    if r.status_code != 200:
        raise SourceError(f"Schwab price history answered {r.status_code}", status=r.status_code)
    try:
        rows = (r.json() or {}).get("candles") or []
    except ValueError:
        raise SourceError("Schwab price history returned something other than JSON") from None
    for b in reversed(rows):
        t, c = _ms(b.get("datetime")), _num(b.get("close"))
        if t is not None and t.astimezone(NY).date() == day:
            return c if c and c > 0 else None
    return None


def regular_close(ticker: str, as_of: datetime, cal: TradingCalendar | None) -> float | None:
    """The last regular-session close of an ETF or stock while the market is closed, never an after-hours print. Same
    rule as the Alpaca path: the official close (Schwab's regular-market last price) first, then the daily candle, then
    the close of the last one minute candle before the bell. Cached per ticker and session only once REGULAR_CLOSE_SETTLE_S has passed since the
    bell, so a read just after 4 PM (before the auction prints) is never kept for the night.
    None for indexes (no extended hours), during the session, or with no calendar."""
    ticker = ticker.upper()
    if ticker in config.INDEX_TICKERS or cal is None or cal.market_open(as_of):
        return None
    try:
        close = cal.last_close(as_of)
    except ValueError:
        return None
    day = close.astimezone(NY).date()
    key = (ticker, day.isoformat())
    if key in _CLOSES:
        return _CLOSES[key]
    px = quote_close(ticker, day)
    if px is None:
        px = daily_close(ticker, day)
    if px is None:
        bars = [b for b in minute_bars(ticker, day) if b["t"] + timedelta(minutes=1) <= close]
        px = float(bars[-1]["c"]) if bars else None
    if px is not None and (as_of - close).total_seconds() >= config.REGULAR_CLOSE_SETTLE_S:
        _CLOSES[key] = px
        if len(_CLOSES) > 512:
            _CLOSES.pop(next(iter(_CLOSES)))
    return px


def fetch_chain(ticker: str, as_of: datetime, cal: TradingCalendar | None) -> Chain:
    """One request for the whole 0 to 7 day window. Any failure (Schwab, schwabdev, a locked sign-in file) becomes a
    SourceError and starts a cooldown, so the map falls back instead of failing."""
    if cooling_down(ticker):
        raise SourceError(last_error(ticker) or "Schwab is cooling down after a failure")
    try:
        close_px = regular_close(ticker, as_of, cal)
        ch = parse_chain(ticker, fetch_raw(ticker, as_of), as_of, cal, close_price=close_px)
    except SourceError as e:
        _fail(ticker, str(e))
        raise
    except Exception as e:  # noqa: BLE001
        msg = f"Schwab request failed ({type(e).__name__})"     # the type only: never echo a URL or a token
        _fail(ticker, msg)
        raise SourceError(msg) from None
    _ok(ticker, as_of)
    return ch


def quarterly_quotes(index: str, expiry, lo: float, hi: float, as_of: datetime,
                     cal: TradingCalendar | None) -> tuple[Spot, dict]:
    """For the Futures view: the live index level and bid/ask of the options expiring on or the day before the
    futures' quarterly expiry, strikes lo to hi, in Alpaca's snapshot shape ({symbol: {"latestQuote": {"bp", "ap"}}})
    so futures.alpaca_payload reads them unchanged. One request; a failure cools down this Futures view only."""
    scope = f"{index} futures"
    if cooling_down(scope):
        raise SourceError(last_error(scope) or "Schwab is cooling down after a failure")
    try:
        body = fetch_raw(index, as_of, (expiry - timedelta(days=1), expiry))
        j = json.loads(body)
        if j.get("status") != "SUCCESS":
            raise SourceError(f"Schwab chain status {j.get('status')!r}")
        u = j.get("underlying") or {}
        price = _num(u.get("last")) or _num(j.get("underlyingPrice")) or _num(u.get("mark"))
        if not price:
            raise SourceError("Schwab chain has no underlying price")
        ts = max([t for t in (_ms(u.get("tradeTime")), _ms(u.get("quoteTime"))) if t is not None], default=None)
        spot = Spot(price, ts or as_of, "schwab", basis="last_trade")
        if cal is not None and not cal.market_open(as_of):
            try:
                spot = Spot(price, cal.last_close(as_of), "schwab", basis="regular_close")
            except ValueError:
                pass
        snaps = {}
        for side in ("callExpDateMap", "putExpDateMap"):
            for strikes in (j.get(side) or {}).values():
                for rows in strikes.values():
                    for o in rows:
                        sym = str(o.get("symbol") or "").replace(" ", "")
                        k, bid, ask = _num(o.get("strikePrice")), _num(o.get("bid")), _num(o.get("ask"))
                        if k is None or not (lo <= k <= hi) or bid is None or ask is None:
                            continue
                        snaps[sym] = {"latestQuote": {"bp": bid, "ap": ask}}
    except SourceError as e:
        _fail(scope, str(e))
        raise
    except Exception as e:  # noqa: BLE001
        msg = f"Schwab request failed ({type(e).__name__})"
        _fail(scope, msg)
        raise SourceError(msg) from None
    _ok(scope, as_of)
    return spot, snaps


# ---------------------------------------------------------------- browser sign-in (the Data sources panel)

def login_url() -> str:
    creds = load_credentials()
    if creds is None:
        raise SourceError("Add SCHWAB_APP_KEY and SCHWAB_APP_SECRET to .env first", status=400)
    q = urllib.parse.urlencode({"client_id": creds.key, "redirect_uri": creds.callback})
    return f"{config.SCHWAB_AUTHORIZE_URL}?{q}"


def complete_login(pasted: str) -> dict:
    """Exchange the address Schwab sent the browser to (callback URL with ?code=) for a fresh 7-day sign-in.
    Schwab's code expires about 30 s after the redirect, so the panel asks for the paste right away."""
    creds = load_credentials()
    if creds is None:
        raise SourceError("Add SCHWAB_APP_KEY and SCHWAB_APP_SECRET to .env first", status=400)
    pasted = (pasted or "").strip()
    parsed = urllib.parse.urlparse(pasted)
    code = urllib.parse.parse_qs(parsed.query).get("code", [None])[0]
    if not code or not pasted.lower().startswith(creds.callback.rstrip("/").lower()):
        raise SourceError("Paste the whole address from the page Schwab sent you to (it starts with "
                          f"{creds.callback} and contains code=)", status=400)
    if not installed():
        raise SourceError("The schwabdev package is missing: run setup again", status=500)
    import schwabdev

    used = {"n": 0}

    def _once(_auth_url):
        used["n"] += 1
        return pasted if used["n"] == 1 else None

    db = tokens_path(creds)
    before = hours_left(db)
    _drop_client()
    try:
        db.parent.mkdir(parents=True, exist_ok=True)
        c = schwabdev.Client(app_key=creds.key, app_secret=creds.secret, callback_url=creds.callback,
                             tokens_db=str(db), timeout=config.SCHWAB_TIMEOUT_S, call_on_auth=_once,
                             open_browser_for_auth=False)
        if used["n"] == 0:                       # a valid sign-in existed, so the client did not ask: renew it now
            c.tokens.update_tokens(force_refresh_token=True)
    except ValueError as e:                      # schwabdev checks the keys and the callback (https, no trailing /)
        raise SourceError(f"Schwab settings rejected: {e}", status=400) from None
    except sqlite3.Error:
        raise SourceError("The Schwab sign-in file is busy (another Schwab app may be renewing it). Wait a few "
                          "seconds and sign in again", status=409) from None
    except Exception as e:  # noqa: BLE001
        raise SourceError(f"Schwab sign-in failed ({type(e).__name__})", status=502) from None
    after = hours_left(db)
    if after is None or (before is not None and after <= before + 0.01):
        raise SourceError("Schwab did not accept the sign-in. Check that the app is Ready For Use, then paste the "
                          "address within 30 seconds of approving. If another Schwab app was renewing its sign-in "
                          "at the same moment, just try again", status=400)
    reset_client()
    return status()
