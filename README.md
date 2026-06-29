# Doradobet Odds Scraper

A robust, stealth-oriented scraper for **doradobet.com**. Instead of scraping
brittle rendered HTML, it captures the site's own backend **JSON/XHR API** calls
inside a hardened browser, then lets you replay those endpoints directly at speed.

## Why this design

`doradobet.com/home` is a marketing shell; the real odds are loaded by a
JavaScript sportsbook front-end that calls a backend JSON API (the common pattern
for Altenar / Digitain / Kambi-style platforms). So the scraper works in two stages:

1. **Capture** — drive a stealth Chromium session, let the page fire its odds
   requests, and record every JSON response. Discovered endpoints are saved to
   `data/discovered_endpoints.json`.
2. **Replay** — once you know the real endpoints, fetch them directly with `httpx`
   (HTTP/2, captured cookies, realistic headers). No browser needed → fast & cheap.

## Anti-detection ("don't get caught") techniques

| Technique | Where |
|---|---|
| `navigator.webdriver` / headless tells patched | `core/stealth.py` init script + `playwright-stealth` |
| Coherent fingerprint (UA + `es-PE` locale + `America/Lima` TZ + viewport) | `core/stealth.py` |
| Rotating realistic user agents | `fake-useragent` |
| Human pacing: randomized delays, mouse jitter, scrolling | `human_pause`, `human_browse` |
| Proxy rotation (single or `proxies.txt`) | `config.py`, both clients |
| Persistent session (cookies/localStorage) → looks like a returning user | `data/session_state.json` |
| `--disable-blink-features=AutomationControlled` launch flag | `core/capture.py` |
| Exponential-backoff retries (don't hammer on failure) | `core/api_client.py` (tenacity) |

> ⚠️ **Use responsibly.** Scrape only public odds data, keep rates modest, respect
> the site's Terms of Service and local law. These techniques reduce trivial bot
> signals; they are not a license to overload the service.

## Setup

```bash
python -m venv .venv
.venv\Scripts\activate            # Windows (PowerShell: .venv\Scripts\Activate.ps1)
pip install -r requirements.txt
playwright install chromium
copy .env.example .env            # then edit values
```

## Usage

```bash
# 1) Discover the API endpoints the page uses (inspect data/discovered_endpoints.json)
python -m doradobet_scraper.main discover

# 2) Full run: capture + parse + save odds to output/
python -m doradobet_scraper.main capture

# 3) After you know the endpoints, fast browser-free fetch:
python -m doradobet_scraper.main replay
```

Outputs land in `doradobet_scraper/output/` as timestamped JSON + CSV and an
appended SQLite table (`odds.db`). Control format via `OUTPUT_FORMAT` in `.env`.

## Tuning the parser

The first run uses a **generic** parser (`parse_generic`) that walks arbitrary
JSON for event/odds shapes. After you inspect `data/discovered_endpoints.json`
and learn doradobet's real schema, map its fields in
`core/parser.py::parse_known_schema` for clean, stable output.

## Project layout

```
doradobet_scraper/
  main.py            # CLI: capture | discover | replay
  config.py          # env-driven settings
  core/
    stealth.py       # anti-detection fingerprinting + human behavior
    capture.py       # browser run + JSON traffic interception
    api_client.py    # fast httpx replay of discovered endpoints
    parser.py        # JSON -> Event/Market/Selection
    models.py        # pydantic data models
    storage.py       # JSON / CSV / SQLite export
```

## Scheduling

Run periodically (e.g. Windows Task Scheduler) with `replay` for low overhead,
and an occasional `capture` to refresh cookies/endpoints.
```bash
schtasks /create /tn "DoradobetOdds" /tr "D:\Proyectos\Odds Scrapper\.venv\Scripts\python.exe -m doradobet_scraper.main replay" /sc minute /mo 5
```
# Odds-Scrapper
