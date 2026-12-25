#!/usr/bin/env python3
"""Engine versionada de recomendacao de distribuicao de uso entre provedores de IA.

Calcula quanto direcionar para cada provedor (`distribution`, soma 100% em multiplos de 5%),
ordem de reserva (`fallback_order`) e postura/esforco sugeridos (`posture`/`effort_hint`),
levando em conta os horarios de atividade do usuario.

Modulo puro (zero I/O) para permitir testes deterministicos passando `now_local`.
"""

from __future__ import annotations

from datetime import datetime, time as dtime, timedelta, timezone
from typing import Any

ENGINE_VERSION = "1.0.0"

POSTURE_LABELS = {
    "burn": "Priorizar uso",
    "normal": "Ritmo normal",
    "conserve": "Conservar",
    "exhausted": "Esgotado",
}


def clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, val))


def parse_iso_utc(raw: str) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def parse_hm(hm: str) -> tuple[int, int]:
    parts = str(hm).strip().split(":")
    return int(parts[0]), int(parts[1])


def active_hours_between(
    start_local: datetime,
    end_local: datetime,
    schedule: dict[str, Any],
) -> float:
    """Retorna a quantidade de horas ativas no intervalo [start_local, end_local]."""
    if end_local <= start_local:
        return 0.0
    if not schedule.get("enabled", True):
        return (end_local - start_local).total_seconds() / 3600.0

    tz = start_local.tzinfo
    weekdays = set(schedule.get("weekdays", [0, 1, 2, 3, 4, 5, 6]))
    if not weekdays:
        return 0.0

    sh, sm = parse_hm(schedule.get("start_time", "07:00"))
    eh, em = parse_hm(schedule.get("end_time", "21:00"))
    overnight = (eh, em) <= (sh, sm)

    total_sec = 0.0
    cur_date = start_local.date() - timedelta(days=1)
    end_date = end_local.date() + timedelta(days=1)
    while cur_date <= end_date:
        if cur_date.weekday() in weekdays:
            w_start = datetime.combine(cur_date, dtime(sh, sm), tzinfo=tz)
            w_end_date = cur_date + timedelta(days=1) if overnight else cur_date
            w_end = datetime.combine(w_end_date, dtime(eh, em), tzinfo=tz)
            lo = max(start_local, w_start)
            hi = min(end_local, w_end)
            if hi > lo:
                total_sec += (hi - lo).total_seconds()
        cur_date += timedelta(days=1)

    return total_sec / 3600.0


def is_within_active_hours(now_local: datetime, schedule: dict[str, Any]) -> bool:
    """Retorna True se `now_local` estiver dentro de uma janela ativa."""
    if not schedule.get("enabled", True):
        return True

    tz = now_local.tzinfo
    weekdays = set(schedule.get("weekdays", [0, 1, 2, 3, 4, 5, 6]))
    if not weekdays:
        return False

    sh, sm = parse_hm(schedule.get("start_time", "07:00"))
    eh, em = parse_hm(schedule.get("end_time", "21:00"))
    overnight = (eh, em) <= (sh, sm)

    for delta_days in (-1, 0):
        day = now_local.date() + timedelta(days=delta_days)
        if day.weekday() not in weekdays:
            continue
        w_start = datetime.combine(day, dtime(sh, sm), tzinfo=tz)
        w_end_date = day + timedelta(days=1) if overnight else day
        w_end = datetime.combine(w_end_date, dtime(eh, em), tzinfo=tz)
        if w_start <= now_local < w_end:
            return True
    return False


def schedule_summary(schedule: dict[str, Any]) -> dict[str, Any]:
    """Resume horas ativas diarias e semanais da configuracao de atividade."""
    enabled = bool(schedule.get("enabled", True))
    if not enabled:
        return {
            "enabled": False,
            "daily_active_hours": 24.0,
            "weekly_active_hours": 168.0,
            "active_days_count": 7,
            "overnight": False,
        }

    sh, sm = parse_hm(schedule.get("start_time", "07:00"))
    eh, em = parse_hm(schedule.get("end_time", "21:00"))
    start_min = sh * 60 + sm
    end_min = eh * 60 + em
    overnight = end_min <= start_min
    daily_min = (end_min + 1440 - start_min) if overnight else (end_min - start_min)
    daily_hours = round(daily_min / 60.0, 2)
    weekdays = sorted(set(schedule.get("weekdays", [0, 1, 2, 3, 4, 5, 6])))
    weekly_hours = round(daily_hours * len(weekdays), 2)

    return {
        "enabled": True,
        "daily_active_hours": daily_hours,
        "weekly_active_hours": weekly_hours,
        "active_days_count": len(weekdays),
        "overnight": overnight,
    }


