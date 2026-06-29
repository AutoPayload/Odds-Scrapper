"""Direct client for the Virtualsoft Lobby API — uses curl_cffi to impersonate Chrome TLS.

Why curl_cffi instead of httpx:
  The Virtualsoft API was returning error 222 for every method with httpx.
  The likely cause is TLS/JA3 fingerprint rejection — httpx sends a Python TLS
  hello (JA3 hash differs from Chrome's). curl_cffi binds to curl-impersonate,
  reproducing Chrome's exact TLS 1.3 ClientHello, cipher suite order, and HTTP/2
  frame sequence. The server sees a Chrome browser, not an HTTP library.

Two-phase strategy:
  1. Run 'discover' mode (capture.py / nodriver) once to load the SPA and capture
     the real request bodies + any auth tokens the SPA sends to the API.
  2. This module replays those calls headlessly with the correct TLS fingerprint.

API discovery (from window.cconfig):
  Primary:  https://publicapiv2.virtualplay.co/partner_api/Lobby/Api
  Fallback: https://partnerapi.virtualsoft.tech/Lobby/Api
  Partner:  doradobet.com  |  Country: pe  |  Language: es
"""
from __future__ import annotations

import json
import random
from pathlib import Path
from typing import Any

from curl_cffi.requests import AsyncSession
from loguru import logger
from tenacity import retry, stop_after_attempt, wait_exponential

from ..config import settings, DATA_DIR
from . import stealth

# ---------------------------------------------------------------------------
# Known endpoints (from window.cconfig)
# ---------------------------------------------------------------------------
_BASES = [
    "https://publicapiv2.virtualplay.co/partner_api/Lobby/Api",
    "https://partnerapi.virtualsoft.tech/Lobby/Api",
]

_PARTNER = "doradobet.com"
_COUNTRY = "pe"
_LANG    = "es"

# All known Virtualsoft Lobby API methods
_METHODS = [
    "GetSportTree",
    "GetPrematchTree",
    "GetPrematchEvents",
    "GetLiveEvents",
    "GetLiveTree",
    "GetEvents",
    "GetEventMarkets",
    "GetTopEvents",
    "GetOdds",
]


def _load_auth() -> dict:
    """Load any auth headers captured during the browser session."""
    path = DATA_DIR / "auth_headers.json"
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def _load_cookies() -> dict:
    """Load cookies from nodriver's persistent profile or a saved state file."""
    # Try nodriver profile cookies (written as Netscape/JSON by Chrome)
    for p in [
        DATA_DIR / "nodriver_profile" / "Cookies",   # Chrome SQLite cookies
        DATA_DIR / "session_state.json",              # playwright-style fallback
    ]:
        if p.exists() and p.suffix == ".json":
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                return {c["name"]: c["value"] for c in data.get("cookies", [])}
            except Exception:
                pass
    return {}


def _headers(extra_auth: dict | None = None) -> dict:
    ua = stealth.pick_user_agent() if settings.rotate_ua else stealth._FALLBACK_UAS[0]
    h = {
        "User-Agent": ua,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "es-PE,es;q=0.9,en;q=0.8",
        "Content-Type": "application/json",
        "Origin": settings.base_url,
        "Referer": f"{settings.base_url}/sports",
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "cross-site",
    }
    if extra_auth:
        h.update(extra_auth)
    return h


def _payload(method: str, extra: dict | None = None) -> dict:
    body: dict[str, Any] = {
        "partner":  _PARTNER,
        "country":  _COUNTRY,
        "language": _LANG,
        "device":   "desktop",
        "timeZone": "America/Lima",
        "platform": "desktop",
    }
    if extra:
        body.update(extra)
    return body


@retry(stop=stop_after_attempt(3),
       wait=wait_exponential(multiplier=1.5, min=2, max=15))
async def _post(session: AsyncSession, url: str, body: dict) -> Any:
    resp = await session.post(url, json=body)
    resp.raise_for_status()
    try:
        return resp.json()
    except Exception:
        raw = resp.text.strip()
        if raw.startswith(("{", "[")):
            return json.loads(raw)
        raise ValueError(f"Non-JSON response: {raw[:200]}")


async def probe_methods() -> dict[str, Any]:
    """Try all known Virtualsoft methods, save results, report what works."""
    auth = _load_auth()
    cookies = _load_cookies()
    proxy = random.choice(settings.proxies) if settings.proxies else None
    results: dict[str, Any] = {}

    # curl_cffi AsyncSession with Chrome impersonation
    async with AsyncSession(
        impersonate="chrome",        # replicates Chrome 120+ JA3/JA4 + HTTP/2
        headers=_headers(auth),
        cookies=cookies,
        timeout=20,
        proxies={"https": proxy} if proxy else None,
    ) as session:
        for base in _BASES:
            logger.info(f"Probing base: {base}")
            for method in _METHODS:
                url = f"{base}/{method}"
                try:
                    data = await _post(session, url, _payload(method))
                    err = (data.get("HasError") or data.get("hasError")) if isinstance(data, dict) else False
                    if err:
                        code = data.get("AlertMessage") or data.get("alertMessage") or "?"
                        logger.warning(f"  ! {method} -> error {code}")
                        continue
                    results[method] = {"url": url, "data": data}
                    logger.success(f"  ✓ {method} -> {url}")
                    (DATA_DIR / f"api_{method}.json").write_text(
                        json.dumps(data)[:50_000], encoding="utf-8"
                    )
                    await stealth.human_pause(0.8, 1.8)
                except Exception as exc:
                    logger.debug(f"  ✗ {method}: {exc}")
            if results:
                logger.info(f"Found working methods on {base}")
                break

    if not results:
        logger.warning(
            "All Virtualsoft methods failed. "
            "Run 'discover' mode first to capture a real browser session — "
            "the API likely requires cookies/tokens from an actual page load."
        )
    return results


async def fetch_sports_data() -> list[Any]:
    """Fetch live + prematch events. Used by 'replay' mode."""
    auth = _load_auth()
    cookies = _load_cookies()
    proxy = random.choice(settings.proxies) if settings.proxies else None
    base = _BASES[0]
    payloads: list[Any] = []

    async with AsyncSession(
        impersonate="chrome",
        headers=_headers(auth),
        cookies=cookies,
        timeout=20,
        proxies={"https": proxy} if proxy else None,
    ) as session:
        for method in ("GetLiveEvents", "GetPrematchEvents", "GetEvents", "GetTopEvents"):
            url = f"{base}/{method}"
            try:
                data = await _post(session, url, _payload(method))
                err = (data.get("HasError") or data.get("hasError")) if isinstance(data, dict) else False
                if err:
                    code = data.get("AlertMessage") or data.get("alertMessage") or "?"
                    logger.warning(f"{method} returned error {code}")
                    continue
                payloads.append(data)
                logger.info(f"Fetched {method}")
                await stealth.human_pause(settings.min_delay, settings.max_delay)
            except Exception as exc:
                logger.debug(f"{method} failed: {exc}")

    logger.success(f"Virtualsoft API: fetched {len(payloads)} response(s).")
    return payloads
