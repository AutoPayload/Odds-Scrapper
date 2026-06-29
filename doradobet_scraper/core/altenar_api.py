"""Direct client for the Altenar sports backend — replays the *exact* GET requests
the SPA's WSDK makes, captured by core/capture.py into data/altenar_requests.json.

Why this works where CDP failed:
  Reading response bodies from Chrome via CDP races the Network Service's buffer
  eviction (`-32000 No resource with given identifier found`). Instead we capture
  the outgoing request losslessly (URL + headers, via `Network.requestWillBeSent`)
  and replay it here with curl_cffi's Chrome TLS impersonation, reading the JSON
  straight from the HTTP response. The Altenar odds endpoints are GET requests
  whose response is fully determined by the URL query string, so a faithful replay
  returns the same data the browser saw — without the browser.

Inputs (produced by `discover`/`capture`):
  data/altenar_requests.json  -> {method: {url, method, headers, post_data}}
  data/altenar_cookies.json   -> [{name, value, domain, path}]
"""
from __future__ import annotations

import json
import random
from typing import Any

from curl_cffi.requests import AsyncSession
from loguru import logger
from tenacity import retry, stop_after_attempt, wait_exponential

from ..config import settings, DATA_DIR
from . import stealth

_REQUESTS_FILE = DATA_DIR / "altenar_requests.json"
_COOKIES_FILE = DATA_DIR / "altenar_cookies.json"

# Headers that curl_cffi sets itself / that must not be forged from a captured set.
_SKIP_HEADERS = {
    "host", "content-length", "connection", "accept-encoding",
    ":authority", ":method", ":path", ":scheme",
}


