#!/usr/bin/env python3
"""Testes unitarios (stdlib unittest) para db, recommender e mcp_core."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parent.parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import db  # noqa: E402
import mcp_core  # noqa: E402
import recommender  # noqa: E402

TZ_LOCAL = timezone(timedelta(hours=-3))
DEFAULT_SCHED = {
    "enabled": True,
    "start_time": "07:00",
    "end_time": "21:00",
    "weekdays": [0, 1, 2, 3, 4, 5, 6],
}


def make_snapshot(providers: list[dict], poll_interval_sec: int = 300) -> dict:
    return {
        "updated_at": "2026-12-24T14:16:00",
        "clock": "14:16",
        "poll_interval_sec": poll_interval_sec,
        "providers": providers,
    }


class TestActivityScheduleAndAuditDb(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "test.db"
        self._orig_env = os.environ.get("DB_PATH")
        os.environ["DB_PATH"] = str(self.db_path)

    def tearDown(self) -> None:
        if self._orig_env is None:
            os.environ.pop("DB_PATH", None)
        else:
            os.environ["DB_PATH"] = self._orig_env
        self._tmp.cleanup()

    def test_default_activity_schedule(self) -> None:
        sched = db.get_activity_schedule()
        self.assertEqual(sched, DEFAULT_SCHED)

    def test_save_and_validate_activity_schedule(self) -> None:
        saved = db.save_activity_schedule(
            {"enabled": True, "start_time": "08:30", "end_time": "19:00", "weekdays": [4, 0, 2, 2]}
        )
        self.assertEqual(
            saved,
            {"enabled": True, "start_time": "08:30", "end_time": "19:00", "weekdays": [0, 2, 4]},
        )
        self.assertEqual(db.get_activity_schedule(), saved)

        with self.assertRaises(ValueError):
            db.save_activity_schedule({"enabled": True, "start_time": "25:00", "end_time": "21:00", "weekdays": [0]})
        with self.assertRaises(ValueError):
            db.save_activity_schedule({"enabled": True, "start_time": "09:00", "end_time": "09:00", "weekdays": [0]})
        with self.assertRaises(ValueError):
            db.save_activity_schedule({"enabled": True, "start_time": "09:00", "end_time": "18:00", "weekdays": []})

    def test_recommendation_logs_and_filters(self) -> None:
        db.record_recommendation(
            engine_version="1.0.0",
            caller="openbot",
            transport="mcp_http",
            distribution={"anthropic": 65, "openai": 35, "gemini": 0},
            fallback_order=["anthropic", "openai", "gemini"],
            schedule=DEFAULT_SCHED,
            snapshot={"providers": []},
            result={"engine_version": "1.0.0"},
        )
        db.record_recommendation(
            engine_version="1.1.0",
            caller="web_manual",
            transport="http",
            distribution={"anthropic": 50, "openai": 50, "gemini": 0},
            fallback_order=["anthropic", "openai", "gemini"],
            schedule=DEFAULT_SCHED,
            snapshot={"providers": []},
            result={"engine_version": "1.1.0"},
        )

        self.assertEqual(db.get_recommendation_versions(), ["1.1.0", "1.0.0"])
        all_items = db.get_recommendation_history(limit=10)
        self.assertEqual(len(all_items), 2)
        self.assertEqual(all_items[0]["engine_version"], "1.1.0")

        v1_items = db.get_recommendation_history(engine_version="1.0.0")
        self.assertEqual(len(v1_items), 1)
        self.assertEqual(v1_items[0]["caller"], "openbot")

        caller_items = db.get_recommendation_history(caller="web_manual")
        self.assertEqual(len(caller_items), 1)
        self.assertEqual(caller_items[0]["distribution"]["openai"], 50)


class TestRecommender(unittest.TestCase):
    def test_active_hours_between_same_day_and_multiday(self) -> None:
        start = datetime(2026, 12, 24, 14, 0, tzinfo=TZ_LOCAL)
        end_same = datetime(2026, 12, 24, 23, 0, tzinfo=TZ_LOCAL)
        self.assertAlmostEqual(recommender.active_hours_between(start, end_same, DEFAULT_SCHED), 7.0, places=2)

        end_next = datetime(2026, 12, 25, 8, 0, tzinfo=TZ_LOCAL)
        self.assertAlmostEqual(recommender.active_hours_between(start, end_next, DEFAULT_SCHED), 8.0, places=2)

    def test_active_hours_overnight_and_weekdays_and_disabled(self) -> None:
        overnight_sched = {"enabled": True, "start_time": "22:00", "end_time": "06:00", "weekdays": [0, 1, 2, 3, 4, 5, 6]}
        start = datetime(2026, 12, 24, 20, 0, tzinfo=TZ_LOCAL)
        end = datetime(2026, 12, 25, 8, 0, tzinfo=TZ_LOCAL)
        self.assertAlmostEqual(recommender.active_hours_between(start, end, overnight_sched), 8.0, places=2)
        self.assertTrue(recommender.is_within_active_hours(datetime(2026, 12, 25, 2, 0, tzinfo=TZ_LOCAL), overnight_sched))
        self.assertFalse(recommender.is_within_active_hours(datetime(2026, 12, 25, 12, 0, tzinfo=TZ_LOCAL), overnight_sched))

        # Weekday filter: 2026-12-24 is Thursday (weekday 3), 2026-12-25 is Friday (4)
        thu_only = {"enabled": True, "start_time": "07:00", "end_time": "21:00", "weekdays": [3]}
        self.assertAlmostEqual(recommender.active_hours_between(start, end, thu_only), 1.0, places=2)

        disabled = {"enabled": False, "start_time": "07:00", "end_time": "21:00", "weekdays": []}
        self.assertAlmostEqual(recommender.active_hours_between(start, end, disabled), 12.0, places=2)
        self.assertTrue(recommender.is_within_active_hours(start, disabled))

    def test_live_scenario_24_dec(self) -> None:
        now = datetime(2026, 12, 24, 14, 16, tzinfo=TZ_LOCAL)
        snap = make_snapshot([
            {
                "id": "anthropic", "label": "Claude", "rem_5h": 67, "rem_7d": 25,
                "reset_5h": "2026-12-24T17:30:00-03:00", "reset_7d": "2026-12-25T08:00:00-03:00",
                "recorded_at": "2026-12-24T14:15:50-03:00", "source": "claude_oauth",
            },
            {
                "id": "openai", "label": "OpenAI", "rem_5h": 78, "rem_7d": 67,
                "reset_5h": "2026-12-24T18:59:00-03:00", "reset_7d": "2026-12-26T21:56:00-03:00",
                "recorded_at": "2026-12-24T14:15:47-03:00", "source": "codex_oauth",
            },
            {
                "id": "gemini", "label": "Gemini", "rem_5h": 89, "rem_7d": 20,
                "reset_5h": "2026-12-24T17:32:00-03:00", "reset_7d": "2026-12-26T19:03:00-03:00",
                "recorded_at": "2026-12-24T14:15:50-03:00", "source": "agy",
            },
        ])
        rec = recommender.recommend(snap, DEFAULT_SCHED, now_local=now)
        self.assertEqual(rec["engine_version"], recommender.ENGINE_VERSION)
        self.assertEqual(sum(rec["distribution"].values()), 100)
        self.assertTrue(all(v % 5 == 0 for v in rec["distribution"].values()))
        # Claude mais urgente no 7D > OpenAI > Gemini (em conservacao apesar do 5H alto)
        self.assertGreater(rec["distribution"]["anthropic"], rec["distribution"]["openai"])
        self.assertEqual(rec["distribution"]["gemini"], 0)
        self.assertEqual(rec["providers"]["gemini"]["posture"], "conserve")
        self.assertEqual(rec["fallback_order"][0], "anthropic")
        self.assertIn("gemini", rec["fallback_order"])
        self.assertTrue(rec["active_now"])

    def test_all_scarce_conserve_and_sum_100(self) -> None:
        now = datetime(2026, 12, 24, 14, 16, tzinfo=TZ_LOCAL)
        snap = make_snapshot([
            {"id": "anthropic", "label": "Claude", "rem_5h": 60, "rem_7d": 15, "reset_5h": "2026-12-24T18:00:00-03:00", "reset_7d": "2026-12-28T08:00:00-03:00", "recorded_at": "2026-12-24T14:15:00-03:00"},
            {"id": "openai", "label": "OpenAI", "rem_5h": 80, "rem_7d": 25, "reset_5h": "2026-12-24T18:00:00-03:00", "reset_7d": "2026-12-28T08:00:00-03:00", "recorded_at": "2026-12-24T14:15:00-03:00"},
            {"id": "gemini", "label": "Gemini", "rem_5h": 50, "rem_7d": 10, "reset_5h": "2026-12-24T18:00:00-03:00", "reset_7d": "2026-12-28T08:00:00-03:00", "recorded_at": "2026-12-24T14:15:00-03:00"},
        ])
        rec = recommender.recommend(snap, DEFAULT_SCHED, now_local=now)
        self.assertEqual(sum(rec["distribution"].values()), 100)
        self.assertTrue(all(rec["providers"][p]["posture"] == "conserve" for p in rec["providers"]))
        self.assertGreater(rec["distribution"]["openai"], rec["distribution"]["anthropic"])
        self.assertGreater(rec["distribution"]["anthropic"], rec["distribution"]["gemini"])

    def test_5h_expiring_with_healthy_7d_boost(self) -> None:
        now = datetime(2026, 12, 24, 14, 16, tzinfo=TZ_LOCAL)
        snap = make_snapshot([
            {"id": "anthropic", "label": "Claude", "rem_5h": 90, "rem_7d": 50, "reset_5h": "2026-12-24T19:00:00-03:00", "reset_7d": "2026-12-27T14:00:00-03:00", "recorded_at": "2026-12-24T14:15:00-03:00"},
            {"id": "openai", "label": "OpenAI", "rem_5h": 70, "rem_7d": 55, "reset_5h": "2026-12-24T15:15:00-03:00", "reset_7d": "2026-12-27T14:00:00-03:00", "recorded_at": "2026-12-24T14:15:00-03:00"},
            {"id": "gemini", "label": "Gemini", "rem_5h": 90, "rem_7d": 50, "reset_5h": "2026-12-24T19:00:00-03:00", "reset_7d": "2026-12-27T14:00:00-03:00", "recorded_at": "2026-12-24T14:15:00-03:00"},
        ])
        rec = recommender.recommend(snap, DEFAULT_SCHED, now_local=now)
        self.assertEqual(sum(rec["distribution"].values()), 100)
        self.assertGreater(rec["providers"]["openai"]["urgency_5h"], 0.2)
        self.assertEqual(rec["providers"]["openai"]["posture"], "burn")
        self.assertGreater(rec["distribution"]["openai"], rec["distribution"]["anthropic"])

    def test_all_exhausted(self) -> None:
        now = datetime(2026, 12, 24, 14, 16, tzinfo=TZ_LOCAL)
        snap = make_snapshot([
            {"id": "anthropic", "label": "Claude", "rem_5h": 0, "rem_7d": 20, "reset_5h": "2026-12-24T16:00:00-03:00", "reset_7d": "2026-12-26T08:00:00-03:00", "recorded_at": "2026-12-24T14:15:00-03:00"},
            {"id": "openai", "label": "OpenAI", "rem_5h": 50, "rem_7d": 0, "reset_5h": "2026-12-24T15:00:00-03:00", "reset_7d": "2026-12-25T10:00:00-03:00", "recorded_at": "2026-12-24T14:15:00-03:00"},
            {"id": "gemini", "label": "Gemini", "rem_5h": 0, "rem_7d": 0, "reset_5h": "2026-12-24T17:00:00-03:00", "reset_7d": "2026-12-26T19:00:00-03:00", "recorded_at": "2026-12-24T14:15:00-03:00"},
        ])
        rec = recommender.recommend(snap, DEFAULT_SCHED, now_local=now)
        self.assertEqual(rec["distribution"], {"anthropic": 0, "openai": 0, "gemini": 0})
        self.assertTrue(all(rec["providers"][p]["posture"] == "exhausted" for p in rec["providers"]))

    def test_low_5h_headroom_attenuates_weight(self) -> None:
        now = datetime(2026, 12, 24, 14, 16, tzinfo=TZ_LOCAL)
        snap = make_snapshot([
            {"id": "anthropic", "label": "Claude", "rem_5h": 5, "rem_7d": 25, "reset_5h": "2026-12-24T17:30:00-03:00", "reset_7d": "2026-12-25T08:00:00-03:00", "recorded_at": "2026-12-24T14:15:50-03:00"},
            {"id": "openai", "label": "OpenAI", "rem_5h": 80, "rem_7d": 67, "reset_5h": "2026-12-24T18:59:00-03:00", "reset_7d": "2026-12-26T21:56:00-03:00", "recorded_at": "2026-12-24T14:15:47-03:00"},
            {"id": "gemini", "label": "Gemini", "rem_5h": 89, "rem_7d": 20, "reset_5h": "2026-12-24T17:32:00-03:00", "reset_7d": "2026-12-26T19:03:00-03:00", "recorded_at": "2026-12-24T14:15:50-03:00"},
        ])
        rec = recommender.recommend(snap, DEFAULT_SCHED, now_local=now)
        self.assertEqual(sum(rec["distribution"].values()), 100)
        self.assertLess(rec["providers"]["anthropic"]["headroom_5h"], 0.5)
        self.assertGreater(rec["distribution"]["openai"], rec["distribution"]["anthropic"])
        self.assertEqual(rec["providers"]["anthropic"]["posture"], "normal")


class TestMcpCore(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "mcp_test.db"
        self._orig_env = os.environ.get("DB_PATH")
        os.environ["DB_PATH"] = str(self.db_path)

        now_iso = datetime.now(TZ_LOCAL).isoformat(timespec="seconds")
        future_5h = (datetime.now(TZ_LOCAL) + timedelta(hours=3)).isoformat(timespec="seconds")
        future_7d_a = (datetime.now(TZ_LOCAL) + timedelta(hours=18)).isoformat(timespec="seconds")
        future_7d_b = (datetime.now(TZ_LOCAL) + timedelta(days=3)).isoformat(timespec="seconds")
        self.fake_snapshot = make_snapshot([
            {"id": "anthropic", "label": "Claude", "rem_5h": 70, "rem_7d": 30, "reset_5h": future_5h, "reset_7d": future_7d_a, "recorded_at": now_iso, "source": "claude_oauth"},
            {"id": "openai", "label": "OpenAI", "rem_5h": 80, "rem_7d": 65, "reset_5h": future_5h, "reset_7d": future_7d_b, "recorded_at": now_iso, "source": "codex_oauth"},
            {"id": "gemini", "label": "Gemini", "rem_5h": 90, "rem_7d": 20, "reset_5h": future_5h, "reset_7d": future_7d_b, "recorded_at": now_iso, "source": "agy"},
        ])
        self.handler = mcp_core.McpSessionHandler(
            get_snapshot=lambda force_refresh, max_age_sec: self.fake_snapshot,
            get_schedule=db.get_activity_schedule,
            transport="mcp_http",
        )

    def tearDown(self) -> None:
        if self._orig_env is None:
            os.environ.pop("DB_PATH", None)
        else:
            os.environ["DB_PATH"] = self._orig_env
        self._tmp.cleanup()

    def test_mcp_lifecycle_and_audit_recording(self) -> None:
        # initialize
        init_resp = self.handler.handle_raw(json.dumps({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-03-26", "clientInfo": {"name": "openbot-test", "version": "0.1"}},
        }))
        self.assertEqual(init_resp["result"]["serverInfo"]["name"], "ai-monitor")
        self.assertEqual(init_resp["result"]["serverInfo"]["version"], recommender.ENGINE_VERSION)

        # notification returns None
        notif = self.handler.handle_raw(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        self.assertIsNone(notif)

        # tools/list
        list_resp = self.handler.handle_raw(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}))
        tool_names = [t["name"] for t in list_resp["result"]["tools"]]
        self.assertEqual(
            tool_names,
            ["get_usage_recommendation", "get_quota_status", "get_recommendation_history", "get_activity_schedule"],
        )

        # call get_usage_recommendation -> records audit snapshot
        rec_resp = self.handler.handle_raw(json.dumps({
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "get_usage_recommendation", "arguments": {"caller": "openbot-cron"}},
        }))
        self.assertFalse(rec_resp["result"]["isError"])
        sc = rec_resp["result"]["structuredContent"]
        self.assertIn("log_id", sc)
        self.assertEqual(sc["engine_version"], "1.0.0")
        self.assertEqual(sum(sc["distribution"].values()), 100)

        # history returns recorded item
        hist_resp = self.handler.handle_raw(json.dumps({
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "get_recommendation_history", "arguments": {"caller": "openbot-cron"}},
        }))
        hist_data = hist_resp["result"]["structuredContent"]
        self.assertEqual(hist_data["count"], 1)
        self.assertEqual(hist_data["items"][0]["id"], sc["log_id"])
        self.assertEqual(hist_data["items"][0]["transport"], "mcp_http")

        # quota status & activity schedule
        quota_resp = self.handler.handle_raw(json.dumps({
            "jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "get_quota_status", "arguments": {}},
        }))
        self.assertEqual(len(quota_resp["result"]["structuredContent"]["providers"]), 3)

        sched_resp = self.handler.handle_raw(json.dumps({
            "jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "get_activity_schedule", "arguments": {}},
        }))
        self.assertEqual(sched_resp["result"]["structuredContent"]["schedule"], DEFAULT_SCHED)

        # unknown tool -> JSON-RPC -32602 error
        err_resp = self.handler.handle_raw(json.dumps({
            "jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "nope", "arguments": {}},
        }))
        self.assertEqual(err_resp["error"]["code"], -32602)


if __name__ == "__main__":
    unittest.main()
