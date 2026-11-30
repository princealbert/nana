"""模型池：把「用哪个视觉模型」从代码里挪出来，变成一份可换的清单。

为什么要有它：
- 换模型不该改代码。清单里加一行就能上线，下线就设 enabled=false。
- 同一批格子在多个模型上都跑过之后，才谈得上「轮换」；否则轮换只是抽奖。
- 每一次调用都要记账（谁、花了多少、几秒、成功还是失败），否则省钱是空话。

清单文件：data/model_pool.json，结构见 default_pool()。
策略（环境变量 NANA_POOL_STRATEGY，或清单里的 strategy）：
- fixed   只用 primary（默认，行为与以前一致，不惊动线上）
- least   选今天调用次数最少的那个——最省事的「雨露均沾」
- rotate  按清单顺序轮流，用 model_health.calls 计数
"""
from __future__ import annotations

import json
import os
from datetime import date

from . import config

POOL_FILE = config.DATA_DIR / "model_pool.json"


def default_pool() -> dict:
    """没有清单时，至少保证现有配置能用。"""
    return {
        "strategy": "fixed",
        "primary": "doubao-seed-2.1-lite",
        "candidates": [
            {
                "id": "doubao-seed-2.1-lite",
                "label": "豆包 Seed 2.1-lite",
                "base_url": config.VISION_BASE_URL,
                "model": config.VISION_MODEL,
                "api_key_env": "ARK_API_KEY",
                "price_in": 0.8,
                "price_out": 2.7,
                "enabled": True,
            }
        ],
    }


def load() -> dict:
    if POOL_FILE.exists():
        try:
            data = json.loads(POOL_FILE.read_text(encoding="utf-8"))
        except Exception:
            data = default_pool()
    else:
        data = default_pool()
    data.setdefault("candidates", [])
    data.setdefault("strategy", "fixed")
    data["strategy"] = (os.environ.get("NANA_POOL_STRATEGY") or data["strategy"]).lower()
    return data


def enabled(pool: dict | None = None) -> list[dict]:
    pool = pool or load()
    return [c for c in pool["candidates"] if c.get("enabled", True)]


def _key(cand: dict) -> str:
    return (os.environ.get(cand.get("api_key_env", ""), "")
            or os.environ.get("NANA_VISION_API_KEY", "")).strip()


def usable(pool: dict | None = None) -> list[dict]:
    """有 key 的候选才真的能跑。"""
    return [c for c in enabled(pool) if _key(c)]


def _calls_today(model_id: str) -> int:
    from . import db
    try:
        with db.get_conn() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM usage_log WHERE model = ? AND at >= ?",
                (model_id, date.today().isoformat() + "T00:00:00"),
            ).fetchone()
            return int(row[0] or 0)
    except Exception:
        return 0


# BYOK 先关：内测阶段不碰用户的 key，信任链优先。代码留着，开关打开即恢复。
BYOK_ENABLED = False


def household_key(conn, household_id: str | None, model_id: str) -> str | None:
    """这一户自己填的 key（BYOK）。有就先用自己的，成本落在用户身上，不占主人的额度。"""
    if not BYOK_ENABLED or not household_id:
        return None
    try:
        row = conn.execute(
            "SELECT api_key FROM household_keys WHERE household_id = ? AND model_id = ?",
            (household_id, model_id),
        ).fetchone()
        return row["api_key"] if row else None
    except Exception:
        return None


