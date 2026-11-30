"""建档流水线：采集页 → 分片 → 抽帧识别 → 候选确认 → 落库。"""
from __future__ import annotations

import base64
import json
import os
import secrets
import shutil
import threading
import time
from datetime import timedelta
from pathlib import Path

from . import archive, config, db, recognition, usage
from .util import iso, new_id, normalize, now, parse_dt


def _scan_dir(scan_id: str) -> Path:
    path = config.SCAN_DIR / scan_id
    path.mkdir(parents=True, exist_ok=True)
    return path


def _base(base: str | None = None) -> str:
    return (base or config.PUBLIC_BASE_URL or "").rstrip("/")


def scan_payload(scan: dict, container: dict | None = None, base: str | None = None) -> dict:
    scan_dir = Path(scan.get("frame_dir")) if scan.get("frame_dir") else config.SCAN_DIR / scan["id"]
    frames = sorted((scan_dir / "frames").glob("*.jpg")) if scan_dir.exists() else []
    raws = sorted(scan_dir.glob("raw.*")) if scan_dir.exists() else []
    video_url = public_media(str(raws[0])) if raws else None
    candidates = []
    for c in json.loads(scan.get("candidates") or "[]"):
        frame_url = public_media(c.get("frame"))
        if not frame_url and frames:
            try:
                fi = int(c.get("frame_index") or 0)
            except Exception:
                fi = 0
            frame_url = public_media(str(frames[min(max(fi, 0), len(frames) - 1)]))
        candidates.append({
            **c,
            "thumb_url": public_media(c.get("thumb")),
            "frame_url": frame_url,
            "thumb": None,
            "frame": None,
        })
    container = container or {}
    capture = None
    if scan.get("capture_state"):
        try:
            capture = json.loads(scan["capture_state"])
        except Exception:
            capture = None
    return {
        "scan_id": scan["id"],
        "token": scan["token"],
        "status": scan["status"],
        "staged": scan["staged"],
        "replace_mode": bool(scan.get("replace_mode", 1)),
        "capture_state": capture,
        "expires_at": scan["expires_at"],
        "collect_url": f"{_base(base)}/collect/{scan['token']}",
        "container": {
            "id": container.get("id"),
            "name": container.get("name"),
            "type": container.get("type"),
            "room": container.get("room_name"),
            "hint": container.get("hint"),
        },
        "candidates": candidates,
        "video_url": video_url,
        "video_ttl_days": config.RAW_MEDIA_TTL_DAYS,
        "diff": json.loads(scan["diff"]) if scan.get("diff") else None,
        "message": scan.get("message"),
        "error_code": scan.get("error_code"),
        "checklist_url": public_media(scan.get("checklist")) if scan.get("checklist") else None,
    }


def public_media(path: str | None) -> str | None:
    if not path:
        return None
    p = Path(path)
    try:
        rel = p.resolve().relative_to(config.MEDIA_DIR.resolve())
    except Exception:
        return None
    return f"/media/{rel.as_posix()}"


def get_scan(conn, scan_id: str) -> dict | None:
    row = conn.execute("SELECT * FROM scans WHERE id = ?", (scan_id,)).fetchone()
    return dict(row) if row else None


def create_collect_link(conn, hid: str, base: str | None = None) -> dict:
    token = secrets.token_urlsafe(18)
    expires = iso(now() + timedelta(hours=config.TICKET_TTL_HOURS))
    conn.execute(
        "INSERT INTO collect_links (token, household_id, scan_id, created_at, expires_at)"
        " VALUES (?, ?, NULL, ?, ?)",
        (token, hid, iso(), expires),
    )
    return {
        "token": token,
        "collect_url": f"{_base(base)}/collect/{token}",
        "expires_at": expires,
        "household_id": hid,
    }


def get_collect_link(conn, token: str) -> dict | None:
    row = conn.execute("SELECT * FROM collect_links WHERE token = ?", (token,)).fetchone()
    return dict(row) if row else None


