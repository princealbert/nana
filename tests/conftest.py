import os
import subprocess
import tempfile
from pathlib import Path

import pytest

TMP_DATA = Path(tempfile.mkdtemp(prefix="nana-test-"))
os.environ["NANA_DATA_DIR"] = str(TMP_DATA)
os.environ["NANA_VISION_PROVIDER"] = "demo"
os.environ["NANA_SYNC_RECOGNITION"] = "1"
os.environ["NANA_PUBLIC_BASE_URL"] = "http://testserver"
os.environ["NANA_SKIP_PUBLIC_PROBE"] = "1"

FFMPEG = None
for candidate in (
    "/opt/homebrew/Caskroom/miniconda/base/bin/ffmpeg",
    "/opt/homebrew/bin/ffmpeg",
    "/usr/local/bin/ffmpeg",
):
    if Path(candidate).exists():
        FFMPEG = candidate
        break
if FFMPEG:
    os.environ["NANA_FFMPEG"] = FFMPEG

from fastapi.testclient import TestClient  # noqa: E402

from app.api import app  # noqa: E402
from app import db, mcp_auth  # noqa: E402


@pytest.fixture()
def client():
    with TestClient(app) as c:
        with db.get_conn() as conn:
            token = mcp_auth.issue_token(conn, "hh_default", "pytest")["token"]
        c.headers.update({"Authorization": f"Bearer {token}"})
        yield c


@pytest.fixture(scope="session")
def video_bytes(tmp_path_factory):
    if not FFMPEG:
        pytest.skip("ffmpeg 不可用")
    out = tmp_path_factory.mktemp("media") / "clip.mp4"
    subprocess.run(
        [
            FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "testsrc=duration=6:size=640x480:rate=15",
            "-pix_fmt", "yuv420p", str(out),
        ],
        check=True,
    )
    return out.read_bytes()


def make_scan(client, container_name, room="卧室", ctype="柜", hint="测试"):
    resp = client.post("/api/scans", json={
        "room": room, "container_name": container_name, "container_type": ctype, "hint": hint,
    })
    assert resp.status_code == 200, resp.text
    return resp.json()


def upload(client, scan_id, data: bytes, part: int = 0, name: str = "chunk.mp4",
           content_type: str = "video/mp4"):
    resp = client.post(
        f"/api/scans/{scan_id}/chunks",
        data={"part": str(part)},
        files={"file": (name, data, content_type)},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()