def resolve(preferred: str | None = None, household_id: str | None = None) -> dict:
    """按策略选一个候选，返回可直接用的 {id, base_url, model, api_key, price_in, price_out}。"""
    pool = load()
    # 自带 key 也算可用：先把有户级 key 的候选补进来
    if household_id:
        from . import db
        with db.get_conn() as conn:
            for c in enabled(pool):
                key = household_key(conn, household_id, c["id"])
                if key:
                    c["_byok_key"] = key
    # 自带 key 的候选即使主人没启用，也对该户生效——用户自己选了，就按他的来
    pool_cands = [c for c in pool["candidates"]
                  if (c.get("enabled", True) or c.get("_byok_key")) and (_key(c) or c.get("_byok_key"))]
    if not pool_cands:
        # 没有池子/没有 key，退回单模型配置，让上层拿到明确的报错
        cand = dict(pool["candidates"][0]) if pool["candidates"] else default_pool()["candidates"][0]
        cand = {**cand, "api_key": ""}
        return cand

    def _final(c):
        return {**c, "api_key": c.get("_byok_key") or _key(c), "byok": bool(c.get("_byok_key"))}

    if preferred:
        for c in pool_cands:
            if c["id"] == preferred:
                return _final(c)

    strategy = pool["strategy"]
    if strategy == "least":
        cand = min(pool_cands, key=lambda c: (_calls_today(c["model"]), c["id"]))
    elif strategy == "rotate":
        from . import db
        with db.get_conn() as conn:
            rows = conn.execute("SELECT * FROM model_health").fetchall()
            health = {r["model_id"]: dict(r) for r in rows}
        cand = min(pool_cands, key=lambda c: (health.get(c["id"], {}).get("calls", 0), c["id"]))
    else:
        cand = next((c for c in pool_cands if c["id"] == pool.get("primary")), pool_cands[0])
    return _final(cand)


def mark(conn, model_id: str, ok: bool, items: int = 0, error: str | None = None) -> None:
    """记一次模型的健康度：成功/失败次数、最近一次错误。评测台和线上共用这张表。"""
    try:
        row = conn.execute("SELECT * FROM model_health WHERE model_id = ?", (model_id,)).fetchone()
        if row:
            conn.execute(
                "UPDATE model_health SET calls = calls + 1, ok = ok + ?, last_at = ?,"
                " last_error = ?, last_items = ? WHERE model_id = ?",
                (1 if ok else 0, date.today().isoformat(),
                 (error or "")[:80] or row["last_error"], items, model_id),
            )
        else:
            conn.execute(
                "INSERT INTO model_health (model_id, calls, ok, last_at, last_error, last_items)"
                " VALUES (?, 1, ?, ?, ?, ?)",
                (model_id, 1 if ok else 0, date.today().isoformat(), (error or "")[:80], items),
            )
    except Exception:
        pass


def report(conn, days: int = 30) -> list[dict]:
    """每个候选：调用次数、花费、平均单次花费、失败数、最近错误。"""
    pool = load()
    start = date.today().toordinal() - days
    from datetime import date as _d
    start_date = _d.fromordinal(max(1, start)).isoformat() + "T00:00:00"
    rows = []
    for cand in pool["candidates"]:
        agg = conn.execute(
            "SELECT COUNT(*) n, COALESCE(SUM(cost_cny),0) c, COALESCE(SUM(input_tokens),0) ti,"
            " COALESCE(SUM(output_tokens),0) to_, COALESCE(AVG(latency_ms),0) lat"
            " FROM usage_log WHERE model = ? AND at >= ?",
            (cand["model"], start_date),
        ).fetchone()
        h = conn.execute("SELECT * FROM model_health WHERE model_id = ?", (cand["id"],)).fetchone()
        n = agg["n"] or 0
        rows.append({
            "id": cand["id"],
            "label": cand.get("label", cand["id"]),
            "enabled": bool(cand.get("enabled", True)),
            "has_key": bool(_key(cand)),
            "calls": n,
            "cost": round(agg["c"] or 0, 4),
            "cost_per_call": round((agg["c"] or 0) / n, 4) if n else 0.0,
            "avg_latency_ms": int(agg["lat"] or 0),
            "ok": (h["ok"] if h else 0),
            "fail": ((h["calls"] - h["ok"]) if h else 0),
            "last_error": (h["last_error"] if h else "") or "",
        })
    return rows