def resolve_collect(conn, token: str) -> dict:
    scan = get_scan_by_token(conn, token)
    if scan:
        container = archive.container_view(conn, scan["container_id"])
        payload = scan_payload(scan, container)
        return {"kind": "scan", "scan": payload, "link_token": None,
                "chunks": len(chunk_list(conn, scan["id"]))}
    link = get_collect_link(conn, token)
    if not link:
        raise KeyError("collect token not found")
    if parse_dt(link["expires_at"]) and parse_dt(link["expires_at"]) < now():
        raise ValueError("采集链接已过期")
    if link["scan_id"]:
        scan = get_scan(conn, link["scan_id"])
        if scan:
            container = archive.container_view(conn, scan["container_id"])
            payload = scan_payload(scan, container)
            return {"kind": "scan", "scan": payload, "link_token": token,
                    "chunks": len(chunk_list(conn, scan["id"]))}
    return {"kind": "link", "link_token": token, "household_id": link["household_id"],
            "expires_at": link["expires_at"], "presets": archive.GRID_PRESETS,
            "container_types": archive.CONTAINER_TYPES}


def claim_collect(conn, token: str, room: str, container_name: str, container_type: str = "柜",
                  hint: str | None = None) -> dict:
    link = get_collect_link(conn, token)
    if not link:
        raise KeyError("collect token not found")
    if parse_dt(link["expires_at"]) and parse_dt(link["expires_at"]) < now():
        raise ValueError("采集链接已过期")
    payload = create_scan(conn, link["household_id"], room, container_name, container_type, hint=hint)
    conn.execute("UPDATE collect_links SET scan_id = ? WHERE token = ?", (payload["scan_id"], token))
    payload["link_token"] = token
    return payload


def get_scan_by_token(conn, token: str) -> dict | None:
    row = conn.execute("SELECT * FROM scans WHERE token = ?", (token,)).fetchone()
    return dict(row) if row else None


def create_scan(conn, hid: str, room: str, container_name: str, container_type: str = "柜",
                hint: str | None = None, container_id: str | None = None,
                base: str | None = None) -> dict:
    if container_id:
        container = archive.container_view(conn, container_id)
    else:
        created = archive.create_container(conn, hid, container_name, container_type, room=room, hint=hint)
        container = archive.container_view(conn, created["id"])
    staged = "rescan" if archive.container_items(conn, container["id"]) else "new"
    sid = new_id("sc")
    token = secrets.token_urlsafe(18)
    expires = iso(now() + timedelta(hours=config.TICKET_TTL_HOURS))
    conn.execute(
        "INSERT INTO scans (id, household_id, container_id, token, created_at, expires_at, status, staged, replace_mode)"
        " VALUES (?, ?, ?, ?, ?, ?, 'created', ?, 1)",
        (sid, hid, container["id"], token, iso(), expires, staged),
    )
    _scan_dir(sid)
    from .retrieval import log_metric

    log_metric(conn, "scan_started", hid, {"scan_id": sid, "container_id": container["id"], "staged": staged})
    scan = get_scan(conn, sid)
    return scan_payload(scan, container, base=base)


def add_chunk(conn, scan_id: str, part: int, upload_path: Path, size: int) -> dict:
    scan = get_scan(conn, scan_id)
    if not scan:
        raise KeyError("scan not found")
    if parse_dt(scan["expires_at"]) and parse_dt(scan["expires_at"]) < now():
        raise ValueError("采集链接已过期")
    d = _scan_dir(scan_id) / "chunks"
    d.mkdir(parents=True, exist_ok=True)
    suffix = upload_path.suffix or ".webm"
    target = d / f"part_{part:04d}{suffix}"
    shutil.move(str(upload_path), target)
    conn.execute(
        "INSERT INTO chunks (scan_id, part, path, bytes, at) VALUES (?, ?, ?, ?, ?)"
        " ON CONFLICT(scan_id, part) DO UPDATE SET path = excluded.path, bytes = excluded.bytes, at = excluded.at",
        (scan_id, part, str(target), size, iso()),
    )
    row = conn.execute(
        "SELECT COUNT(*) AS n, COALESCE(SUM(bytes),0) AS b FROM chunks WHERE scan_id = ?", (scan_id,)
    ).fetchone()
    conn.execute("UPDATE scans SET status = 'uploading' WHERE id = ? AND status = 'created'", (scan_id,))
    heartbeat(conn, scan_id, seconds=max(row["n"] * 10, 0), parts=row["n"])
    return {"scan_id": scan_id, "parts": row["n"], "bytes": row["b"]}


