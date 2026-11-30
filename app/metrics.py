"""指标：只算 PRD 第 9 节列的六个数。"""
from __future__ import annotations

import json
from collections import defaultdict

from . import archive, db
from .util import parse_dt


def summary(conn, hid: str | None = None) -> dict:
    names = ["scan_started", "scan_confirmed", "manual_confirmed", "pending_applied",
             "query", "fill", "export", "archive_deleted"]
    data: dict[str, list[dict]] = {}
    for name in names:
        if hid:
            rows = conn.execute(
                "SELECT * FROM metrics WHERE name = ? AND household_id = ? ORDER BY at", (name, hid)
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM metrics WHERE name = ? ORDER BY at", (name,)).fetchall()
        data[name] = [dict(r) for r in rows]

    started = {r["payload"] and json.loads(r["payload"]).get("scan_id") for r in data["scan_started"]}
    started = {s for s in started if s}
    confirmed = {json.loads(r["payload"]).get("scan_id") for r in data["scan_confirmed"] + data["manual_confirmed"]}
    confirmed.discard(None)
    completion = round(len(confirmed) / len(started), 3) if started else None

    # 第二格发生率：首格后 7 天内再确认一格
    per_house: dict[str, list] = defaultdict(list)
    for r in data["scan_confirmed"] + data["manual_confirmed"]:
        per_house[r["household_id"]].append(parse_dt(r["at"]))
    second_households = 0
    total_households = 0
    for _, times in per_house.items():
        times = sorted(t for t in times if t)
        if not times:
            continue
        total_households += 1
        if len(times) >= 2 and (times[1] - times[0]).days <= 7:
            second_households += 1
    second_rate = round(second_households / total_households, 3) if total_households else None

    queries = data["query"]
    hits = 0
    for r in queries:
        status = (json.loads(r["payload"] or "{}") or {}).get("status")
        if status in ("found", "conflict", "container", "removed"):
            hits += 1
    hit_rate = round(hits / len(queries), 3) if queries else None

    fills = len(data["fill"])
    fill_rate = round(fills / (len(queries) / 10), 2) if queries else None

    exported = {r["household_id"] for r in data["export"]}
    export_rate = round(len(exported & set(per_house)) / len(per_house), 3) if per_house else None

    # 30 天回访：首格 30 天后仍有查询的户数（观察值）
    revisit = 0
    for hh, times in per_house.items():
        first = min(t for t in times if t)
        qs = [parse_dt(r["at"]) for r in queries if r["household_id"] == hh]
        if any(q and (q - first).days >= 30 for q in qs):
            revisit += 1

    total_items = len(archive.list_items(conn, hid)) if hid else conn.execute(
        "SELECT COUNT(*) AS n FROM items").fetchone()["n"]

    return {
        "single_grid_completion": {"value": completion, "target": 0.70,
                                   "note": "已确认落库的格 / 已开始的格"},
        "second_grid_rate": {"value": second_rate, "target": 0.50,
                             "note": "完成首格后 7 天内再扫一格"},
        "query_hit_rate": {"value": hit_rate, "target": 0.60,
                           "note": "代理口径：返回 found/conflict/container 的查询占比；真实 Top-3 命中需要用户点「我看到了」回执校准"},
        "fill_rate": {"value": fill_rate, "target": 3.0,
                      "note": "每 10 次查询产生的新事件数"},
        "export_rate": {"value": export_rate, "target": 0.40,
                        "note": "建档用户中导出过档案的比例"},
        "revisit_30d": {"value": revisit, "target": None, "note": "观察值，不设目标"},
        "counts": {
            "scans_started": len(started), "scans_confirmed": len(confirmed),
            "queries": len(queries), "fills": fills, "exports": len(data["export"]),
            "households_with_archive": len(per_house), "items": total_items,
        },
    }
