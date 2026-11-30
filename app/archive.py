"""档案领域层：户 / 房间 / 容器 / 物品 / 事件。

关键约束：物品不持有位置字段，当前位置完全由最新事件推导。
"""
from __future__ import annotations

import json
from typing import Any

from .util import iso, new_id, now, parse_dt

ROOM_PRESETS = [
    ("客厅", "1"),
    ("卧室", "1"),
    ("厨房", "1"),
    ("书房", "1"),
    ("卫生间", "1"),
    ("储物间", "-1"),
]

CONTAINER_TYPES = ["柜", "抽屉", "箱", "架", "挂钩", "台面", "缝隙"]

GRID_PRESETS = [
    {"name": "入户柜", "type": "柜", "room": "客厅", "hint": "玄关处"},
    {"name": "厨房吊柜", "type": "柜", "room": "厨房", "hint": "灶台上方"},
    {"name": "厨房地柜", "type": "柜", "room": "厨房", "hint": "灶台下方"},
    {"name": "冰箱", "type": "柜", "room": "厨房", "hint": "冷藏与冷冻"},
    {"name": "衣柜", "type": "柜", "room": "卧室", "hint": "卧室大衣柜"},
    {"name": "床头柜", "type": "抽屉", "room": "卧室", "hint": "床边"},
    {"name": "床下收纳", "type": "箱", "room": "卧室", "hint": "床底"},
    {"name": "立柜", "type": "柜", "room": "客厅", "hint": "靠墙"},
    {"name": "书柜", "type": "架", "room": "书房", "hint": "书桌旁"},
    {"name": "书桌", "type": "台面", "room": "书房", "hint": "桌面与抽屉"},
    {"name": "电视柜", "type": "柜", "room": "客厅", "hint": "电视下方"},
    {"name": "储物箱", "type": "箱", "room": "储物间", "hint": "地面堆放"},
]

EVENT_TYPES = ["看到", "放入", "移动", "取出", "移除", "推断", "确认", "手动新增", "归档"]
SOURCE_BASE = {"user": 0.95, "scan": 0.80, "inference": 0.50, "import": 0.60, "manual": 0.95, "host": 0.85}
SOURCE_LABEL = {
    "user": "你确认的", "scan": "扫描识别", "inference": "对话推断",
    "import": "旧档案导入", "manual": "你手动改的", "host": "宿主模型",
}
REMOVED_TYPES = ("取出", "移除")
ARCHIVED_STATE = "已归档"


def band(score: float) -> str:
    if score >= 0.9:
        return "确认"
    if score >= 0.6:
        return "较可信"
    return "推测"


def decayed_confidence(base: float, at: str | None) -> float:
    dt = parse_dt(at)
    if not dt:
        return round(base, 2)
    age_days = (now() - dt).days
    if age_days > 90:
        steps = (age_days - 90) // 30 + 1
        base = base - 0.1 * steps
    return round(max(0.0, base), 2)


def touch(conn, household_id: str) -> None:
    conn.execute(
        "UPDATE households SET version = version + 1, updated_at = ? WHERE id = ?",
        (iso(), household_id),
    )


def ensure_household(conn, name: str = "我的家", hid: str = "hh_default") -> dict:
    row = conn.execute("SELECT * FROM households WHERE id = ?", (hid,)).fetchone()
    if row:
        return dict(row)
    conn.execute(
        "INSERT INTO households (id, name, version, updated_at) VALUES (?, ?, 1, ?)",
        (hid, name, iso()),
    )
    for room_name, floor in ROOM_PRESETS:
        conn.execute(
            "INSERT INTO rooms (id, household_id, name, floor, created_at) VALUES (?, ?, ?, ?, ?)",
            (new_id("rm"), hid, room_name, floor, iso()),
        )
    return dict(conn.execute("SELECT * FROM households WHERE id = ?", (hid,)).fetchone())


