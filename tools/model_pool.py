#!/usr/bin/env python3
"""模型池看板 / 开关。

用法（nana/ 目录下）：
    python tools/model_pool.py                 # 看板：每个候选的调用、花费、失败、最近错误
    python tools/model_pool.py --days 7
    python tools/model_pool.py --strategy least        # 切换策略（写回 data/model_pool.json）
    python tools/model_pool.py --enable glm-4.6v-flash # 上线/下线某个候选
    python tools/model_pool.py --disable hy4-flash
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import db, model_pool  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--strategy", choices=["fixed", "least", "rotate"])
    ap.add_argument("--enable")
    ap.add_argument("--disable")
    ap.add_argument("--primary")
    args = ap.parse_args()

    if args.strategy or args.enable or args.disable or args.primary:
        data = json.loads(model_pool.POOL_FILE.read_text(encoding="utf-8"))
        if args.strategy:
            data["strategy"] = args.strategy
        if args.primary:
            data["primary"] = args.primary
        for c in data["candidates"]:
            if args.enable and c["id"] == args.enable:
                c["enabled"] = True
            if args.disable and c["id"] == args.disable:
                c["enabled"] = False
        model_pool.POOL_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"已写入 {model_pool.POOL_FILE}：strategy={data['strategy']} primary={data.get('primary')}")
        return

    pool = model_pool.load()
    print(f"策略 {pool['strategy']}，主用 {pool.get('primary')}，清单 {model_pool.POOL_FILE}\n")
    print(f"{'候选':<34}{'开':<4}{'key':<5}{'调用':>6}{'花费':>10}{'单次':>9}{'耗时':>8}{'失败':>5}")
    with db.get_conn() as conn:
        for r in model_pool.report(conn, args.days):
            mark = "✓" if r["enabled"] else "–"
            key = "有" if r["has_key"] else "无"
            print(f"{r['label'][:32]:<34}{mark:<4}{key:<5}{r['calls']:>6}{r['cost']:>10.4f}"
                  f"{r['cost_per_call']:>9.4f}{r['avg_latency_ms']:>7}ms{r['fail']:>5}")
            if r["last_error"]:
                print(f"    最近错误：{r['last_error']}")


if __name__ == "__main__":
    main()
