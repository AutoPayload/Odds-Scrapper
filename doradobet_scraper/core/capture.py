"""Browser-driven capture using nodriver (CDP-native, 0/31 blocked in 2026 benchmark).

Professional two-phase approach:
  Phase 1 — nodriver loads the SPA; CDP network events capture every API response body
             and request headers (including session tokens, auth cookies).
  Phase 2 — curl_cffi replays the same endpoints with Chrome's TLS fingerprint,
             10-50x faster than a browser and without any CDP detection risk.

Why nodriver instead of patchright/playwright:
  Anti-bot systems check 3 layers: TLS fingerprint, JS-level signals, and the CDP
  protocol handshake shape. Playwright-derived tools (including patchright) leave a
  protocol fingerprint at layer 3. nodriver drives Chrome natively via its DevTools
  WebSocket — the same channel Chrome itself uses — so there is no middleware
  fingerprint at all. 2026 benchmark: nodriver 28/31 (0 blocked) vs patchright 25/31.
"""
from __future__ import annotations

import asyncio
import base64
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

import nodriver as uc
import nodriver.cdp.page as cdp_page
from loguru import logger

from ..config import settings, DATA_DIR
from . import stealth

# JS injected before each page load — patches fetch/XHR to capture API responses.
# Stored in window.__api_captures as [{url, method, reqBody, body}].
_FETCH_INTERCEPTOR_JS = r"""
(function() {
    if (window.__api_capture_active) return;
    window.__api_capture_active = true;
    window.__api_captures = window.__api_captures || [];

    function trySave(url, method, reqBody, responseText) {
        try {
            if (!responseText || (!responseText.trimStart().startsWith('{') && !responseText.trimStart().startsWith('['))) return;
            const body = JSON.parse(responseText);
            window.__api_captures.push({ url: String(url), method: method, reqBody: reqBody, body: body });
        } catch(e) {}
    }

    // Patch fetch
    const _fetch = window.fetch;
    window.fetch = function(input, init) {
        const url = (input && input.url) ? input.url : String(input);
        const method = (init && init.method) ? init.method.toUpperCase() : 'GET';
        const reqBody = (init && init.body) ? init.body : null;
        return _fetch.apply(this, arguments).then(function(resp) {
            resp.clone().text().then(function(t) { trySave(url, method, reqBody, t); }).catch(function(){});
            return resp;
        });
    };

    // Patch XMLHttpRequest
    const _XHR = window.XMLHttpRequest;
    window.XMLHttpRequest = function() {
        const xhr = new _XHR();
        const origOpen = xhr.open.bind(xhr);
        const origSend = xhr.send.bind(xhr);
        let _url = '', _method = '', _reqBody = null;
        xhr.open = function(m, u) { _method = m.toUpperCase(); _url = u; return origOpen.apply(this, arguments); };
        xhr.send = function(body) {
            _reqBody = body;
            xhr.addEventListener('load', function() {
                if (xhr.status >= 200 && xhr.status < 300) { trySave(_url, _method, _reqBody, xhr.responseText); }
            });
            return origSend.apply(this, arguments);
        };
        return xhr;
    };
})();
"""

# ---------------------------------------------------------------------------
# Heuristics
# ---------------------------------------------------------------------------
_API_HINTS = re.compile(
    r"(api|odds|event|sport|market|prematch|live|inplay|fixture|offer|"
    r"selection|betoffer|sportsbook|feed|graphql|lobby|altenar|biahosted)",
    re.I,
)
_JSON_CT = re.compile(r"application/(json|.*\+json)|text/plain|application/octet-stream", re.I)
# Altenar sports backend hosts (the real odds API; biahosted = Altenar's CDN)
_ALTENAR_HOSTS = re.compile(
    r"(sb2frontend|sb2commongateway|sb2auth|sb2integration|dataexport)"
    r"[\w-]*\.biahosted\.com",
    re.I,
)
_SKIP_DOMAINS = re.compile(
    r"(amplitude\.com|google-analytics|doubleclick|facebook\.net|"
    r"containermedia|hotjar|segment\.io|mixpanel|newrelic|sentry\.io|"
    r"criteo|akamai|fastly\.net|cloudfront\.net|posthog)",
    re.I,
)


