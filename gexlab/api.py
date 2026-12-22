"""Edge GEX Lab FastAPI app (port 8240). Shapes follow the v1 API contract.

Run: launch.bat, or
  .venv\\Scripts\\python -m uvicorn gexlab.api:app --host 127.0.0.1 --port 8240
(launch.bat takes the port from GEXLAB_PORT, 8240 by default.)
GEXLAB_DEMO=1 serves synthetic fixtures with no keys and no network.
"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from datetime import date

from fastapi import FastAPI, HTTPException, Query, Request
from pydantic import BaseModel
from starlette.middleware.trustedhost import TrustedHostMiddleware
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from gexlab import config, heatmap, service, update_check
from gexlab.sources import schwab
from gexlab.sources.base import SourceError

log = logging.getLogger("gexlab.api")


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    update_check.start_background_check()      # at most once a day, silent offline, GEXLAB_NO_UPDATE_CHECK=1 skips it
    yield


app = FastAPI(title="Edge GEX Lab", version=config.MODEL_VERSION, lifespan=_lifespan)
# Refuse rebound hostnames before any route can expose local data.
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"], www_redirect=False)
app.add_middleware(CORSMiddleware, allow_origins=["http://127.0.0.1:5240", "http://localhost:5240"],
                   allow_methods=["GET", "POST"], allow_headers=["*"])


def _ticker(t: str) -> str:
    t = (t or "").strip().upper()
    if not t or len(t) > 10 or not t.replace(".", "").isalnum():
        raise HTTPException(400, "invalid ticker")
    return t


def _vendor_error(e: SourceError) -> HTTPException:
    if e.status == 404:
        return HTTPException(404, str(e))
    if e.status == 401:
        return HTTPException(503, "Alpaca rejected the configured keys (HTTP 401).")
    return HTTPException(503, f"Data source unavailable: {e}")


@app.get("/api/health")
def health():
    return service.health()


@app.get("/api/sources")
def sources(ticker: str | None = None):
    """Data sources: state, what each powers, setup steps, and which source each pinned ticker uses now. ticker: the
    one on screen; a stock gets its own row and picker."""
    try:
        extra = _ticker(ticker) if ticker else None
    except HTTPException:               # a bad ticker in the URL must not take the whole panel down
        extra = None
    return service.data_sources(extra)


class SourcePref(BaseModel):
    ticker: str
    source: str
    screen: str | None = None      # the ticker on screen, so its row stays in the answer


@app.post("/api/sources/pref")
def source_pref(body: SourcePref):
    """Pick the live map's source for a ticker with a choice (SPX, SPY, QQQ or a stock: auto, schwab, alpaca). JSON only."""
    try:
        t = _ticker(body.ticker)
        service.set_source_pref(t, body.source)
    except SourceError as e:
        raise HTTPException(e.status or 400, str(e))
    try:
        screen = _ticker(body.screen) if body.screen else None
    except HTTPException:
        screen = None
    return service.data_sources(t, screen)  # both rows stay listed (and in place), even after going back to Auto


class SchwabLogin(BaseModel):
    url: str


def _signin_allowed(request: Request) -> None:
    host = request.client.host if request.client else ""
    if host not in ("127.0.0.1", "::1", "localhost"):
        raise HTTPException(403, "Schwab sign-in is accepted only from this computer (on a headless server, reach "
                                 "the lab through an SSH tunnel)")


@app.get("/api/sources/schwab/login")
def schwab_login_url(request: Request):
    _signin_allowed(request)
    try:
        return {"url": schwab.login_url()}
    except SourceError as e:
        raise HTTPException(e.status or 400, str(e))


@app.post("/api/sources/schwab/login")
def schwab_login(body: SchwabLogin, request: Request):
    """Finish the sign-in with the address Schwab redirected to. JSON only, so a foreign page cannot post it."""
    _signin_allowed(request)
    try:
        st = schwab.complete_login(body.url)
    except SourceError as e:
        raise HTTPException(e.status or 400, str(e))
    service.invalidate_chains()      # the next map refresh picks the new source up at once
    return {"schwab": st, **service.data_sources()}


@app.get("/api/update")
def update():
    """Is a newer release out? From the day-old cache, or one request to GitHub (3 s timeout). Never fails."""
    return update_check.check()


@app.get("/api/tickers")
def tickers():
    return {"pinned": config.PINNED_TICKERS}


@app.get("/api/search")
def search(q: str = Query("", max_length=40)):
    return service.search(q)


@app.get("/api/expirations")
def expirations(ticker: str):
    try:
        return service.expirations(_ticker(ticker))
    except SourceError as e:
        raise _vendor_error(e)


@app.get("/api/map")
def gex_map(ticker: str, expiries: str | None = None, signed: bool = True,
            positions: str = Query("oi", pattern="^(oi|oi_vol)$")):
    exp = None
    if expiries:
        try:
            exp = [date.fromisoformat(x.strip()).isoformat() for x in expiries.split(",") if x.strip()]
        except ValueError:
            raise HTTPException(400, "expiries must be YYYY-MM-DD, comma separated")
    try:
        return service.build_map(_ticker(ticker), exp, signed, positions)
    except SourceError as e:
        raise _vendor_error(e)


@app.get("/api/heatmap")
def heatmap_view(ticker: str, view: str = Query("board", pattern="^(board|session|profiles|pane)$"),
                 positions: str = Query("oi", pattern="^(oi|oi_vol)$"), expiries: str | None = None,
                 range: float = Query(5, gt=0, le=10)):
    """Heatmap views beside the map (display only): board, session, profiles or pane."""
    exp = None
    if expiries:
        try:
            exp = [date.fromisoformat(x.strip()).isoformat() for x in expiries.split(",") if x.strip()]
        except ValueError:
            raise HTTPException(400, "expiries must be YYYY-MM-DD, comma separated")
    try:
        return heatmap.build(_ticker(ticker), view, positions, exp, range)
    except SourceError as e:
        raise _vendor_error(e)


@app.get("/api/futures")
def futures_view(ticker: str, override_price: float | None = Query(None, gt=0),
                 override_basis: float | None = None):
    """Futures view conversion for SPX, NDX, SPY and QQQ (display only; the map is unchanged)."""
    try:
        return service.futures_view(_ticker(ticker), override_price, override_basis)
    except SourceError as e:
        raise _vendor_error(e)


@app.get("/api/tos")
def tos_script(ticker: str, target: str = Query("index", pattern="^(index|futures)$")):
    """thinkorswim study with the day's 0DTE call wall, put wall and gamma flip (display only)."""
    try:
        return service.tos_script(_ticker(ticker), target)
    except SourceError as e:
        raise _vendor_error(e)


try:   # trade guidance (gexlab/guidance); optional, must never take down the core API
    from gexlab.guidance.api import router as _guidance_router
    app.include_router(_guidance_router)
except Exception as _e:  # noqa: BLE001
    log.warning("guidance router not loaded: %s", _e)

_dist = config.ROOT / "web" / "dist"
if _dist.is_dir():
    app.mount("/", StaticFiles(directory=_dist, html=True), name="web")
