#!/usr/bin/env python3
"""Camada SQLite leve (stdlib) para persistir leituras e historico do ai-monitor."""

from __future__ import annotations

import json
import os
import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_DB_PATH = Path.home() / "Library" / "Application Support" / "ai-monitor" / "ai_monitor.db"

DEFAULT_ACTIVITY_SCHEDULE: dict[str, Any] = {
    "enabled": True,
    "start_time": "07:00",
    "end_time": "21:00",
    "weekdays": [0, 1, 2, 3, 4, 5, 6],  # 0=Seg .. 6=Dom
}

_TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")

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

CREATE TABLE IF NOT EXISTS settings (
    key        TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS recommendation_logs (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    engine_version TEXT NOT NULL,
    caller         TEXT NOT NULL DEFAULT 'unknown',
    transport      TEXT NOT NULL DEFAULT 'http',
    distribution   TEXT NOT NULL,
    fallback_order TEXT NOT NULL,
    schedule_json  TEXT NOT NULL,
    snapshot_json  TEXT NOT NULL,
    result_json    TEXT NOT NULL,
    created_at     TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_rec_logs_created_at
    ON recommendation_logs(created_at DESC);

CREATE INDEX IF NOT EXISTS idx_rec_logs_version
    ON recommendation_logs(engine_version, id DESC);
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


def _validate_hhmm(value: object, field_name: str) -> str:
    text = str(value).strip()
    if not _TIME_RE.match(text):
        raise ValueError(f"{field_name} invalido (use HH:MM entre 00:00 e 23:59)")
    return text


def validate_activity_schedule(raw: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("activity_schedule deve ser um objeto JSON")

    enabled_raw = raw.get("enabled", DEFAULT_ACTIVITY_SCHEDULE["enabled"])
    if isinstance(enabled_raw, bool):
        enabled = enabled_raw
    elif isinstance(enabled_raw, (int, float)) and enabled_raw in (0, 1):
        enabled = bool(enabled_raw)
    else:
        raise ValueError("enabled deve ser booleano")

    start_time = _validate_hhmm(raw.get("start_time", DEFAULT_ACTIVITY_SCHEDULE["start_time"]), "start_time")
    end_time = _validate_hhmm(raw.get("end_time", DEFAULT_ACTIVITY_SCHEDULE["end_time"]), "end_time")

    weekdays_raw = raw.get("weekdays", DEFAULT_ACTIVITY_SCHEDULE["weekdays"])
    if not isinstance(weekdays_raw, list):
        raise ValueError("weekdays deve ser uma lista de inteiros entre 0 e 6")
    weekdays_set: set[int] = set()
    for item in weekdays_raw:
        if isinstance(item, bool) or not isinstance(item, int):
            raise ValueError("weekdays deve conter apenas inteiros entre 0 (seg) e 6 (dom)")
        if item < 0 or item > 6:
            raise ValueError("weekdays fora do intervalo 0..6")
        weekdays_set.add(item)
    weekdays = sorted(weekdays_set)

    if enabled:
        if not weekdays:
            raise ValueError("Selecione pelo menos um dia da semana quando o horario estiver ativo")
        if start_time == end_time:
            raise ValueError("start_time e end_time devem ser diferentes quando o horario estiver ativo")

    return {
        "enabled": enabled,
        "start_time": start_time,
        "end_time": end_time,
        "weekdays": weekdays,
    }


def get_setting(key: str, default: Any = None, db_path: Path | None = None) -> Any:
    with connect(db_path) as conn:
        row = conn.execute(
            "SELECT value_json FROM settings WHERE key = ?",
            (key,),
        ).fetchone()
    if not row:
        return default
    try:
        return json.loads(row["value_json"])
    except (json.JSONDecodeError, TypeError):
        return default


def set_setting(key: str, value: Any, db_path: Path | None = None) -> dict[str, Any]:
    ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
    serialized = json.dumps(value, ensure_ascii=False)
    with connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO settings (key, value_json, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value_json = excluded.value_json,
                updated_at = excluded.updated_at
            """,
            (key, serialized, ts),
        )
    return {"key": key, "value": value, "updated_at": ts}


def get_activity_schedule(db_path: Path | None = None) -> dict[str, Any]:
    stored = get_setting("activity_schedule", None, db_path=db_path)
    merged = dict(DEFAULT_ACTIVITY_SCHEDULE)
    if isinstance(stored, dict):
        merged.update(stored)
    try:
        return validate_activity_schedule(merged)
    except ValueError:
        return dict(DEFAULT_ACTIVITY_SCHEDULE)


def save_activity_schedule(schedule: dict[str, Any], db_path: Path | None = None) -> dict[str, Any]:
    merged = dict(DEFAULT_ACTIVITY_SCHEDULE)
    if isinstance(schedule, dict):
        merged.update(schedule)
    validated = validate_activity_schedule(merged)
    set_setting("activity_schedule", validated, db_path=db_path)
    return validated


def _rec_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "engine_version": row["engine_version"],
        "caller": row["caller"],
        "transport": row["transport"],
        "distribution": json.loads(row["distribution"]),
        "fallback_order": json.loads(row["fallback_order"]),
        "schedule": json.loads(row["schedule_json"]),
        "snapshot": json.loads(row["snapshot_json"]),
        "result": json.loads(row["result_json"]),
        "created_at": row["created_at"],
    }


def record_recommendation(
    engine_version: str,
    caller: str,
    transport: str,
    distribution: dict[str, int],
    fallback_order: list[str],
    schedule: dict[str, Any],
    snapshot: dict[str, Any],
    result: dict[str, Any],
    created_at: str | None = None,
    db_path: Path | None = None,
) -> dict[str, Any]:
    ts = created_at or datetime.now(timezone.utc).isoformat(timespec="seconds")
    caller_c = str(caller or "unknown")[:64]
    transport_c = str(transport or "http")[:32]
    version_c = str(engine_version)[:32]

    dist_json = json.dumps(distribution, ensure_ascii=False)
    fb_json = json.dumps(fallback_order, ensure_ascii=False)
    sched_json = json.dumps(schedule, ensure_ascii=False)
    snap_json = json.dumps(snapshot, ensure_ascii=False)
    res_json = json.dumps(result, ensure_ascii=False)

    with connect(db_path) as conn:
        cur = conn.execute(
            """
            INSERT INTO recommendation_logs
                (engine_version, caller, transport, distribution, fallback_order, schedule_json, snapshot_json, result_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (version_c, caller_c, transport_c, dist_json, fb_json, sched_json, snap_json, res_json, ts),
        )
        row_id = cur.lastrowid

    return {
        "id": row_id,
        "engine_version": version_c,
        "caller": caller_c,
        "transport": transport_c,
        "distribution": distribution,
        "fallback_order": fallback_order,
        "schedule": schedule,
        "snapshot": snapshot,
        "result": result,
        "created_at": ts,
    }


def get_recommendation_history(
    limit: int = 50,
    engine_version: str | None = None,
    caller: str | None = None,
    db_path: Path | None = None,
) -> list[dict[str, Any]]:
    limit_c = max(1, min(200, int(limit)))
    clauses: list[str] = []
    params: list[Any] = []
    if engine_version:
        clauses.append("engine_version = ?")
        params.append(str(engine_version).strip())
    if caller:
        clauses.append("caller = ?")
        params.append(str(caller).strip())

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(limit_c)

    with connect(db_path) as conn:
        rows = conn.execute(
            f"""
            SELECT id, engine_version, caller, transport, distribution, fallback_order,
                   schedule_json, snapshot_json, result_json, created_at
            FROM recommendation_logs
            {where_sql}
            ORDER BY id DESC
            LIMIT ?
            """,
            tuple(params),
        ).fetchall()
    return [_rec_row_to_dict(r) for r in rows]


def get_recommendation_versions(db_path: Path | None = None) -> list[str]:
    with connect(db_path) as conn:
        rows = conn.execute(
            "SELECT DISTINCT engine_version FROM recommendation_logs ORDER BY engine_version DESC"
        ).fetchall()
    return [str(r["engine_version"]) for r in rows]
