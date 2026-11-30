"""查询与回填：给最后已知位置，不给当前位置。"""
from __future__ import annotations

import re
from typing import Any

from . import archive
from .util import human_ago, jaccard, normalize, now, parse_dt

CN_NUM = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


def _aliases(item: dict) -> list[str]:
    import json

    return json.loads(item["aliases"] or "[]")


def score_item(q: str, item: dict) -> float:
    name = normalize(item["name"])
    aliases = [normalize(a) for a in _aliases(item)]
    cat = normalize(item["category"] or "")
    if not q:
        return 0.0
    if q == name:
        return 1.0
    if q in aliases or any(q == a for a in aliases):
        return 0.97
    if q in name or name in q:
        return 0.90
    if any(q in a or a in q for a in aliases):
        return 0.85
    if cat and (cat in q or q in cat):
        return 0.70
    j = max(jaccard(q, name), max((jaccard(q, a) for a in aliases), default=0.0))
    # 只共享编号/泛词不算匹配，避免「A18-护照」命中「A18-钥匙」
    if j >= 0.34:
        return round(0.45 + 0.5 * j, 2)
    return 0.0


def _effective(conn, item: dict) -> tuple[float, str]:
    ev = archive.latest_event(conn, item["id"])
    if not ev:
        return 0.50, ""
    return archive.decayed_confidence(ev["confidence"], ev["at"]), ev["at"]


def speech_for(card: dict) -> str:
    conf = card["confidence"]
    last = card["last_confirm"]
    if not last:
        return f"我还没有{card['title']}的位置记录。"
    ago = human_ago(parse_dt(last["at"]))
    return (
        f"{card['title']}在{card['location']}，{conf['level']}。"
        f"最后一条记录是{last['source_label']}，{ago}。"
    )


def query(conn, hid: str, text: str) -> dict:
    q = normalize(text)
    items = archive.list_items(conn, hid)
    scored: list[tuple[float, float, str, dict]] = []
    for item in items:
        score = score_item(q, item)
        if score <= 0:
            continue
        conf, at = _effective(conn, item)
        scored.append((score, conf, at, item))
    scored.sort(key=lambda x: (x[0], x[1], x[2]), reverse=True)

    if not scored:
        return _fallback_location_or_missing(conn, hid, text, q)

    best = scored[0]
    # 被「重拍」取代的旧结果：保留在归档里，但不再当作当前位置回答
    if best[3]["state"] == archive.ARCHIVED_STATE:
        archived = archive.last_archived(conn, best[3]["id"])
        return {
            "status": "archived",
            "query": text,
            "title": best[3]["name"],
            "archived_at": archived["at"] if archived else None,
            "message": f"这条是旧记录，已被最近一次重拍归档，不再作为当前位置。可以重新扫一下那一格。",
            "actions": [{"id": "record_now", "label": "重扫一格"}],
        }
    # 已移除：明确说明，不做“可能还在”的猜测
    if best[3]["state"] == "已移除":
        removal = archive.last_removal(conn, best[3]["id"])
        return {
            "status": "removed",
            "query": text,
            "title": best[3]["name"],
            "removed_at": removal["at"] if removal else None,
            "message": f"这条记录在{_cn_date(removal['at']) if removal else '之前'}标记为不在了，现在没有位置。",
            "actions": [{"id": "re_record", "label": "重新记一次", "item_id": best[3]["id"]}],
        }

    conflict = archive.detect_conflict(conn, best[3]["id"])
    if conflict:
        primary = archive.location_of_event(conn, conflict["primary"])
        secondary = archive.location_of_event(conn, conflict["secondary"])
        return {
            "status": "conflict",
            "query": text,
            "title": best[3]["name"],
            "message": "两处都有记录，哪一处是现在？",
            "options": [
                {
                    "location": archive.location_text(primary),
                    "container_id": conflict["primary"]["container_id"],
                    "layer": conflict["primary"].get("layer"),
                    "confidence": archive.band(conflict["primary"]["confidence"]),
                },
                {
                    "location": archive.location_text(secondary),
                    "container_id": conflict["secondary"]["container_id"],
                    "layer": conflict["secondary"].get("layer"),
                    "confidence": archive.band(conflict["secondary"]["confidence"]),
                },
            ],
            "item_id": best[3]["id"],
        }

    # 低分且与第二名接近：只做一轮澄清
    if best[0] < 0.60 and len(scored) > 1 and (best[0] - scored[1][0]) < 0.06:
        return {
            "status": "clarify",
            "query": text,
            "message": "我找到了几件相近的东西，是哪一件？",
            "options": [
                {
                    "item_id": it["id"],
                    "label": f"{it['name']}（{it['category']}，{archive.snapshot(conn, it)['location_text']}）",
                }
                for _, _, _, it in scored[:3]
            ],
        }

    if best[0] < 0.45:
        return _fallback_location_or_missing(conn, hid, text, q)

    alternatives = [
        {
            "item_id": it["id"],
            "title": it["name"],
            "location": archive.snapshot(conn, it)["location_text"],
            "confidence": archive.snapshot(conn, it)["confidence"],
        }
        for _, _, _, it in scored[1:4]
    ]
    card = archive.card(conn, best[3], alternatives=alternatives)
    return {"status": "found", "query": text, "card": card, "speech": speech_for(card)}


