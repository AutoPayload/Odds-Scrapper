"""Turn captured JSON payloads into Event/Market/Selection models.

Because the exact API schema is only known after the first capture run, this
parser is *generic*: it walks arbitrary JSON looking for structures that smell
like events (team names + odds). Once you inspect data/discovered_endpoints.json
and know doradobet's real schema, tighten `parse_known_schema` for clean output.
"""
from __future__ import annotations

from typing import Any, Iterable

from loguru import logger

from .models import Event, Market, Selection

# Field-name candidates seen across common sportsbook feeds.
_HOME_KEYS = ("home", "homeTeam", "team1", "competitor1", "localTeam", "home_name")
_AWAY_KEYS = ("away", "awayTeam", "team2", "competitor2", "visitorTeam", "away_name")
_ODDS_KEYS = ("odds", "price", "value", "coefficient", "rate", "decimal", "k")
_NAME_KEYS = ("name", "title", "caption", "label", "outcome", "type")
_SPORT_KEYS = ("sport", "sportName", "category")
_LEAGUE_KEYS = ("league", "tournament", "competition", "championship", "groupName")


def _first(d: dict, keys: Iterable[str]) -> Any:
    for k in keys:
        if k in d and d[k] not in (None, ""):
            return d[k]
    return None


def _looks_like_event(d: dict) -> bool:
    return bool(_first(d, _HOME_KEYS)) and bool(_first(d, _AWAY_KEYS))


def _to_float(v: Any) -> float | None:
    try:
        f = float(v)
        return f if f > 1.0 else None  # decimal odds are > 1.0
    except (TypeError, ValueError):
        return None


def _walk(node: Any):
    """Yield every dict in a nested JSON structure."""
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from _walk(v)
    elif isinstance(node, list):
        for item in node:
            yield from _walk(item)


def _extract_markets(event_dict: dict) -> list[Market]:
    markets: list[Market] = []
    for sub in _walk(event_dict):
        # A market usually has a name + a list of selections each carrying odds.
        for key, val in sub.items():
            if isinstance(val, list) and val and isinstance(val[0], dict):
                sels = []
                for item in val:
                    odds = _to_float(_first(item, _ODDS_KEYS))
                    if odds is None:
                        continue
                    sels.append(Selection(
                        name=str(_first(item, _NAME_KEYS) or "?"),
                        odds=odds,
                        handicap=str(item.get("handicap")) if item.get("handicap") else None,
                    ))
                if sels:
                    markets.append(Market(name=str(_first(sub, _NAME_KEYS) or key),
                                          selections=sels))
    # de-dup by (name, #selections)
    seen, unique = set(), []
    for m in markets:
        sig = (m.name, len(m.selections))
        if sig not in seen:
            seen.add(sig)
            unique.append(m)
    return unique


def parse_generic(payloads: list[Any], source_url: str = "") -> list[Event]:
    """Best-effort extraction from unknown JSON schemas."""
    events: list[Event] = []
    for payload in payloads:
        for node in _walk(payload):
            if not _looks_like_event(node):
                continue
            home = _first(node, _HOME_KEYS)
            away = _first(node, _AWAY_KEYS)
            ev = Event(
                event_id=str(node.get("id") or node.get("eventId") or "") or None,
                sport=_stringify(_first(node, _SPORT_KEYS)),
                league=_stringify(_first(node, _LEAGUE_KEYS)),
                home=_stringify(home),
                away=_stringify(away),
                start_time=_stringify(node.get("startTime") or node.get("date")
                                      or node.get("kickoff")),
                is_live=bool(node.get("live") or node.get("isLive") or node.get("inplay")),
                markets=_extract_markets(node),
                source_url=source_url,
            )
            events.append(ev)
    # de-dup events by (home, away, start)
    seen, unique = set(), []
    for e in events:
        sig = (e.home, e.away, e.start_time)
        if sig not in seen:
            seen.add(sig)
            unique.append(e)
    logger.info(f"Parsed {len(unique)} unique events (generic).")
    return unique


def _stringify(v: Any) -> str | None:
    if v is None:
        return None
    if isinstance(v, dict):
        return str(_first(v, _NAME_KEYS) or v)
    return str(v)


def _index(items: list, key: str = "id") -> dict:
    return {it[key]: it for it in items if isinstance(it, dict) and key in it}


def _parse_altenar_payload(data: dict, source_url: str) -> list[Event]:
    """Join Altenar's relational payload (events/markets/odds + lookups) into Events.

    Shape (from data/altenar_GetTopEvents.json):
      events[]:  {id, name "Home vs. Away", startDate, liveTime, status,
                  sportId, catId, champId, marketIds[], competitorIds[]}
      markets[]: {id, name, typeId, oddIds[]}
      odds[]:    {id, name, price, typeId, competitorId}
      sports[] / categories[] / champs[]: lookup tables by id
    """
    markets_by_id = _index(data.get("markets", []))
    odds_by_id = _index(data.get("odds", []))
    sports_by_id = _index(data.get("sports", []))
    champs_by_id = _index(data.get("champs", []))

    events: list[Event] = []
    for ev in data.get("events", []):
        if not isinstance(ev, dict):
            continue
        name = ev.get("name") or ""
        home = away = None
        if " vs. " in name:
            home, away = (p.strip() for p in name.split(" vs. ", 1))
        elif " vs " in name:
            home, away = (p.strip() for p in name.split(" vs ", 1))

        markets: list[Market] = []
        for mid in ev.get("marketIds", []):
            m = markets_by_id.get(mid)
            if not m:
                continue
            sels = []
            for oid in m.get("oddIds", []):
                o = odds_by_id.get(oid)
                if not o:
                    continue
                price = o.get("price")
                sels.append(Selection(
                    name=str(o.get("name") or "?"),
                    odds=float(price) if isinstance(price, (int, float)) else None,
                ))
            if sels:
                markets.append(Market(name=str(m.get("name") or "?"), selections=sels))

        sport = sports_by_id.get(ev.get("sportId"), {}).get("name")
        league = champs_by_id.get(ev.get("champId"), {}).get("name")
        events.append(Event(
            event_id=str(ev.get("id")) if ev.get("id") is not None else None,
            sport=sport,
            league=league,
            home=home,
            away=away,
            start_time=ev.get("startDate"),
            is_live=bool(ev.get("liveTime")) or ev.get("status") == 1,
            markets=markets,
            source_url=source_url,
        ))
    return events


def parse_altenar(payloads: list[Any], source_url: str = "") -> list[Event]:
    """Parse Altenar GetTopEvents/GetEvents relational payloads into Events.

    Falls back to the generic walker for any payload that isn't the expected
    Altenar shape (e.g. a future endpoint with nested events)."""
    events: list[Event] = []
    for payload in payloads:
        if isinstance(payload, dict) and "events" in payload and "odds" in payload:
            events.extend(_parse_altenar_payload(payload, source_url))
        else:
            events.extend(parse_generic([payload], source_url=source_url))

    # de-dup by (home, away, start)
    seen, unique = set(), []
    for e in events:
        sig = (e.home, e.away, e.start_time)
        if sig not in seen:
            seen.add(sig)
            unique.append(e)
    logger.info(f"Parsed {len(unique)} events (altenar).")
    return unique


def parse_known_schema(payloads: list[Any], source_url: str = "") -> list[Event]:
    """Placeholder for a tightened parser once doradobet's schema is known.

    Inspect data/discovered_endpoints.json, identify the events endpoint, and
    map its fields here for clean, stable output. Falls back to generic for now.
    """
    return parse_generic(payloads, source_url)