def get_household(conn, hid: str = "hh_default") -> dict:
    row = conn.execute("SELECT * FROM households WHERE id = ?", (hid,)).fetchone()
    if not row:
        return ensure_household(conn, hid=hid)
    return dict(row)


def list_rooms(conn, hid: str) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM rooms WHERE household_id = ? ORDER BY created_at, name", (hid,)
    ).fetchall()
    return [dict(r) for r in rows]


def resolve_room(conn, hid: str, name: str, create: bool = True) -> dict | None:
    name = (name or "").strip()
    if not name:
        return None
    rooms = list_rooms(conn, hid)
    for room in rooms:
        if room["name"] == name:
            return room
    for room in rooms:
        if name in room["name"] or room["name"] in name:
            return room
    if not create:
        return None
    rid = new_id("rm")
    conn.execute(
        "INSERT INTO rooms (id, household_id, name, floor, created_at) VALUES (?, ?, ?, ?, ?)",
        (rid, hid, name, "1", iso()),
    )
    return dict(conn.execute("SELECT * FROM rooms WHERE id = ?", (rid,)).fetchone())


def create_container(conn, hid: str, name: str, ctype: str = "柜", room: str | None = None,
                     hint: str | None = None, capacity: str | None = None) -> dict:
    name = (name or "").strip() or "未命名格"
    ctype = ctype if ctype in CONTAINER_TYPES else "柜"
    existing = conn.execute(
        "SELECT * FROM containers WHERE household_id = ? AND name = ? AND archived_at IS NULL", (hid, name)
    ).fetchone()
    if existing:
        return {**dict(existing), "created": False}
    room_row = resolve_room(conn, hid, room or "储物间") if room else None
    if room_row is None:
        room_row = resolve_room(conn, hid, "储物间")
    cid = new_id("ct")
    conn.execute(
        "INSERT INTO containers (id, household_id, room_id, name, type, hint, parent_id, capacity, last_scan_at, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, NULL, ?, NULL, ?)",
        (cid, hid, room_row["id"], name, ctype, hint, capacity, iso()),
    )
    touch(conn, hid)
    return {**dict(conn.execute("SELECT * FROM containers WHERE id = ?", (cid,)).fetchone()), "created": True}


def update_container(conn, hid: str, cid: str, name: str | None = None, ctype: str | None = None,
                     room: str | None = None, hint: str | None = None) -> dict:
    """编辑格子名、房间、类型、备注；不动物品和事件历史。"""
    container = container_view(conn, cid)
    if not container or container["household_id"] != hid or container.get("archived_at"):
        raise KeyError("container not found")
    new_name = (name if name is not None else container["name"]).strip()
    if not new_name:
        raise ValueError("格子名不能为空")
    if len(new_name) > 20:
        raise ValueError("格子名最多 20 个字")
    new_type = ctype if ctype is not None else container["type"]
    if new_type not in CONTAINER_TYPES:
        raise ValueError("格子类型不对")
    duplicate = conn.execute(
        "SELECT id FROM containers WHERE household_id = ? AND name = ? AND id <> ? AND archived_at IS NULL",
        (hid, new_name, cid),
    ).fetchone()
    if duplicate:
        raise ValueError("已经有同名格子，换一个名字再存")
    if room is not None:
        room_row = resolve_room(conn, hid, room.strip() or "储物间", create=True)
        rid = room_row["id"]
    else:
        rid = container["room_id"]
    conn.execute(
        "UPDATE containers SET name = ?, type = ?, room_id = ?, hint = ? WHERE id = ?",
        (new_name, new_type, rid, (hint if hint is not None else container.get("hint")) or None, cid),
    )
    touch(conn, hid)
    return container_view(conn, cid)


