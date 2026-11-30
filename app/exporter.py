"""导出：十秒拿到一份能自己打开的档案（md + json + photos + wiki 兼容目录）。"""
from __future__ import annotations

import json
import shutil
import threading
import zipfile
from datetime import timedelta
from pathlib import Path
from typing import Callable

from . import archive, config, db
from .util import iso, new_id, now

ROOM_SLUG = {
    "客厅": "living_room", "卧室": "bedroom", "厨房": "kitchen", "书房": "study_room",
    "卫生间": "bathroom", "储物间": "storage_room",
}


def _slug(name: str) -> str:
    return ROOM_SLUG.get(name, name.replace(" ", "_"))


def _json_archive(conn, hid: str) -> dict:
    household = archive.get_household(conn, hid)
    rooms = archive.list_rooms(conn, hid)
    containers = archive.list_containers(conn, hid)
    items = [archive.snapshot(conn, i) for i in archive.list_items(conn, hid)]
    events = [dict(r) for r in conn.execute(
        "SELECT * FROM events WHERE household_id = ? ORDER BY at", (hid,)
    ).fetchall()]
    return {
        "household": {
            "id": household["id"], "name": household["name"],
            "rooms": [r["name"] for r in rooms], "version": household["version"],
        },
        "containers": [
            {"id": c["id"], "room": c["room_name"], "name": c["name"], "type": c["type"],
             "hint": c["hint"], "capacity": c["capacity"]}
            for c in containers
        ],
        "items": [
            {"id": i["id"], "name": i["name"], "aliases": i["aliases"], "category": i["category"],
             "state": i["state"], "room": (i["location"] or {}).get("room"),
             "container": (i["location"] or {}).get("container"),
             "layer": (i["location"] or {}).get("layer"),
             "location": i["location_text"], "confidence": i["confidence"]["score"],
             "confidence_level": i["confidence"]["level"],
             "last_confirm": i["last_confirm"]}
            for i in items
        ],
        "events": events,
    }


def _md(conn, hid: str) -> str:
    household = archive.get_household(conn, hid)
    lines = [
        f"# {household['name']} · 纳纳档案",
        "",
        f"导出时间：{iso()} ｜ 版本：v{household['version']}",
        "",
        "> 位置是「最后已知」，不是实时位置。每条记录都带依据与时间。",
        "",
        "## 目录",
        "",
    ]
    rooms = archive.list_rooms(conn, hid)
    containers = archive.list_containers(conn, hid)
    items = [archive.snapshot(conn, i) for i in archive.list_items(conn, hid)]
    for room in rooms:
        cs = [c for c in containers if c["room_name"] == room["name"]]
        room_items = [i for i in items if (i["location"] or {}).get("room") == room["name"]]
        if not cs and not room_items:
            continue
        lines.append(f"- {room['name']}：{len(room_items)} 件 / {len(cs)} 个容器")
    lines.append("")
    for room in rooms:
        cs = [c for c in containers if c["room_name"] == room["name"]]
        room_items = [i for i in items if (i["location"] or {}).get("room") == room["name"]]
        if not cs and not room_items:
            continue
        lines += [f"## {room['name']}", ""]
        for c in cs:
            ci = [i for i in room_items if (i["location"] or {}).get("container_id") == c["id"]]
            head = f"### {c['name']}（{c['type']}"
            if c["hint"]:
                head += f"，{c['hint']}"
            head += "）"
            lines += [head, ""]
            if not ci:
                lines += ["暂无记录。", ""]
                continue
            lines += ["| 物品 | 层 | 置信度 | 上次确认 |", "| --- | --- | --- | --- |"]
            for i in sorted(ci, key=lambda x: ((x["location"] or {}).get("layer") or 0, x["name"])):
                layer = (i["location"] or {}).get("layer")
                last = i["last_confirm"]
                last_txt = f"{last['at'][:10]}（{last['source_label']}）" if last else "无"
                lines.append(f"| {i['name']} | {layer or '—'} | {i['confidence']['level']} {i['confidence']['score']:.2f} | {last_txt} |")
            lines.append("")
        loose = [i for i in room_items if not i["location"] or not any(
            i["location"]["container_id"] == c["id"] for c in cs)]
        if loose:
            lines += ["### 未归档到容器", ""]
            for i in loose:
                lines.append(f"- {i['name']}：{i['location_text']}（{i['confidence']['level']}）")
            lines.append("")
    lines += ["## 已取出", ""]
    removed = [i for i in items if i["state"] == "已移除"]
    if not removed:
        lines.append("暂无。")
    for i in removed:
        lines.append(f"- {i['name']}：{i['removed_at'][:10] if i['removed_at'] else '之前'} 标记为取出")
    lines.append("")
    return "\n".join(lines)


