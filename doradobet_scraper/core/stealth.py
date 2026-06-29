"""Anti-detection layer.

Strategy (cheapest -> strongest):
  1. Realistic, consistent browser fingerprint (UA, viewport, locale, timezone).
  2. Patch the well-known automation tells (navigator.webdriver, headless chrome
     markers, WebGL vendor, plugins, languages) via init scripts + playwright-stealth.
  3. Human-like pacing: randomized delays, mouse jitter, scrolling.
  4. Rotating user agents + optional proxy rotation.
  5. Persistent session (cookies/localStorage) so we look like a returning user.

None of this defeats a determined WAF on its own — it minimizes the *trivial*
signals that get bots blocked instantly, and pairs with respectful rate limits.
"""
from __future__ import annotations

import asyncio
import random

from fake_useragent import UserAgent
from loguru import logger

try:
    from playwright_stealth import stealth_async  # type: ignore
    _HAS_STEALTH = True
except Exception:  # pragma: no cover - optional dep
    _HAS_STEALTH = False

_ua = UserAgent(browsers=["chrome", "edge"], os=["windows", "macos"], platforms=["desktop"])

# A few realistic, current desktop UAs as fallback if fake-useragent fails.
_FALLBACK_UAS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
]

# Locale/timezone aligned to the target market (Peru) so fingerprint is coherent.
LOCALE = "es-PE"
TIMEZONE = "America/Lima"

# JS injected before any page script runs — removes common automation tells.
_INIT_SCRIPT = """
Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
Object.defineProperty(navigator, 'languages', {get: () => ['es-PE', 'es', 'en']});
Object.defineProperty(navigator, 'plugins', {get: () => [1, 2, 3, 4, 5]});
window.chrome = window.chrome || { runtime: {} };
const _getParameter = WebGLRenderingContext.prototype.getParameter;
WebGLRenderingContext.prototype.getParameter = function (p) {
  if (p === 37445) return 'Intel Inc.';            // UNMASKED_VENDOR_WEBGL
  if (p === 37446) return 'Intel Iris OpenGL Engine'; // UNMASKED_RENDERER_WEBGL
  return _getParameter.call(this, p);
};
const orig = navigator.permissions && navigator.permissions.query;
if (orig) {
  navigator.permissions.query = (p) =>
    p && p.name === 'notifications'
      ? Promise.resolve({ state: Notification.permission })
      : orig(p);
}
"""


def pick_user_agent() -> str:
    try:
        return _ua.random
    except Exception:
        return random.choice(_FALLBACK_UAS)


def context_kwargs(user_agent: str, proxy: str | None = None) -> dict:
    """Build new_context kwargs with a coherent fingerprint."""
    kwargs: dict = {
        "user_agent": user_agent,
        "locale": LOCALE,
        "timezone_id": TIMEZONE,
        "viewport": {"width": random.choice([1366, 1440, 1536, 1920]),
                     "height": random.choice([768, 864, 900, 1080])},
        "device_scale_factor": 1,
        "is_mobile": False,
        "has_touch": False,
        "extra_http_headers": {
            "Accept-Language": "es-PE,es;q=0.9,en;q=0.8",
            "Sec-CH-UA-Platform": '"Windows"',
            "Upgrade-Insecure-Requests": "1",
        },
    }
    if proxy:
        kwargs["proxy"] = {"server": proxy}
    return kwargs


async def harden(page, context) -> None:
    """Apply init script + playwright-stealth to a context/page."""
    await context.add_init_script(_INIT_SCRIPT)
    if _HAS_STEALTH:
        try:
            await stealth_async(page)
        except Exception as exc:  # pragma: no cover
            logger.warning(f"playwright-stealth failed, continuing: {exc}")
    else:
        logger.info("playwright-stealth not installed; using init-script hardening only.")


async def human_pause(lo: float, hi: float) -> None:
    await asyncio.sleep(random.uniform(lo, hi))


async def human_browse(page, lo: float, hi: float) -> None:
    """Simulate a human reading: small scrolls + mouse moves."""
    width = page.viewport_size["width"] if page.viewport_size else 1366
    height = page.viewport_size["height"] if page.viewport_size else 768
    for _ in range(random.randint(2, 5)):
        await page.mouse.move(random.randint(0, width), random.randint(0, height),
                              steps=random.randint(5, 15))
        await page.mouse.wheel(0, random.randint(300, 900))
        await human_pause(lo / 2, hi / 2)
