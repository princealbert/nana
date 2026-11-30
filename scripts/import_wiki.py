#!/usr/bin/env python3
"""把已有的 home_storage_wiki（rooms / items 的 markdown）导进纳纳档案。

只读旧目录，不修改原文件。旧格式不是必须迁移，这一步只是让 v0.1 一上来就有
可以查询的真实数据。
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import archive, db  # noqa: E402
from app.util import new_id  # noqa: E402

LAYER = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5}


def parse_frontmatter(text: str) -> dict:
    m = re.match(r"---\s*\n(.*?)\n---", text, re.S)
    if not m:
        return {}
    data = {}
    for line in m.group(1).splitlines():
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        value = value.strip()
        if value.startswith("[") and value.endswith("]"):
            data[key.strip()] = [v.strip() for v in value[1:-1].split(",") if v.strip()]
        else:
            data[key.strip()] = value
    return data


def parse_layer(text: str) -> int | None:
    m = re.search(r"第\s*([一二三四五六七八九十0-9]+)\s*层", text or "")
    if not m:
        return None
    raw = m.group(1)
    return int(raw) if raw.isdigit() else LAYER.get(raw)


def container_type(name: str) -> str:
    for t in archive.CONTAINER_TYPES:
        if t in name:
            return t
    if "柜" in name:
        return "柜"
    if "架" in name:
        return "架"
    return "柜"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--wiki", default="../home_storage_wiki")
    parser.add_argument("--household", default="hh_default")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    root = Path(args.wiki)
    items_dir = root / "items"
    if not items_dir.exists():
        print(f"找不到 {items_dir}")
        return 1

    db.init_db()
    parsed = []
    for path in sorted(items_dir.glob("*.md")):
        fm = parse_frontmatter(path.read_text(encoding="utf-8"))
        if not fm.get("name"):
            continue
        parsed.append((path, fm))

    print(f"读到 {len(parsed)} 个物品文件")
    if args.dry_run:
        for path, fm in parsed[:20]:
            print(f"- {fm.get('name')} @ {fm.get('room')} > {fm.get('container')} ({path.name})")
        return 0

    with db.get_conn() as conn:
        archive.ensure_household(conn, hid=args.household)
        created = 0
        for _, fm in parsed:
            name = str(fm["name"]).strip()
            room = str(fm.get("room") or "储物间").strip()
            cname = str(fm.get("container") or "未分类").strip()
            c = archive.create_container(conn, args.household, cname, container_type(cname), room=room)
            item = archive.upsert_item(
                conn, args.household, name,
                aliases=fm.get("aliases") if isinstance(fm.get("aliases"), list) else [],
                category=str(fm.get("category") or "杂物"),
            )
            layer = parse_layer(str(fm.get("location") or ""))
            existing = archive.latest_event(conn, item["id"])
            if existing:
                continue
            archive.add_event(
                conn, args.household, item["id"], "看到", c["id"], layer,
                source="import", confidence=0.60, note=f"从旧 wiki 导入：{fm.get('location', '')}",
            )
            created += 1
        print(f"导入 {created} 件物品，容器 {len(archive.list_containers(conn, args.household))} 个")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