def _wiki_files(conn, hid: str) -> dict[str, str]:
    household = archive.get_household(conn, hid)
    rooms = archive.list_rooms(conn, hid)
    containers = archive.list_containers(conn, hid)
    items = [archive.snapshot(conn, i) for i in archive.list_items(conn, hid)]
    files: dict[str, str] = {}
    for room in rooms:
        cs = [c for c in containers if c["room_name"] == room["name"]]
        ri = [i for i in items if (i["location"] or {}).get("room") == room["name"]]
        fm = [
            "---",
            f"id: {room['id']}",
            f"name: {room['name']}",
            "aliases: []",
            f"containers: [{', '.join(c['name'] for c in cs)}]",
            f"items_count: {len(ri)}",
            f"created: {room['created_at'][:10]}",
            "---",
            "",
            f"# {room['name']}",
            "",
            "## 容器",
            "",
        ]
        for c in cs:
            fm.append(f"- {c['name']}（{c['type']}）")
        if not cs:
            fm.append("- 暂无")
        fm += ["", "## 物品", ""]
        for i in ri:
            fm.append(f"- {i['name']}：{i['location_text']}（{i['confidence']['level']}）")
        if not ri:
            fm.append("- 暂无")
        files[f"wiki/rooms/{_slug(room['name'])}.md"] = "\n".join(fm) + "\n"
    for c in containers:
        ci = [i for i in items if (i["location"] or {}).get("container_id") == c["id"]]
        fm = [
            "---",
            f"id: {c['id']}",
            f"name: {c['name']}",
            f"room: {c['room_name']}",
            f"type: {c['type']}",
            f"hint: {c['hint'] or ''}",
            f"items_count: {len(ci)}",
            "---",
            "",
            f"# {c['name']}",
            "",
            "## 物品",
            "",
        ]
        for i in ci:
            fm.append(f"- {i['name']}（第{(i['location'] or {}).get('layer') or '?'}层，{i['confidence']['level']}）")
        if not ci:
            fm.append("- 暂无")
        files[f"wiki/containers/{_slug(c['name'])}.md"] = "\n".join(fm) + "\n"
    for i in items:
        loc = i["location"] or {}
        fm = [
            "---",
            f"id: {i['id']}",
            f"name: {i['name']}",
            f"aliases: [{', '.join(i['aliases'])}]",
            f"category: {i['category']}",
            f"room: {loc.get('room', '')}",
            f"container: {loc.get('container', '')}",
            f"location: {i['location_text']}",
            f"state: {i['state']}",
            f"confidence: {i['confidence']['score']}",
            "---",
            "",
            f"# {i['name']}",
            "",
            "## 位置信息",
            f"- **房间**: {loc.get('room', '未记录')}",
            f"- **容器**: {loc.get('container', '未记录')}",
            f"- **具体位置**: 第{loc.get('layer') or '?'}层",
            f"- **置信度**: {i['confidence']['level']}（{i['confidence']['score']:.2f}）",
            "",
            "## 依据",
        ]
        if i["last_confirm"]:
            fm.append(f"- 上次确认：{i['last_confirm']['at']}（{i['last_confirm']['source_label']}）")
            fm.append(f"- 确认位置：{i['last_confirm']['location_text']}")
        else:
            fm.append("- 暂无确认记录")
        files[f"wiki/items/{_slug(i['name'])}.md"] = "\n".join(fm) + "\n"
    return files