def delete_container(conn, hid: str, cid: str) -> dict:
    """R2：删除整格。物品记为归档，照片和事件保留；容器移出当前档案。"""
    container = container_view(conn, cid)
    if not container or container["household_id"] != hid:
        raise KeyError("container not found")
    items = container_items(conn, cid)
    archived = []
    for item in items:
        ev = latest_event(conn, item["id"])
        add_event(
            conn, hid, item["id"], "归档", cid, ev.get("layer") if ev else None,
            source="manual", confidence=0.95, note="删除整格：旧记录归档，不再参与查询",
        )
        archived.append(item["id"])
    conn.execute("UPDATE containers SET archived_at = ? WHERE id = ?", (iso(), cid))
    touch(conn, hid)
    return {"status": "deleted", "container_id": cid, "name": container["name"],
            "archived_items": archived,
            "message": "这一格已从当前档案移走；旧记录和照片还保留，只是不再参与查询。"}


def get_container(conn, cid: str) -> dict | None:
    row = conn.execute("SELECT * FROM containers WHERE id = ?", (cid,)).fetchone()
    return dict(row) if row else None


def container_view(conn, cid: str) -> dict | None:
    row = conn.execute(
        "SELECT c.*, r.name AS room_name, r.floor AS floor FROM containers c"
        " JOIN rooms r ON r.id = c.room_id WHERE c.id = ?",
        (cid,),
    ).fetchone()
    return dict(row) if row else None


def list_containers(conn, hid: str, room: str | None = None) -> list[dict]:
    sql = (
        "SELECT c.*, r.name AS room_name FROM containers c JOIN rooms r ON r.id = c.room_id"
        " WHERE c.household_id = ? AND c.archived_at IS NULL"
    )
    params: list[Any] = [hid]
    if room:
        sql += " AND r.name = ?"
        params.append(room)
    sql += " ORDER BY c.last_scan_at DESC, c.created_at DESC"
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def find_container_by_name(conn, hid: str, name: str) -> list[dict]:
    """按名称模糊查找容器；用于回填时列出候选。"""
    from .util import normalize

    q = normalize(name)
    hits = []
    for c in list_containers(conn, hid):
        n = normalize(c["name"])
        if not q:
            continue
        score = 0.0
        if n == q:
            score = 1.0
        elif q in n or n in q:
            score = 0.8
        elif c["room_name"] and (c["room_name"] in q or q in c["room_name"]):
            score = 0.4
        if score:
            hits.append((score, c))
    hits.sort(key=lambda x: (-x[0], x[1]["created_at"]))
    return [c for _, c in hits]


def upsert_item(conn, hid: str, name: str, aliases: list[str] | None = None,
                category: str | None = None, photo: str | None = None) -> dict:
    name = (name or "").strip() or "未命名物品"
    row = conn.execute(
        "SELECT * FROM items WHERE household_id = ? AND name = ?", (hid, name)
    ).fetchone()
    alias_list = [a.strip() for a in (aliases or []) if a and a.strip()]
    if row:
        merged = set(json.loads(row["aliases"] or "[]")) | set(alias_list)
        conn.execute(
            "UPDATE items SET aliases = ?, category = COALESCE(?, category), photo = COALESCE(?, photo) WHERE id = ?",
            (json.dumps(sorted(merged), ensure_ascii=False), category, photo, row["id"]),
        )
        return dict(conn.execute("SELECT * FROM items WHERE id = ?", (row["id"],)).fetchone())
    iid = new_id("it")
    conn.execute(
        "INSERT INTO items (id, household_id, name, aliases, category, state, photo, created_at)"
        " VALUES (?, ?, ?, ?, ?, '在档', ?, ?)",
        (iid, hid, name, json.dumps(alias_list, ensure_ascii=False), category or "杂物", photo, iso()),
    )
    touch(conn, hid)
    return dict(conn.execute("SELECT * FROM items WHERE id = ?", (iid,)).fetchone())


def get_item(conn, iid: str) -> dict | None:
    row = conn.execute("SELECT * FROM items WHERE id = ?", (iid,)).fetchone()
    return dict(row) if row else None


