"""宿主视觉通道：抽帧 → awaiting_host → Agent 回写候选 → 确认落库。"""
from pathlib import Path

from conftest import make_scan, upload

from app import config


def test_host_channel_end_to_end(client, video_bytes, monkeypatch):
    monkeypatch.setattr(config, "VISION_PROVIDER", "host")
    scan = make_scan(client, "HOST-书架")
    upload(client, scan["scan_id"], video_bytes)
    finished = client.post(f"/api/scans/{scan['scan_id']}/finish").json()
    assert finished["status"] == "awaiting_host"

    frames = client.get(f"/api/scans/{scan['scan_id']}/frames").json()
    assert 0 < frames["count"] <= config.VISION_KEYFRAMES
    assert all(Path(f["path"]).exists() for f in frames["frames"])
    assert all(f["url"].startswith("/media/") for f in frames["frames"])

    items = [
        {"name": "《人类简史》", "category": "书", "layer": 2, "confidence": 0.8},
        {"name": "剪刀", "category": "工具", "layer": 1, "confidence": 0.9},
    ]
    written = client.post(f"/api/scans/{scan['scan_id']}/host-candidates", json={"items": items}).json()
    assert written["status"] == "ready"
    assert [c["name"] for c in written["candidates"]] == ["《人类简史》", "剪刀"]
    assert all(c["source"] == "host" for c in written["candidates"])
    assert all(c["thumb_url"].startswith("/media/") for c in written["candidates"])

    confirmed = client.post(f"/api/scans/{scan['scan_id']}/confirm", json={"all_ok": True}).json()
    assert confirmed["status"] == "confirmed"
    assert len(confirmed["items"]) == 2


def test_host_channel_rejects_empty_items(client, video_bytes, monkeypatch):
    monkeypatch.setattr(config, "VISION_PROVIDER", "host")
    scan = make_scan(client, "HOST-空清单")
    upload(client, scan["scan_id"], video_bytes)
    assert client.post(f"/api/scans/{scan['scan_id']}/finish").json()["status"] == "awaiting_host"
    resp = client.post(f"/api/scans/{scan['scan_id']}/host-candidates", json={"items": []})
    assert resp.status_code == 400