def chunk_list(conn, scan_id: str) -> list[dict]:
    rows = conn.execute("SELECT * FROM chunks WHERE scan_id = ? ORDER BY part", (scan_id,)).fetchall()
    return [dict(r) for r in rows]


def heartbeat(conn, scan_id: str, seconds: int | float | None = None,
              parts: int | None = None, state: str | None = None) -> dict:
    """R1：每 5 秒的录制元数据。只记秒数/分片，不记画面内容。"""
    scan = get_scan(conn, scan_id)
    if not scan:
        raise KeyError("scan not found")
    try:
        prev = json.loads(scan.get("capture_state") or "{}")
    except Exception:
        prev = {}
    payload = {
        "seconds": int(max(prev.get("seconds", 0), seconds or 0)),
        "parts": int(max(prev.get("parts", 0), parts or 0)),
        "state": state or prev.get("state") or "recording",
        "updated_at": iso(),
    }
    conn.execute("UPDATE scans SET capture_state = ? WHERE id = ?",
                 (json.dumps(payload, ensure_ascii=False), scan_id))
    return payload


def retake_scan(conn, scan_id: str) -> dict:
    """R2：重拍这一格。丢弃本次候选/片段，旧档案不动；下次确认时再归档旧结果。"""
    scan = get_scan(conn, scan_id)
    if not scan:
        raise KeyError("scan not found")
    for c in chunk_list(conn, scan_id):
        try:
            Path(c["path"]).unlink(missing_ok=True)
        except Exception:
            pass
    conn.execute("DELETE FROM chunks WHERE scan_id = ?", (scan_id,))
    d = _scan_dir(scan_id)
    for name in ("frames", "candidates"):
        sub = d / name
        if sub.exists():
            shutil.rmtree(sub, ignore_errors=True)
    (d / "checklist.png").unlink(missing_ok=True)
    conn.execute(
        "UPDATE scans SET status = 'created', candidates = '[]', diff = NULL, message = NULL,"
        " checklist = NULL, confirmed_at = NULL, frame_dir = NULL, error_code = NULL,"
        " capture_state = NULL, replace_mode = 1 WHERE id = ?",
        (scan_id,),
    )
    container = archive.container_view(conn, scan["container_id"])
    return scan_payload(get_scan(conn, scan_id), container)


def reset_scan(conn, scan_id: str) -> dict:
    """放弃已录片段，从 0 重新录（A3 的另一种恢复方式）。"""
    return retake_scan(conn, scan_id)


def finish_scan(conn, scan_id: str) -> dict:
    scan = get_scan(conn, scan_id)
    if not scan:
        raise KeyError("scan not found")
    chunks = chunk_list(conn, scan_id)
    if not chunks:
        conn.execute("UPDATE scans SET status = 'failed', error_code = 'no_chunks', message = ? WHERE id = ?",
                     ("没有收到视频片段，可以重新录一次，或者手动记五件。", scan_id))
        return scan_payload(get_scan(conn, scan_id))
    conn.execute("UPDATE scans SET status = 'processing', message = ? WHERE id = ?", ("正在抽帧识别…", scan_id))
    return scan_payload(get_scan(conn, scan_id))


def run_processing(scan_id: str) -> None:
    if os.environ.get("NANA_SYNC_RECOGNITION") == "1":
        process_scan(scan_id)
    else:
        threading.Thread(target=process_scan, args=(scan_id,), daemon=True).start()


