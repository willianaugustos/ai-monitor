#!/usr/bin/env python3
"""Servidor MCP via stdio para o ai-monitor (sem dependencias externas).

Pode ser invocado diretamente por clientes MCP como openBot, Claude Desktop, etc.
Nunca escreve logs em stdout (apenas JSON-RPC 2.0 linha-a-linha).
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any
from urllib.request import urlopen

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

import db  # noqa: E402
import mcp_core  # noqa: E402
import server as monitor_server  # noqa: E402


def _trigger_http_refresh(port: int) -> dict[str, Any] | None:
    url = f"http://127.0.0.1:{port}/api/refresh"
    try:
        with urlopen(url, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        print(f"[ai-monitor-mcp] HTTP refresh indisponivel ({exc}); usando fallback local", file=sys.stderr)
        return None


def main() -> None:
    monitor_server.load_dotenv(monitor_server.ENV_PATH)
    port = int(os.environ.get("PORT", "8765"))
    poll_interval = int(os.environ.get("POLL_INTERVAL_SEC", "300"))

    with db.connect():
        pass

    state = monitor_server.MonitorState(poll_interval_sec=poll_interval)

    def get_snapshot(force_refresh: bool, max_age_sec: int | None) -> dict[str, Any]:
        snap = state.build_snapshot()
        needs_refresh = force_refresh or (
            max_age_sec is not None and state.snapshot_is_stale(snap, max_age_sec)
        )
        if not needs_refresh:
            return snap

        refreshed = _trigger_http_refresh(port)
        if isinstance(refreshed, dict) and "providers" in refreshed:
            return refreshed

        state.poll()
        return state.build_snapshot()

    handler = mcp_core.McpSessionHandler(
        get_snapshot=get_snapshot,
        get_schedule=db.get_activity_schedule,
        transport="mcp_stdio",
    )

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        response = handler.handle_raw(line)
        if response is None:
            continue
        sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