def _cn_date(at: str | None) -> str:
    dt = parse_dt(at)
    return f"{dt.year}年{dt.month}月{dt.day}日" if dt else "之前"


def _fallback_location_or_missing(conn, hid: str, text: str, q: str) -> dict:
    """没有物品命中时，先看看是不是在问某个容器/房间；否则明确说没有记录。"""
    containers = archive.find_container_by_name(conn, hid, text) or archive.find_container_by_name(conn, hid, q)
    if containers:
        c = containers[0]
        items = archive.container_items(conn, c["id"])
        return {
            "status": "container",
            "query": text,
            "title": f"{c['room_name']} > {c['name']}",
            "items": [
                {"name": i["name"], "layer": i["layer"], "confidence": i["confidence"]}
                for i in sorted(items, key=lambda x: (x["layer"] or 0, x["name"]))
            ],
            "message": f"{c['room_name']}的{c['name']}里记录了{len(items)}件物品。",
        }
    return {
        "status": "not_found",
        "query": text,
        "message": "档案里没有这个物品的记录。要现在记一次吗？拍一张它所在的位置，十秒就能记下来。",
        "actions": [{"id": "record_now", "label": "现在记一次"}],
    }


LAYER_RE = re.compile(r"第?([0-9一二三四五六七八九十]+)层")
ORDINAL_RE = re.compile(r"(上|中|下)层")


def parse_layer(text: str) -> int | None:
    m = LAYER_RE.search(text or "")
    if m:
        raw = m.group(1)
        if raw.isdigit():
            return int(raw)
        if raw == "十":
            return 10
        return CN_NUM.get(raw[0])
    m = ORDINAL_RE.search(text or "")
    if m:
        return {"上": 1, "中": 2, "下": 3}[m.group(1)]
    return None


def parse_location(conn, hid: str, text: str) -> dict:
    text = text or ""
    rooms = archive.list_rooms(conn, hid)
    room_hit = None
    for room in sorted(rooms, key=lambda r: len(r["name"]), reverse=True):
        if room["name"] in text or normalize(room["name"]) in normalize(text):
            room_hit = room
            break
    layer = parse_layer(text)
    containers = [
        c for c in archive.list_containers(conn, hid)
        if c["name"] and (c["name"] in text or normalize(c["name"]) in normalize(text))
    ]
    if room_hit:
        containers = [c for c in containers if c["room_name"] == room_hit["name"]]
    if len(containers) == 1:
        return {"status": "ok", "container": containers[0], "layer": layer}
    scope = containers or [
        c for c in archive.list_containers(conn, hid) if room_hit and c["room_name"] == room_hit["name"]
    ] or archive.list_containers(conn, hid)
    return {
        "status": "need_container",
        "room": room_hit["name"] if room_hit else None,
        "layer": layer,
        "candidates": [
            {"container_id": c["id"], "label": f"{c['room_name']} > {c['name']}", "room": c["room_name"],
             "name": c["name"], "hint": c["hint"]}
            for c in scope[:3]
        ],
        "message": "解析不出唯一的容器，点一个最近的容器吧。" if room_hit or containers else "档案里还没有容器，先建一格。",
    }