def process_scan(scan_id: str) -> None:
    """识别。任何失败都降级到「手动记五件」，不写入脏数据。"""
    with db.get_conn() as conn:
        scan = get_scan(conn, scan_id)
        if not scan:
            return
        container = archive.container_view(conn, scan["container_id"])
        d = _scan_dir(scan_id)
        pool_model_id = None
        try:
            chunks = chunk_list(conn, scan_id)
            video = recognition.merge_chunks([Path(c["path"]) for c in chunks], d)
            if not video or video.stat().st_size < 1024:
                raise RuntimeError("视频片段不可读")
            frames = recognition.extract_frames(video, d / "frames")
            if not frames:
                raise RuntimeError("抽帧失败，可能视频编码不受支持")
            if config.VISION_PROVIDER == "host":
                conn.execute(
                    "UPDATE scans SET status = 'awaiting_host', frame_dir = ?, message = ? WHERE id = ?",
                    (str(d), "帧已抽好，等宿主模型看图；在对话里说「看这一格」即可。", scan_id),
                )
                return
            t_detect = time.time()
            candidates, meta = recognition.detect(frames, container, d)
            pool_model_id = meta.get("model_id")
            if meta.get("usage"):
                usage.record(
                    conn, household_id=scan["household_id"], scan_id=scan_id,
                    provider=meta.get("provider") or config.VISION_PROVIDER,
                    model=meta.get("model") or config.VISION_MODEL,
                    usage=meta["usage"], image_count=int(meta.get("frames") or 0),
                    latency_ms=int((time.time() - t_detect) * 1000),
                    request_id=meta.get("request_id"),
                    note=f"bbox:{meta.get('bbox_mode','coord')} boxes:{meta.get('boxes_ok',0)}",
                )
            if not candidates:
                conn.execute(
                    "UPDATE scans SET status = 'empty', error_code = 'low_confidence', message = ?, frame_dir = ? WHERE id = ?",
                    ("这一格没看清。画面可能太暗或被玻璃挡住，手动记五件也一样能存。", str(d), scan_id),
                )
                return
            conn.execute(
                "UPDATE scans SET status = 'ready', error_code = NULL, candidates = ?, frame_dir = ?, message = ? WHERE id = ?",
                (json.dumps(candidates, ensure_ascii=False), str(d),
                 f"识别到 {len(candidates)} 个候选，逐张点「对」就好。", scan_id),
            )
            if pool_model_id:
                from app import model_pool
                model_pool.mark(conn, pool_model_id, True, len(candidates))
            if scan["staged"] == "rescan":
                diff = _diff(conn, scan["container_id"], candidates)
                conn.execute("UPDATE scans SET diff = ? WHERE id = ?", (json.dumps(diff, ensure_ascii=False), scan_id))
        except Exception as exc:  # noqa: BLE001
            if pool_model_id:
                try:
                    from app import model_pool
                    model_pool.mark(conn, pool_model_id, False, 0, str(exc))
                except Exception:
                    pass
            try:
                conn.execute(
                    "UPDATE scans SET status = 'failed', error_code = 'recognize_failed', message = ?, frame_dir = ? WHERE id = ?",
                    (f"识别没跑通：{exc}。可以手动记五件，片段保留 7 天。", str(d), scan_id),
                )
            except Exception:
                pass


def scan_frames(conn, scan_id: str) -> dict:
    """宿主视觉模式：把抽好的帧暴露给 Agent（它有多模态），服务端不调第三方模型。"""
    scan = get_scan(conn, scan_id)
    if not scan:
        raise KeyError("scan not found")
    d = Path(scan["frame_dir"]) if scan.get("frame_dir") else _scan_dir(scan_id)
    frame_dir = d / "frames"
    files = sorted(frame_dir.glob("*.jpg")) or sorted(frame_dir.glob("*.png")) or sorted(frame_dir.glob("*.jpeg"))
    files = recognition._pick_frames(files, config.VISION_KEYFRAMES)
    container = archive.container_view(conn, scan["container_id"]) or {}
    return {
        "scan_id": scan_id,
        "status": scan["status"],
        "container": {
            "id": container.get("id"), "name": container.get("name"),
            "type": container.get("type"), "room": container.get("room_name"),
            "hint": container.get("hint"),
        },
        "frames": [{"index": i, "path": str(f), "url": public_media(str(f))}
                   for i, f in enumerate(files)],
        "count": len(files),
    }


