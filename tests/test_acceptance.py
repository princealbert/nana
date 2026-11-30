import time
from datetime import timedelta
from pathlib import Path

from fastapi.testclient import TestClient

from conftest import make_scan, upload

from app import archive, db, exporter, mcp_auth
from app.util import iso, now


def _count_items(client, container_name: str) -> int:
    data = client.get("/api/archive").json()
    cid = next(c["id"] for c in data["containers"] if c["name"] == container_name)
    return sum(1 for i in data["items"] if (i["location"] or {}).get("container_id") == cid)


# ---------------- A1 单格建档成功 ----------------
def test_a1_single_grid_build(client, video_bytes):
    started = time.time()
    scan = make_scan(client, "A1-衣柜左格")
    upload(client, scan["scan_id"], video_bytes)
    finished = client.post(f"/api/scans/{scan['scan_id']}/finish").json()
    assert finished["status"] == "ready"
    assert len(finished["candidates"]) >= 8
    assert all(c["confidence"] >= 0.7 for c in finished["candidates"])
    assert finished["video_url"].startswith("/media/")
    assert finished["candidates"][0]["frame_url"].startswith("/media/")

    confirmed = client.post(f"/api/scans/{scan['scan_id']}/confirm", json={"all_ok": True}).json()
    assert confirmed["status"] == "confirmed"
    assert len(confirmed["items"]) >= 8
    assert confirmed["checklist_url"].startswith("/media/")
    assert confirmed["suggestions"]
    assert time.time() - started < 180  # 90 秒录制 + 确认，总预算 3 分钟


def test_a1b_partial_confirm_only_writes_selected(client, video_bytes):
    """逐件确认是机制：只落点过「对」的，其余候选不写入档案。"""
    scan = make_scan(client, "A1b-部分确认")
    upload(client, scan["scan_id"], video_bytes)
    finished = client.post(f"/api/scans/{scan['scan_id']}/finish").json()
    assert finished["status"] == "ready"
    first = finished["candidates"][0]

    confirmed = client.post(f"/api/scans/{scan['scan_id']}/confirm", json={
        "decisions": [{"candidate_id": first["candidate_id"], "action": "ok", "name": first["name"]}],
    }).json()
    assert confirmed["status"] == "confirmed"
    assert len(confirmed["items"]) == 1

    reloaded = client.get(f"/api/scans/{scan['scan_id']}").json()
    flags = {c["candidate_id"]: c["confirmed"] for c in reloaded["candidates"]}
    assert flags[first["candidate_id"]] is True
    assert sum(1 for v in flags.values() if v) == 1


# ---------------- A2 识别质量不达标 ----------------
def test_a2_bad_footage_no_dirty_data(client):
    scan = make_scan(client, "A2-玻璃柜")
    finished = client.post(f"/api/scans/{scan['scan_id']}/finish").json()
    assert finished["status"] == "failed"

    before = client.get("/api/archive").json()["counts"]["items"]
    manual = client.post(f"/api/scans/{scan['scan_id']}/manual", json={
        "items": [{"name": "玻璃杯", "layer": 1}, {"name": "保温杯", "layer": 2}],
    }).json()
    assert manual["status"] == "confirmed"
    after = client.get("/api/archive").json()["counts"]["items"]
    assert after == before + 2
    assert manual["checklist_url"] == "/media/" + f"scans/{scan['scan_id']}/checklist.png"


def test_a2_corrupt_video_becomes_failed(client):
    scan = make_scan(client, "A2-暗格")
    upload(client, scan["scan_id"], b"this-is-not-a-video" * 100)
    finished = client.post(f"/api/scans/{scan['scan_id']}/finish").json()
    assert finished["status"] == "failed"
    assert "手动" in finished["message"]


