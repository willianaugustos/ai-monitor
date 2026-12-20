#!/usr/bin/env python3
"""Hook statusLine do Claude Code -> grava limites 5H/7D no SQLite do ai-monitor.

Uso no ~/.claude/settings.json:
{
  "statusLine": {
    "type": "command",
    "command": "python3 /Users/willian/Projetos/iot/ai-monitor/server/claude_statusline.py"
  }
}
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import db  # noqa: E402


def epoch_to_iso(val: object) -> str:
    if val is None:
        return ""
    if isinstance(val, (int, float)):
        return datetime.fromtimestamp(float(val), tz=timezone.utc).isoformat(timespec="seconds")
    return str(val)


def main() -> None:
    raw = sys.stdin.read().strip()
    if not raw:
        return

    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return

    rate_limits = payload.get("rate_limits") or {}
    five = rate_limits.get("five_hour") or {}
    week = rate_limits.get("seven_day") or {}

    used_5h = five.get("used_percentage")
    used_7d = week.get("used_percentage")

    parts: list[str] = []
    if used_5h is not None or used_7d is not None:
        rem_5h = db.clamp_pct(100.0 - float(used_5h)) if used_5h is not None else 100
        rem_7d = db.clamp_pct(100.0 - float(used_7d)) if used_7d is not None else 100
        reset_5h = epoch_to_iso(five.get("resets_at"))
        reset_7d = epoch_to_iso(week.get("resets_at"))

        try:
            db.record_reading(
                provider="anthropic",
                label="Claude",
                rem_5h=rem_5h,
                rem_7d=rem_7d,
                reset_5h=reset_5h,
                reset_7d=reset_7d,
                source="claude_statusline",
                ok=True,
            )
        except Exception as exc:
            log_path = Path.home() / "Library" / "Logs" / "ai-monitor" / "claude_statusline.log"
            try:
                log_path.parent.mkdir(parents=True, exist_ok=True)
                with log_path.open("a", encoding="utf-8") as fh:
                    fh.write(f"[{datetime.now(timezone.utc).isoformat()}] db error: {exc}\n")
            except OSError:
                pass

        if used_5h is not None:
            parts.append(f"5h:{rem_5h}%")
        if used_7d is not None:
            parts.append(f"7d:{rem_7d}%")

    if parts:
        print("Claude " + " ".join(parts))


if __name__ == "__main__":
    main()