def list_items(conn, hid: str) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM items WHERE household_id = ? ORDER BY created_at", (hid,)
    ).fetchall()
    return [dict(r) for r in rows]


def add_event(conn, hid: str, item_id: str, etype: str, container_id: str | None = None,
              layer: int | None = None, source: str = "user", confidence: float | None = None,
              note: str | None = None, at: str | None = None) -> dict:
    if etype not in EVENT_TYPES:
        raise ValueError(f"unknown event type: {etype}")
    base = SOURCE_BASE.get(source, 0.50)
    score = round(float(confidence if confidence is not None else base), 2)
    eid = new_id("ev")
    at = at or iso()
    conn.execute(
        "INSERT INTO events (id, household_id, item_id, type, container_id, layer, at, source, confidence, note)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (eid, hid, item_id, etype, container_id, layer, at, source, score, note),
    )
    if etype in REMOVED_TYPES:
        conn.execute("UPDATE items SET state = '已移除' WHERE id = ?", (item_id,))
    elif etype == "归档":
        conn.execute("UPDATE items SET state = ? WHERE id = ?", (ARCHIVED_STATE, item_id))
    elif score < 0.6:
        conn.execute("UPDATE items SET state = '待确认' WHERE id = ?", (item_id,))
    else:
        conn.execute("UPDATE items SET state = '在档' WHERE id = ?", (item_id,))
    touch(conn, hid)
    return dict(conn.execute("SELECT * FROM events WHERE id = ?", (eid,)).fetchone())


def latest_event(conn, item_id: str, etype_exclude: tuple[str, ...] = REMOVED_TYPES + ("归档",)) -> dict | None:
    sql = "SELECT * FROM events WHERE item_id = ?"
    params: list[Any] = [item_id]
    if etype_exclude:
        sql += " AND type NOT IN (%s)" % ",".join("?" for _ in etype_exclude)
        params.extend(etype_exclude)
    sql += " ORDER BY at DESC, rowid DESC LIMIT 1"
    row = conn.execute(sql, params).fetchone()
    return dict(row) if row else None


def last_removal(conn, item_id: str) -> dict | None:
    row = conn.execute(
        "SELECT * FROM events WHERE item_id = ? AND type IN ('取出','移除')"
        " ORDER BY at DESC, rowid DESC LIMIT 1",
        (item_id,),
    ).fetchone()
    return dict(row) if row else None


def last_archived(conn, item_id: str) -> dict | None:
    row = conn.execute(
        "SELECT * FROM events WHERE item_id = ? AND type = '归档' ORDER BY at DESC, rowid DESC LIMIT 1",
        (item_id,),
    ).fetchone()
    return dict(row) if row else None


def recent_events(conn, item_id: str, days: int = 7) -> list[dict]:
    cutoff = now().timestamp() - days * 86400
    rows = conn.execute("SELECT * FROM events WHERE item_id = ? ORDER BY at DESC, rowid DESC", (item_id,)).fetchall()
    out = []
    for r in rows:
        dt = parse_dt(r["at"])
        if dt and dt.timestamp() >= cutoff:
            out.append(dict(r))
    return out


def location_of_event(conn, event: dict | None) -> dict | None:
    if not event or not event.get("container_id"):
        return None
    c = container_view(conn, event["container_id"])
    if not c:
        return None
    return {
        "room": c["room_name"],
        "container": c["name"],
        "container_id": c["id"],
        "container_type": c["type"],
        "hint": c["hint"],
        "layer": event.get("layer"),
    }


def location_text(loc: dict | None) -> str:
    if not loc:
        return "尚未记录位置"
    parts = [loc["room"], loc["container"]]
    if loc.get("layer"):
        parts.append(f"第{loc['layer']}层")
    return " > ".join(parts)


def path_steps(loc: dict | None) -> list[str]:
    if not loc:
        return ["还没有位置记录"]
    steps = [f"进{loc['room']}"]
    step2 = f"找到{loc['container']}"
    if loc.get("hint"):
        step2 += f"（{loc['hint']}）"
    steps.append(step2)
    steps.append(f"看第{loc['layer']}层" if loc.get("layer") else "打开查看")
    return steps


