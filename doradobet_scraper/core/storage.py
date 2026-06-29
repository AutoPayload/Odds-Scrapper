"""Persist scraped events to JSON / CSV / SQLite."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone

import pandas as pd
from loguru import logger

from ..config import settings, OUTPUT_DIR
from .models import Event


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")


def save(events: list[Event]) -> None:
    if not events:
        logger.warning("No events to save.")
        return
    fmt = settings.output_format
    stamp = _stamp()
    if fmt in ("json", "all"):
        _save_json(events, stamp)
    if fmt in ("csv", "all"):
        _save_csv(events, stamp)
    if fmt in ("sqlite", "all"):
        _save_sqlite(events)


def _save_json(events: list[Event], stamp: str) -> None:
    path = OUTPUT_DIR / f"odds_{stamp}.json"
    path.write_text(
        json.dumps([e.model_dump(mode="json") for e in events], indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    logger.success(f"Wrote {path}")


def _save_csv(events: list[Event], stamp: str) -> None:
    rows = [row for e in events for row in e.flatten()]
    df = pd.DataFrame(rows)
    path = OUTPUT_DIR / f"odds_{stamp}.csv"
    df.to_csv(path, index=False, encoding="utf-8-sig")
    logger.success(f"Wrote {path} ({len(df)} rows)")


def _save_sqlite(events: list[Event]) -> None:
    rows = [row for e in events for row in e.flatten()]
    df = pd.DataFrame(rows)
    db = OUTPUT_DIR / "odds.db"
    with sqlite3.connect(db) as conn:
        df.to_sql("odds", conn, if_exists="append", index=False)
    logger.success(f"Appended {len(df)} rows -> {db} (table: odds)")