def apply_host_candidates(conn, scan_id: str, items: list[dict]) -> dict:
    """把宿主模型看出来的清单写成候选，后续走同一套确认/差异流程。"""
    scan = get_scan(conn, scan_id)
    if not scan:
        raise KeyError("scan not found")
    d = Path(scan["frame_dir"]) if scan.get("frame_dir") else _scan_dir(scan_id)
    frame_dir = d / "frames"
    frames = sorted(frame_dir.glob("*.jpg")) or sorted(frame_dir.glob("*.png"))
    if not frames:
        raise ValueError("这一格还没有抽帧")
    candidates = []
    for idx, item in enumerate((items or [])[:25]):
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        fi = int(item.get("frame_index") or 0)
        fi = min(max(fi, 0), len(frames) - 1)
        frame = frames[fi]
        cid = f"h{idx + 1:02d}"
        thumb = d / "candidates" / f"{cid}.jpg"
        from PIL import Image
        try:
            with Image.open(frame) as im:
                bbox = recognition.normalize_bbox(item.get("bbox"), im.size)
        except Exception:
            bbox = None
        recognition._thumb(frame, thumb, bbox, normalized=True)
        try:
            layer = min(3, max(1, int(item.get("layer") or 2)))
        except Exception:
            layer = 2
        conf = round(min(0.99, max(0.5, float(item.get("confidence") or 0.8))), 2)
        candidates.append({
            "candidate_id": cid,
            "name": name,
            "category": str(item.get("category") or "杂物")[:12],
            "layer": layer,
            "confidence": conf,
            "thumb": str(thumb),
            "frame": str(frame),
            "frame_index": fi,
            "bbox": bbox,
            "demo": False,
            "source": "host",
        })
    conn.execute(
        "UPDATE scans SET status = 'ready', candidates = ?, frame_dir = ?, message = ? WHERE id = ?",
        (json.dumps(candidates, ensure_ascii=False), str(d),
         f"宿主视觉识别到 {len(candidates)} 个候选，逐张确认就好。", scan_id),
    )
    scan = get_scan(conn, scan_id)
    if scan["staged"] == "rescan":
        diff = _diff(conn, scan["container_id"], candidates)
        conn.execute("UPDATE scans SET diff = ? WHERE id = ?", (json.dumps(diff, ensure_ascii=False), scan_id))
    container = archive.container_view(conn, scan["container_id"])
    return scan_payload(get_scan(conn, scan_id), container)


def _diff(conn, container_id: str, candidates: list[dict]) -> dict:
    existing = {normalize(i["name"]): i for i in archive.container_items(conn, container_id)}
    incoming = {normalize(c["name"]): c for c in candidates}
    added = [c for k, c in incoming.items() if k not in existing]
    missing = [
        {"item_id": i["id"], "name": i["name"], "location": i["location_text"]}
        for k, i in existing.items() if k not in incoming
    ]
    return {
        "added": [{"name": c["name"], "layer": c["layer"], "confidence": c["confidence"]} for c in added],
        "missing": missing,
    }


def _write_candidate(conn, scan: dict, cand: dict, name: str | None = None, source: str = "scan") -> dict:
    name = (name or cand["name"]).strip()
    item = archive.upsert_item(
        conn, scan["household_id"], name,
        aliases=[cand["name"]] if name != cand["name"] else [],
        category=cand.get("category"),
    )
    photo = _save_photo(conn, item, cand.get("thumb"))
    if photo:
        item = archive.upsert_item(conn, scan["household_id"], name, photo=photo)
    conf = float(cand.get("confidence") or 0.8)
    etype = "手动新增" if source in ("manual", "user_manual") else "确认"
    ev = archive.add_event(
        conn, scan["household_id"], item["id"], etype, scan["container_id"],
        cand.get("layer"), source="manual" if source in ("manual", "user_manual") else source,
        confidence=0.95 if source in ("user", "manual", "user_manual") else conf,
        note=f"建档：{cand.get('category', '')}",
    )
    return {"item": item, "event": ev}


