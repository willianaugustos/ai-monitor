#!/usr/bin/env python3
"""Implementacao MCP (Model Context Protocol, JSON-RPC 2.0) sem dependencias externas.

Reutilizada tanto pelo transporte Streamable HTTP (`POST /mcp` em `server.py`)
quanto pelo transporte stdio (`server/mcp_server.py`).
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

import db  # noqa: E402
import recommender  # noqa: E402

SUPPORTED_PROTOCOL_VERSIONS = ("2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL_VERSION = "2025-03-26"

TOOLS_SPEC: list[dict[str, Any]] = [
    {
        "name": "get_usage_recommendation",
        "description": (
            "Calcula a distribuicao percentual recomendada entre os provedores de IA "
            "(anthropic, openai, gemini), ordem de reserva (fallback_order) e sugestao "
            "de postura/esforco considerando o horario de atividade configurado. "
            "Sempre registra um snapshot de auditoria no SQLite."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "caller": {
                    "type": "string",
                    "description": "Identificador opcional de quem solicitou a recomendacao (ex.: openbot).",
                },
                "force_refresh": {
                    "type": "boolean",
                    "description": "Se true, forca nova coleta dos provedores antes de recomendar.",
                    "default": False,
                },
                "max_age_sec": {
                    "type": "integer",
                    "description": "Idade maxima (em segundos) aceitavel para as leituras antes de fazer refresh automatico.",
                    "default": 300,
                    "minimum": 0,
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "get_quota_status",
        "description": "Retorna o snapshot bruto atual de cotas (5H e 7D) dos provedores monitorados.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "force_refresh": {
                    "type": "boolean",
                    "description": "Se true, forca nova coleta dos provedores.",
                    "default": False,
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "get_recommendation_history",
        "description": "Consulta o historico auditado de recomendacoes geradas, com filtro opcional por versao da engine ou caller.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {
                    "type": "integer",
                    "description": "Quantidade maxima de registros (1..100).",
                    "default": 20,
                    "minimum": 1,
                    "maximum": 100,
                },
                "engine_version": {
                    "type": "string",
                    "description": "Filtra por versao da engine (ex.: 1.0.0).",
                },
                "caller": {
                    "type": "string",
                    "description": "Filtra por caller registrado.",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "get_activity_schedule",
        "description": "Retorna a configuracao atual de horarios de atividade e resumo de horas uteis.",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
]


def _jsonrpc_ok(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(req_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


class McpSessionHandler:
    """Despacha mensagens JSON-RPC 2.0 MCP com callbacks injetados."""

    def __init__(
        self,
        get_snapshot: Callable[[bool, int | None], dict[str, Any]],
        get_schedule: Callable[[], dict[str, Any]] = db.get_activity_schedule,
        transport: str = "mcp_http",
    ) -> None:
        self._get_snapshot = get_snapshot
        self._get_schedule = get_schedule
        self.transport = transport
        self.client_name: str | None = None

    def handle_raw(self, raw_text: str) -> dict[str, Any] | list[dict[str, Any]] | None:
        try:
            payload = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            return _jsonrpc_error(None, -32700, f"Parse error: {exc}")

        if isinstance(payload, list):
            if not payload:
                return _jsonrpc_error(None, -32600, "Empty batch request")
            responses = []
            for item in payload:
                resp = self.handle_message(item)
                if resp is not None:
                    responses.append(resp)
            return responses or None

        return self.handle_message(payload)

    def handle_message(self, msg: Any) -> dict[str, Any] | None:
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            req_id = msg.get("id") if isinstance(msg, dict) else None
            return _jsonrpc_error(req_id, -32600, "Invalid Request: expected JSON-RPC 2.0 object")

        method = msg.get("method")
        if not isinstance(method, str):
            return _jsonrpc_error(msg.get("id"), -32600, "Invalid Request: missing method")

        is_notification = "id" not in msg or msg.get("id") is None
        req_id = msg.get("id")
        params = msg.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            return _jsonrpc_error(req_id, -32602, "Invalid params: expected object")

        # Notificacoes nao recebem resposta JSON-RPC
        if method in {"notifications/initialized", "notifications/cancelled"}:
            return None
        if is_notification and method.startswith("notifications/"):
            return None

        if method == "initialize":
            client_info = params.get("clientInfo") or {}
            if isinstance(client_info, dict) and client_info.get("name"):
                self.client_name = str(client_info["name"])[:64]
            requested = str(params.get("protocolVersion") or "")
            protocol_version = (
                requested if requested in SUPPORTED_PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION
            )
            return _jsonrpc_ok(
                req_id,
                {
                    "protocolVersion": protocol_version,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {
                        "name": "ai-monitor",
                        "version": recommender.ENGINE_VERSION,
                    },
                },
            )

        if method == "ping":
            return _jsonrpc_ok(req_id, {})

        if method == "tools/list":
            return _jsonrpc_ok(req_id, {"tools": TOOLS_SPEC})

        if method == "tools/call":
            return self._handle_tool_call(req_id, params)

        if is_notification:
            return None
        return _jsonrpc_error(req_id, -32601, f"Method not found: {method}")

    def _handle_tool_call(self, req_id: Any, params: dict[str, Any]) -> dict[str, Any]:
        name = params.get("name")
        arguments = params.get("arguments") or {}
        if not isinstance(name, str) or not name:
            return _jsonrpc_error(req_id, -32602, "Invalid params: missing tool name")
        if not isinstance(arguments, dict):
            return _jsonrpc_error(req_id, -32602, "Invalid params: arguments must be an object")

        try:
            payload = self._dispatch_tool(name, arguments)
        except KeyError:
            return _jsonrpc_error(req_id, -32602, f"Unknown tool: {name}")
        except ValueError as exc:
            return _jsonrpc_ok(
                req_id,
                {
                    "content": [{"type": "text", "text": f"Erro de parametro: {exc}"}],
                    "isError": True,
                },
            )
        except Exception as exc:
            return _jsonrpc_ok(
                req_id,
                {
                    "content": [{"type": "text", "text": f"Erro ao executar {name}: {exc}"}],
                    "isError": True,
                },
            )

        return _jsonrpc_ok(
            req_id,
            {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(payload, ensure_ascii=False, indent=2),
                    }
                ],
                "structuredContent": payload,
                "isError": False,
            },
        )

    def _dispatch_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "get_usage_recommendation":
            force_refresh = bool(args.get("force_refresh", False))
            max_age_raw = args.get("max_age_sec", 300)
            max_age_sec = max(0, int(max_age_raw)) if max_age_raw is not None else 300
            caller = str(args.get("caller") or self.client_name or "mcp").strip() or "mcp"

            snapshot = self._get_snapshot(force_refresh, max_age_sec)
            schedule = self._get_schedule()
            result = recommender.recommend(snapshot, schedule)
            log_entry = db.record_recommendation(
                engine_version=result["engine_version"],
                caller=caller,
                transport=self.transport,
                distribution=result["distribution"],
                fallback_order=result["fallback_order"],
                schedule=schedule,
                snapshot=snapshot,
                result=result,
            )
            result["log_id"] = log_entry["id"]
            return result

        if name == "get_quota_status":
            force_refresh = bool(args.get("force_refresh", False))
            return self._get_snapshot(force_refresh, None)

        if name == "get_recommendation_history":
            limit = max(1, min(100, int(args.get("limit", 20))))
            engine_version = args.get("engine_version")
            caller = args.get("caller")
            items = db.get_recommendation_history(
                limit=limit,
                engine_version=str(engine_version).strip() if engine_version else None,
                caller=str(caller).strip() if caller else None,
            )
            return {
                "count": len(items),
                "engine_version": recommender.ENGINE_VERSION,
                "versions": db.get_recommendation_versions(),
                "items": items,
            }

        if name == "get_activity_schedule":
            schedule = self._get_schedule()
            now_local = datetime.now().astimezone()
            return {
                "schedule": schedule,
                "active_now": recommender.is_within_active_hours(now_local, schedule),
                "schedule_metrics": recommender.schedule_summary(schedule),
                "timezone": now_local.tzname() or str(now_local.utcoffset() or ""),
            }

        raise KeyError(name)
