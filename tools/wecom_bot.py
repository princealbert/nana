"""纳纳助手 · 企微智能机器人长连接服务

用法：
    cd nana && set -a; . ./.env; set +a
    /tmp/nanaenv/bin/python tools/wecom_bot.py

依赖 .env 中的 WECOM_BOT_ID / WECOM_BOT_SECRET。
机器人只能在这个进程活着的时候说话；断线会自动重连。
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import time
from pathlib import Path

from wecom_aibot_sdk import WSClient, generate_req_id

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import db, invites  # noqa: E402

LOG = ROOT / "data" / "wecom_bot.log"
LOG.parent.mkdir(parents=True, exist_ok=True)
BASE_FILE = ROOT / "data" / "tunnel_url.txt"


def base_url() -> str:
    try:
        return BASE_FILE.read_text(encoding="utf-8").strip().rstrip("/")
    except OSError:
        return ""


_issued: dict[str, float] = {}


def issue_invite(label: str) -> tuple[str, str]:
    """发一个一码一人的新码，返回 (code, 链接)。"""
    with db.get_conn() as conn:
        inv = invites.create(conn, label=label, days=30, uses=1)
    link = f"{base_url()}/i/{inv['code']}"
    return inv["code"], link


def invite_reply(who: str) -> str:
    code, link = issue_invite(f"企微 · {who or '内测'}")
    log(f"发码 {code} → {who}")
    return f"""你的码：**{code}**

· 一码一人，30 天有效，领了就归你
· 入口：{link}
· 打开后先给自己起个名字——这个名字 + 码，以后就是登录凭证
· 进屋先拍一格柜子：打开柜门，对着里面扫一段，我就把这一格的东西记下来"""


def log(msg: str) -> None:
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line, flush=True)
    with LOG.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


# ---------------------------------------------------------------- 话术

WELCOME = """你好，我是纳纳。家里的东西记在哪、什么时候放的，问我一句就行。

想先看看能做什么，可以发：
· 「内测」——怎么进来、要什么
· 「能干什么」——我实际能帮的三件事
· 「准吗」——我的边界，先说明白
"""

FAQ: list[tuple[tuple[str, ...], str]] = [
    (
        ("内测", "怎么加入", "怎么进", "申请", "资格", "邀请码", "名额"),
        """**内测怎么进**

1. 我给你一个邀请码，一码一人，领了就归你，30 天内有效
2. 打开链接，填上你的名字 + 邀请码，直接进屋，不用注册也不用密码
3. 进屋先拍一个柜子：打开柜门，手机对着里面扫一段，我就把这一格的东西记下来

第一批只有 6 户，优先给正在搬家、刚结婚的人。你身边有这种可以跟我说。""",
    ),
    (
        ("能干什么", "做什么", "功能", "有什么用", "怎么用"),
        """**我实际能帮的三件事**

· **记**：对着一格柜子扫一段，我按层把东西记下来，不需要你说名字
· **问**：随口问一句「充电线在哪」，我回你房间、柜子、第几层，加一句「大概在哪儿」
· **找**：你说不清的时候，我给你最近的几张记录，你自己认

我不做的事也说清楚：不承诺精确位置、不做广告、不卖你的原始数据。""",
    ),
    (
        ("准吗", "准确", "靠谱", "会不会错", "识别"),
        """**准不准，我先说实话**

柜内遮挡、深色物品、叠放这三类，我会漏。现在的水平是松口径 89%、严口径 78%（18 件样品的实测）。

所以我从不给你「一定在第 3 层」这种话，只给「大概在哪儿」+ 时间 + 来源，让你自己判断。""",
    ),
    (
        ("收费", "多少钱", "免费", "价格", "付费"),
        """**钱的事**

内测不收钱。以后个人用也不做订阅、不卖席位；导出永远是免费的——你记的东西是你的，随时能拿走。""",
    ),
    (
        ("隐私", "安全", "数据", "照片", "会不会泄露"),
        """**你的照片去哪了**