def _save_photo(conn, item: dict, thumb: str | None) -> str | None:
    if not thumb:
        return None
    src = Path(thumb)
    if not src.exists():
        return None
    dest = config.PHOTO_DIR / f"{item['id']}.jpg"
    try:
        shutil.copyfile(src, dest)
        return str(dest)
    except Exception:
        return None


def confirm_scan(conn, scan_id: str, decisions: list[dict] | None = None, all_ok: bool = False) -> dict:
    scan = get_scan(conn, scan_id)
    if not scan:
        raise KeyError("scan not found")
    if scan["status"] != "ready":
        return {"status": "error", "message": "这一格还没有可确认的候选。"}
    candidates = {c["candidate_id"]: c for c in json.loads(scan["candidates"] or "[]")}
    decisions = decisions or []
    accepted: list[tuple[dict, str | None]] = []
    for cid, c in candidates.items():
        decision = next((d for d in decisions if d.get("candidate_id") == cid), None)
        if all_ok or (decision and decision.get("action") == "ok"):
            accepted.append((c, decision.get("name") if decision else None))
        elif decision and decision.get("action") == "rename":
            new_name = (decision.get("name") or "").strip()
            if new_name:
                accepted.append((c, new_name))
    if not accepted:
        return {"status": "error", "message": "至少确认一件，再落库。"}

    if scan["staged"] == "rescan":
        diff = json.loads(scan["diff"] or "{}")
        if not diff.get("added") and not diff.get("missing"):
            diff = {
                "added": [{"name": n or c["name"], "layer": c["layer"]} for c, n in accepted],
                "missing": [],
            }
        pid = new_id("pc")
        payload = {
            "scan_id": scan_id,
            "accepted": [{"candidate_id": c["candidate_id"], "name": n or c["name"]} for c, n in accepted],
            "added": diff.get("added", []),
            "missing": diff.get("missing", []),
            "replace": bool(scan.get("replace_mode", 1)),
        }
        conn.execute(
            "INSERT INTO pending_changes (id, scan_id, container_id, payload, status, created_at)"
            " VALUES (?, ?, ?, ?, 'pending', ?)",
            (pid, scan_id, scan["container_id"], json.dumps(payload, ensure_ascii=False), iso()),
        )
        return {
            "status": "pending_change",
            "pending_id": pid,
            "scan_id": scan_id,
            "diff": {"added": diff.get("added", []), "missing": diff.get("missing", [])},
            "message": "这一格已有档案。差异先放在待确认变更里，你确认后才覆盖。",
        }

    written = [_write_candidate(conn, scan, c, n) for c, n in accepted]
    checklist, suggestions = _finish_scan_assets(conn, scan, written)
    conn.execute(
        "UPDATE scans SET status = 'confirmed', confirmed_at = ?, checklist = ?, message = ?, candidates = ? WHERE id = ?",
        (iso(), str(checklist), "已存进档案。", json.dumps([
            {**c, "confirmed": any(c["candidate_id"] == a[0]["candidate_id"] for a in accepted)}
            for c in candidates.values()
        ], ensure_ascii=False), scan_id),
    )
    conn.execute("UPDATE containers SET last_scan_at = ? WHERE id = ?", (iso(), scan["container_id"]))
    from .retrieval import log_metric

    log_metric(conn, "scan_confirmed", scan["household_id"], {"scan_id": scan_id, "items": len(written)})
    return {
        "status": "confirmed",
        "scan_id": scan_id,
        "items": [archive.snapshot(conn, w["item"]) for w in written],
        "checklist_url": public_media(str(checklist)),
        "suggestions": suggestions,
    }


