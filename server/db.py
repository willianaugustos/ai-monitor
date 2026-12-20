#!/usr/bin/env python3
"""Camada SQLite leve (stdlib) para persistir leituras e historico do ai-monitor."""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_DB_PATH = Path.home() / "Library" / "Application Support" / "ai-monitor" / "ai_monitor.db"

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS readings (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    provider    TEXT NOT NULL,
    label       TEXT NOT NULL,
    rem_5h      INTEGER NOT NULL,
    rem_7d      INTEGER NOT NULL,
    reset_5h    TEXT NOT NULL DEFAULT '',
    reset_7d    TEXT NOT NULL DEFAULT '',
    source      TEXT NOT NULL,
    ok          INTEGER NOT NULL DEFAULT 1,
    error       TEXT NOT NULL DEFAULT '',
    recorded_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_readings_provider_id
    ON readings(provider, id DESC);

CREATE INDEX IF NOT EXISTS idx_readings_recorded_at
    ON readings(recorded_at DESC);
"""


def get_db_path() -> Path:
    env_path = os.environ.get("DB_PATH", "").strip()
    return Path(env_path) if env_path else DEFAULT_DB_PATH


@contextmanager
def connect(db_path: Path | None = None) -> Iterator[sqlite3.Connection]:
    path = db_path or get_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=5.0)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.executescript(SCHEMA_SQL)
        with conn:
            yield conn
    finally:
        conn.close()


def clamp_pct(val: float) -> int:
    return max(0, min(100, int(round(val))))


def record_reading(
    provider: str,
    label: str,
    rem_5h: int,
    rem_7d: int,
    source: str,
    reset_5h: str = "",
    reset_7d: str = "",
    ok: bool = True,
    error: str = "",
    recorded_at: str | None = None,
    db_path: Path | None = None,
) -> dict[str, Any]:
    ts = recorded_at or datetime.now(timezone.utc).isoformat(timespec="seconds")
    rem_5h_c = clamp_pct(rem_5h)
    rem_7d_c = clamp_pct(rem_7d)
    label_c = str(label)[:8]
    err_c = str(error)[:200]

    with connect(db_path) as conn:
        cur = conn.execute(
            """
            INSERT INTO readings
                (provider, label, rem_5h, rem_7d, reset_5h, reset_7d, source, ok, error, recorded_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (provider, label_c, rem_5h_c, rem_7d_c, reset_5h, reset_7d, source, 1 if ok else 0, err_c, ts),
        )
        row_id = cur.lastrowid

    return {
        "id": provider,
        "row_id": row_id,
        "label": label_c,
        "rem_5h": rem_5h_c,
        "rem_7d": rem_7d_c,
        "reset_5h": reset_5h,
        "reset_7d": reset_7d,
        "source": source,
        "ok": ok,
        "error": err_c,
        "recorded_at": ts,
    }


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    item: dict[str, Any] = {
        "id": row["provider"],
        "label": row["label"],
        "rem_5h": row["rem_5h"],
        "rem_7d": row["rem_7d"],
        "reset_5h": row["reset_5h"],
        "reset_7d": row["reset_7d"],
        "source": row["source"],
        "ok": bool(row["ok"]),
        "recorded_at": row["recorded_at"],
    }
    if row["error"]:
        item["error"] = row["error"]
    return item


def get_latest(provider: str, db_path: Path | None = None) -> dict[str, Any] | None:
    with connect(db_path) as conn:
        row = conn.execute(
            """
            SELECT provider, label, rem_5h, rem_7d, reset_5h, reset_7d, source, ok, error, recorded_at
            FROM readings
            WHERE provider = ?
            ORDER BY id DESC
            LIMIT 1
            """,
            (provider,),
        ).fetchone()
    return _row_to_dict(row) if row else None


def get_history(
    provider: str | None = None,
    limit: int = 50,
    db_path: Path | None = None,
) -> list[dict[str, Any]]:
    limit_c = max(1, min(1000, int(limit)))
    with connect(db_path) as conn:
        if provider:
            rows = conn.execute(
                """
                SELECT provider, label, rem_5h, rem_7d, reset_5h, reset_7d, source, ok, error, recorded_at
                FROM readings
                WHERE provider = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (provider, limit_c),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT provider, label, rem_5h, rem_7d, reset_5h, reset_7d, source, ok, error, recorded_at
                FROM readings
                ORDER BY id DESC
                LIMIT ?
                """,
                (limit_c,),
            ).fetchall()
    return [_row_to_dict(r) for r in rows]