def fill(conn, hid: str, item_id: str | None = None, text: str | None = None,
         container_id: str | None = None, layer: int | None = None, action: str = "moved") -> dict:
    item = archive.get_item(conn, item_id) if item_id else None
    if item is None and text:
        result = query(conn, hid, text)
        if result["status"] == "found":
            item = archive.get_item(conn, result["card"]["item_id"])
    if item is None:
        return {"status": "error", "message": "没找到要回填的物品，先说物品名或在结果卡上点选。"}
    if item["household_id"] != hid:
        return {"status": "error", "message": "这件物品不在当前家庭的档案里。"}

    current = archive.latest_event(conn, item["id"])
    cur_loc = archive.location_of_event(conn, current)

    if action in ("not_there", "removed", "missing"):
        ev = archive.add_event(
            conn, hid, item["id"], "移除", cur_loc["container_id"] if cur_loc else None,
            cur_loc.get("layer") if cur_loc else None, source="user", confidence=0.95,
            note="结果卡回复：不在了",
        )
        candidates = [
            {"container_id": c["id"], "label": f"{c['room_name']} > {c['name']}",
             "room": c["room_name"], "name": c["name"]}
            for c in archive.recent_containers(
                conn, hid, exclude_id=cur_loc["container_id"] if cur_loc else None, limit=3)
        ]
        loc_text = archive.location_text(cur_loc) if cur_loc else "上次记录的位置"
        return {
            "status": "ok", "action": "not_there", "event_id": ev["id"],
            "candidates": candidates,
            "message": f"已记下：{item['name']}不在{loc_text}。最近动过的是下面三格，点一个就能改位置。",
        }

    if action == "seen" and not container_id:
        if not cur_loc:
            return {
                "status": "need_container",
                "item_id": item["id"],
                "message": "这件东西还没有位置记录，先告诉我它在哪个容器。",
                "candidates": [
                    {"container_id": c["id"], "label": f"{c['room_name']} > {c['name']}"}
                    for c in archive.list_containers(conn, hid)[:3]
                ],
            }
        ev = archive.add_event(
            conn, hid, item["id"], "确认", cur_loc["container_id"], cur_loc.get("layer"),
            source="user", confidence=0.95, note="结果卡回复：我看到了",
        )
        card = archive.card(conn, archive.get_item(conn, item["id"]))
        return {"status": "ok", "action": "seen", "card": card, "event_id": ev["id"],
                "message": f"已记录：{item['name']}在{card['location']}，{human_ago(parse_dt(ev['at']))}看到。"}

    target_container = container_id
    target_layer = layer
    if not target_container and text:
        parsed = parse_location(conn, hid, text)
        if parsed["status"] != "ok":
            return {"status": "need_container", "item_id": item["id"], **parsed}
        target_container = parsed["container"]["id"]
        target_layer = layer if layer is not None else parsed["layer"]
    if not target_container:
        return {
            "status": "need_container",
            "item_id": item["id"],
            "message": "告诉我房间或容器，或者从下面选一个。",
            "candidates": [
                {"container_id": c["id"], "label": f"{c['room_name']} > {c['name']}"}
                for c in archive.list_containers(conn, hid)[:3]
            ],
        }

    container = archive.container_view(conn, target_container)
    if not container:
        return {"status": "error", "message": "这个容器不在档案里。"}
    had_conflict = archive.detect_conflict(conn, item["id"]) is not None
    same = cur_loc and cur_loc["container_id"] == target_container and (cur_loc.get("layer") == target_layer)
    etype = "确认" if same else "移动"
    ev = archive.add_event(
        conn, hid, item["id"], etype, target_container, target_layer,
        source="user", confidence=0.95,
        note="冲突确认：用户选择这一处" if had_conflict else "用户回填位置",
    )
    card = archive.card(conn, archive.get_item(conn, item["id"]))
    return {
        "status": "ok",
        "action": "seen" if same else "moved",
        "card": card,
        "event_id": ev["id"],
        "message": f"已记下：{item['name']}现在在{card['location']}。",
    }


def log_metric(conn, name: str, hid: str | None, payload: dict | None = None) -> None:
    import json

    conn.execute(
        "INSERT INTO metrics (household_id, name, payload, at) VALUES (?, ?, ?, ?)",
        (hid, name, json.dumps(payload or {}, ensure_ascii=False), now().isoformat()),
    )