def _finish_scan_assets(conn, scan: dict, written: list[dict]) -> tuple[Path, list[str]]:
    items = [{"name": w["item"]["name"], "layer": w["event"].get("layer")} for w in written]
    suggestions = build_suggestions(items)
    path = config.SCAN_DIR / scan["id"] / "checklist.png"
    recognition.make_checklist_image(conn, scan, items, suggestions, path)
    return path, suggestions


def build_suggestions(items: list[dict]) -> list[str]:
    out = []
    n = len(items)
    layers = {i.get("layer") for i in items if i.get("layer")}
    if n >= 25:
        out.append("这一格超过 25 件，建议分两层，低频的移到下层或另找一格。")
    if len(layers) == 1 and n >= 8:
        out.append("所有物品都在同一层，建议按使用频率分区，常用的放外侧。")
    if 1 not in layers and n >= 8:
        out.append("顺手层（第 1 层）还没放东西，把高频物品往前挪。")
    if n < 8:
        out.append("这一格物品偏少，下次可以补扫下层，别一次录太久。")
    if not out:
        out.append("每一层只放一类，下次找起来更快。")
    return out[:3]


def apply_pending(conn, pending_id: str) -> dict:
    row = conn.execute("SELECT * FROM pending_changes WHERE id = ?", (pending_id,)).fetchone()
    if not row:
        raise KeyError("pending change not found")
    row = dict(row)
    if row["status"] != "pending":
        return {"status": row["status"], "message": "这条变更已经处理过了。"}
    scan = get_scan(conn, row["scan_id"])
    payload = json.loads(row["payload"])
    candidates = {c["candidate_id"]: c for c in json.loads(scan["candidates"] or "[]")}
    written = []
    archived = []
    for acc in payload.get("accepted", []):
        c = candidates.get(acc["candidate_id"])
        if c:
            written.append(_write_candidate(conn, scan, c, acc.get("name")))
    if payload.get("replace", True):
        for miss in payload.get("missing", []):
            item = archive.get_item(conn, miss.get("item_id")) if miss.get("item_id") else None
            if not item:
                continue
            ev = archive.add_event(
                conn, scan["household_id"], item["id"], "归档", scan["container_id"],
                miss.get("layer"), source="manual", confidence=0.95,
                note="重拍取代：这次没看到，旧结果归档，不再参与查询",
            )
            archived.append({"item_id": item["id"], "name": item["name"], "event_id": ev["id"]})
    conn.execute("UPDATE pending_changes SET status = 'applied' WHERE id = ?", (pending_id,))
    conn.execute("UPDATE scans SET status = 'confirmed', confirmed_at = ?, message = ? WHERE id = ?",
                 (iso(), "重拍结果已取代旧记录，旧结果归档但不删除。", scan["id"]))
    conn.execute("UPDATE containers SET last_scan_at = ? WHERE id = ?", (iso(), scan["container_id"]))
    from .retrieval import log_metric

    log_metric(conn, "pending_applied", scan["household_id"],
               {"pending_id": pending_id, "items": len(written), "archived": len(archived)})
    return {
        "status": "applied",
        "items": [archive.snapshot(conn, w["item"]) for w in written],
        "kept": [] if payload.get("replace", True) else payload.get("missing", []),
        "archived": archived,
        "message": "新看到的已落库；这次没看到的旧结果已归档，不再参与查询，但照片和事件都还在。",
    }


def _data_url_to_file(data_url: str, target: Path) -> Path | None:
    if not data_url:
        return None
    if not isinstance(data_url, str) or not data_url.startswith("data:image/"):
        raise ValueError("照片格式不对，请重新拍一张")
    try:
        head, b64 = data_url.split(",", 1)
        mime = head.split(";")[0].split(":", 1)[1].lower()
        raw = base64.b64decode(b64, validate=True)
    except Exception:
        raise ValueError("照片读不出来，请重新拍一张")
    if len(raw) > 6 * 1024 * 1024:
        raise ValueError("照片太大，最多 6MB；可以拍小一点")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(raw)
    return target