def export_archive(conn, hid: str, base: str | None = None,
                   progress: Callable[[int, int], None] | None = None) -> dict:
    household = archive.get_household(conn, hid)
    eid = new_id("ex")
    work = config.EXPORT_DIR / eid
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    (work / "photos").mkdir()
    data = _json_archive(conn, hid)
    total = len(data["items"])
    if progress:
        progress(0, total)
    (work / "nana.json").write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    (work / "nana.md").write_text(_md(conn, hid), encoding="utf-8")
    for rel, content in _wiki_files(conn, hid).items():
        path = work / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    photos = {i["id"]: i.get("photo") for i in archive.list_items(conn, hid)}
    for idx, item in enumerate(data["items"], start=1):
        photo = photos.get(item["id"])
        if photo and Path(photo).exists():
            shutil.copyfile(photo, work / "photos" / f"{item['id']}.jpg")
        if progress and (idx % 20 == 0 or idx == total):
            progress(idx, total)
    zip_path = config.EXPORT_DIR / f"{eid}.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(work.rglob("*")):
            if path.is_file():
                zf.write(path, path.relative_to(work).as_posix())
    shutil.rmtree(work, ignore_errors=True)
    expires = iso(now() + timedelta(hours=config.EXPORT_TTL_HOURS))
    conn.execute(
        "INSERT INTO exports (id, household_id, path, created_at, expires_at) VALUES (?, ?, ?, ?, ?)",
        (eid, hid, str(zip_path), iso(), expires),
    )
    from .retrieval import log_metric

    log_metric(conn, "export", hid, {"export_id": eid, "items": total})
    return {
        "status": "ok",
        "export_id": eid,
        "download_url": f"{(base or config.PUBLIC_BASE_URL or '').rstrip('/')}/d/{eid}",
        "expires_at": expires,
        "items": total,
        "containers": len(data["containers"]),
        "bytes": zip_path.stat().st_size,
        "files": ["nana.md", "nana.json", "photos/", "wiki/rooms/", "wiki/containers/", "wiki/items/"],
        "delete_cloud_copy": {
            "available": True,
            "default": "不删除",
            "note": "导出包默认不删除云端副本；需要删除时显式调用 delete_archive，并会二次确认。",
        },
        "household": household["name"],
    }


def create_job(conn, hid: str, base: str | None = None) -> dict:
    job_id = new_id("ej")
    total = len(archive.list_items(conn, hid))
    conn.execute(
        "INSERT INTO export_jobs (id, household_id, status, total, done, created_at, updated_at)"
        " VALUES (?, ?, 'packing', ?, 0, ?, ?)",
        (job_id, hid, total, iso(), iso()),
    )
    return {"status": "packing", "job_id": job_id, "total": total, "done": 0}


def run_job(job_id: str, hid: str, base: str | None = None) -> None:
    with db.get_conn() as conn:
        def tick(done: int, total: int) -> None:
            conn.execute(
                "UPDATE export_jobs SET done = ?, total = ?, updated_at = ? WHERE id = ?",
                (done, total, iso(), job_id),
            )
            conn.commit()

        try:
            result = export_archive(conn, hid, base=base, progress=tick)
            conn.execute(
                "UPDATE export_jobs SET status = 'done', done = total, export_id = ?, updated_at = ? WHERE id = ?",
                (result["export_id"], iso(), job_id),
            )
        except Exception as exc:  # noqa: BLE001
            conn.execute(
                "UPDATE export_jobs SET status = 'failed', error = ?, updated_at = ? WHERE id = ?",
                (str(exc)[:160], iso(), job_id),
            )


def start_job(job_id: str, hid: str, base: str | None = None) -> None:
    threading.Thread(target=run_job, args=(job_id, hid, base), daemon=True).start()


def get_job(conn, job_id: str) -> dict | None:
    row = conn.execute("SELECT * FROM export_jobs WHERE id = ?", (job_id,)).fetchone()
    if not row:
        return None
    job = dict(row)
    if job["status"] == "done" and job.get("export_id"):
        exp = get_export(conn, job["export_id"])
        if exp:
            job["download_url"] = f"/d/{exp['id']}"
            job["items"] = job["total"]
            job["expires_at"] = exp["expires_at"]
    job["progress_text"] = f"正在打包 {job['done']}/{job['total']}"
    if job["status"] == "done":
        job["progress_text"] = f"已打包 {job['total']} 件"
    return job


def get_export(conn, eid: str) -> dict | None:
    row = conn.execute("SELECT * FROM exports WHERE id = ?", (eid,)).fetchone()
    return dict(row) if row else None


def delete_archive(conn, hid: str) -> dict:
    household = archive.get_household(conn, hid)
    photos = [Path(i["photo"]) for i in archive.list_items(conn, hid) if i.get("photo")]
    conn.execute("DELETE FROM events WHERE household_id = ?", (hid,))
    conn.execute("DELETE FROM items WHERE household_id = ?", (hid,))
    conn.execute("DELETE FROM containers WHERE household_id = ?", (hid,))
    conn.execute("DELETE FROM rooms WHERE household_id = ?", (hid,))
    conn.execute("UPDATE households SET version = version + 1, updated_at = ? WHERE id = ?", (iso(), hid))
    for p in photos:
        try:
            if p.exists():
                p.unlink()
        except Exception:
            pass
    for d in config.SCAN_DIR.glob("*"):
        if d.is_dir():
            shutil.rmtree(d, ignore_errors=True)
    from .retrieval import log_metric

    log_metric(conn, "archive_deleted", hid, {"name": household["name"]})
    return {"status": "deleted", "household": household["name"],
            "message": "云端档案已删除；本地导出包仍在你的设备上。"}