def _round_shares_to_5pct(weights: dict[str, float]) -> dict[str, int]:
    """Arredonda pesos para multiplos de 5% somando exatamente 100 (quando sum > 0)."""
    total = sum(weights.values())
    if total <= 0:
        return {pid: 0 for pid in weights}

    raw_shares = {pid: (w / total) * 100.0 for pid, w in weights.items()}
    units = {pid: int(raw_shares[pid] // 5) for pid in raw_shares}
    rem_units = 20 - sum(units.values())
    order = sorted(
        raw_shares.keys(),
        key=lambda k: (raw_shares[k] % 5, raw_shares[k]),
        reverse=True,
    )
    for pid in order[:rem_units]:
        units[pid] += 1
    return {pid: units[pid] * 5 for pid in weights}


def _fmt_hours_pt(hours: float | None) -> str:
    if hours is None:
        return "—"
    if hours < 1.0:
        mins = max(1, int(round(hours * 60)))
        return f"{mins}min"
    return f"{hours:.1f}h"


def _build_reason(
    label: str,
    available: bool,
    rem_5h: int,
    rem_7d: int,
    posture: str,
    share: int,
    ah7: float | None,
    delta7: float,
    ah5: float | None,
    delta5: float,
    urgency_5h: float,
) -> str:
    if not available:
        if rem_7d <= 0 and rem_5h <= 0:
            return f"{label} esgotado nas janelas 5H e 7D; aguardar próximo reset"
        if rem_7d <= 0:
            return f"{label} sem saldo na janela 7D (0%); manter fora do uso até reset semanal"
        return f"{label} sem saldo na janela 5H (0%); aguardar reset da janela curta"

    if posture == "burn":
        if urgency_5h >= 0.25 and ah5 is not None:
            return (
                f"Janela 5H com sobra ({rem_5h}%, {delta5:+.1f} pp) vencendo em {_fmt_hours_pt(ah5)} úteis "
                f"e 7D saudável ({delta7:+.1f} pp); priorizar para evitar desperdício"
            )
        if ah7 is not None and ah7 <= 16:
            return (
                f"{rem_7d}% do 7D expira em {_fmt_hours_pt(ah7)} úteis ({delta7:+.1f} pp vs linear); "
                f"prioridade alta para não perder saldo"
            )
        return (
            f"Grande folga semanal ({rem_7d}%, {delta7:+.1f} pp acima do linear em {_fmt_hours_pt(ah7)} úteis); "
            f"absorver mais carga com esforço alto"
        )

    if posture == "conserve":
        if share == 0:
            if delta5 > 10:
                return (
                    f"7D abaixo do ritmo ({delta7:+.1f} pp); manter apenas como reserva "
                    f"apesar da folga na janela 5H ({rem_5h}%)"
                )
            return f"7D abaixo do ritmo ({delta7:+.1f} pp); reservar para fallback"
        return f"Todos os provedores estão abaixo do ritmo ideal; usar {label} com esforço baixo ({delta7:+.1f} pp no 7D)"

    if rem_5h < 15:
        return f"7D com folga ({delta7:+.1f} pp), mas 5H em {rem_5h}%; moderar ritmo até o próximo reset curto"

    return f"Ritmo equilibrado no 7D ({rem_7d}%, {delta7:+.1f} pp vs linear); manter uso normal"


def recommend(
    snapshot: dict[str, Any],
    schedule: dict[str, Any],
    now_local: datetime | None = None,
    poll_interval_sec: int | None = None,
) -> dict[str, Any]:
    """Gera recomendacao deterministica de distribuicao entre provedores."""
    if now_local is None:
        ref = datetime.now().astimezone()
    elif now_local.tzinfo is None:
        ref = now_local.astimezone()
    else:
        ref = now_local
    now_utc = ref.astimezone(timezone.utc)

    poll_sec = poll_interval_sec
    if poll_sec is None:
        poll_sec = int(snapshot.get("poll_interval_sec") or 300)
    stale_threshold = max(poll_sec * 3, 900)

    sched_metrics = schedule_summary(schedule)
    active_now = is_within_active_hours(ref, schedule)

    interim: dict[str, dict[str, Any]] = {}
    future_resets: list[datetime] = []

    for p in snapshot.get("providers", []):
        pid = str(p.get("id", "")).strip()
        if not pid:
            continue
        label = str(p.get("label") or pid.title())
        rem_5h = int(clamp(round(float(p.get("rem_5h", 0))), 0, 100))
        rem_7d = int(clamp(round(float(p.get("rem_7d", 0))), 0, 100))
        reset_5h_raw = str(p.get("reset_5h") or "")
        reset_7d_raw = str(p.get("reset_7d") or "")
        recorded_at_raw = str(p.get("recorded_at") or "")

        rec_utc = parse_iso_utc(recorded_at_raw)
        age_sec: int | None = None
        if rec_utc is not None:
            age_sec = max(0, int((now_utc - rec_utc).total_seconds()))
        stale = (age_sec is None) or (age_sec > stale_threshold)

        r5_utc = parse_iso_utc(reset_5h_raw)
        r7_utc = parse_iso_utc(reset_7d_raw)
        r5_local = r5_utc.astimezone(ref.tzinfo) if r5_utc is not None else None
        r7_local = r7_utc.astimezone(ref.tzinfo) if r7_utc is not None else None

        if r5_local is not None and r5_local > ref:
            future_resets.append(r5_local)
        if r7_local is not None and r7_local > ref:
            future_resets.append(r7_local)

        available = (rem_5h > 0) and (rem_7d > 0)

        # --- Metricas 7D ---
        wall_h7: float | None = None
        active_h7: float | None = None
        expected_7d: float
        burn_ratio_7d: float
        delta_7d: float
        if r7_local is not None:
            wall_h7 = max(0.0, (r7_local - ref).total_seconds() / 3600.0)
            active_h7 = active_hours_between(ref, r7_local, schedule)
            total_active_7d = active_hours_between(r7_local - timedelta(days=7), r7_local, schedule)
            if total_active_7d < 1.0:
                total_active_7d = max(float(sched_metrics["weekly_active_hours"]), 1.0)
            expected_7d = (active_h7 / total_active_7d) * 100.0
            eff_h7 = max(active_h7, 1.5)
            baseline_rate_7d = 100.0 / total_active_7d
            burn_ratio_7d = (rem_7d / eff_h7) / baseline_rate_7d
            delta_7d = rem_7d - expected_7d
            needed_rate_7d_per_active_h = rem_7d / eff_h7
        else:
            expected_7d = 50.0
            burn_ratio_7d = rem_7d / 50.0
            delta_7d = rem_7d - expected_7d
            needed_rate_7d_per_active_h = None

        # --- Metricas 5H (condicionadas a folga no 7D) ---
        wall_h5: float | None = None
        active_h5: float | None = None
        expected_5h: float | None = None
        delta_5h = 0.0
        if r5_local is not None and r5_local > ref:
            wall_h5 = (r5_local - ref).total_seconds() / 3600.0
            active_h5 = active_hours_between(ref, r5_local, schedule)
            total_active_5h = active_hours_between(r5_local - timedelta(hours=5), r5_local, schedule)
            if total_active_5h > 0.1:
                expected_5h = (active_h5 / total_active_5h) * 100.0
                delta_5h = rem_5h - expected_5h

        gate_7d = clamp((burn_ratio_7d - 0.85) / 0.30, 0.0, 1.0)
        urgency_5h = 0.0
        if active_h5 is not None and delta_5h > 0 and rem_5h > 10:
            time_factor = 1.0 + max(0.0, (2.5 - active_h5) / 2.5)
            urgency_5h = gate_7d * (delta_5h / 100.0) * time_factor

        # --- Score e postura absoluta ---
        headroom_5h = clamp(rem_5h / 20.0, 0.25, 1.0) if available else 0.0
        size_7d = 0.4 + 0.6 * min(rem_7d / 25.0, 1.0)
        base_7d = (burn_ratio_7d ** 1.35) * size_7d
        score = (base_7d + urgency_5h) * headroom_5h if available else 0.0

        if not available:
            posture, effort_hint = "exhausted", "none"
        elif (
            burn_ratio_7d >= 1.35
            or (burn_ratio_7d >= 1.05 and delta_5h >= 20.0 and active_h5 is not None and active_h5 <= 2.5)
        ) and rem_5h >= 15:
            posture, effort_hint = "burn", "high"
        elif burn_ratio_7d >= 0.85:
            posture, effort_hint = "normal", "medium"
        else:
            posture, effort_hint = "conserve", "low"

        next_own_reset: datetime | None = None
        own_candidates = [dt for dt in (r5_local, r7_local) if dt is not None and dt > ref]
        if own_candidates:
            next_own_reset = min(own_candidates)

        interim[pid] = {
            "id": pid,
            "label": label,
            "source": str(p.get("source") or ""),
            "recorded_at": recorded_at_raw,
            "age_sec": age_sec,
            "stale": stale,
            "available": available,
            "rem_5h": rem_5h,
            "rem_7d": rem_7d,
            "reset_5h": reset_5h_raw,
            "reset_7d": reset_7d_raw,
            "wall_hours_to_reset_5h": round(wall_h5, 2) if wall_h5 is not None else None,
            "active_hours_to_reset_5h": round(active_h5, 2) if active_h5 is not None else None,
            "expected_rem_5h_pct": round(expected_5h, 1) if expected_5h is not None else None,
            "pace_delta_5h_pp": round(delta_5h, 1) if expected_5h is not None else None,
            "wall_hours_to_reset_7d": round(wall_h7, 2) if wall_h7 is not None else None,
            "active_hours_to_reset_7d": round(active_h7, 2) if active_h7 is not None else None,
            "expected_rem_7d_pct": round(expected_7d, 1),
            "pace_delta_7d_pp": round(delta_7d, 1),
            "burn_ratio_7d": round(burn_ratio_7d, 2),
            "needed_rate_7d_per_active_h": round(needed_rate_7d_per_active_h, 2) if needed_rate_7d_per_active_h is not None else None,
            "gate_7d": round(gate_7d, 2),
            "urgency_5h": round(urgency_5h, 3),
            "headroom_5h": round(headroom_5h, 2),
            "score": round(score, 4),
            "posture": posture,
            "posture_label": POSTURE_LABELS[posture],
            "effort_hint": effort_hint,
            "_raw_score": score,
            "_raw_ah7": active_h7,
            "_raw_ah5": active_h5,
            "_raw_delta7": delta_7d,
            "_raw_delta5": delta_5h,
            "_raw_urg5": urgency_5h,
            "_next_own_reset": next_own_reset,
        }

    # --- Distribuicao percentual ---
    any_healthy = any(
        d["available"] and d["burn_ratio_7d"] >= 0.80
        for d in interim.values()
    )
    weights: dict[str, float] = {}
    for pid, d in interim.items():
        if not d["available"]:
            weights[pid] = 0.0
        elif any_healthy and d["burn_ratio_7d"] < 0.80:
            weights[pid] = 0.0
        else:
            weights[pid] = d["_raw_score"]

    distribution = _round_shares_to_5pct(weights)

    # --- Ordem de reserva (disponiveis primeiro, depois esgotados por reset mais proximo) ---
    available_ids = [pid for pid, d in interim.items() if d["available"]]
    exhausted_ids = [pid for pid, d in interim.items() if not d["available"]]
    available_ids.sort(
        key=lambda pid: (
            distribution[pid],
            interim[pid]["_raw_score"],
            interim[pid]["rem_7d"],
            interim[pid]["rem_5h"],
        ),
        reverse=True,
    )
    exhausted_ids.sort(
        key=lambda pid: (
            interim[pid]["_next_own_reset"] is None,
            interim[pid]["_next_own_reset"].timestamp() if interim[pid]["_next_own_reset"] is not None else 0.0,
        )
    )
    fallback_order = available_ids + exhausted_ids

    providers_out: dict[str, dict[str, Any]] = {}
    for pid, d in interim.items():
        share = distribution[pid]
        reason = _build_reason(
            label=d["label"],
            available=d["available"],
            rem_5h=d["rem_5h"],
            rem_7d=d["rem_7d"],
            posture=d["posture"],
            share=share,
            ah7=d["_raw_ah7"],
            delta7=d["_raw_delta7"],
            ah5=d["_raw_ah5"],
            delta5=d["_raw_delta5"],
            urgency_5h=d["_raw_urg5"],
        )
        cleaned = {k: v for k, v in d.items() if not k.startswith("_")}
        cleaned["target_share_pct"] = share
        cleaned["reason"] = reason
        providers_out[pid] = cleaned

    next_reset_at = min(future_resets).isoformat(timespec="seconds") if future_resets else None
    thirty_min = ref + timedelta(minutes=30)
    next_recheck_dt = min(future_resets + [thirty_min]) if future_resets else thirty_min

    # --- Resumo geral ---
    if not available_ids:
        summary = "Todos os provedores estão esgotados no momento; aguardar próximo reset."
    else:
        parts = [
            f"{providers_out[pid]['label']} {distribution[pid]}%"
            for pid in fallback_order
            if distribution[pid] > 0
        ]
        reserve = [
            providers_out[pid]["label"]
            for pid in available_ids
            if distribution[pid] == 0
        ]
        summary = "Distribuição recomendada: " + " · ".join(parts)
        if reserve:
            summary += f" (reserva: {', '.join(reserve)})"
        if not any_healthy:
            summary += " — todos abaixo do ritmo semanal, priorize esforço baixo."
        if not active_now and schedule.get("enabled", True):
            summary += " [fora do horário ativo configurado]"

    tz_name = ref.tzname() or str(ref.utcoffset() or "")

    return {
        "engine_version": ENGINE_VERSION,
        "generated_at": ref.isoformat(timespec="seconds"),
        "active_now": active_now,
        "timezone": tz_name,
        "activity_schedule": schedule,
        "schedule_metrics": sched_metrics,
        "next_reset_at": next_reset_at,
        "next_recheck_suggested_at": next_recheck_dt.isoformat(timespec="seconds"),
        "distribution": distribution,
        "fallback_order": fallback_order,
        "summary": summary,
        "providers": providers_out,
    }
