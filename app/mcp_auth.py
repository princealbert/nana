"""MCP Header Token：一户一 token，库里只存 sha256，不存原文。"""
from __future__ import annotations

import hashlib
import secrets

from .util import iso, new_id


def _hash(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def issue_token(conn, household_id: str, label: str = "") -> dict:
    household = conn.execute("SELECT id, name FROM households WHERE id = ?", (household_id,)).fetchone()
    if not household:
        raise KeyError("household not found")
    raw = "nana_mcp_" + secrets.token_urlsafe(24)
    tid = new_id("mt")
    conn.execute(
        "INSERT INTO mcp_tokens (id, household_id, label, token_hash, prefix, created_at, active)"
        " VALUES (?, ?, ?, ?, ?, ?, 1)",
        (tid, household_id, (label or "").strip()[:40] or None, _hash(raw), raw[:16], iso()),
    )
    return {
        "id": tid, "household_id": household_id, "household": household["name"],
        "label": label, "token": raw,
        "message": "token 只显示这一次；请放进宿主的 Authorization: Bearer 或 X-Nana-Token。",
    }


def resolve_token(conn, raw: str | None) -> dict | None:
    token = (raw or "").strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    if not token:
        return None
    row = conn.execute(
        "SELECT * FROM mcp_tokens WHERE token_hash = ? AND active = 1", (_hash(token),)
    ).fetchone()
    if not row:
        return None
    conn.execute("UPDATE mcp_tokens SET last_used_at = ? WHERE id = ?", (iso(), row["id"]))
    return dict(row)


def list_tokens(conn, household_id: str | None = None) -> list[dict]:
    sql = "SELECT id, household_id, label, prefix, created_at, last_used_at, active FROM mcp_tokens"
    params: list = []
    if household_id:
        sql += " WHERE household_id = ?"
        params.append(household_id)
    sql += " ORDER BY created_at DESC"
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def revoke_token(conn, token_id: str) -> dict:
    row = conn.execute("SELECT id, household_id FROM mcp_tokens WHERE id = ?", (token_id,)).fetchone()
    if not row:
        raise KeyError("token not found")
    conn.execute("UPDATE mcp_tokens SET active = 0 WHERE id = ?", (token_id,))
    return {"status": "revoked", "id": token_id, "household_id": row["household_id"]}