def detect_conflict(conn, item_id: str, days: int = 7) -> dict | None:
    """同一物品 7 天内有两条以上互相矛盾（不同容器）且置信度差 <0.2 的事件。

    用户一旦回答过「哪处是现在」，就写一条带「冲突确认」备注的看到事件，
    之前的矛盾不再重复打扰；旧事件保留，作为历史。
    """
    events = [e for e in recent_events(conn, item_id, days)
              if e["container_id"] and e["type"] not in REMOVED_TYPES + ("归档",)]
    resolved = conn.execute(
        "SELECT at FROM events WHERE item_id = ? AND note LIKE '%冲突确认%' ORDER BY at DESC LIMIT 1",
        (item_id,),
    ).fetchone()
    if resolved:
        events = [e for e in events if e["at"] > resolved["at"]]
    by_container: dict[str, dict] = {}
    for e in events:
        conf = decayed_confidence(e["confidence"], e["at"])
        cur = by_container.get(e["container_id"])
        if not cur or conf > cur["confidence"] or (conf == cur["confidence"] and e["at"] > cur["at"]):
            by_container[e["container_id"]] = {**e, "confidence": conf}
    if len(by_container) < 2:
        return None
    ranked = sorted(by_container.values(), key=lambda e: (e["confidence"], e["at"]), reverse=True)
    if ranked[0]["confidence"] - ranked[1]["confidence"] >= 0.2:
        return None
    return {"primary": ranked[0], "secondary": ranked[1]}


def snapshot(conn, item: dict) -> dict:
    """物品的查询视图：位置 + 置信度 + 上次确认 + 三步路径。"""
    ev = latest_event(conn, item["id"])
    removal = last_removal(conn, item["id"]) if item["state"] == "已移除" else None
    archived = last_archived(conn, item["id"]) if item["state"] == ARCHIVED_STATE else None
    loc = location_of_event(conn, ev)
    conf = decayed_confidence(ev["confidence"], ev["at"]) if ev else 0.50
    user_ev = conn.execute(
        "SELECT * FROM events WHERE item_id = ? AND source IN ('user','manual')"
        " ORDER BY at DESC, rowid DESC LIMIT 1",
        (item["id"],),
    ).fetchone()
    last_confirm = dict(user_ev) if user_ev else ev
    return {
        "id": item["id"],
        "name": item["name"],
        "aliases": json.loads(item["aliases"] or "[]"),
        "category": item["category"],
        "state": item["state"],
        "photo": item["photo"],
        "location": loc,
        "location_text": location_text(loc),
        "path": path_steps(loc),
        "confidence": {"score": conf, "level": band(conf)},
        "last_event": _event_view(conn, ev),
        "last_confirm": _event_view(conn, last_confirm),
        "removed_at": removal["at"] if removal else None,
        "archived_at": archived["at"] if archived else None,
        "edit_version": item.get("edit_version", 1),
    }


def _event_view(conn, ev: dict | None) -> dict | None:
    if not ev:
        return None
    loc = location_of_event(conn, ev)
    return {
        "at": ev["at"],
        "type": ev["type"],
        "source": ev["source"],
        "source_label": SOURCE_LABEL.get(ev["source"], ev["source"]),
        "confidence": decayed_confidence(ev["confidence"], ev["at"]),
        "location_text": location_text(loc) if loc else None,
    }


def container_items(conn, cid: str) -> list[dict]:
    """容器内物品：由每件物品的最新事件推导，不做反查表。归档/已移除不进当前格。"""
    items = list_items(conn, get_container(conn, cid)["household_id"])
    out = []
    for item in items:
        if item["state"] in ("已移除", ARCHIVED_STATE, "待确认"):
            continue
        ev = latest_event(conn, item["id"])
        if ev and ev.get("container_id") == cid:
            out.append({**snapshot(conn, item), "layer": ev.get("layer")})
    return out


