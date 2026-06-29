"""Fast, browser-free replay of discovered API endpoints.

Once capture.py has found the real odds endpoints (data/discovered_endpoints.json),
hitting them directly with httpx is much faster than driving a browser. We reuse
the captured session cookies + a realistic header set so requests blend in.
"""
from __future__ import annotations

import json
import random
from pathlib import Path

import httpx
from loguru import logger
from tenacity import retry, stop_after_attempt, wait_exponential

from ..config import settings, DATA_DIR
from . import stealth


def _load_cookies() -> dict:
    state = DATA_DIR / "session_state.json"
    if not state.exists():
        return {}
    data = json.loads(state.read_text(encoding="utf-8"))
    return {c["name"]: c["value"] for c in data.get("cookies", [])}


def _headers() -> dict:
    return {
        "User-Agent": stealth.pick_user_agent() if settings.rotate_ua
        else stealth._FALLBACK_UAS[0],
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "es-PE,es;q=0.9,en;q=0.8",
        "Origin": settings.base_url,
        "Referer": settings.start_url,
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "same-origin",
    }


@retry(stop=stop_after_attempt(3),
       wait=wait_exponential(multiplier=1.5, min=2, max=20))
async def _get(client: httpx.AsyncClient, url: str) -> object:
    resp = await client.get(url)
    resp.raise_for_status()
    return resp.json()


def load_discovered_urls() -> list[str]:
    f = DATA_DIR / "discovered_endpoints.json"
    if not f.exists():
        logger.warning("No discovered_endpoints.json yet — run a capture first.")
        return []
    catalog = json.loads(f.read_text(encoding="utf-8"))
    # Prefer GET endpoints (replayable without body) that returned 200.
    return [c["url"] for c in catalog if c.get("method") == "GET" and c.get("status") == 200]


async def fetch_endpoints(urls: list[str]) -> list[object]:
    """Replay endpoints directly; returns list of JSON payloads."""
    proxy = random.choice(settings.proxies) if settings.proxies else None
    payloads: list[object] = []
    async with httpx.AsyncClient(
        http2=True, headers=_headers(), cookies=_load_cookies(),
        timeout=30.0, proxy=proxy, follow_redirects=True,
    ) as client:
        for url in urls:
            try:
                payloads.append(await _get(client, url))
                logger.debug(f"Fetched {url}")
            except Exception as exc:
                logger.warning(f"Failed {url}: {exc}")
            await stealth.human_pause(settings.min_delay, settings.max_delay)
    logger.success(f"Replayed {len(payloads)}/{len(urls)} endpoints.")
    return payloads
