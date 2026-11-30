"""视觉模型用量记账：每次识别落一条，按天/模型/格汇总并折算成钱。"""
from __future__ import annotations

import csv
import io
from datetime import datetime, timedelta
from . import config
from .util import iso, now, parse_dt

# 元 / 百万 tokens。两元组＝单一价；四元组＝(闲时入, 闲时出, 峰时入, 峰时出)，按北京时间峰谷切。
PRICES: dict[str, tuple] = {
    "doubao-seed-2-1-lite": (0.8, 2.7),
    "doubao-seed-2-0-lite": (0.6, 3.6),
    "doubao-seed-2-0-mini": (0.2, 2.0),
    "doubao-seed-2-1-pro": (6.0, 30.0),
    "qwen3-vl-flash": (0.15, 1.5),
    "qwen3-vl-plus": (1.0, 10.0),
    "glm-4.6v-flash": (0.0, 0.0),
    "glm-4.6v": (1.0, 3.0),
    "hy4-flash": (0.25, 1.0),       # 5 折期至 2026-11-30，之后 0.5 / 2
    "hy4": (3.0, 9.0),              # 5 折期至 2026-12-31，之后 6 / 18
    "deepseek-flash": (1.0, 4.0, 2.0, 8.0),   # 峰谷定价
}
DEFAULT_PRICE = (0.8, 2.7)


def _is_peak() -> bool:
    """DeepSeek 口径：工作日 9–12、14–18 为高峰，其余（含周末）闲时。"""
    n = now()
    return n.weekday() < 5 and (9 <= n.hour < 12 or 14 <= n.hour < 18)


def price_of(model: str) -> tuple[float, float]:
    for prefix, p in PRICES.items():
        if model.startswith(prefix):
            if len(p) == 4:
                return (p[2], p[3]) if _is_peak() else (p[0], p[1])
            return p
    return DEFAULT_PRICE


def cost_of(model: str, input_tokens: int, output_tokens: int) -> float:
    pin, pout = price_of(model)
    return round(input_tokens * pin / 1_000_000 + output_tokens * pout / 1_000_000, 4)


def record(conn, *, household_id: str | None, scan_id: str | None, provider: str,
           model: str, usage: dict, image_count: int = 0, latency_ms: int = 0,
           request_id: str | None = None, note: str | None = None) -> dict:
    pin = int((usage or {}).get("prompt_tokens") or (usage or {}).get("input_tokens") or 0)
    pout = int((usage or {}).get("completion_tokens") or (usage or {}).get("output_tokens") or 0)
    cost = cost_of(model, pin, pout)
    conn.execute(
        "INSERT INTO usage_log (at, household_id, scan_id, provider, model, input_tokens,"
        " output_tokens, image_count, latency_ms, cost_cny, request_id, note)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (iso(), household_id, scan_id, provider, model, pin, pout, image_count,
         latency_ms, cost, request_id, note),
    )
    return {"input_tokens": pin, "output_tokens": pout, "cost_cny": cost}


def _day_range(days: int) -> list[str]:
    today = now().date()
    return [(today - timedelta(days=days - 1 - i)).isoformat() for i in range(days)]


def summary(conn, days: int = 30, household_id: str | None = None) -> dict:
    days = max(1, min(365, int(days)))
    start = (now().date() - timedelta(days=days - 1)).isoformat()
    where = "at >= ?"
    params: list = [start + "T00:00:00"]
    if household_id:
        where += " AND household_id = ?"
        params.append(household_id)

    rows = [dict(r) for r in conn.execute(
        f"SELECT * FROM usage_log WHERE {where} ORDER BY at DESC", params
    ).fetchall()]

    total_calls = len(rows)
    total_in = sum(r["input_tokens"] for r in rows)
    total_out = sum(r["output_tokens"] for r in rows)
    total_cost = round(sum(r["cost_cny"] for r in rows), 4)
    today = now().date().isoformat()
    today_rows = [r for r in rows if r["at"][:10] == today]
    today_cost = round(sum(r["cost_cny"] for r in today_rows), 4)
    budget = config.DAILY_BUDGET_CNY
    scans = len({r["scan_id"] for r in rows if r["scan_id"]})

    by_day = {d: {"date": d, "calls": 0, "cost_cny": 0.0, "input_tokens": 0, "output_tokens": 0}
              for d in _day_range(days)}
    for r in rows:
        d = r["at"][:10]
        if d in by_day:
            by_day[d]["calls"] += 1
            by_day[d]["cost_cny"] = round(by_day[d]["cost_cny"] + r["cost_cny"], 4)
            by_day[d]["input_tokens"] += r["input_tokens"]
            by_day[d]["output_tokens"] += r["output_tokens"]

    models: dict[str, dict] = {}
    for r in rows:
        m = models.setdefault(r["model"], {"model": r["model"], "calls": 0, "cost_cny": 0.0,
                                           "input_tokens": 0, "output_tokens": 0})
        m["calls"] += 1
        m["cost_cny"] = round(m["cost_cny"] + r["cost_cny"], 4)
        m["input_tokens"] += r["input_tokens"]
        m["output_tokens"] += r["output_tokens"]

    recent = [{
        "at": r["at"], "model": r["model"], "scan_id": r["scan_id"],
        "input_tokens": r["input_tokens"], "output_tokens": r["output_tokens"],
        "cost_cny": r["cost_cny"], "latency_ms": r["latency_ms"],
        "request_id": r["request_id"],
    } for r in rows[:20]]

    return {
        "days": days,
        "calls": total_calls,
        "scans": scans,
        "input_tokens": total_in,
        "output_tokens": total_out,
        "cost_cny": total_cost,
        "avg_cost_per_scan": round(total_cost / scans, 4) if scans else 0.0,
        "today": {"date": today, "calls": len(today_rows), "cost_cny": today_cost,
                  "budget_cny": budget,
                  "used_ratio": round(today_cost / budget, 3) if budget else 0.0,
                  "over_budget": bool(budget and today_cost > budget),
                  "warn": bool(budget and today_cost >= budget * 0.8)},
        "by_day": list(by_day.values()),
        "by_model": sorted(models.values(), key=lambda x: -x["cost_cny"]),
        "recent": recent,
    }


def csv_bytes(conn, days: int = 30, household_id: str | None = None) -> bytes:
    start = (now().date() - timedelta(days=days - 1)).isoformat() + "T00:00:00"
    rows = conn.execute(
        "SELECT at, scan_id, model, input_tokens, output_tokens, image_count,"
        " latency_ms, cost_cny, request_id FROM usage_log WHERE at >= ? ORDER BY at DESC",
        (start,),
    ).fetchall()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["时间", "scan_id", "模型", "输入tokens", "输出tokens", "图片数",
                "耗时ms", "估算成本元", "request_id"])
    for r in rows:
        w.writerow([r["at"], r["scan_id"], r["model"], r["input_tokens"], r["output_tokens"],
                    r["image_count"], r["latency_ms"], r["cost_cny"], r["request_id"]])
    return buf.getvalue().encode("utf-8-sig")


def prune(conn, days: int = 365) -> int:
    cutoff = (now() - timedelta(days=days)).isoformat()
    cur = conn.execute("DELETE FROM usage_log WHERE at < ?", (cutoff,))
    return cur.rowcount
