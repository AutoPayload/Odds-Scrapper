"""Typed data models for scraped odds."""
from __future__ import annotations

from datetime import datetime, timezone

from pydantic import BaseModel, Field


def _now() -> datetime:
    return datetime.now(timezone.utc)


class Selection(BaseModel):
    """A single outcome you can bet on, e.g. 'Home win @ 2.10'."""
    name: str
    odds: float | None = None
    handicap: str | None = None


class Market(BaseModel):
    """A market groups selections, e.g. '1X2', 'Over/Under 2.5'."""
    name: str
    selections: list[Selection] = Field(default_factory=list)


class Event(BaseModel):
    """A sporting event with its markets."""
    event_id: str | None = None
    sport: str | None = None
    league: str | None = None
    home: str | None = None
    away: str | None = None
    start_time: str | None = None
    is_live: bool = False
    markets: list[Market] = Field(default_factory=list)
    source_url: str | None = None
    scraped_at: datetime = Field(default_factory=_now)

    def flatten(self) -> list[dict]:
        """One row per selection — convenient for CSV / dataframes."""
        rows: list[dict] = []
        base = {
            "event_id": self.event_id, "sport": self.sport, "league": self.league,
            "home": self.home, "away": self.away, "start_time": self.start_time,
            "is_live": self.is_live, "scraped_at": self.scraped_at.isoformat(),
        }
        if not self.markets:
            rows.append({**base, "market": None, "selection": None, "odds": None})
        for m in self.markets:
            for s in m.selections:
                rows.append({**base, "market": m.name, "selection": s.name,
                             "odds": s.odds, "handicap": s.handicap})
        return rows