def _load_requests() -> dict[str, dict]:
    if _REQUESTS_FILE.exists():
        try:
            return json.loads(_REQUESTS_FILE.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning(f"Could not read altenar_requests.json: {exc}")
    return {}


def _load_cookies() -> dict[str, str]:
    if _COOKIES_FILE.exists():
        try:
            data = json.loads(_COOKIES_FILE.read_text(encoding="utf-8"))
            return {c["name"]: c["value"] for c in data if c.get("name")}
        except Exception as exc:
            logger.warning(f"Could not read altenar_cookies.json: {exc}")
    return {}


def _clean_headers(captured: dict) -> dict:
    """Keep the SPA's headers (Origin/Referer/integration/auth), drop hop-by-hop ones."""
    out = {}
    for k, v in (captured or {}).items():
        if k.lower() in _SKIP_HEADERS:
            continue
        out[k] = v
    # Guarantee the essentials Altenar checks even if the capture missed them.
    out.setdefault("Origin", settings.base_url)
    out.setdefault("Referer", f"{settings.base_url}/sports")
    out.setdefault("Accept", "application/json, text/plain, */*")
    return out


def _is_error(data: Any) -> str | None:
    """Return an error code/string if the payload is an Altenar/Virtualsoft error."""
    if isinstance(data, dict):
        if data.get("HasError") or data.get("hasError"):
            return str(data.get("AlertMessage") or data.get("alertMessage") or "?")
    return None


@retry(stop=stop_after_attempt(3),
       wait=wait_exponential(multiplier=1.5, min=2, max=15))
async def _get(session: AsyncSession, url: str, headers: dict) -> Any:
    resp = await session.get(url, headers=headers)
    resp.raise_for_status()
    try:
        return resp.json()
    except Exception:
        raw = resp.text.strip()
        if raw.startswith(("{", "[")):
            return json.loads(raw)
        raise ValueError(f"Non-JSON response ({resp.status_code}): {raw[:200]}")


async def _replay(methods: list[str] | None = None) -> dict[str, Any]:
    """Replay captured Altenar GET endpoints. Returns {method: payload}."""
    catalog = _load_requests()
    if not catalog:
        logger.error(
            "No data/altenar_requests.json — run 'discover' first to capture the "
            "Altenar API requests from a real browser session."
        )
        return {}

    cookies = _load_cookies()
    proxy = random.choice(settings.proxies) if settings.proxies else None
    wanted = methods or list(catalog.keys())
    results: dict[str, Any] = {}

    async with AsyncSession(
        impersonate="chrome",
        cookies=cookies,
        timeout=20,
        proxies={"https": proxy, "http": proxy} if proxy else None,
    ) as session:
        for method in wanted:
            meta = catalog.get(method)
            if not meta:
                continue
            if (meta.get("method") or "GET").upper() != "GET":
                logger.debug(f"Skipping non-GET endpoint {method}")
                continue
            url = meta["url"]
            headers = _clean_headers(meta.get("headers"))
            try:
                data = await _get(session, url, headers)
                err = _is_error(data)
                if err:
                    logger.warning(f"  ! {method} -> error {err}")
                    continue
                results[method] = data
                (DATA_DIR / f"altenar_{method}.json").write_text(
                    json.dumps(data, ensure_ascii=False)[:200_000], encoding="utf-8"
                )
                logger.success(f"  ✓ {method} -> {len(json.dumps(data))} bytes")
                await stealth.human_pause(0.4, 1.0)
            except Exception as exc:
                logger.warning(f"  ✗ {method}: {exc}")

    if not results:
        logger.warning(
            "All Altenar endpoints failed/empty. The captured session may be stale "
            "(cookies/integration token expired) — re-run 'discover'."
        )
    return results


async def probe() -> dict[str, Any]:
    """Replay every captured endpoint and report which return data."""
    results = await _replay()
    if results:
        logger.success(f"Working Altenar endpoints: {list(results.keys())}")
        logger.info("Sample responses saved to data/altenar_*.json")
    return results


async def fetch_odds() -> list[Any]:
    """Fetch odds payloads for the parser (used by 'capture'/'replay' modes)."""
    preferred = ["GetTopEvents", "GetEvents", "GetLiveEvents", "GetPrematchEvents"]
    catalog = _load_requests()
    methods = [m for m in preferred if m in catalog] or list(catalog.keys())
    results = await _replay(methods)
    payloads = list(results.values())
    logger.success(f"Altenar API: fetched {len(payloads)} payload(s).")
    return payloads


def _base_params(top_events_url: str) -> str:
    """Extract the common query-string prefix from the captured GetTopEvents URL."""
    qs = top_events_url.split("?", 1)[-1] if "?" in top_events_url else ""
    keep = {}
    for part in qs.split("&"):
        if "=" in part:
            k, v = part.split("=", 1)
            if k in ("culture", "timezoneOffset", "integration",
                     "deviceType", "numFormat", "countryCode"):
                keep[k] = v
    return "&".join(f"{k}={v}" for k, v in keep.items())


async def fetch_full_odds() -> list[Any]:
    """Fetch all soccer events for today using GetEvents (sportId=66, timePeriod=1).

    Returns a list containing the single relational payload from GetEvents.
    The payload has the same events/markets/odds/sports/champs structure as
    GetTopEvents but covers the full day's schedule (~600+ events).
    """
    catalog = _load_requests()
    if "GetTopEvents" not in catalog:
        logger.error("No GetTopEvents in catalog — run 'discover' first.")
        return []

    cookies = _load_cookies()
    proxy = random.choice(settings.proxies) if settings.proxies else None
    top_meta = catalog["GetTopEvents"]
    base_qs = _base_params(top_meta["url"])
    base_headers = _clean_headers(top_meta.get("headers"))

    frontend_base = "https://sb2frontend-altenar2.biahosted.com/api/widget"
    url = f"{frontend_base}/GetEvents?{base_qs}&sportId=66&timePeriod=1"

    async with AsyncSession(
        impersonate="chrome",
        cookies=cookies,
        timeout=30,
        proxies={"https": proxy, "http": proxy} if proxy else None,
    ) as session:
        try:
            data = await _get(session, url, base_headers)
        except Exception as exc:
            logger.error(f"GetEvents(soccer) failed: {exc}")
            return []

        err = _is_error(data)
        if err:
            logger.error(f"GetEvents returned error {err} — session may be stale, re-run 'discover'.")
            return []

        events_count = len(data.get("events", []))
        markets_count = len(data.get("markets", []))
        odds_count = len(data.get("odds", []))
        logger.success(
            f"GetEvents(soccer/today): {events_count} events, "
            f"{markets_count} markets, {odds_count} odds"
        )
        (DATA_DIR / "altenar_GetEvents_soccer.json").write_text(
            json.dumps(data, ensure_ascii=False), encoding="utf-8"
        )
        return [data]
