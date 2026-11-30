"""邀请制内测：一户一码，换 cookie 进门。

设计取舍（写给以后的我）：
- 邀请码不是口令，是**门牌**：一个朋友一份，能停、能限次、能限时，泄露了只影响那一个人。
- 进门后拿到的是**她自己那户**的 cookie，看不到主户的 84 件东西——测的是她自己的家，
  这既是隐私，也是产品逻辑：纳纳记的是「你家有几个格」。
- 不加密码、不加短信。alpha 阶段多一道密码，只会多一个放弃的理由。
"""
from __future__ import annotations

import secrets
from datetime import timedelta

from .util import iso, now, parse_dt

# 去掉容易看错的 0/O/1/I
_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
DEFAULT_ROOMS = ("客厅", "卧室", "厨房", "储物间")


def _code() -> str:
    return "NANA-" + "".join(secrets.choice(_ALPHABET) for _ in range(6))


def ensure_household(conn, name: str) -> str:
    """给新朋友建一户：households + 四个默认房间，免得档案页空得像坏了。"""
    hid = "hh_" + secrets.token_hex(6)
    conn.execute(
        "INSERT INTO households (id, name, version, updated_at) VALUES (?, ?, 1, ?)",
        (hid, name, iso()),
    )
    for idx, room in enumerate(DEFAULT_ROOMS):
        conn.execute(
            "INSERT INTO rooms (id, household_id, name, floor, created_at) VALUES (?, ?, ?, ?, ?)",
            (f"rm_{secrets.token_hex(6)}", hid, room, 1 - idx, iso()),
        )
    return hid


def create(conn, label: str, days: int = 14, uses: int = 1, household: str | None = None,
           new_household: bool = True) -> dict:
    """签发一个邀请码。new_household=True 时为她单独开一户。"""
    if household:
        hid = household
    elif new_household:
        hid = ensure_household(conn, label)
    else:
        hid = conn.execute("SELECT id FROM households ORDER BY updated_at LIMIT 1").fetchone()[0]
    code = _code()
    conn.execute(
        "INSERT INTO invites (id, code, household_id, label, max_uses, uses, days, created_at, active)"
        " VALUES (?, ?, ?, ?, ?, 0, ?, ?, 1)",
        (f"inv_{secrets.token_hex(6)}", code, hid, label, uses, days, iso()),
    )
    return {"code": code, "household_id": hid, "label": label, "days": days, "uses": uses}


def claim(conn, code: str, username: str) -> dict | None:
    """用「名字 + 邀请码」进门。

    第一次：占用这个码（一码只能被一个人领取一次），把名字记在码上。
    以后：名字对得上就用同一个码登录，不再算领取；名字不对，一律拒绝——
    码被别人捡走也进不来你的家。
    """
    name = (username or "").strip()[:24]
    if not name:
        return None
    row = conn.execute("SELECT * FROM invites WHERE code = ?", (code.strip().upper(),)).fetchone()
    if not row or not row["active"]:
        return None
    if row["username"]:
        if name.casefold() != row["username"].strip().casefold():
            return {"error": "name_mismatch"}
        conn.execute("UPDATE invites SET last_used_at = ? WHERE id = ?", (iso(), row["id"]))
        return {"household_id": row["household_id"], "username": row["username"], "first_time": False}
    if row["uses"] >= row["max_uses"] and row["uses"] > 0:
        return None
    expires = parse_dt(row["created_at"]) + timedelta(days=row["days"] or 14)
    if now() > expires:
        return {"error": "expired"}
    conn.execute(
        "UPDATE invites SET username = ?, claimed_at = ?, uses = uses + 1, last_used_at = ? WHERE id = ?",
        (name, iso(), iso(), row["id"]),
    )
    # 户名跟着名字走：她自己看到的是「李姐的家」，不是主人备注的标签
    conn.execute("UPDATE households SET name = ?, updated_at = ? WHERE id = ?",
                 (name, iso(), row["household_id"]))
    return {"household_id": row["household_id"], "username": name, "first_time": True}


def peek(conn, code: str) -> dict | None:
    """看这个码能不能用、领没领过（给登录页决定显示哪个表单）。"""
    row = conn.execute("SELECT * FROM invites WHERE code = ?", (code.strip().upper(),)).fetchone()
    if not row or not row["active"]:
        return None
    if row["username"]:
        return {"code": row["code"], "state": "claimed", "username": row["username"], "label": row["label"]}
    expires = parse_dt(row["created_at"]) + timedelta(days=row["days"] or 14)
    if now() > expires or (row["uses"] >= row["max_uses"] and row["uses"] > 0):
        return None
    return {"code": row["code"], "state": "open", "label": row["label"]}


