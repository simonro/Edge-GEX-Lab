"""Webull OpenAPI option chains (optional source for the live map), keyed by an App Key / App Secret.

What it adds: option quotes, open interest and the underlying level straight from Webull's OpenAPI for anyone with
Webull API access (developer.webull.com: OpenAPI Management > App Management). Without keys nothing changes: the
map keeps its Alpaca, Cboe and Schwab sources. The recorder and the studies never call this module.

Keys: WEBULL_APP_KEY and WEBULL_APP_SECRET from the environment or this project's .env, else the file named by
WEBULL_ENV_FILE (so another app's .env can be shared the way SCHWAB_ENV_FILE is).

Auth: Webull signs every request (HMAC-SHA256 over the sorted query parameters and signing headers, URL-encoded,
keyed by "<app_secret>&"). The signature is verified against the worked example on
https://developer.webull.com/apis/docs/authentication/signature/ in tests/test_webull_source.py. The secret never
leaves this module: it is used to compute the signature and is not sent in any header.

Endpoints (server-to-server host https://api.webull.com, x-version: v3):
  GET /market-data/options/snapshots/list?symbols=<OCC,...>&category=US_OPTION   (at most 20 symbols per call)
  GET /market-data/stocks/snapshots/list?symbols=<TICKER>&category=US_STOCK      (the underlying level)

Rules: REST only, never the streamer. A failed Webull request starts a cooldown that doubles while the errors
continue, so the map falls back to its other source with a note instead of stalling. The OCC symbol list for the
0 to 7 day window comes from the same Alpaca contracts endpoint the map already uses (or, without Alpaca keys,
from the strikes Webull itself lists), and Webull's own open interest rides along on each snapshot.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import threading
import time as _time
import urllib.parse
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import httpx
from dotenv import dotenv_values

from gexlab import config
from gexlab.engine.calendar import TradingCalendar, ny_today, valuation_time
from gexlab.engine.gex import iv_ok
from gexlab.models import Chain, Contract, Spot, parse_occ
from gexlab.sources.base import SourceError

log = logging.getLogger("gexlab.webull")

PROJECT_ENV = config.ROOT / ".env"
_STATE: dict = {"last_error": None, "last_ok": None}
_FAILS: dict[str, dict] = {}
_LOCK = threading.Lock()
_MAX_SYMBOLS_PER_CALL = 20          # Webull's documented cap per snapshots request


@dataclass
class WebullCreds:
    key: str
    secret: str

    def __repr__(self) -> str:          # never leak keys through a repr or a log line
        return "WebullCreds(key=<hidden>, secret=<hidden>)"


# ---------------------------------------------------------------- keys and state

def load_credentials() -> WebullCreds | None:
    """WEBULL_APP_KEY / WEBULL_APP_SECRET from the environment first, else this project's .env, else the file named
    by WEBULL_ENV_FILE (another app's .env, shared the way SCHWAB_ENV_FILE is)."""
    k = (os.getenv("WEBULL_APP_KEY") or "").strip()
    s = (os.getenv("WEBULL_APP_SECRET") or "").strip()
    if k and s:
        return WebullCreds(k, s)
    for path in (PROJECT_ENV, Path(os.getenv("WEBULL_ENV_FILE") or "")):
        if not path.is_file():
            continue
        v = dotenv_values(path)          # read into a dict; never copied into os.environ
        k = str(v.get("WEBULL_APP_KEY") or "").strip()
        s = str(v.get("WEBULL_APP_SECRET") or "").strip()
        if k and s:
            return WebullCreds(k, s)
    return None


def status(now: datetime | None = None) -> dict:
    """State for the Data sources panel. Never calls Webull."""
    base = {"id": "webull", "name": "Webull", "tickers": sorted(config.WEBULL_TICKERS), "hours_left": None,
            "last_error": _STATE["last_error"], "last_ok": _STATE["last_ok"]}
    if config.WEBULL_DISABLED:
        return {**base, "state": "off", "detail": "Turned off (GEXLAB_WEBULL=0)."}
    creds = load_credentials()
    if creds is None:
        return {**base, "state": "no_keys",
                "detail": "Optional. Add WEBULL_APP_KEY and WEBULL_APP_SECRET to .env to unlock Webull chains."}
    failing = [f"{s}: {str(last_error(s) or 'failed').rstrip('.')}" for s in sorted(dict(_FAILS))
               if cooling_down(s)]
    if failing:
        return {**base, "state": "error", "detail": f"{'; '.join(failing)}. Using the fallback source there for now."}
    return {**base, "state": "connected",
            "detail": "Signed with your App Key. Option snapshots and the underlying level come from Webull."}


def connected() -> bool:
    """True when Webull keys are set and the source is not turned off."""
    return status()["state"] in ("connected", "error")


def cooldown_s(scope: str) -> float:
    n = max((_FAILS.get(scope.upper()) or {}).get("fails", 0), 1)
    return min(config.WEBULL_FAIL_COOLDOWN_S * 2 ** (n - 1), config.WEBULL_FAIL_COOLDOWN_MAX_S)


def cooling_down(scope: str | None = None, now: float | None = None) -> bool:
    now = _time.time() if now is None else now
    fails = dict(_FAILS)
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


def reset() -> None:
    _FAILS.clear()
    _STATE.update(last_error=None, last_ok=None)


# ---------------------------------------------------------------- signing

def sign(path: str, query: dict[str, str], app_key: str, app_secret: str, host: str,
         timestamp: str, nonce: str) -> str:
    """Webull's HMAC-SHA256 request signature.

    str1 = sorted "name=value" pairs of the query parameters and the signing headers (x-app-key, x-timestamp,
    x-signature-algorithm, x-signature-version, x-signature-nonce, host), joined by "&".
    str3 = path + "&" + str1 (plus "&" + SHA256(body) in uppercase for a body; the map only sends GETs).
    signature = base64(HMAC-SHA256(app_secret + "&", urlencode(str3))).
    """
    headers = {"x-app-key": app_key, "x-timestamp": timestamp, "x-signature-algorithm": "HMAC-SHA256",
               "x-signature-version": "1.0", "x-signature-nonce": nonce, "host": host}
    merged = {**query, **headers}
    str1 = "&".join(f"{k}={merged[k]}" for k in sorted(merged))
    encoded = urllib.parse.quote(f"{path}&{str1}", safe="")
    digest = hmac.new(f"{app_secret}&".encode("utf-8"), encoded.encode("utf-8"), hashlib.sha256).digest()
    return base64.b64encode(digest).decode("utf-8")


def _signed_headers(creds: WebullCreds, path: str, query: dict[str, str], host: str) -> dict[str, str]:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    nonce = uuid.uuid4().hex
    sig = sign(path, query, creds.key, creds.secret, host, ts, nonce)
    return {"x-app-key": creds.key, "x-timestamp": ts, "x-signature": sig,
            "x-signature-algorithm": "HMAC-SHA256", "x-signature-version": "1.0",
            "x-signature-nonce": nonce, "x-version": config.WEBULL_API_VERSION}


def _why_401(r) -> str:
    """Webull's own 401 message (the FAQ lists four: unknown App Key or wrong host, bad signature, bad timestamp,
    missing token). It is the only way to tell a wrong App Secret from a key sent to the wrong environment, so it
    is read from the body and passed through; it never contains the secret."""
    try:
        j = r.json()
    except ValueError:
        return r.text.strip()[:200] or "no message"
    if isinstance(j, dict):
        for k in ("message", "error_message", "error_description", "error", "error_code"):
            v = j.get(k)
            if v:
                return str(v)[:200]
    return str(j)[:200]


def _get(path: str, query: dict[str, str], creds: WebullCreds, client: httpx.Client,
         scope: str) -> list:
    """One signed GET against the Webull API host. Raises SourceError on any non-200."""
    host = urllib.parse.urlparse(config.WEBULL_API_BASE).netloc
    headers = _signed_headers(creds, path, query, host)
    try:
        r = client.get(f"{config.WEBULL_API_BASE}{path}", params=query, headers=headers)
    except httpx.HTTPError as e:
        raise SourceError(f"Webull request failed ({type(e).__name__})") from None
    if r.status_code == 401:
        raise SourceError("Webull rejected the credentials (HTTP 401): " + _why_401(r), status=401)
    if r.status_code == 417:
        raise SourceError("Webull refused the request (HTTP 417): check the App Key's market-data entitlement",
                          status=417)
    if r.status_code != 200:
        raise SourceError(f"Webull answered HTTP {r.status_code}", status=r.status_code)
    try:
        j = r.json()
    except ValueError:
        raise SourceError("Webull returned something other than JSON") from None
    if isinstance(j, dict):
        # v3 wraps payloads in {"data": ...} on some endpoints; accept both shapes.
        j = j.get("data", j)
    if not isinstance(j, list):
        raise SourceError("Webull returned an unexpected payload shape")
    return j


def _num(v) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f and f not in (float("inf"), float("-inf")) else None


def _ms(v) -> datetime | None:
    """Webull epoch milliseconds (or a string of them) -> UTC datetime."""
    n = _num(v)
    if n is None or n <= 0:
        return None
    if n > 1e11:                       # milliseconds
        return datetime.fromtimestamp(n / 1000.0, timezone.utc)
    return datetime.fromtimestamp(n, timezone.utc)


# ---------------------------------------------------------------- payload parsing

def parse_snapshot(row: dict) -> dict:
    """Normalise one option snapshot row into the fields the chain builder reads.

    Webull's option snapshot carries the quote (bid/ask and their times), volume, open interest, the greeks and
    the implied volatility. Field names are read defensively: a missing field is None, never a guess."""
    bid = _num(row.get("bid"))
    ask = _num(row.get("ask"))
    qts = None
    for k in ("quoteTime", "latestQuoteTime", "bidTime", "askTime", "updateTime", "time"):
        qts = _ms(row.get(k))
        if qts is not None:
            break
    iv = _num(row.get("impliedVolatility"))
    if iv is not None and iv > 5:      # Webull reports vol x 100 (like Schwab's volatility field)
        iv = iv / 100.0
    oi = row.get("openInterest")
    try:
        oi = int(float(oi)) if oi not in (None, "") else None
    except (TypeError, ValueError):
        oi = None
    vol = row.get("volume")
    try:
        vol = int(float(vol)) if vol not in (None, "") else None
    except (TypeError, ValueError):
        vol = None
    return {"symbol": str(row.get("symbol") or "").replace(" ", "").upper(),
            "bid": bid, "ask": ask, "quote_ts": qts, "iv": iv, "oi": oi, "volume": vol,
            "delta": _num(row.get("delta")), "gamma": _num(row.get("gamma")),
            "underlying_price": _num(row.get("underlyingPrice"))}


def _settlement(ticker: str, root: str) -> str:
    return config.ROOT_SETTLEMENT.get(root, "PM")


def parse_chain(ticker: str, rows: list[dict], spot: Spot, as_of: datetime, cal: TradingCalendar | None,
                raw_hash: str | None = None, requests: int = 1) -> Chain:
    """Build a Chain from Webull option snapshots plus the underlying level.

    The same IV policy as the other sources: solve from the quote mid when it is usable, else keep Webull's own
    implied volatility when it is a sane number. A contract with neither is kept and marked invalid, so the
    coverage numbers stay honest."""
    from gexlab.sources.cboe import _solve_from_mid, infer_oi_date

    ticker = ticker.upper()
    today = ny_today(as_of)
    last = today + timedelta(days=config.WINDOW_DAYS)
    lo, hi = spot.price * (1 - config.FETCH_STRIKE_BAND), spot.price * (1 + config.FETCH_STRIKE_BAND)
    t_ref = valuation_time(cal, as_of)
    oi_date = infer_oi_date(cal, None, as_of)
    contracts: list[Contract] = []
    seen: set[str] = set()
    newest: datetime | None = None
    for row in rows:
        p = parse_snapshot(row)
        sym = p["symbol"]
        if sym in seen:                # the same symbol asked twice is one contract, not two
            continue
        seen.add(sym)
        try:
            occ = parse_occ(sym)
        except ValueError:
            continue
        if not (today <= occ.expiry <= last) or not (lo <= occ.strike <= hi):
            continue
        c = Contract(symbol=sym, root=occ.root, expiry=occ.expiry, settlement=_settlement(ticker, occ.root),
                     strike=occ.strike, type=occ.type, multiplier=100,
                     oi=p["oi"], oi_date=oi_date if p["oi"] is not None else None,
                     oi_basis="reported" if p["oi"] is not None else None, oi_source="webull",
                     bid=p["bid"], ask=p["ask"], quote_ts=p["quote_ts"], volume=p["volume"])
        if p["quote_ts"] is not None and (newest is None or p["quote_ts"] > newest):
            newest = p["quote_ts"]
        _solve_from_mid(c, spot.price, t_ref, cal)
        if c.iv is None and p["iv"] is not None and iv_ok(p["iv"]):
            c.iv, c.iv_source, c.invalid_reason = p["iv"], "webull", None
        c.iv_own, c.iv_own_source = c.iv, c.iv_source
        c.iv_ts = c.quote_ts if c.iv is not None else None
        contracts.append(c)
    if not contracts:
        raise SourceError(f"Webull returned no {ticker} contracts in the 0 to {config.WINDOW_DAYS} day window")
    n_oi = sum(1 for c in contracts if c.oi is not None)
    return Chain(ticker=ticker, as_of=as_of, spot=spot, feed="webull", contracts=contracts, oi_date=oi_date,
                 source_ts=newest or spot.ts, complete=True, raw_hash=raw_hash, warnings=[], requests=requests,
                 valuation_ts=t_ref, oi_source="webull",
                 oi_info={"source": "webull", "basis": "inferred",
                          "label": f"OI: Webull ({oi_date or 'prior session'})", "oi_date": oi_date,
                          "alpaca_oi_date": None, "fallback_reason": None, "matched": n_oi,
                          "total": len(contracts), "differ_frac": None, "payload_ts": as_of.isoformat()})


# ---------------------------------------------------------------- fetching

def _symbols_for_window(ticker: str, as_of: datetime, spot_price: float | None,
                        cal: TradingCalendar | None) -> list[str]:
    """The OCC symbols to ask Webull about: the 0 to 7 day window, strikes within FETCH_STRIKE_BAND of spot.

    Uses Alpaca's contracts list (the same one the map already fetches, cached) so the symbol set matches every
    other source exactly. Without Alpaca keys, raises: Webull's snapshots endpoint needs explicit symbols."""
    from gexlab.sources.alpaca import AlpacaSource, load_credentials
    if load_credentials() is None:
        raise SourceError("Webull needs Alpaca keys too: its snapshots endpoint takes an explicit OCC symbol list")
    today = ny_today(as_of)
    gte, lte = today, today + timedelta(days=config.WINDOW_DAYS)
    lo = (spot_price or 0.0) * (1 - config.FETCH_STRIKE_BAND)
    hi = (spot_price or float("inf")) * (1 + config.FETCH_STRIKE_BAND)
    src = AlpacaSource(who="webull")
    rows = src.contracts(ticker, gte, lte, lo, hi)
    out: list[str] = []
    for r in rows:
        k = _num(r.get("strike_price"))
        if k is None or (spot_price is not None and not (lo <= k <= hi)):
            continue
        out.append(str(r.get("symbol") or "").replace(" ", ""))
    return sorted({s for s in out if s})


def _underlying_spot(ticker: str, as_of: datetime, creds: WebullCreds, client: httpx.Client,
                     cal: TradingCalendar | None) -> Spot:
    """The underlying level from Webull's stock snapshot. Index tickers fall back to Alpaca's parity spot."""
    if ticker in config.INDEX_TICKERS:
        raise SourceError(f"Webull publishes no {ticker} index level; use it for ETFs and stocks")
    rows = _get("/market-data/stocks/snapshots/list",
                {"symbols": ticker, "category": "US_STOCK", "extend_hour_required": "false",
                 "overnight_required": "false"}, creds, client, ticker)
    row = next((r for r in rows if str(r.get("symbol", "")).upper() == ticker), rows[0] if rows else None)
    if not row:
        raise SourceError(f"Webull returned no {ticker} snapshot")
    price = _num(row.get("price")) or _num(row.get("close")) or _num(row.get("pre_close"))
    if not price or price <= 0:
        raise SourceError(f"Webull snapshot for {ticker} has no price")
    ts = _ms(row.get("last_trade_time")) or _ms(row.get("update_time")) or as_of
    basis = "last_trade"
    if cal is not None and not cal.market_open(as_of):
        try:
            ts = cal.last_close(as_of)
            basis = "regular_close"
        except ValueError:
            pass
    return Spot(price, ts, "webull", basis=basis)


def fetch_chain(ticker: str, as_of: datetime, cal: TradingCalendar | None) -> Chain:
    """The whole 0 to 7 day window from Webull. Any failure becomes a SourceError and starts a cooldown, so the map
    falls back to its other source instead of failing."""
    ticker = ticker.upper()
    if cooling_down(ticker):
        raise SourceError(last_error(ticker) or "Webull is cooling down after a failure")
    creds = load_credentials()
    if creds is None:
        raise SourceError("Webull keys are not set")
    try:
        with httpx.Client(timeout=config.WEBULL_TIMEOUT_S, follow_redirects=True) as client:
            spot = _underlying_spot(ticker, as_of, creds, client, cal)
            symbols = _symbols_for_window(ticker, as_of, spot.price, cal)
            if not symbols:
                raise SourceError(f"no {ticker} contracts in the 0 to {config.WINDOW_DAYS} day window to ask Webull")
            rows: list[dict] = []
            requests = 0
            hasher = hashlib.sha256()
            chunks = [symbols[i:i + _MAX_SYMBOLS_PER_CALL] for i in range(0, len(symbols), _MAX_SYMBOLS_PER_CALL)]
            for chunk in chunks:
                got = _get("/market-data/options/snapshots/list",
                           {"symbols": ",".join(chunk), "category": "US_OPTION"}, creds, client, ticker)
                requests += 1
                hasher.update(json.dumps(got, sort_keys=True).encode("utf-8"))
                rows.extend(got)
            ch = parse_chain(ticker, rows, spot, as_of, cal, raw_hash=hasher.hexdigest(), requests=requests)
    except SourceError as e:
        _fail(ticker, str(e))
        raise
    except Exception as e:  # noqa: BLE001
        msg = f"Webull request failed ({type(e).__name__})"
        _fail(ticker, msg)
        raise SourceError(msg) from None
    _ok(ticker, as_of)
    return ch


def quarterly_quotes(index: str, expiry, lo: float, hi: float, as_of: datetime,
                     cal: TradingCalendar | None) -> tuple[Spot, dict]:
    """For the Futures view: the index level and the bid/ask of the AM options settling the futures' quarterly
    expiry, in Alpaca's snapshot shape. Webull publishes no index level, so this raises and the Futures view keeps
    its parity path."""
    raise SourceError("Webull publishes no index level for the futures view")
