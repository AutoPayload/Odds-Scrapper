"""CLI entry point.

Modes:
  capture   -> drive a hardened browser, record JSON API traffic, parse + save.
  replay    -> hit previously discovered endpoints directly (fast, no browser).
  discover  -> capture only; just dump endpoints for you to inspect.
  fullodds  -> fetch ALL markets for every top event (GetEventDetails per event).

Examples:
  python -m doradobet_scraper.main capture
  python -m doradobet_scraper.main discover
  python -m doradobet_scraper.main replay
  python -m doradobet_scraper.main fullodds
"""
from __future__ import annotations

import argparse
import asyncio
import sys

from loguru import logger

from .config import settings, OUTPUT_DIR, DATA_DIR
from .core import (
    altenar_api,
    api_client,
    capture as capture_mod,
    parser,
    storage,
    virtualsoft_api,
)

logger.remove()
logger.add(sys.stderr, level="INFO",
           format="<green>{time:HH:mm:ss}</green> | <level>{level: <7}</level> | {message}")
logger.add(OUTPUT_DIR / "scraper.log", level="DEBUG", rotation="5 MB", retention=3)


async def run_capture(save: bool = True) -> None:
    # Phase 1: browser logs in and captures the Altenar API requests + cookies.
    result = await capture_mod.capture()
    if not save:
        logger.info("Discover-only mode: see data/altenar_requests.json "
                    "and data/altenar_cookies.json")
        return
    # Phase 2: replay the captured Altenar GETs with curl_cffi to get real bodies.
    payloads = await altenar_api.fetch_odds()
    # Bonus: any bodies the JS interceptor managed to grab in-browser.
    payloads += [r.body for r in result.api_responses()]
    events = parser.parse_altenar(payloads, source_url=result.final_url)
    storage.save(events)


async def run_replay() -> None:
    # Fast path: replay the captured Altenar requests directly (no browser).
    payloads = await altenar_api.fetch_odds()
    if not payloads:
        logger.error("No Altenar data. Run 'discover' first to capture a session.")
        return
    events = parser.parse_altenar(payloads, source_url=settings.start_url)
    storage.save(events)


async def run_full_odds() -> None:
    """Fetch ALL markets for every top event via GetEventDetails, then save."""
    import json

    payloads = await altenar_api.fetch_full_odds()
    if not payloads:
        logger.error("No event details fetched. Run 'discover' first to capture a session.")
        return

    # Save the raw combined payload for inspection.
    combined_path = DATA_DIR / "altenar_full_odds.json"
    combined_path.write_text(
        json.dumps(payloads, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    logger.success(f"Raw combined payload -> {combined_path}")

    # Parse into structured events and save via storage.
    events = parser.parse_altenar(payloads, source_url=settings.start_url)
    storage.save(events)

    total_markets = sum(len(e.markets) for e in events)
    total_odds = sum(len(s) for e in events for m in e.markets for s in [m.selections])
    logger.success(
        f"Full odds: {len(events)} events, {total_markets} markets, {total_odds} selections"
    )


async def run_probe() -> None:
    """Try every known Virtualsoft API method to find what's accessible."""
    results = await virtualsoft_api.probe_methods()
    if results:
        logger.success(f"Working methods: {list(results.keys())}")
        logger.info("Sample responses saved to data/api_*.json")
    else:
        logger.warning("No methods worked. The API may require authentication.")


def main() -> None:
    ap = argparse.ArgumentParser(description="Stealth odds scraper for doradobet.com")
    ap.add_argument(
        "mode",
        choices=["capture", "discover", "replay", "fullodds", "probe"],
        help=(
            "capture: browser+parse+save | discover: dump endpoints | "
            "replay: fast direct fetch (1x2 only) | "
            "fullodds: ALL markets per event (GetEventDetails) | "
            "probe: test Virtualsoft API methods"
        ),
    )
    args = ap.parse_args()

    logger.info(f"Mode={args.mode} | target={settings.start_url} | "
                f"headless={settings.headless} | proxies={len(settings.proxies)}")

    if args.mode == "capture":
        asyncio.run(run_capture(save=True))
    elif args.mode == "discover":
        asyncio.run(run_capture(save=False))
    elif args.mode == "replay":
        asyncio.run(run_replay())
    elif args.mode == "fullodds":
        asyncio.run(run_full_odds())
    elif args.mode == "probe":
        asyncio.run(run_probe())


if __name__ == "__main__":
    main()