def redeem(conn, code: str) -> dict | None:
    """兑换：校验次数与时效，返回 household_id；兑换记录落库。"""
    row = conn.execute("SELECT * FROM invites WHERE code = ?", (code.strip().upper(),)).fetchone()
    if not row or not row["active"]:
        return None
    if row["uses"] >= row["max_uses"]:
        return None
    expires = parse_dt(row["created_at"]) + timedelta(days=row["days"] or 14)
    if now() > expires:
        return None
    conn.execute("UPDATE invites SET uses = uses + 1, last_used_at = ? WHERE id = ?", (iso(), row["id"]))
    return {"household_id": row["household_id"], "invite_id": row["id"], "label": row["label"]}


def listing(conn, include_inactive: bool = False) -> list[dict]:
    sql = "SELECT * FROM invites"
    if not include_inactive:
        sql += " WHERE active = 1"
    sql += " ORDER BY created_at DESC"
    out = []
    for r in conn.execute(sql).fetchall():
        d = dict(r)
        d["used_up"] = d["uses"] >= d["max_uses"]
        out.append(d)
    return out


def revoke(conn, code: str) -> bool:
    cur = conn.execute("UPDATE invites SET active = 0 WHERE code = ?", (code.strip().upper(),))
    return cur.rowcount > 0


# ---------- 自助领码：主页/朋友自己领，不用人守 ----------
# 取舍：自助发码必须有上限，否则一个链接被转发到群里就会一夜之间长出几百户，
# 每户都占库、占识别额度。上限放在代码里而不是后台，改额度就改这一行。
SELF_DAYS = 30
SELF_DAILY_CAP = 10      # 每天最多自助发多少条
SELF_TOTAL_CAP = 60      # 累计最多发多少条
SELF_IP_WINDOW_MIN = 30  # 同一个 IP 多久之内只能领一次


def _today_start() -> str:
    return iso(now().replace(hour=0, minute=0, second=0))


def _self_count(conn, sql: str, params=()) -> int:
    row = conn.execute(sql, params).fetchone()
    return int(row[0]) if row else 0


def self_issue(conn, name: str, ip: str = "") -> dict:
    """匿名访客自助领码：一名一码，30 天，一码只能进一个人。

    返回 ok=False 时带 error 码，页面据此显示不同的话。
    """
    clean = (name or "").strip()[:16]
    if not clean:
        return {"ok": False, "error": "name_required"}
    dup = conn.execute(
        "SELECT code, username FROM invites WHERE source = 'self' AND active = 1 AND label = ? COLLATE NOCASE",
        (clean,),
    ).fetchone()
    if dup:
        return {"ok": False, "error": "duplicate", "hint": "这个名字已经领过了"}
    if ip:
        since = iso(now() - timedelta(minutes=SELF_IP_WINDOW_MIN))
        n_ip = _self_count(conn, "SELECT COUNT(*) FROM invites WHERE source='self' AND ip=? AND created_at>=?",
                           (ip, since))
        if n_ip >= 1:
            return {"ok": False, "error": "rate_limited"}
    today = _self_count(conn, "SELECT COUNT(*) FROM invites WHERE source='self' AND created_at>=?",
                        (_today_start(),))
    total = _self_count(conn, "SELECT COUNT(*) FROM invites WHERE source='self' AND active=1")
    if today >= SELF_DAILY_CAP:
        return {"ok": False, "error": "daily_full"}
    if total >= SELF_TOTAL_CAP:
        return {"ok": False, "error": "total_full"}

    rec = create(conn, clean, days=SELF_DAYS, uses=1)
    conn.execute("UPDATE invites SET source='self', ip=? WHERE code=?", (ip, rec["code"]))
    return {
        "ok": True,
        "code": rec["code"],
        "household_id": rec["household_id"],
        "days": SELF_DAYS,
        "remaining_today": max(0, SELF_DAILY_CAP - today - 1),
        "remaining_total": max(0, SELF_TOTAL_CAP - total - 1),
    }


def self_stats(conn) -> dict:
    """给主人看的计数：发了多少、领了多少、今天多少、还剩多少。"""
    issued = _self_count(conn, "SELECT COUNT(*) FROM invites WHERE source='self'")
    active = _self_count(conn, "SELECT COUNT(*) FROM invites WHERE source='self' AND active=1")
    claimed = _self_count(conn, "SELECT COUNT(*) FROM invites WHERE source='self' AND username IS NOT NULL")
    today = _self_count(conn, "SELECT COUNT(*) FROM invites WHERE source='self' AND created_at>=?",
                        (_today_start(),))
    recent = []
    for r in conn.execute(
        "SELECT code, label, username, created_at, claimed_at FROM invites WHERE source='self'"
        " ORDER BY created_at DESC LIMIT 20"
    ).fetchall():
        recent.append(dict(r))
    return {
        "issued": issued,
        "active": active,
        "claimed": claimed,
        "unclaimed": active - claimed,
        "today": today,
        "daily_cap": SELF_DAILY_CAP,
        "total_cap": SELF_TOTAL_CAP,
        "remaining_today": max(0, SELF_DAILY_CAP - today),
        "remaining_total": max(0, SELF_TOTAL_CAP - active),
        "recent": recent,
    }