def recent_containers(conn, hid: str, exclude_id: str | None = None, limit: int = 3) -> list[dict]:
    """回填「不在了」时给三个最近容器，不带当前容器。"""
    rows = [c for c in list_containers(conn, hid) if c["id"] != exclude_id]
    rows.sort(key=lambda c: (c["last_scan_at"] or "", c["created_at"] or ""), reverse=True)
    return rows[:limit]


def edit_item(conn, hid: str, item_id: str, name: str | None = None,
              container_id: str | None = None, layer: int | None = None,
              state: str | None = None, source: str = "manual") -> dict:
    """R3：改名（≤12 字）/ 换层 / 标记不在了。每次编辑追加一条人工事件。"""
    item = get_item(conn, item_id)
    if not item or item["household_id"] != hid:
        raise KeyError("item not found")
    current = latest_event(conn, item_id)
    cur_container = current.get("container_id") if current else None
    cur_layer = current.get("layer") if current else None

    events: list[dict] = []
    if name is not None:
        new_name = (name or "").strip()
        if not new_name:
            raise ValueError("名字不能为空")
        if len(new_name) > 12:
            raise ValueError("名字最多 12 个字，短一点更好找")
        if new_name != item["name"]:
            other = conn.execute(
                "SELECT id FROM items WHERE household_id = ? AND name = ? AND id != ?",
                (hid, new_name, item_id),
            ).fetchone()
            if other:
                raise ValueError("档案里已有同名物品，先给它换个更具体的名字")
            aliases = sorted(set(json.loads(item["aliases"] or "[]")) | {item["name"]})
            conn.execute(
                "UPDATE items SET name = ?, aliases = ?, edit_version = edit_version + 1 WHERE id = ?",
                (new_name, json.dumps(aliases, ensure_ascii=False), item_id),
            )
            events.append(add_event(
                conn, hid, item_id, "确认", cur_container, cur_layer, source=source,
                confidence=0.95, note=f"手动改名：{item['name']} → {new_name}"[:80],
            ))
            item = get_item(conn, item_id)

    if state == "已移除":
        events.append(add_event(
            conn, hid, item_id, "移除", cur_container, cur_layer, source=source,
            confidence=0.95, note="手动标记：不在了",
        ))
    elif container_id or layer is not None:
        target = container_id or cur_container
        if not target:
            raise ValueError("这件物品还没有位置，先选一个容器")
        container = container_view(conn, target)
        if not container or container["household_id"] != hid:
            raise ValueError("这个容器不在档案里")
        target_layer = layer if layer is not None else cur_layer
        events.append(add_event(
            conn, hid, item_id, "移动", target, target_layer, source=source,
            confidence=0.95, note="手动改位置",
        ))
    elif state == "在档":
        events.append(add_event(
            conn, hid, item_id, "确认", cur_container, cur_layer, source=source,
            confidence=0.95, note="手动恢复为在档",
        ))

    return {"status": "ok", "item": snapshot(conn, get_item(conn, item_id)),
            "events": events, "version": get_item(conn, item_id).get("edit_version", 1)}


def card(conn, item: dict, alternatives: list[dict] | None = None) -> dict:
    snap = snapshot(conn, item)
    return {
        "title": snap["name"],
        "item_id": snap["id"],
        "category": snap["category"],
        "state": snap["state"],
        "location": snap["location_text"],
        "location_parts": snap["location"],
        "confidence": snap["confidence"],
        "last_confirm": snap["last_confirm"],
        "path": snap["path"],
        "photo": snap["photo"],
        "actions": [
            {"id": "seen", "label": "我看到了", "item_id": snap["id"], "style": "outline"},
            {"id": "not_there", "label": "不在了", "item_id": snap["id"], "style": "outline"},
        ],
        "alternatives": alternatives or [],
    }
