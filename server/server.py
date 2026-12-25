#!/usr/bin/env python3
"""Servidor local leve com historico SQLite para monitorar limites (5H / 7D restante).

Fontes:
- OpenAI: `~/.codex/sessions/**/*.jsonl` (`payload.rate_limits`, gravado no SQLite a cada poll)
- Claude: `server/claude_statusline.py` (gravado no SQLite via statusLine do Claude Code)
- Gemini: `agy usage --json` (gravado no SQLite a cada poll)

Endpoints:
- GET  /api/status                      -> snapshot atual dos 3 provedores (para o ESP32)
- GET  /api/history?provider=&limit=50  -> historico persistido no SQLite
- GET  /api/refresh                     -> forca nova coleta dos provedores agora
- GET  /api/recommendation              -> distribuicao recomendada (engine versionada)
- GET  /api/recommendation/history      -> historico auditado de recomendacoes
- GET  /api/settings/activity           -> configuracao de horarios de atividade
- POST/PUT /api/settings/activity       -> salva configuracao de horarios de atividade
- POST /mcp                             -> servidor MCP (Streamable HTTP JSON-RPC 2.0)
- POST /api/manual                      -> registra leitura manual no SQLite
- GET  /health                          -> health check
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse
from urllib.request import Request, urlopen

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))
import db  # noqa: E402
import mcp_core  # noqa: E402
import recommender  # noqa: E402

ENV_PATH = BASE_DIR / ".env"
CONFIG_PATH = BASE_DIR / "config.json"
INDEX_HTML_PATH = BASE_DIR / "static" / "index.html"


def load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def load_config() -> dict[str, Any]:
    if not CONFIG_PATH.exists():
        return {
            "openai": {"label": "OpenAI", "rem_5h": 28, "rem_7d": 66},
            "anthropic": {"label": "Claude", "rem_5h": 9, "rem_7d": 39},
            "gemini": {"label": "Gemini", "rem_5h": 100, "rem_7d": 100},
        }
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def find_agy_bin() -> str | None:
    configured = os.environ.get("AGY_BIN", "").strip()
    if configured and Path(configured).exists():
        return configured
    found = shutil.which("agy")
    if found:
        return found
    fallback = Path.home() / ".local" / "bin" / "agy"
    if fallback.exists():
        return str(fallback)
    return None


def epoch_to_iso(val: object) -> str:
    if val is None:
        return ""
    if isinstance(val, (int, float)):
        return datetime.fromtimestamp(float(val), tz=timezone.utc).isoformat(timespec="seconds")
    return str(val)


def parse_iso_utc(raw: str) -> datetime | None:
    text = raw.strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def compute_days_until_reset(reset_iso: str, now_local: datetime | None = None) -> int | None:
    """Retorna quantos dias faltam de hoje ate a data local do reset (0..9), ou None."""
    dt = parse_iso_utc(reset_iso)
    if dt is None:
        return None

    ref = now_local if now_local is not None else datetime.now().astimezone()
    if ref.tzinfo is None:
        ref = ref.astimezone()

    reset_local = dt.astimezone(ref.tzinfo)
    if reset_local <= ref:
        return 0
    days = (reset_local.date() - ref.date()).days
    return max(0, min(9, days))


def poll_openai_oauth_to_db(label: str) -> dict[str, Any]:
    auth_path = Path.home() / ".codex" / "auth.json"
    if not auth_path.exists():
        raise FileNotFoundError("~/.codex/auth.json nao encontrado")

    auth = json.loads(auth_path.read_text(encoding="utf-8"))
    tokens = auth.get("tokens") or {}
    token = str(tokens.get("access_token", "")).strip()
    account_id = str(tokens.get("account_id", "")).strip()
    if not token:
        raise ValueError("access_token ausente em ~/.codex/auth.json")

    headers = {
        "Authorization": f"Bearer {token}",
        "User-Agent": "codex-cli",
    }
    if account_id:
        headers["ChatGPT-Account-Id"] = account_id

    req = Request("https://chatgpt.com/backend-api/wham/usage", headers=headers)
    with urlopen(req, timeout=15) as resp:
        payload = json.loads(resp.read().decode("utf-8"))

    rl = payload.get("rate_limit") or {}
    primary = rl.get("primary_window") or {}
    secondary = rl.get("secondary_window") or {}
    if not primary and not secondary:
        raise ValueError("primary_window/secondary_window ausentes em wham/usage")

    rem_5h = db.clamp_pct(100.0 - float(primary.get("used_percent", 0.0))) if primary else 100
    rem_7d = db.clamp_pct(100.0 - float(secondary.get("used_percent", 0.0))) if secondary else 100
    reset_5h = epoch_to_iso(primary.get("reset_at"))
    reset_7d = epoch_to_iso(secondary.get("reset_at"))

    return db.record_reading(
        provider="openai",
        label=label,
        rem_5h=rem_5h,
        rem_7d=rem_7d,
        reset_5h=reset_5h,
        reset_7d=reset_7d,
        source="codex_oauth",
        ok=True,
    )


def fetch_openai_reset_credits() -> list[dict[str, Any]]:
    """Lista redefinicoes de limite (reset credits) disponiveis na conta OpenAI/Codex."""
    auth_path = Path.home() / ".codex" / "auth.json"
    auth = json.loads(auth_path.read_text(encoding="utf-8"))
    tokens = auth.get("tokens") or {}
    token = str(tokens.get("access_token", "")).strip()
    account_id = str(tokens.get("account_id", "")).strip()
    if not token:
        raise ValueError("access_token ausente em ~/.codex/auth.json")

    headers = {"Authorization": f"Bearer {token}", "User-Agent": "codex-cli"}
    if account_id:
        headers["ChatGPT-Account-Id"] = account_id

    req = Request("https://chatgpt.com/backend-api/wham/rate-limit-reset-credits", headers=headers)
    with urlopen(req, timeout=15) as resp:
        payload = json.loads(resp.read().decode("utf-8"))

    now_utc = datetime.now(timezone.utc)
    items: list[dict[str, Any]] = []
    for c in payload.get("credits") or []:
        if c.get("status") != "available":
            continue
        exp = parse_iso_utc(str(c.get("expires_at") or ""))
        if exp is not None and exp <= now_utc:
            continue
        items.append({
            "reset_type": str(c.get("reset_type") or ""),
            "expires_at": exp.isoformat(timespec="seconds") if exp else "",
        })
    items.sort(key=lambda i: i["expires_at"] or "9999")
    return items


def poll_openai_codex_to_db(label: str) -> dict[str, Any] | None:
    sessions_root = Path.home() / ".codex" / "sessions"
    if not sessions_root.exists():
        raise FileNotFoundError("Diretorio ~/.codex/sessions nao encontrado")

    files = sorted(sessions_root.rglob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
    last_rl: dict[str, Any] | None = None
    last_ts = ""

    for f in files[:10]:
        try:
            with f.open(encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if "rate_limits" not in line:
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    rl = (obj.get("payload") or {}).get("rate_limits")
                    if isinstance(rl, dict) and (rl.get("primary") or rl.get("secondary")):
                        ts = str(obj.get("timestamp", ""))
                        if ts >= last_ts:
                            last_rl = rl
                            last_ts = ts
        except OSError:
            continue
        if last_rl is not None:
            break

    if not last_rl:
        raise ValueError("Nenhum objeto rate_limits encontrado em ~/.codex/sessions")

    primary = last_rl.get("primary") or {}
    secondary = last_rl.get("secondary") or {}

    rem_5h = db.clamp_pct(100.0 - float(primary.get("used_percent", 0.0))) if primary else 100
    rem_7d = db.clamp_pct(100.0 - float(secondary.get("used_percent", 0.0))) if secondary else 100
    reset_5h = epoch_to_iso(primary.get("resets_at"))
    reset_7d = epoch_to_iso(secondary.get("resets_at"))

    latest = db.get_latest("openai")
    if (
        latest
        and latest.get("source") == "codex_sessions"
        and latest.get("recorded_at") == last_ts
    ):
        return latest

    return db.record_reading(
        provider="openai",
        label=label,
        rem_5h=rem_5h,
        rem_7d=rem_7d,
        reset_5h=reset_5h,
        reset_7d=reset_7d,
        source="codex_sessions",
        ok=True,
        recorded_at=last_ts or None,
    )


def poll_gemini_to_db(label: str) -> dict[str, Any]:
    agy_bin = find_agy_bin()
    if not agy_bin:
        raise FileNotFoundError("CLI 'agy' nao encontrado")

    proc = subprocess.run(
        [agy_bin, "usage", "--json"],
        capture_output=True,
        text=True,
        timeout=25,
        check=True,
    )
    payload = json.loads(proc.stdout)
    groups = payload.get("command", {}).get("data", {}).get("groups", [])

    rem_5h: int | None = None
    rem_7d: int | None = None
    reset_5h = ""
    reset_7d = ""

    for group in groups:
        if "gemini" not in str(group.get("name", "")).lower():
            continue
        for bucket in group.get("buckets", []):
            window = str(bucket.get("window", "")).lower()
            frac = bucket.get("remaining_fraction")
            if frac is None:
                continue
            pct = db.clamp_pct(float(frac) * 100.0)
            reset = str(bucket.get("reset_time", ""))
            if window == "5h":
                rem_5h = pct
                reset_5h = reset
            elif window == "weekly":
                rem_7d = pct
                reset_7d = reset

    if rem_5h is None and rem_7d is None:
        raise ValueError("Buckets de quota do Gemini nao encontrados em agy usage --json")

    return db.record_reading(
        provider="gemini",
        label=label,
        rem_5h=rem_5h if rem_5h is not None else 0,
        rem_7d=rem_7d if rem_7d is not None else 0,
        reset_5h=reset_5h,
        reset_7d=reset_7d,
        source="agy",
        ok=True,
    )


def poll_claude_oauth_to_db(label: str) -> dict[str, Any]:
    raw = subprocess.check_output(
        ["security", "find-generic-password", "-s", "Claude Code-credentials", "-w"],
        text=True,
        timeout=5,
    ).strip()
    creds = json.loads(raw)
    token = str((creds.get("claudeAiOauth") or {}).get("accessToken", "")).strip()
    if not token:
        raise ValueError("Token OAuth do Claude Code nao encontrado no Keychain")

    req = Request(
        "https://api.anthropic.com/api/oauth/usage",
        headers={
            "Authorization": f"Bearer {token}",
            "anthropic-beta": "oauth-2025-04-20",
            "User-Agent": "claude-code/2.0.32",
        },
    )
    with urlopen(req, timeout=15) as resp:
        payload = json.loads(resp.read().decode("utf-8"))

    five = payload.get("five_hour") or {}
    week = payload.get("seven_day") or {}
    if five.get("utilization") is None and week.get("utilization") is None:
        raise ValueError("Campos five_hour/seven_day ausentes em api/oauth/usage")

    rem_5h = db.clamp_pct(100.0 - float(five.get("utilization", 0.0)))
    rem_7d = db.clamp_pct(100.0 - float(week.get("utilization", 0.0)))
    reset_5h = str(five.get("resets_at") or "")
    reset_7d = str(week.get("resets_at") or "")

    return db.record_reading(
        provider="anthropic",
        label=label,
        rem_5h=rem_5h,
        rem_7d=rem_7d,
        reset_5h=reset_5h,
        reset_7d=reset_7d,
        source="claude_oauth",
        ok=True,
    )


def get_provider_from_db_or_config(provider: str, cfg: dict[str, Any]) -> dict[str, Any]:
    latest = db.get_latest(provider)
    if latest is not None:
        return latest

    p_cfg = cfg.get(provider, {})
    default_label = "Claude" if provider == "anthropic" else provider.title()
    return {
        "id": provider,
        "label": str(p_cfg.get("label", default_label))[:8],
        "rem_5h": db.clamp_pct(float(p_cfg.get("rem_5h", 0))),
        "rem_7d": db.clamp_pct(float(p_cfg.get("rem_7d", 0))),
        "reset_5h": str(p_cfg.get("reset_5h", "")),
        "reset_7d": str(p_cfg.get("reset_7d", "")),
        "source": "config_fallback",
        "ok": True,
        "recorded_at": "",
    }


class MonitorState:
    def __init__(self, poll_interval_sec: int) -> None:
        self.poll_interval_sec = poll_interval_sec
        self._lock = threading.Lock()
        self._last_poll_error: dict[str, str] = {}
        self._openai_reset_credits: list[dict[str, Any]] | None = None

    def poll(self) -> None:
        cfg = load_config()
        try:
            credits = fetch_openai_reset_credits()
            with self._lock:
                self._openai_reset_credits = credits
        except Exception:
            with self._lock:
                self._openai_reset_credits = None
        openai_label = str(cfg.get("openai", {}).get("label", "OpenAI"))[:8]
        try:
            try:
                poll_openai_oauth_to_db(openai_label)
            except Exception:
                poll_openai_codex_to_db(openai_label)
            with self._lock:
                self._last_poll_error.pop("openai", None)
        except Exception as exc:
            with self._lock:
                self._last_poll_error["openai"] = str(exc)[:120]

        gemini_label = str(cfg.get("gemini", {}).get("label", "Gemini"))[:8]
        try:
            poll_gemini_to_db(gemini_label)
            with self._lock:
                self._last_poll_error.pop("gemini", None)
        except Exception as exc:
            with self._lock:
                self._last_poll_error["gemini"] = str(exc)[:120]

        claude_label = str(cfg.get("anthropic", {}).get("label", "Claude"))[:8]
        try:
            poll_claude_oauth_to_db(claude_label)
            with self._lock:
                self._last_poll_error.pop("anthropic", None)
        except Exception as exc:
            with self._lock:
                self._last_poll_error["anthropic"] = str(exc)[:120]

    def build_snapshot(self) -> dict[str, Any]:
        cfg = load_config()
        providers = [
            get_provider_from_db_or_config("openai", cfg),
            get_provider_from_db_or_config("anthropic", cfg),
            get_provider_from_db_or_config("gemini", cfg),
        ]
        with self._lock:
            errors = dict(self._last_poll_error)
            reset_credits = None if self._openai_reset_credits is None else list(self._openai_reset_credits)
        now_local = datetime.now().astimezone()
        now_utc = now_local.astimezone(timezone.utc)
        for p in providers:
            if p["id"] == "openai" and reset_credits is not None:
                live = [
                    c for c in reset_credits
                    if not c["expires_at"] or (parse_iso_utc(c["expires_at"]) or now_utc) > now_utc
                ]
                p["reset_credits"] = {"available": len(live), "items": live}
            if p["id"] in errors:
                p["last_error"] = errors[p["id"]]
            r5 = parse_iso_utc(str(p.get("reset_5h", "")))
            if r5 is not None and r5 <= now_utc:
                p["rem_5h"] = 100
            r7 = parse_iso_utc(str(p.get("reset_7d", "")))
            if r7 is not None and r7 <= now_utc:
                p["rem_7d"] = 100
            p["days_7d"] = compute_days_until_reset(str(p.get("reset_7d", "")), now_local)

        return {
            "updated_at": now_local.replace(tzinfo=None).isoformat(timespec="seconds"),
            "clock": now_local.strftime("%H:%M"),
            "poll_interval_sec": self.poll_interval_sec,
            "db_path": str(db.get_db_path()),
            "providers": providers,
        }

    def snapshot_is_stale(self, snapshot: dict[str, Any], max_age_sec: int) -> bool:
        now_utc = datetime.now(timezone.utc)
        providers = snapshot.get("providers") or []
        if not providers:
            return True
        for p in providers:
            rec_utc = parse_iso_utc(str(p.get("recorded_at", "")))
            if rec_utc is None:
                return True
            age_sec = (now_utc - rec_utc).total_seconds()
            if age_sec > max_age_sec:
                return True
        return False

    def get_fresh_snapshot(
        self,
        force_refresh: bool = False,
        max_age_sec: int | None = None,
    ) -> dict[str, Any]:
        if force_refresh:
            self.poll()
            return self.build_snapshot()
        snap = self.build_snapshot()
        if max_age_sec is not None and self.snapshot_is_stale(snap, max_age_sec):
            self.poll()
            return self.build_snapshot()
        return snap

    def build_recommendation(
        self,
        force_refresh: bool = False,
        max_age_sec: int | None = None,
        record: bool = False,
        caller: str = "web",
        transport: str = "http",
    ) -> dict[str, Any]:
        snap = self.get_fresh_snapshot(force_refresh=force_refresh, max_age_sec=max_age_sec)
        schedule = db.get_activity_schedule()
        result = recommender.recommend(
            snap,
            schedule,
            poll_interval_sec=self.poll_interval_sec,
        )
        if record:
            log_entry = db.record_recommendation(
                engine_version=result["engine_version"],
                caller=caller,
                transport=transport,
                distribution=result["distribution"],
                fallback_order=result["fallback_order"],
                schedule=schedule,
                snapshot=snap,
                result=result,
            )
            result["log_id"] = log_entry["id"]
        return result


def make_handler(state: MonitorState) -> type[BaseHTTPRequestHandler]:
    mcp_handler = mcp_core.McpSessionHandler(
        get_snapshot=state.get_fresh_snapshot,
        get_schedule=db.get_activity_schedule,
        transport="mcp_http",
    )

    class Handler(BaseHTTPRequestHandler):
        def _send_json(self, code: int, payload: Any) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_empty(self, code: int) -> None:
            self.send_response(code)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _send_html(self, code: int, path: Path) -> None:
            if not path.exists():
                self._send_json(404, {"error": "dashboard_not_found"})
                return
            body = path.read_bytes()
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            return json.loads(raw.decode("utf-8"))

        def _activity_payload(self, schedule: dict[str, Any]) -> dict[str, Any]:
            now_local = datetime.now().astimezone()
            return {
                "schedule": schedule,
                "active_now": recommender.is_within_active_hours(now_local, schedule),
                "schedule_metrics": recommender.schedule_summary(schedule),
                "timezone": now_local.tzname() or str(now_local.utcoffset() or ""),
            }

        def _save_activity_settings(self) -> None:
            try:
                body = self._read_json_body()
                saved = db.save_activity_schedule(body)
                payload = self._activity_payload(saved)
                payload["recommendation"] = state.build_recommendation(record=False)
                self._send_json(200, payload)
            except Exception as exc:
                self._send_json(400, {"error": str(exc)})

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path in {"/", "/history", "/index.html"}:
                self._send_html(200, INDEX_HTML_PATH)
                return
            if parsed.path == "/api/status":
                self._send_json(200, state.build_snapshot())
                return
            if parsed.path == "/api/refresh":
                state.poll()
                self._send_json(200, state.build_snapshot())
                return
            if parsed.path == "/api/recommendation":
                qs = parse_qs(parsed.query)
                force_refresh = qs.get("refresh", ["0"])[0] in {"1", "true", "yes"}
                record = qs.get("record", ["0"])[0] in {"1", "true", "yes"}
                caller = qs.get("caller", ["web"])[0] or "web"
                max_age_raw = qs.get("max_age_sec", [None])[0]
                max_age_sec: int | None = None
                if max_age_raw is not None and max_age_raw != "":
                    try:
                        max_age_sec = max(0, int(max_age_raw))
                    except ValueError:
                        self._send_json(400, {"error": "max_age_sec invalido"})
                        return
                result = state.build_recommendation(
                    force_refresh=force_refresh,
                    max_age_sec=max_age_sec,
                    record=record,
                    caller=caller,
                    transport="http",
                )
                self._send_json(200, result)
                return
            if parsed.path == "/api/recommendation/history":
                qs = parse_qs(parsed.query)
                engine_version = qs.get("engine_version", [None])[0] or None
                caller = qs.get("caller", [None])[0] or None
                try:
                    limit = int(qs.get("limit", ["50"])[0])
                except ValueError:
                    limit = 50
                items = db.get_recommendation_history(
                    limit=limit,
                    engine_version=engine_version,
                    caller=caller,
                )
                self._send_json(
                    200,
                    {
                        "count": len(items),
                        "engine_version": recommender.ENGINE_VERSION,
                        "versions": db.get_recommendation_versions(),
                        "items": items,
                    },
                )
                return
            if parsed.path == "/api/settings/activity":
                self._send_json(200, self._activity_payload(db.get_activity_schedule()))
                return
            if parsed.path == "/api/history":
                qs = parse_qs(parsed.query)
                provider = qs.get("provider", [None])[0]
                if provider == "":
                    provider = None
                try:
                    limit = int(qs.get("limit", ["50"])[0])
                except ValueError:
                    limit = 50
                items = db.get_history(provider=provider, limit=limit)
                self._send_json(200, {"count": len(items), "items": items})
                return
            if parsed.path == "/mcp":
                body = json.dumps(
                    {"error": "Use POST /mcp com corpo JSON-RPC 2.0 (Streamable HTTP)."},
                    ensure_ascii=False,
                ).encode("utf-8")
                self.send_response(405)
                self.send_header("Allow", "POST")
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if parsed.path == "/health":
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "db_path": str(db.get_db_path()),
                        "engine_version": recommender.ENGINE_VERSION,
                    },
                )
                return
            self._send_json(404, {"error": "not_found"})

        def do_PUT(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path == "/api/settings/activity":
                self._save_activity_settings()
                return
            self._send_json(404, {"error": "not_found"})

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path == "/mcp":
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length).decode("utf-8", errors="replace") if length > 0 else ""
                resp = mcp_handler.handle_raw(raw)
                if resp is None:
                    self._send_empty(202)
                    return
                self._send_json(200, resp)
                return
            if parsed.path == "/api/settings/activity":
                self._save_activity_settings()
                return
            if parsed.path != "/api/manual":
                self._send_json(404, {"error": "not_found"})
                return
            try:
                body = self._read_json_body()
                provider = str(body["provider"]).strip().lower()
                if provider not in {"openai", "anthropic", "gemini"}:
                    raise ValueError("provider invalido")
                cfg = load_config()
                default_label = "Claude" if provider == "anthropic" else provider.title()
                label = str(body.get("label") or cfg.get(provider, {}).get("label", default_label))
                existing = db.get_latest(provider) or {}
                rem_5h = body.get("rem_5h", existing.get("rem_5h", 0))
                rem_7d = body.get("rem_7d", existing.get("rem_7d", 0))
                db.record_reading(
                    provider=provider,
                    label=label,
                    rem_5h=int(round(float(rem_5h))),
                    rem_7d=int(round(float(rem_7d))),
                    reset_5h=str(body.get("reset_5h", "")),
                    reset_7d=str(body.get("reset_7d", "")),
                    source="manual",
                    ok=True,
                )
                self._send_json(200, state.build_snapshot())
            except Exception as exc:
                self._send_json(400, {"error": str(exc)})

        def address_string(self) -> str:
            return self.client_address[0]

        def log_message(self, format: str, *args: Any) -> None:
            print(f"[{datetime.now().strftime('%H:%M:%S')}] {self.address_string()} - {format % args}")

    return Handler


def poller_loop(state: MonitorState) -> None:
    while True:
        time.sleep(state.poll_interval_sec)
        try:
            state.poll()
            snap = state.build_snapshot()
            print(f"[{snap['clock']}] Poll concluido (SQLite atualizado)")
        except Exception as exc:
            print(f"[ERRO] Falha ao atualizar: {exc}")


def main() -> None:
    load_dotenv(ENV_PATH)
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8765"))
    poll_interval = int(os.environ.get("POLL_INTERVAL_SEC", "300"))

    # Garante que o banco existe antes de iniciar
    with db.connect():
        pass

    state = MonitorState(poll_interval_sec=poll_interval)
    state.poll()
    snap = state.build_snapshot()

    print(f"=== ai-monitor server em http://{host}:{port} (poll={poll_interval}s) ===")
    print(f"SQLite: {snap['db_path']}")
    for p in snap["providers"]:
        print(f"  - {p['label']:<8} 5H={p['rem_5h']:3d}%  7D={p['rem_7d']:3d}%  [{p['source']}]")

    t = threading.Thread(target=poller_loop, args=(state,), daemon=True)
    t.start()

    server = ThreadingHTTPServer((host, port), make_handler(state))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nEncerrando servidor...")
        server.server_close()


if __name__ == "__main__":
    main()