@dataclass
class CapturedResponse:
    url: str
    status: int
    method: str
    content_type: str
    body: object          # parsed JSON
    req_headers: dict = field(default_factory=dict)
    req_body: object = None


@dataclass
class CaptureResult:
    responses: list[CapturedResponse] = field(default_factory=list)
    html: str = ""
    final_url: str = ""
    ws_messages: list[dict] = field(default_factory=list)
    # Extracted auth artifacts for direct API replay
    auth_headers: dict = field(default_factory=dict)
    cookies: dict = field(default_factory=dict)

    def api_responses(self) -> list[CapturedResponse]:
        return [r for r in self.responses if _API_HINTS.search(r.url)
                and not _SKIP_DOMAINS.search(r.url)]

    def all_non_tracking(self) -> list[CapturedResponse]:
        return [r for r in self.responses if not _SKIP_DOMAINS.search(r.url)]

    def ws_data_messages(self) -> list[dict]:
        return [m for m in self.ws_messages if m["type"] == "message"]


def _session_path(name: str = "session") -> Path:
    return DATA_DIR / f"{name}_state.json"


# ---------------------------------------------------------------------------
# nodriver CDP network interceptor
# ---------------------------------------------------------------------------
class _NetworkCapture:
    """Captures the *outgoing requests* the SPA makes to the Altenar backend.

    We deliberately do NOT read response bodies via CDP: Chrome's Network Service
    evicts the response buffer before `Network.getResponseBody` can run, returning
    `-32000 No resource with given identifier found` (see output/scraper.log).
    Instead we record the exact GET URL + headers from `RequestWillBeSent` — which
    is lossless — and let `core/altenar_api.py` replay it with curl_cffi to read
    the JSON body straight from the HTTP response.
    """

    def __init__(self, tab):
        self._tab = tab
        # method -> {url, method, headers}; keyed by the path's last segment so the
        # newest (most complete) querystring for each endpoint wins.
        self.altenar_requests: dict[str, dict] = {}
        self._cdp_events = 0   # debug counter

    async def enable(self):
        import nodriver.cdp.network as cdp_net
        await self._tab.send(cdp_net.enable())
        self._tab.add_handler(cdp_net.RequestWillBeSent, self._on_request)
        # Lightweight status-only observer for diagnostics (no body fetch).
        self._tab.add_handler(cdp_net.ResponseReceived, self._on_response_received)

    @staticmethod
    def _method_key(url: str) -> str:
        # ".../api/widget/GetTopEvents?culture=es-ES" -> "GetTopEvents"
        path = url.split("?", 1)[0]
        return path.rsplit("/", 1)[-1] or path

    async def _on_request(self, event):
        try:
            self._cdp_events += 1
            url = event.request.url
            if not _ALTENAR_HOSTS.search(url):
                return
            key = self._method_key(url)
            self.altenar_requests[key] = {
                "url": url,
                "method": event.request.method,
                "headers": dict(event.request.headers or {}),
                "post_data": event.request.post_data,
            }
            logger.info(f"[ALTENAR REQ] {event.request.method} {key} <- {url[:90]}")
        except Exception as exc:
            logger.debug(f"[REQ ERR] {exc}")

    async def _on_response_received(self, event):
        try:
            url = event.response.url
            if _ALTENAR_HOSTS.search(url):
                logger.debug(f"[ALTENAR RESP] {event.response.status} {url[:80]}")
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Login automation
# ---------------------------------------------------------------------------
async def _ensure_logged_in(browser, tab) -> bool:
    """Log in via the header modal if credentials are set and session is fresh.

    doradobet.com uses a modal popup (not a /login page).
    Flow: load /home → single-spa "sitios" mounts → click header login button
          → modal appears → fill email + password → submit → wait for redirect.

    Returns True if already logged in or login succeeded.
    """
    if not settings.doradobet_user or not settings.doradobet_pass:
        logger.info("No credentials in .env (DORADOBET_USER/DORADOBET_PASS) — skipping login.")
        return False

    home_url = f"{settings.base_url.rstrip('/')}/home"
    logger.info("Loading home page to check login state…")
    await tab.get(home_url)

    # Wait for the "sitios" layout micro-frontend to mount (header must be visible).
    for _ in range(20):
        await asyncio.sleep(1)
        try:
            html = await tab.evaluate("document.getElementById('single-spa-application:sitios')?.innerHTML || ''")
            if html and len(html) > 100:
                break
        except Exception:
            pass

    # Check if already logged in: the header shows a balance/profile button instead of login.
    try:
        already = await tab.evaluate("""
            (() => {
                // Look for any element that suggests an active session
                const markers = [
                    '[data-analytics-label*="balance"]',
                    '[data-analytics-label*="profile"]',
                    '[data-analytics-label*="logout"]',
                    '[class*="balance"]',
                    '[class*="user-menu"]',
                ];
                for (const sel of markers) {
                    if (document.querySelector(sel)) return true;
                }
                // If the login button is gone, we're logged in
                const loginBtn = document.querySelector('[data-analytics-label="header:login-btn"]');
                return !loginBtn;
            })()
        """)
        if already:
            logger.success("Already logged in (no login button in header).")
            return True
    except Exception:
        pass

    # --- Click the "Iniciar Sesión" header button to open the login modal ---
    logger.info(f"Opening login modal…")
    clicked = False
    for sel in [
        '[data-analytics-label="header:login-btn"]',
        'button.btn-pyramid',
        'button:has-text("Iniciar")',
    ]:
        try:
            btn = await tab.find(sel, timeout=3)
            if btn:
                await btn.click()
                clicked = True
                logger.debug(f"Clicked login button: {sel}")
                break
        except Exception:
            continue

    if not clicked:
        # Fallback: evaluate a JS click on the button
        try:
            await tab.evaluate("""
                (() => {
                    const btn = document.querySelector('[data-analytics-label="header:login-btn"]')
                              || [...document.querySelectorAll('button')].find(b => b.textContent.includes('Iniciar'));
                    if (btn) { btn.click(); return true; }
                    return false;
                })()
            """)
            clicked = True
            logger.debug("Clicked login button via JS evaluate fallback")
        except Exception:
            pass

    if not clicked:
        logger.warning("Could not click the login button.")
        return False

    # --- Wait for the modal / form to appear ---
    await asyncio.sleep(2)

    # Dump the modal HTML so we can debug selector mismatches.
    try:
        modal_html = await tab.evaluate("document.documentElement.outerHTML")
        (DATA_DIR / "login_modal.html").write_text(modal_html or "", encoding="utf-8")
        logger.debug("Saved login_modal.html for debugging.")
    except Exception:
        pass

    # --- Discover all visible input fields ---
    logger.info(f"Filling login form as {settings.doradobet_user}")
    try:
        # Use JS to enumerate visible inputs and fill them by Vue-compatible method.
        filled = await tab.evaluate(f"""
        (() => {{
            const setVal = (el, val) => {{
                // Trigger Vue's reactivity by setting nativeInputValueSetter
                const nativeInputValueSetter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
                nativeInputValueSetter.call(el, val);
                el.dispatchEvent(new Event('input', {{ bubbles: true }}));
                el.dispatchEvent(new Event('change', {{ bubbles: true }}));
            }};

            const inputs = [...document.querySelectorAll('input:not([type=hidden])')];
            const visible = inputs.filter(i => {{
                const r = i.getBoundingClientRect();
                return r.width > 0 && r.height > 0;
            }});

            if (visible.length === 0) return 'no_visible_inputs';

            // Log what we found
            const info = visible.map(i => i.type + ':' + (i.name||i.id||i.placeholder)).join('|');

            // Fill by type
            let filledUser = false, filledPass = false;
            for (const inp of visible) {{
                const t = inp.type || 'text';
                const n = (inp.name + inp.id + inp.placeholder).toLowerCase();
                if (!filledUser && (t === 'text' || t === 'email' || n.includes('user') || n.includes('email') || n.includes('correo'))) {{
                    setVal(inp, '{settings.doradobet_user}');
                    filledUser = true;
                }} else if (!filledPass && t === 'password') {{
                    setVal(inp, '{settings.doradobet_pass}');
                    filledPass = true;
                }}
            }}
            return 'inputs:' + info + '|user:' + filledUser + '|pass:' + filledPass;
        }})()
        """)
        logger.info(f"Form fill result: {filled}")

        if "no_visible_inputs" in str(filled):
            logger.warning("No visible input fields found in the modal — modal may not have opened.")
            return False

    except Exception as exc:
        logger.error(f"JS form fill error: {exc}")
        return False

    await stealth.human_pause(0.5, 1.0)

    # --- Submit the form ---
    submitted = False
    try:
        submitted = await tab.evaluate("""
        (() => {
            const submitSelectors = [
                'button[type="submit"]',
                'form button:last-of-type',
                'button.btn-login', 'button.login-btn',
                '[data-analytics-label*="login"][data-analytics-label*="submit"]',
            ];
            for (const sel of submitSelectors) {
                const btn = document.querySelector(sel);
                if (btn && btn.offsetParent !== null) { btn.click(); return true; }
            }
            // Fallback: Enter on any password field
            const pw = document.querySelector('input[type="password"]');
            if (pw) {
                pw.dispatchEvent(new KeyboardEvent('keydown', {key:'Enter',bubbles:true}));
                pw.dispatchEvent(new KeyboardEvent('keyup',  {key:'Enter',bubbles:true}));
                return true;
            }
            return false;
        })()
        """)
    except Exception:
        pass

    if not submitted:
        logger.warning("Could not submit login form — trying Enter key on password field.")

    await asyncio.sleep(6)

    # --- Verify login succeeded ---
    try:
        post_url = tab.url
        # Also check DOM for session markers
        has_session = await tab.evaluate("""
            (() => {
                const loginBtn = document.querySelector('[data-analytics-label="header:login-btn"]');
                return !loginBtn;
            })()
        """)
        if has_session or "/login" not in post_url:
            logger.success(f"Login succeeded → {post_url}")
            return True
        else:
            # Save modal for debugging
            err_html = await tab.evaluate("document.documentElement.outerHTML")
            (DATA_DIR / "login_error.html").write_text(err_html or "", encoding="utf-8")
            logger.warning(f"Login may have failed. URL: {post_url}. See data/login_error.html.")
            return False
    except Exception as exc:
        logger.warning(f"Could not verify login state: {exc}")
        return True  # Assume success; betting app mount check will validate


