"""R9 十事件埋点：结构化、白名单、不采原文与原图。"""
from __future__ import annotations

import json
from datetime import date as date_cls
from typing import Any

from .util import iso, now, parse_dt

EVENT_NAMES = {
    "screen_open", "grid_select", "record_start", "record_end",
    "recognize_result", "confirm_finish", "manual_add", "query_answer",
    "backfill_click", "export_job", "error_shown", "session_end",
}

# 只允许这些字段；text / image / photo / query 等原文类字段一律丢弃。
PAYLOAD_KEYS = {
    "screen", "grid_id", "container_id", "scan_id", "duration_ms", "error_code",
    "count", "status", "action", "item_id", "source", "progress", "total",
    "parts", "seconds", "mode", "export_id", "session_id", "app_version",
}

ERROR_CODES = {
    "camera_permission", "microphone_permission", "offline", "recognize_failed",
    "low_confidence", "host_return_failed", "storage_full", "quota_full",
    "no_chunks", "upload_failed", "export_failed",
}


def _clean_payload(payload: dict[str, Any] | None) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in (payload or {}).items():
        if key not in PAYLOAD_KEYS:
            continue
        if isinstance(value, (str, int, float, bool)) or value is None:
            if isinstance(value, str):
                value = value[:160]
            out[key] = value
    return out


def record_events(conn, events: list[dict], hid: str = "hh_default") -> dict:
    if not isinstance(events, list):
        events = [events]
    saved = 0
    skipped = 0
    for raw in events[:50]:
        if not isinstance(raw, dict):
            skipped += 1
            continue
        name = str(raw.get("name") or "").strip()
        if name not in EVENT_NAMES:
            skipped += 1
            continue
        payload = _clean_payload(raw.get("payload"))
        session_id = str(raw.get("session_id") or payload.get("session_id") or "")[:64] or None
        scan_id = str(raw.get("scan_id") or payload.get("scan_id") or "")[:64] or None
        container_id = str(raw.get("container_id") or payload.get("container_id") or "")[:64] or None
        error_code = str(raw.get("error_code") or payload.get("error_code") or "")[:48] or None
        if error_code and error_code not in ERROR_CODES:
            error_code = error_code[:48]
        duration_ms = raw.get("duration_ms", payload.get("duration_ms"))
        try:
            duration_ms = int(duration_ms) if duration_ms is not None else None
        except Exception:
            duration_ms = None
        at = raw.get("at") or iso()
        conn.execute(
            "INSERT INTO app_events (household_id, session_id, name, scan_id, container_id,"
            " duration_ms, error_code, payload, at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (str(raw.get("household_id") or hid), session_id, name, scan_id, container_id,
             duration_ms, error_code, json.dumps(payload, ensure_ascii=False), at),
        )
        saved += 1
    return {"status": "ok", "saved": saved, "skipped": skipped}


def summary(conn, day: str | None = None) -> dict:
    day = day or now().date().isoformat()
    rows = conn.execute(
        "SELECT name, COUNT(*) AS n FROM app_events WHERE at >= ? AND at < ? GROUP BY name",
        (day, f"{day}T99"),
    ).fetchall()
    counts = {name: 0 for name in EVENT_NAMES}
    for row in rows:
        counts[row["name"]] = row["n"]
    errors = conn.execute(
        "SELECT error_code, COUNT(*) AS n FROM app_events"
        " WHERE at >= ? AND at < ? AND error_code IS NOT NULL GROUP BY error_code",
        (day, f"{day}T99"),
    ).fetchall()
    sessions = conn.execute(
        "SELECT COUNT(DISTINCT session_id) AS n FROM app_events WHERE at >= ? AND at < ?",
        (day, f"{day}T99"),
    ).fetchone()["n"]
    return {
        "date": day,
        "counts": counts,
        "errors": {r["error_code"]: r["n"] for r in errors},
        "sessions": sessions,
        "privacy": "只存事件名、格号、时长、错误码；不存查询原文与原图。",
    }