只用来识别格子里的东西，不做别的用途，不对外提供，不喂给第三方模型做训练。你随时可以删，删了就是删了。""",
    ),
    (
        ("搬家", "新婚", "结婚"),
        """搬家和刚结婚这两类，是内测最想找的人——东西一半还在箱子里、一半已经上架，正是最容易记不清的时候。

你把情况说一句，我优先给你码。""",
    ),
    (
        ("手机", "app", "下载", "小程序"),
        """**不用装 App**

我给的是网页链接，点开就用，可以加到桌面。微信里也能打开。""",
    ),
]

FALLBACK = """这句我还没接上对应的答案。

你可以试试这几个词：**内测** / **能干什么** / **准吗** / **收费** / **隐私**。
如果是想聊具体的收纳问题，直接说家里哪个柜子最乱，我按那个柜子跟你聊。"""

MEDIA_REPLY = """我看到你发的图/语音了，不过我这边现在只认文字。先打字告诉我：哪个房间、哪一格、想找什么。"""


def clean(text: str) -> str:
    text = re.sub(r"@\S+\s*", "", text or "").strip()
    return text


def answer(text: str) -> str:
    t = clean(text).lower()
    for keys, reply in FAQ:
        if any(k.lower() in t for k in keys):
            return reply
    if t in ("你好", "hi", "hello", "在吗", "在不在"):
        return WELCOME
    return FALLBACK


# ---------------------------------------------------------------- 机器人


def build_client() -> WSClient:
    bot_id = os.environ.get("WECOM_BOT_ID", "").strip()
    secret = os.environ.get("WECOM_BOT_SECRET", "").strip()
    if not bot_id or not secret:
        log("缺少 WECOM_BOT_ID / WECOM_BOT_SECRET，退出")
        sys.exit(2)
    client = WSClient(
        bot_id=bot_id,
        secret=secret,
        max_reconnect_attempts=-1,
        heartbeat_interval=30000,
    )

    client.on("authenticated", lambda: log("认证成功，已连上企微"))
    client.on("disconnected_event", lambda *a: log("被新连接顶替（同一机器人只能有一个长连接）"))
    client.on("error", lambda e: log(f"错误: {e}"))

    async def on_text(frame):
        body = frame.get("body", {}) if isinstance(frame, dict) else {}
        content = body.get("text", {}).get("content", "")
        chat = body.get("chattype") or body.get("chat_type") or "single"
        who = (body.get("from") or {}).get("userid") or ""
        log(f"收到文本 chattype={chat} content={content[:80]!r}")
        stream_id = generate_req_id("stream")
        await client.reply_stream(frame, stream_id, "收到，我看一下…", False)
        await asyncio.sleep(0.6)

        low = clean(content).lower()
        if any(k in low for k in ("邀请码", "给我码", "要码", "领码", "一个码", "内测码")):
            if chat != "single":
                final = "群里公开发码不安全——私聊我，说一句「邀请码」，我给你一个一码一人的。"
            elif time.time() - _issued.get(who, 0) < 60:
                final = "刚给你发过了，往上翻一条。"
            else:
                _issued[who] = time.time()
                try:
                    final = invite_reply(who)
                except Exception as exc:  # noqa: BLE001
                    log(f"发码失败: {exc}")
                    final = "码这边出了点问题，我记下来了，稍等我再发你一个。"
        else:
            final = answer(content)
        await client.reply_stream(frame, stream_id, final, True)

    async def on_enter(frame):
        log("用户进入会话，发欢迎语")
        await client.reply_welcome(frame, {"msgtype": "text", "text": {"content": WELCOME}})

    async def on_media(frame):
        body = frame.get("body", {}) if isinstance(frame, dict) else {}
        log(f"收到媒体消息 msgtype={body.get('msgtype')}")
        await client.reply(frame, {"msgtype": "text", "text": {"content": MEDIA_REPLY}})

    client.on("message.text", on_text)
    client.on("event.enter_chat", on_enter)
    for ev in ("message.image", "message.voice", "message.file", "message.video"):
        client.on(ev, on_media)

    return client


async def main() -> None:
    client = build_client()
    await client.connect()
    log("长连接已建立，等待消息")
    try:
        await asyncio.Event().wait()
    except (KeyboardInterrupt, asyncio.CancelledError):
        await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