def manual_entry(conn, scan_id: str, items: list[dict], note: str = "手动记五件") -> dict:
    """R4：一屏最多五件；名称必填、层可选、每件可带一张照片。"""
    scan = get_scan(conn, scan_id)
    if not scan:
        raise KeyError("scan not found")
    if not isinstance(items, list) or not items:
        return {"status": "error", "message": "至少写一件。"}
    if len(items) > 5:
        raise ValueError("一屏最多补五件，超过就先存下这五件，再补下一屏")
    written = []
    manual_candidates = []
    for idx, raw in enumerate(items[:5]):
        name = (raw.get("name") or "").strip()
        if not name:
            continue
        if len(name) > 12:
            raise ValueError("物品名最多 12 个字")
        thumb = None
        if raw.get("photo"):
            suffix = ".png" if "image/png" in str(raw["photo"])[:32] else ".jpg"
            thumb = _data_url_to_file(raw["photo"], _scan_dir(scan_id) / "manual" / f"m{idx + 1}{suffix}")
        cand = {
            "name": name,
            "category": raw.get("category") or "杂物",
            "layer": raw.get("layer"),
            "confidence": 0.95,
            "thumb": str(thumb) if thumb else None,
        }
        w = _write_candidate(conn, scan, cand, source="manual")
        written.append(w)
        manual_candidates.append({
            "candidate_id": f"m{idx + 1:02d}",
            "name": name,
            "category": cand["category"],
            "layer": raw.get("layer"),
            "confidence": 0.95,
            "thumb": w["item"].get("photo"),
            "demo": False,
            "source": "manual",
            "confirmed": True,
        })
        if thumb:
            thumb.unlink(missing_ok=True)
    if not written:
        return {"status": "error", "message": "至少写一件。"}
    checklist, suggestions = _finish_scan_assets(conn, scan, written)
    conn.execute(
        "UPDATE scans SET status = 'confirmed', confirmed_at = ?, checklist = ?, message = ?,"
        " error_code = NULL, candidates = ? WHERE id = ?",
        (iso(), str(checklist), note, json.dumps(manual_candidates, ensure_ascii=False), scan_id),
    )
    conn.execute("UPDATE containers SET last_scan_at = ? WHERE id = ?", (iso(), scan["container_id"]))
    from .retrieval import log_metric

    log_metric(conn, "manual_confirmed", scan["household_id"], {"scan_id": scan_id, "items": len(written)})
    return {
        "status": "confirmed",
        "scan_id": scan_id,
        "items": [archive.snapshot(conn, w["item"]) for w in written],
        "checklist_url": public_media(str(checklist)),
        "suggestions": suggestions,
    }


def cleanup_expired() -> dict:
    """原始视频只保留 7 天；导出包保留 24 小时。"""
    removed_scans = 0
    removed_exports = 0
    with db.get_conn() as conn:
        cutoff = iso(now() - timedelta(days=config.RAW_MEDIA_TTL_DAYS))
        rows = conn.execute("SELECT id, frame_dir FROM scans WHERE created_at < ? AND frame_dir IS NOT NULL", (cutoff,)).fetchall()
        for row in rows:
            d = config.SCAN_DIR / row["id"]
            if d.exists():
                shutil.rmtree(d, ignore_errors=True)
            conn.execute("UPDATE scans SET frame_dir = NULL, message = COALESCE(message, '') || '（原始片段已按 7 天规则删除）' WHERE id = ?", (row["id"],))
            removed_scans += 1
        exp_cut = iso(now() - timedelta(hours=config.EXPORT_TTL_HOURS))
        rows = conn.execute("SELECT id, path FROM exports WHERE created_at < ?", (exp_cut,)).fetchall()
        for row in rows:
            p = Path(row["path"])
            if p.exists():
                p.unlink()
            conn.execute("DELETE FROM exports WHERE id = ?", (row["id"],))
            removed_exports += 1
    return {"scans": removed_scans, "exports": removed_exports}