# ---------------------------------------------------------------------------
# Main capture coroutine
# ---------------------------------------------------------------------------
async def capture() -> CaptureResult:
    """Load the target in nodriver, intercept all JSON API traffic."""
    result = CaptureResult()
    ua = stealth.pick_user_agent() if settings.rotate_ua else stealth._FALLBACK_UAS[0]

    # nodriver accepts Chrome launch arguments just like Playwright.
    extra_args = [
        f"--user-agent={ua}",
        "--disable-blink-features=AutomationControlled",
        "--lang=es-PE",
        "--no-sandbox",
        "--disable-dev-shm-usage",
    ]
    if settings.proxies:
        import random
        px = random.choice(settings.proxies)
        extra_args.append(f"--proxy-server={px}")
        logger.info(f"Using proxy: {px.split('@')[-1]}")

    browser_kwargs = dict(
        headless=settings.headless,
        browser_args=extra_args,
        lang="es-PE",
    )
    # Use system Chrome for real TLS fingerprint — avoids "random fallback" in nodriver.
    if settings.chrome_path:
        browser_kwargs["browser_executable_path"] = settings.chrome_path
        logger.info(f"Using system Chrome: {settings.chrome_path}")

    # Restore user data dir for session persistence (equivalent to storage_state).
    session_dir = DATA_DIR / "nodriver_profile"
    if settings.persist_session:
        session_dir.mkdir(parents=True, exist_ok=True)
        browser_kwargs["user_data_dir"] = str(session_dir)
        logger.info(f"Using persistent profile: {session_dir}")

    browser = await uc.start(**browser_kwargs)
    try:
        tab = await browser.get("about:blank")

        # Set up CDP network capture BEFORE navigating.
        net = _NetworkCapture(tab)
        await net.enable()

        # Inject fetch/XHR interceptor to run on EVERY new document load.
        # This is a belt-and-suspenders backup to CDP network events.
        try:
            await tab.send(cdp_page.add_script_to_evaluate_on_new_document(
                source=_FETCH_INTERCEPTOR_JS
            ))
            logger.debug("Fetch interceptor init script registered.")
        except Exception as exc:
            logger.warning(f"Could not register fetch interceptor: {exc}")

        # --- Phase 1: login if credentials are set and session is fresh ---
        logged_in = await _ensure_logged_in(browser, tab)
        if not logged_in and settings.doradobet_user:
            logger.warning("Login failed or skipped. Betting content may not load.")

        # --- Navigate to /sports ---
        sports_url = f"{settings.base_url.rstrip('/')}/sports"
        logger.info(f"Navigating to {sports_url}")
        await tab.get(sports_url)
        await asyncio.sleep(settings.min_delay)

        # Wait for the SPA to hydrate — poll for non-empty app div.
        app_mounted = False
        for _ in range(45):  # up to 45 s
            await asyncio.sleep(1)
            try:
                html_snippet = await tab.evaluate(
                    "document.getElementById('app')?.innerHTML || ''"
                )
                if html_snippet and len(html_snippet) > 200:
                    app_mounted = True
                    logger.success("SPA app div hydrated!")
                    break
            except Exception:
                pass

        if not app_mounted:
            logger.warning(
                "app div still empty after 45 s. "
                "If DORADOBET_USER is not set in .env, login is required. "
                "Check data/last_page.html."
            )

        # Extra dwell time to let the SPA fire more API calls / WS connections.
        await asyncio.sleep(max(5, settings.capture_window / 1000 - 30))

        # --- Report CDP event stats (debug) ---
        logger.info(f"CDP RequestWillBeSent events received: {getattr(net, '_cdp_events', 0)}")

        # --- Collect JS fetch interceptor captures ---
        js_captures: list[CapturedResponse] = []
        try:
            raw = await tab.evaluate("JSON.stringify(window.__api_captures || [])")
            if raw:
                items = json.loads(raw)
                logger.info(f"JS fetch interceptor captured {len(items)} API calls.")
                for item in items:
                    url = item.get("url", "")
                    if _SKIP_DOMAINS.search(url):
                        continue
                    body = item.get("body")
                    if body is None:
                        continue
                    req_body_raw = item.get("reqBody")
                    req_body = None
                    try:
                        if req_body_raw:
                            req_body = json.loads(req_body_raw)
                    except Exception:
                        pass
                    method = item.get("method", "GET")
                    js_captures.append(CapturedResponse(
                        url=url, status=200, method=method,
                        content_type="application/json", body=body,
                        req_body=req_body,
                    ))
                    if method == "POST" and req_body:
                        logger.info(f"[JS POST] {url} <- {json.dumps(req_body)[:300]}")
                    else:
                        logger.info(f"[JS] {method} {url}")
        except Exception as exc:
            logger.warning(f"Could not read JS captures: {exc}")

        # JS captures (if any) are a bonus body source for the parser. The primary
        # data path is the captured Altenar request catalog replayed by altenar_api.
        result.responses = js_captures

        # --- Persist the captured Altenar request catalog (URL + headers per method) ---
        logger.info(f"Captured {len(net.altenar_requests)} distinct Altenar endpoints.")
        (DATA_DIR / "altenar_requests.json").write_text(
            json.dumps(net.altenar_requests, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        for k in net.altenar_requests:
            logger.info(f"  altenar endpoint: {k}")

        # --- Export cookies for biahosted + doradobet origins for curl_cffi replay ---
        try:
            all_cookies = await browser.cookies.get_all()
            cookie_dump = []
            for c in all_cookies:
                dom = getattr(c, "domain", "") or ""
                if "biahosted.com" in dom or "doradobet" in dom or "altenar" in dom:
                    cookie_dump.append({
                        "name": getattr(c, "name", ""),
                        "value": getattr(c, "value", ""),
                        "domain": dom,
                        "path": getattr(c, "path", "/"),
                    })
            (DATA_DIR / "altenar_cookies.json").write_text(
                json.dumps(cookie_dump, indent=2, ensure_ascii=False), encoding="utf-8"
            )
            logger.info(f"Saved {len(cookie_dump)} cookies -> data/altenar_cookies.json")
        except Exception as exc:
            logger.warning(f"Could not export cookies: {exc}")

        # --- Extract window.cconfig ---
        try:
            cconfig_raw = await tab.evaluate(
                "JSON.stringify(window.cconfig || {})"
            )
            cconfig = json.loads(cconfig_raw) if cconfig_raw else {}
            if cconfig:
                (DATA_DIR / "window_cconfig.json").write_text(
                    json.dumps(cconfig, indent=2, ensure_ascii=False), encoding="utf-8"
                )
                logger.success("Dumped window.cconfig -> data/window_cconfig.json")
                for k in ("urlApi", "url_api", "apiUrl", "wsUrl", "sportsUrl"):
                    if k in cconfig:
                        logger.info(f"  cconfig.{k} = {cconfig[k]}")
        except Exception as exc:
            logger.warning(f"Could not read window.cconfig: {exc}")

        # --- Extract auth headers from the captured Altenar requests (for replay) ---
        for meta in net.altenar_requests.values():
            for h, v in (meta.get("headers") or {}).items():
                if h.lower() in ("authorization", "x-auth-token", "x-api-key",
                                 "token", "integration", "x-integration"):
                    result.auth_headers[h] = v
                    logger.info(f"Captured auth header: {h}={str(v)[:40]}...")

        result.html = await tab.evaluate("document.documentElement.outerHTML")
        result.final_url = tab.url

        # Save HTML
        (DATA_DIR / "last_page.html").write_text(result.html or "", encoding="utf-8")
        logger.info("Saved page HTML -> data/last_page.html")

        # Save auth artifacts for replay
        if result.auth_headers:
            (DATA_DIR / "auth_headers.json").write_text(
                json.dumps(result.auth_headers, indent=2), encoding="utf-8"
            )

    finally:
        try:
            await browser.stop()
        except Exception:
            pass

    ws_count = len(result.ws_data_messages())
    logger.success(
        f"Captured {len(result.responses)} JSON responses "
        f"({len(result.api_responses())} look like API endpoints) + "
        f"{ws_count} WebSocket messages."
    )
    if not result.api_responses() and result.all_non_tracking():
        logger.warning(
            f"No sports-API HTTP responses found. "
            f"Check data/all_responses.json for raw captures."
        )
    _dump_endpoints(result)
    return result


def _dump_endpoints(result: CaptureResult) -> None:
    catalog = []
    for r in result.api_responses():
        sample = json.dumps(r.body)[:2000]
        catalog.append({
            "url": r.url, "method": r.method, "status": r.status,
            "req_headers": r.req_headers, "sample": sample,
        })
    (DATA_DIR / "discovered_endpoints.json").write_text(
        json.dumps(catalog, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    logger.info(f"Wrote {len(catalog)} endpoints -> data/discovered_endpoints.json")

    all_resp = []
    for r in result.all_non_tracking():
        all_resp.append({
            "url": r.url, "method": r.method, "status": r.status,
            "sample": json.dumps(r.body)[:3000],
        })
    (DATA_DIR / "all_responses.json").write_text(
        json.dumps(all_resp, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    logger.info(f"Wrote {len(all_resp)} total responses -> data/all_responses.json")