# ---------------- A3 中断恢复 ----------------
def test_a3_resume_and_reset(client, video_bytes):
    scan = make_scan(client, "A3-中断柜")
    upload(client, scan["scan_id"], video_bytes[: len(video_bytes) // 2], part=0, name="a.mp4")
    upload(client, scan["scan_id"], video_bytes[len(video_bytes) // 2:], part=1, name="b.mp4")
    info = client.get(f"/api/collect/{scan['token']}").json()
    assert info["chunks"] == 2

    finished = client.post(f"/api/scans/{scan['scan_id']}/finish").json()
    assert finished["status"] == "ready"

    reset = client.post(f"/api/scans/{scan['scan_id']}/reset").json()
    assert reset["status"] == "created"
    info = client.get(f"/api/collect/{scan['token']}").json()
    assert info["chunks"] == 0


# ---------------- A4 查询命中 ----------------
def test_a4_query_hit(client):
    scan = make_scan(client, "A4-衣柜左格")
    manual = client.post(f"/api/scans/{scan['scan_id']}/manual", json={
        "items": [{"name": "护照", "layer": 2, "category": "证件"}],
    }).json()
    item = manual["items"][0]

    started = time.time()
    result = client.post("/api/query", json={"text": "护照在哪"}).json()
    elapsed = time.time() - started
    assert result["status"] == "found"
    assert result["card"]["item_id"] == item["id"]
    assert "卧室" in result["card"]["location"] and "A4-衣柜左格" in result["card"]["location"]
    assert len(result["card"]["path"]) == 3
    assert result["card"]["confidence"]["level"] == "确认"
    assert result["card"]["last_confirm"]["source_label"] == "你手动改的"
    assert elapsed < 5


# ---------------- A5 查询未命中 ----------------
def test_a5_miss_never_guesses(client):
    result = client.post("/api/query", json={"text": "车钥匙在哪"}).json()
    assert result["status"] == "not_found"
    assert "没有" in result["message"]
    assert "可能" not in result["message"]


# ---------------- A6 位置冲突 ----------------
def test_a6_conflict_and_resolution(client):
    with db.get_conn() as conn:
        hid = "hh_default"
        c1 = archive.create_container(conn, hid, "A6-抽屉一", "抽屉", room="书房")
        c2 = archive.create_container(conn, hid, "A6-抽屉二", "抽屉", room="书房")
        item = archive.upsert_item(conn, hid, "A6-充电线", category="电器")
        archive.add_event(conn, hid, item["id"], "看到", c1["id"], 1, source="user", confidence=0.95,
                          at=iso(now() - timedelta(days=3)))
        archive.add_event(conn, hid, item["id"], "移动", c2["id"], 2, source="user", confidence=0.95,
                          at=iso(now() - timedelta(days=2)))

    result = client.post("/api/query", json={"text": "A6-充电线"}).json()
    assert result["status"] == "conflict"
    assert len(result["options"]) == 2

    resolved = client.post("/api/fill", json={
        "item_id": item["id"], "container_id": c1["id"], "layer": 1, "action": "moved",
    }).json()
    assert resolved["status"] == "ok"
    again = client.post("/api/query", json={"text": "A6-充电线"}).json()
    assert again["status"] == "found"
    with db.get_conn() as conn:
        n = conn.execute("SELECT COUNT(*) AS n FROM events WHERE item_id = ?", (item["id"],)).fetchone()["n"]
    assert n == 3  # 旧事件保留，只追加一条确认


# ---------------- A7 回填改判 ----------------
def test_a7_ambiguous_location_asks_container(client):
    with db.get_conn() as conn:
        hid = "hh_default"
        c1 = archive.create_container(conn, hid, "A7-书柜", "架", room="书房")
        archive.create_container(conn, hid, "A7-书桌", "抽屉", room="书房")
        item = archive.upsert_item(conn, hid, "A7-台灯", category="电器")
        archive.add_event(conn, hid, item["id"], "看到", c1["id"], 1, source="user", confidence=0.95)
    with db.get_conn() as conn:
        before = conn.execute("SELECT COUNT(*) AS n FROM events WHERE item_id = ?", (item["id"],)).fetchone()["n"]

    result = client.post("/api/fill", json={"item_id": item["id"], "text": "在书房第二层"}).json()
    assert result["status"] == "need_container"
    assert len(result["candidates"]) <= 3
    with db.get_conn() as conn:
        after = conn.execute("SELECT COUNT(*) AS n FROM events WHERE item_id = ?", (item["id"],)).fetchone()["n"]
    assert after == before  # 解析不出容器时不写库

    target = result["candidates"][0]["container_id"]
    ok = client.post("/api/fill", json={"item_id": item["id"], "container_id": target, "layer": 2}).json()
    assert ok["status"] == "ok"
    assert "第2层" in ok["card"]["location"]


# ---------------- A8 导出与删除 ----------------
def test_a8_export_200_items(client):
    with db.get_conn() as conn:
        hid = "hh_default"
        container = archive.create_container(conn, hid, "A8-大柜", "柜", room="卧室")
        for i in range(200):
            item = archive.upsert_item(conn, hid, f"A8-物品{i:03d}", category="杂物")
            archive.add_event(conn, hid, item["id"], "看到", container["id"], (i % 3) + 1,
                              source="scan", confidence=0.8)

    started = time.time()
    exported = client.post("/api/exports", json={}).json()
    elapsed = time.time() - started
    assert elapsed < 10
    assert exported["items"] >= 200
    assert exported["expires_at"]
    assert set(["nana.md", "nana.json", "photos/"]).issubset(set(exported["files"]))

    download = client.get(f"/d/{exported['export_id']}")
    assert download.status_code == 200
    assert download.headers["content-type"] == "application/zip"

    import io
    import zipfile

    with zipfile.ZipFile(io.BytesIO(download.content)) as zf:
        names = zf.namelist()
        assert "nana.md" in names and "nana.json" in names
        assert any(n.startswith("wiki/rooms/") for n in names)
        md = zf.read("nana.md").decode("utf-8")
        assert "## 卧室" in md
        data = __import__("json").loads(zf.read("nana.json").decode("utf-8"))
        assert len(data["items"]) >= 200
        assert data["events"]


def test_a8_delete_requires_confirm(client):
    resp = client.delete("/api/households/hh_default/archive")
    assert resp.status_code == 400


# ---------------- A9 重复扫描同一格 ----------------
def test_a9_rescan_goes_to_pending_change(client, video_bytes):
    scan = make_scan(client, "A9-重扫柜")
    manual = client.post(f"/api/scans/{scan['scan_id']}/manual", json={
        "items": [{"name": "护照", "layer": 2}],
    }).json()
    assert manual["status"] == "confirmed"

    rescan = make_scan(client, "A9-重扫柜")
    assert rescan["staged"] == "rescan"
    upload(client, rescan["scan_id"], video_bytes)
    ready = client.post(f"/api/scans/{rescan['scan_id']}/finish").json()
    assert ready["status"] == "ready"
    assert ready["diff"]["added"]
    assert any(m["name"] == "护照" for m in ready["diff"]["missing"])

    pending = client.post(f"/api/scans/{rescan['scan_id']}/confirm", json={"all_ok": True}).json()
    assert pending["status"] == "pending_change"

    before = client.get("/api/archive").json()["counts"]["items"]
    # 旧档案不被覆盖：确认候选前，档案里仍然只有那一件
    assert _count_items(client, "A9-重扫柜") == 1
    assert before >= 1

    applied = client.post(f"/api/pending/{pending['pending_id']}/apply").json()
    assert applied["status"] == "applied"
    assert _count_items(client, "A9-重扫柜") > 1
    states = {i["name"]: i["state"] for i in client.get("/api/archive").json()["items"]}
    assert states["护照"] == "已归档"  # A11：没看到的旧结果归档，但记录和照片保留


# ---------------- 指标与置信度 ----------------
def test_metrics_cover_prd_section_9(client):
    summary = client.get("/api/metrics/summary").json()
    for key in ("single_grid_completion", "second_grid_rate", "query_hit_rate",
                "fill_rate", "export_rate", "revisit_30d"):
        assert key in summary
    assert summary["counts"]["items"] >= 200


def test_confidence_decay_and_bands():
    assert archive.decayed_confidence(0.95, iso(now())) == 0.95
    assert archive.decayed_confidence(0.95, iso(now() - timedelta(days=120))) == 0.75
    assert archive.decayed_confidence(0.95, iso(now() - timedelta(days=200))) == 0.55
    assert archive.band(0.95) == "确认"
    assert archive.band(0.75) == "较可信"
    assert archive.band(0.45) == "推测"


# ---------------- A10 强杀重进续拍 ----------------
def test_a10_capture_state_survives_new_client(client):
    scan = make_scan(client, "A10-续拍柜")
    hb = client.post(f"/api/scans/{scan['scan_id']}/heartbeat", json={
        "seconds": 40, "parts": 2, "state": "recording",
    }).json()
    assert hb["status"] == "ok"
    assert hb["capture_state"]["seconds"] == 40

    with TestClient(__import__("app.api", fromlist=["app"]).app) as fresh:
        fresh.headers.update({"Authorization": f"Bearer {_mcp_token(client)}"})
        got = fresh.get(f"/api/scans/{scan['scan_id']}").json()
        assert got["capture_state"]["seconds"] == 40
        assert got["capture_state"]["parts"] == 2
        assert got["capture_state"]["state"] == "recording"


# ---------------- A11 重拍取代旧结果 ----------------
def test_a11_retake_replaces_old_result_without_orphans(client, video_bytes):
    old = make_scan(client, "A11-重拍柜")
    photo = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
    manual = client.post(f"/api/scans/{old['scan_id']}/manual", json={
        "items": [{"name": "旧护照", "layer": 1, "photo": photo}],
    }).json()
    old_item = manual["items"][0]
    assert old_item["photo"]

    rescan = make_scan(client, "A11-重拍柜")
    assert rescan["staged"] == "rescan"
    upload(client, rescan["scan_id"], video_bytes)
    ready = client.post(f"/api/scans/{rescan['scan_id']}/finish").json()
    assert ready["status"] == "ready"
    pending = client.post(f"/api/scans/{rescan['scan_id']}/confirm", json={"all_ok": True}).json()
    assert pending["status"] == "pending_change"
    applied = client.post(f"/api/pending/{pending['pending_id']}/apply", json={"replace": True}).json()
    assert applied["status"] == "applied"
    assert any(a["item_id"] == old_item["id"] for a in applied["archived"])

    archive_data = client.get("/api/archive").json()
    old_row = next(i for i in archive_data["items"] if i["id"] == old_item["id"])
    assert old_row["state"] == "已归档"
    assert old_row["photo"] and Path(old_row["photo"]).exists()
    assert client.post("/api/query", json={"text": "旧护照在哪"}).json()["status"] in ("not_found", "archived")


# ---------------- A12 改名换层 3 秒内生效 ----------------
def test_a12_edit_item_takes_effect_fast(client):
    scan = make_scan(client, "A12-编辑柜")
    manual = client.post(f"/api/scans/{scan['scan_id']}/manual", json={
        "items": [{"name": "充电头", "layer": 1}],
    }).json()
    item = manual["items"][0]
    started = time.time()
    edited = client.patch(f"/api/items/{item['id']}", json={
        "name": "65W 充电头", "layer": 2, "source": "manual",
    }).json()
    elapsed = time.time() - started
    assert elapsed < 3
    assert edited["item"]["name"] == "65W 充电头"
    assert edited["item"]["location"]["layer"] == 2
    assert edited["item"]["edit_version"] == 2


# ---------------- A13 手动补 5 件 ----------------
def test_a13_manual_five_items_confirms_scan(client):
    before = client.get("/api/archive").json()["counts"]["items"]
    scan = make_scan(client, "A13-手补柜")
    items = [{"name": f"手补{i}", "layer": (i % 2) + 1} for i in range(1, 6)]
    res = client.post(f"/api/scans/{scan['scan_id']}/manual", json={"items": items}).json()
    assert res["status"] == "confirmed"
    assert len(res["items"]) == 5
    assert client.get(f"/api/scans/{scan['scan_id']}").json()["status"] == "confirmed"
    assert client.get("/api/archive").json()["counts"]["items"] == before + 5


# ---------------- A14 不在了写移除事件 + 三候选容器 ----------------
def test_a14_not_there_event_and_three_candidates(client):
    for i in range(1, 4):
        make_scan(client, f"A14-候选柜{i}")
    scan = make_scan(client, "A14-原位柜")
    manual = client.post(f"/api/scans/{scan['scan_id']}/manual", json={
        "items": [{"name": "旧钥匙", "layer": 2}],
    }).json()
    item = manual["items"][0]
    res = client.post("/api/fill", json={"item_id": item["id"], "action": "not_there"}).json()
    assert res["status"] == "ok"
    assert len(res["candidates"]) == 3
    with db.get_conn() as conn:
        last = conn.execute(
            "SELECT * FROM events WHERE item_id = ? AND type = '移除' ORDER BY rowid DESC LIMIT 1",
            (item["id"],),
        ).fetchone()
    assert last and last["type"] == "移除"
    events = client.get("/api/events/summary").json()
    assert events["counts"].get("backfill_click", 0) >= 1


# ---------------- A15 200 件异步导出 ----------------
def test_a15_export_job_200_items_under_10s(client):
    with db.get_conn() as conn:
        hid = "hh_default"
        container = archive.create_container(conn, hid, "A15-满额柜", "柜", room="卧室")
        for i in range(200):
            item = archive.upsert_item(conn, hid, f"A15-物品{i:03d}", category="杂物")
            archive.add_event(conn, hid, item["id"], "看到", container["id"], (i % 3) + 1,
                              source="scan", confidence=0.8)
    started = time.time()
    job = client.post("/api/exports/jobs", json={}).json()
    assert job["status"] == "packing" and job["total"] >= 200
    while True:
        status = client.get(f"/api/exports/jobs/{job['job_id']}").json()
        if status["status"] == "done":
            break
        assert status["status"] == "packing", status
        assert 0 <= status["done"] <= status["total"]
        time.sleep(0.05)
    elapsed = time.time() - started
    assert elapsed < 10
    assert status["download_url"].startswith("/d/")
    assert status["progress_text"].startswith("已打包")
    download = client.get(status["download_url"])
    assert download.status_code == 200
    import io
    import zipfile
    with zipfile.ZipFile(io.BytesIO(download.content)) as zf:
        assert "nana.md" in zf.namelist()


# ---------------- A16 相机权限被拒的出路 ----------------
def test_a16_permission_denied_has_manual_fallback(client):
    storage = client.get("/api/storage").json()
    assert "free_bytes" in storage and "enough" in storage
    html = Path("app/static/collect.html").read_text()
    assert "camera_permission" in html and "NotAllowedError" in html
    assert "errorSettings" in html and "manualFallback" in html
    assert "先手动记五件" in html


# ---------------- R9 十事件：白名单与原文丢弃 ----------------
def test_r9_event_tracking_whitelist(client):
    names = ["screen_open", "grid_select", "record_start", "record_end", "recognize_result",
             "confirm_finish", "manual_add", "query_answer", "backfill_click", "export_job",
             "error_shown", "session_end"]
    events = [{
        "name": name, "household_id": "hh_default", "session_id": "s_test_r9",
        "scan_id": "sc_test", "duration_ms": 1234,
        "payload": {"grid_id": "ct_test", "count": 3, "status": "ok",
                    "error_code": "offline" if name == "error_shown" else None,
                    "text": "这句话不该存", "photo": "data:image/jpeg;base64,xxx"},
    } for name in names]
    res = client.post("/api/events", json={"events": events}).json()
    assert res["saved"] == len(names)
    summary = client.get("/api/events/summary").json()
    for name in names:
        assert summary["counts"][name] >= 1
    with db.get_conn() as conn:
        row = conn.execute("SELECT payload FROM app_events WHERE session_id = 's_test_r9' LIMIT 1").fetchone()
    payload = __import__("json").loads(row["payload"])
    assert "text" not in payload and "photo" not in payload
    assert payload["grid_id"] == "ct_test"


# ---------------- A17 档案图片可放大、格子有独立编辑页 ----------------
def test_a17_archive_photo_viewer_and_container_page(client):
    scan = make_scan(client, "A17-待编辑格子")
    cid = scan["container"]["id"]

    archive_html = client.get("/archive").text
    assert 'id="photoMask"' in archive_html
    assert "openPhoto(" in archive_html
    assert f"/container/${{encodeURIComponent(c.id)}}" in archive_html

    page = client.get(f"/container/{cid}")
    assert page.status_code == 200
    assert "编辑这一格" in page.text
    assert 'id="photoMask"' in page.text

    detail = client.get(f"/api/containers/{cid}").json()
    assert detail["container"]["name"] == "A17-待编辑格子"
    assert detail["types"]

    edited = client.patch(f"/api/containers/{cid}", json={
        "name": "A17-书柜第二层", "room": "书房", "type": "架", "hint": "左边证件",
    }).json()
    assert edited["container"]["name"] == "A17-书柜第二层"
    assert edited["container"]["room_name"] == "书房"
    assert edited["container"]["type"] == "架"
    assert edited["container"]["hint"] == "左边证件"

    reloaded = client.get(f"/api/containers/{cid}").json()["container"]
    assert reloaded["name"] == "A17-书柜第二层"
    assert reloaded["room_name"] == "书房"


# ---------------- A18 MCP：五工具、Header token、一户一档 ----------------
def _mcp_rpc(client, method, params=None, token=None):
    headers = {"Authorization": f"Bearer {token}"} if token else {"Authorization": ""}
    return client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}, headers=headers)


def _mcp_token(client, household="hh_default"):
    with db.get_conn() as conn:
        return mcp_auth.issue_token(conn, household, "pytest")["token"]


def test_a18_mcp_four_tools_auth_and_tenant_isolation(client):
    with db.get_conn() as conn:
        archive.ensure_household(conn)
        c1 = archive.create_container(conn, "hh_default", "A18-MCP书柜", "架", room="书房")
        item = archive.upsert_item(conn, "hh_default", "A18-护照", category="证件")
        archive.add_event(conn, "hh_default", item["id"], "看到", c1["id"], 2, source="user", confidence=0.95)
        archive.ensure_household(conn, name="别家", hid="hh_mcp_other")
        c2 = archive.create_container(conn, "hh_mcp_other", "A18-别家抽屉", "抽屉", room="储物间")
        other = archive.upsert_item(conn, "hh_mcp_other", "A18-别家钥匙", category="杂物")
        archive.add_event(conn, "hh_mcp_other", other["id"], "看到", c2["id"], 1, source="user", confidence=0.95)
        default_token = mcp_auth.issue_token(conn, "hh_default", "pytest")["token"]
        other_token = mcp_auth.issue_token(conn, "hh_mcp_other", "pytest-other")["token"]

    init = _mcp_rpc(client, "initialize", {"protocolVersion": "2025-03-26"})
    assert init.status_code == 200
    assert init.headers["Mcp-Session-Id"].startswith("mcps_")
    assert init.json()["result"]["protocolVersion"] == "2025-03-26"

    listed = _mcp_rpc(client, "tools/list").json()["result"]["tools"]
    assert {t["name"] for t in listed} == {
        "nana_start", "nana_collect", "nana_search_archive", "nana_backfill", "nana_export_archive",
    }
    assert "当用户问" in next(t for t in listed if t["name"] == "nana_search_archive")["description"]

    welcome = _mcp_rpc(client, "tools/call", {"name": "nana_start", "arguments": {}}, default_token).json()["result"]
    assert welcome["isError"] is False
    assert welcome["structuredContent"]["status"] == "onboarding"
    assert welcome["structuredContent"]["archive_url"].startswith("http://testserver/archive")
    assert welcome["structuredContent"]["collect_url"].startswith("http://testserver/collect/")
    assert any(c.get("type") == "image" for c in welcome["content"])

    unauth = _mcp_rpc(client, "tools/call", {"name": "nana_search_archive", "arguments": {"query": "A18-护照"}})
    assert unauth.status_code == 401

    found = _mcp_rpc(client, "tools/call", {"name": "nana_search_archive", "arguments": {"query": "A18-护照"}}, default_token)
    found = found.json()["result"]
    assert found["isError"] is False
    card = found["structuredContent"]["card"]
    assert card["item_id"] == item["id"]
    assert "A18-MCP书柜" in card["location"]

    collected = _mcp_rpc(client, "tools/call", {"name": "nana_collect", "arguments": {
        "container_name": "A18-MCP新格", "room": "书房", "container_type": "抽屉",
    }}, default_token).json()["result"]
    assert collected["isError"] is False
    assert collected["structuredContent"]["collect_url"].startswith("http://testserver/collect/")

    seen = _mcp_rpc(client, "tools/call", {"name": "nana_backfill", "arguments": {
        "item_id": item["id"], "action": "seen",
    }}, default_token).json()["result"]
    assert seen["isError"] is False
    assert seen["structuredContent"]["status"] == "ok"
    assert seen["structuredContent"]["action"] == "seen"

    # 用别家 token 查不到、写不到
    cross_search = _mcp_rpc(client, "tools/call", {"name": "nana_search_archive", "arguments": {"query": "A18-护照"}}, other_token).json()["result"]
    assert cross_search["structuredContent"].get("card", {}).get("item_id") != item["id"]
    with db.get_conn() as conn:
        before = conn.execute("SELECT COUNT(*) AS n FROM events WHERE item_id = ?", (item["id"],)).fetchone()["n"]
    cross_write = _mcp_rpc(client, "tools/call", {"name": "nana_backfill", "arguments": {
        "item_id": item["id"], "action": "not_there",
    }}, other_token).json()["result"]
    assert cross_write["isError"] is True
    with db.get_conn() as conn:
        after = conn.execute("SELECT COUNT(*) AS n FROM events WHERE item_id = ?", (item["id"],)).fetchone()["n"]
    assert after == before

    export = _mcp_rpc(client, "tools/call", {"name": "nana_export_archive", "arguments": {}}, default_token).json()["result"]
    assert export["isError"] is False
    assert export["structuredContent"]["download_url"].startswith("http://testserver/d/")
    assert client.get(export["structuredContent"]["download_url"].replace("http://testserver", "")).status_code == 200


def test_a19_mcp_empty_archive_first_run_and_meta(client):
    with db.get_conn() as conn:
        archive.ensure_household(conn, name="空档家", hid="hh_mcp_empty")
        token = mcp_auth.issue_token(conn, "hh_mcp_empty", "pytest-empty")["token"]

    first = _mcp_rpc(client, "tools/call", {"name": "nana_search_archive", "arguments": {
        "query": "我家护照放哪了",
    }}, token).json()["result"]
    assert first["isError"] is False
    sc = first["structuredContent"]
    assert sc["status"] == "empty_archive"
    assert "还没有建档" in sc["message"]
    assert "90 秒" in sc["message"]
    assert "未找到" not in sc["message"]
    assert sc["collect_url"].startswith("http://testserver/collect/")
    image = next((c for c in first["content"] if c.get("type") == "image"), None)
    assert image is not None
    assert image["mimeType"] == "image/jpeg"
    assert len(image["data"]) > 1000

    empty_collect = _mcp_rpc(client, "tools/call", {"name": "nana_collect", "arguments": {
        "container_name": "A19-空档第一格", "room": "玄关", "container_type": "柜",
    }}, token).json()["result"]
    assert empty_collect["structuredContent"]["collect_url"].startswith("http://testserver/collect/")
    assert any(c.get("type") == "image" for c in empty_collect["content"])

    meta = _mcp_rpc(client, "tools/call", {"name": "nana_search_archive", "arguments": {
        "query": "我家有没有建档",
    }}, token).json()["result"]["structuredContent"]
    assert meta["status"] == "empty_archive"

    with db.get_conn() as conn:
        c = archive.create_container(conn, "hh_mcp_empty", "A19-入户柜", "柜", room="玄关")
        item = archive.upsert_item(conn, "hh_mcp_empty", "A19-护照", category="证件")
        archive.add_event(conn, "hh_mcp_empty", item["id"], "看到", c["id"], 1, source="user", confidence=0.95)

    meta2 = _mcp_rpc(client, "tools/call", {"name": "nana_search_archive", "arguments": {
        "query": "我家有没有建档",
    }}, token).json()["result"]["structuredContent"]
    assert meta2["status"] == "has_archive"
    assert meta2["items"] >= 1
    assert meta2["containers"] >= 1
    assert meta2["collect_url"].startswith("http://testserver/collect/")

    meta3 = _mcp_rpc(client, "tools/call", {"name": "nana_search_archive", "arguments": {
        "query": "家里建档没有",
    }}, token).json()["result"]["structuredContent"]
    assert meta3["status"] == "has_archive"

    miss = _mcp_rpc(client, "tools/call", {"name": "nana_search_archive", "arguments": {
        "query": "A19-不存在的东西",
    }}, token).json()["result"]["structuredContent"]
    assert miss["status"] == "not_found"
    assert miss["collect_url"].startswith("http://testserver/collect/")
