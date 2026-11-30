from __future__ import annotations

import sqlite3
from contextlib import contextmanager

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS mcp_tokens (
    id TEXT PRIMARY KEY,
    household_id TEXT NOT NULL,
    label TEXT,
    token_hash TEXT NOT NULL UNIQUE,
    prefix TEXT,
    created_at TEXT NOT NULL,
    last_used_at TEXT,
    active INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS households (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS rooms (
    id TEXT PRIMARY KEY,
    household_id TEXT NOT NULL,
    name TEXT NOT NULL,
    floor TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS containers (
    id TEXT PRIMARY KEY,
    household_id TEXT NOT NULL,
    room_id TEXT NOT NULL,
    name TEXT NOT NULL,
    type TEXT NOT NULL,
    hint TEXT,
    parent_id TEXT,
    capacity TEXT,
    last_scan_at TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS items (
    id TEXT PRIMARY KEY,
    household_id TEXT NOT NULL,
    name TEXT NOT NULL,
    aliases TEXT NOT NULL DEFAULT '[]',
    category TEXT,
    state TEXT NOT NULL DEFAULT '在档',
    photo TEXT,
    created_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_items_name ON items(household_id, name);

CREATE TABLE IF NOT EXISTS events (
    id TEXT PRIMARY KEY,
    household_id TEXT NOT NULL,
    item_id TEXT NOT NULL,
    type TEXT NOT NULL,
    container_id TEXT,
    layer INTEGER,
    at TEXT NOT NULL,
    source TEXT NOT NULL,
    confidence REAL NOT NULL,
    note TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_item ON events(item_id, at);

CREATE TABLE IF NOT EXISTS scans (
    id TEXT PRIMARY KEY,
    household_id TEXT NOT NULL,
    container_id TEXT NOT NULL,
    token TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    status TEXT NOT NULL,
    staged TEXT NOT NULL DEFAULT 'new',
    candidates TEXT NOT NULL DEFAULT '[]',
    diff TEXT,
    confirmed_at TEXT,
    frame_dir TEXT,
    checklist TEXT,
    message TEXT
);

CREATE TABLE IF NOT EXISTS chunks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scan_id TEXT NOT NULL,
    part INTEGER NOT NULL,
    path TEXT NOT NULL,
    bytes INTEGER NOT NULL,
    at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_chunks_unique ON chunks(scan_id, part);

CREATE TABLE IF NOT EXISTS pending_changes (
    id TEXT PRIMARY KEY,
    scan_id TEXT,
    container_id TEXT,
    payload TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS exports (
    id TEXT PRIMARY KEY,
    household_id TEXT NOT NULL,
    path TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS collect_links (
    token TEXT PRIMARY KEY,
    household_id TEXT NOT NULL,
    scan_id TEXT,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS usage_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    household_id TEXT,
    scan_id TEXT,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    image_count INTEGER NOT NULL DEFAULT 0,
    latency_ms INTEGER NOT NULL DEFAULT 0,
    cost_cny REAL NOT NULL DEFAULT 0,
    request_id TEXT,
    note TEXT
);
CREATE INDEX IF NOT EXISTS idx_usage_at ON usage_log(at);

-- 模型池健康度：每个候选的成功/失败次数、最近错误、最近一次识别件数
CREATE TABLE IF NOT EXISTS model_health (
    model_id TEXT PRIMARY KEY,
    calls INTEGER NOT NULL DEFAULT 0,
    ok INTEGER NOT NULL DEFAULT 0,
    last_at TEXT,
    last_error TEXT,
    last_items INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS metrics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    household_id TEXT,
    name TEXT NOT NULL,
    payload TEXT,
    at TEXT NOT NULL
);

-- Alpha R9：十事件结构化埋点。不采原文、不存原图。
CREATE TABLE IF NOT EXISTS app_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    household_id TEXT,
    session_id TEXT,
    name TEXT NOT NULL,
    scan_id TEXT,
    container_id TEXT,
    duration_ms INTEGER,
    error_code TEXT,
    payload TEXT,
    at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_app_events_name_at ON app_events(name, at);
CREATE INDEX IF NOT EXISTS idx_app_events_session ON app_events(session_id);

-- Alpha R8：导出任务，用于「正在打包 87/200」进度。
CREATE TABLE IF NOT EXISTS export_jobs (
    id TEXT PRIMARY KEY,
    household_id TEXT NOT NULL,
    status TEXT NOT NULL,
    total INTEGER NOT NULL DEFAULT 0,
    done INTEGER NOT NULL DEFAULT 0,
    export_id TEXT,
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


def connect() -> sqlite3.Connection:
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(config.DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db() -> None:
    for path in (config.DATA_DIR, config.MEDIA_DIR, config.SCAN_DIR, config.PHOTO_DIR, config.EXPORT_DIR):
        path.mkdir(parents=True, exist_ok=True)
    with get_conn() as conn:
        conn.executescript(SCHEMA)
        _migrate(conn)


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _migrate(conn: sqlite3.Connection) -> None:
    """原地升级旧库：只加列 / 加表，不重建、不清数据。"""
    if "capture_state" not in _columns(conn, "scans"):
        conn.execute("ALTER TABLE scans ADD COLUMN capture_state TEXT")
    if "replace_mode" not in _columns(conn, "scans"):
        # 1 = 这次重拍确认后取代旧结果；0 = 旧的待确认追加模式
        conn.execute("ALTER TABLE scans ADD COLUMN replace_mode INTEGER NOT NULL DEFAULT 1")
    if "error_code" not in _columns(conn, "scans"):
        conn.execute("ALTER TABLE scans ADD COLUMN error_code TEXT")
    if "edit_version" not in _columns(conn, "items"):
        conn.execute("ALTER TABLE items ADD COLUMN edit_version INTEGER NOT NULL DEFAULT 1")
    if "archived_at" not in _columns(conn, "containers"):
        conn.execute("ALTER TABLE containers ADD COLUMN archived_at TEXT")
    # 邀请码（内测/搬家朋友）：一户一码，可限次数、限时间
    conn.execute("""CREATE TABLE IF NOT EXISTS invites (
        id TEXT PRIMARY KEY,
        code TEXT NOT NULL UNIQUE,
        household_id TEXT NOT NULL,
        label TEXT,
        max_uses INTEGER NOT NULL DEFAULT 1,
        uses INTEGER NOT NULL DEFAULT 0,
        days INTEGER NOT NULL DEFAULT 14,
        created_at TEXT NOT NULL,
        last_used_at TEXT,
        username TEXT,
        claimed_at TEXT,
        active INTEGER NOT NULL DEFAULT 1
    )""")
    if "username" not in _columns(conn, "invites"):
        conn.execute("ALTER TABLE invites ADD COLUMN username TEXT")
    if "claimed_at" not in _columns(conn, "invites"):
        conn.execute("ALTER TABLE invites ADD COLUMN claimed_at TEXT")
    # 自助领码：记来源（self / bot / manual）和请求 IP，用来做限流与统计
    if "source" not in _columns(conn, "invites"):
        conn.execute("ALTER TABLE invites ADD COLUMN source TEXT")
    if "ip" not in _columns(conn, "invites"):
        conn.execute("ALTER TABLE invites ADD COLUMN ip TEXT")
    # 自带 key（BYOK）：用户把自己的模型 key 存在自己那份库里，不占主人的额度
    conn.execute("""CREATE TABLE IF NOT EXISTS household_keys (
        household_id TEXT NOT NULL,
        model_id TEXT NOT NULL,
        api_key TEXT NOT NULL,
        created_at TEXT NOT NULL,
        last_used_at TEXT,
        ok_count INTEGER NOT NULL DEFAULT 0,
        fail_count INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (household_id, model_id)
    )""")
    # 模型池健康度表（老库没有就补上）
    conn.execute("""CREATE TABLE IF NOT EXISTS model_health (
        model_id TEXT PRIMARY KEY,
        calls INTEGER NOT NULL DEFAULT 0,
        ok INTEGER NOT NULL DEFAULT 0,
        last_at TEXT,
        last_error TEXT,
        last_items INTEGER NOT NULL DEFAULT 0
    )""")


@contextmanager
def get_conn():
    conn = connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
