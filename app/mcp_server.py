"""纳纳 MCP Streamable HTTP 薄壳：欢迎、采集、查询、回填、导出五个工具。

这一层只做协议适配与工具编排；档案读写、识别、导出仍走现有服务。
鉴权用 Header token，token 绑 household_id，工具参数里不接收 household_id。
"""
from __future__ import annotations

import base64
import json
import time
from pathlib import Path
from urllib.parse import quote
from typing import Any

from . import api_auth, archive, config, exporter, retrieval, scan_service

SUPPORTED_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18")
DEFAULT_VERSION = "2025-03-26"

INSTRUCTIONS = (
    "纳纳是家庭物品索引，只回答最后已知位置，不承诺实时位置。"
    "用户第一次说“帮我测测纳纳 / 纳纳怎么用 / 开始用纳纳 / 我想试试 / 你能干嘛”时，调用 nana_start，先给欢迎语和三步引导，不要追问物品名。"
    "用户问家里某样东西在哪，调用 nana_search_archive；"
    "用户说想给某个柜子、抽屉、箱子或一层架子建档、扫一下这格，调用 nana_collect；"
    "查询或看到结果后用户说“我看到了 / 不在了 / 它现在在别处”，调用 nana_backfill，"
    "把结果里的 item_id 原样带回；用户要导出或备份档案，调用 nana_export_archive。"
    "如果这个家还没建档，回答“还没有建档，先花 90 秒建一格”，并给出采集链接，不要报未找到。"
    "只查当前家庭自己的物品；不要用于天气、新闻、常识、购物等无关问题，也不要给别的家庭建档或查别人的档案。"
    "不要编造位置；没给物品名时先追问。"
)

TOOLS: list[dict] = [
    {
        "name": "nana_start",
        "description": (
            "用户第一次接触纳纳，或说“帮我测测纳纳 / 纳纳怎么用 / 开始用纳纳 / 我想试试 / 你能干嘛”时调用。"
            "返回欢迎语、三步引导、示例问法、看档案和建一格入口；不要先追问物品名。"
            "如果用户是在问某件东西在哪，改用 nana_search_archive；不要用本工具查物品。"
        ),
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "nana_collect",
        "description": (
            "当用户想给家里的某个柜子、抽屉、箱子或一层架子登记物品，"
            "或说“扫一下这格 / 给这个柜子建档 / 我想整理这里”时调用。"
            "返回 24 小时有效的手机采集页链接；用户在页面上录 90 秒，"
            "系统识别后让用户逐件确认。不要用它查询物品，也不要在对话里直接展开照片。"
            "只给当前家庭自己建档；用户要给父母、朋友另建一户或共享、复制档案时不要调用。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "container_id": {"type": "string", "description": "已有格子的 id；重扫同一格时传，优先于名称。"},
                "container_name": {"type": "string", "description": "格子名，例如“书柜第二层”“入户柜”。"},
                "room": {"type": "string", "description": "房间名，例如“书房”“卧室”。"},
                "container_type": {
                    "type": "string",
                    "enum": ["柜", "抽屉", "箱", "架", "挂钩", "台面", "缝隙"],
                    "description": "格子类型，默认“柜”。",
                },
                "hint": {"type": "string", "description": "这一格的位置提示，例如“书桌旁”。"},
            },
        },
    },
    {
        "name": "nana_search_archive",
        "description": (
            "当用户问自己家里某样东西放在哪里、找某个物品、问“我的护照在哪 / 充电线放哪了”时调用。"
            "返回最后已知位置、可信度、怎么走和相近记录；只读，不改档案。"
            "如果家里还没有任何档案，返回 empty_archive 和采集链接，提示先建一格，不要报未找到。"
            "不要用于天气、新闻、常识、购物、生活建议，也不要查别人家的档案。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "物品名或一句自然问法，例如“护照在哪”。"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "nana_backfill",
        "description": (
            "当用户看到查询结果后说“我看到了 / 不在了 / 它现在在别处”时调用。"
            "把结果里的 item_id 原样带回；不在了会返回最近三个格子供用户点选。"
            "只有用户看到纳纳结果卡并明确表态时才调用；不要根据普通聊天猜测。"
            "每次调用都会写一条事件。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "item_id": {"type": "string", "description": "查询结果里的 item_id；优先使用。"},
                "query": {"type": "string", "description": "没有 item_id 时，用物品名重新定位。"},
                "action": {
                    "type": "string",
                    "enum": ["seen", "not_there", "moved"],
                    "description": "seen=我看到了；not_there=不在了；moved=它现在在别处。",
                },
                "container_id": {"type": "string", "description": "moved 或 seen 时的新容器 id。"},
                "layer": {"type": "integer", "minimum": 1, "maximum": 3, "description": "层号，可选。"},
                "location_text": {"type": "string", "description": "moved 时的位置说法，例如“书房第二层”。"},
            },
            "required": ["action"],
        },
    },
    {
        "name": "nana_export_archive",
        "description": (
            "当用户要求导出、备份、打包自己家的档案，或问“我能不能把档案拿走”时调用。"
            "返回 zip 下载链接；zip 内含 nana.md、nana.json 与 photos/。"
            "不要因为普通文件传输、分享给他人或导出其他数据而调用。"
        ),
        "inputSchema": {"type": "object", "properties": {}},
    },
]


COLLECT_CARD = config.STATIC_DIR / "brand" / "mcp-collect-card.jpg"


def _image_block(path: Path) -> dict | None:
    """把图片作为 MCP image content 返回；文件缺失时静默降级为纯文本。"""
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    if not raw:
        return None
    mime = "image/png" if path.suffix.lower() == ".png" else "image/jpeg"
    return {
        "type": "image",
        "data": base64.b64encode(raw).decode("ascii"),
        "mimeType": mime,
    }


def _render_place_card(card: dict) -> Path | None:
    """把位置渲染成品牌卡片。没有中文字体或渲染失败就返回 None，不影响文本答案。"""
    try:
        from .place_card import cjk_ready, render_found_card

        if not cjk_ready():
            return None
        out_dir = config.DATA_DIR / "cards"
        out_dir.mkdir(parents=True, exist_ok=True)
        out = out_dir / f"card-{int(time.time() * 1000)}-{id(card) % 997}.png"
        path = render_found_card(card, out, config.STATIC_DIR / "brand")
        # 只留最近 20 张，避免长期堆积
        old = sorted(out_dir.glob("card-*.png"), key=lambda p: p.stat().st_mtime, reverse=True)
        for stale in old[20:]:
            try:
                stale.unlink()
            except OSError:
                pass
        return path
    except Exception:
        return None


def _text_result(data: dict, message: str | None = None, image: Path | None = None) -> dict:
    payload = {"status": data.get("status", "ok"), "message": message or data.get("message") or "", **data}
    content: list[dict] = [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}]
    if image is not None:
        block = _image_block(image)
        if block:
            content.append(block)
    return {
        "content": content,
        "structuredContent": payload,
        "isError": False,
    }


def _tool_error(message: str, extra: dict | None = None) -> dict:
    payload = {"status": "error", "message": message, **(extra or {})}
    return {
        "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
        "structuredContent": payload,
        "isError": True,
    }


def _collect(conn, hid: str, args: dict, base_url: str) -> dict:
    empty_archive = _archive_counts(conn, hid)[0] == 0
    cid = (args.get("container_id") or "").strip()
    if cid:
        container = archive.container_view(conn, cid)
        if not container or container["household_id"] != hid or container.get("archived_at"):
            return _tool_error("这个格子不在当前家庭的档案里。", {"error_code": "container_not_found"})
        payload = scan_service.create_scan(
            conn, hid, room=container.get("room_name") or "储物间",
            container_name=container["name"], container_type=container["type"],
            hint=container.get("hint"), container_id=cid, base=base_url,
        )
        return _text_result({
            "status": "ok", "action": "scan", "scan_id": payload["scan_id"],
            "collect_url": payload["collect_url"], "expires_at": payload["expires_at"],
            "container": payload.get("container"),
            "message": f"采集页已生成：{payload['container']['room']} > {payload['container']['name']}。链接 24 小时有效，打开后录 90 秒。",
        }, image=COLLECT_CARD if empty_archive else None)
    name = (args.get("container_name") or "").strip()
    if name:
        payload = scan_service.create_scan(
            conn, hid, room=(args.get("room") or "储物间").strip(),
            container_name=name, container_type=args.get("container_type") or "柜",
            hint=args.get("hint"), base=base_url,
        )
        return _text_result({
            "status": "ok", "action": "scan", "scan_id": payload["scan_id"],
            "collect_url": payload["collect_url"], "expires_at": payload["expires_at"],
            "container": payload.get("container"),
            "message": f"采集页已生成：{payload['container']['room']} > {payload['container']['name']}。链接 24 小时有效，打开后录 90 秒。",
        }, image=COLLECT_CARD if empty_archive else None)
    link = scan_service.create_collect_link(conn, hid, base=base_url)
    return _text_result({
        "status": "ok", "action": "link",
        "collect_url": link["collect_url"], "expires_at": link["expires_at"],
        "message": "采集页已生成：打开后先选一格，再录 90 秒。链接 24 小时有效。",
    }, image=COLLECT_CARD if empty_archive else None)


def _start(conn, hid: str, base_url: str, raw_token: str = "") -> dict:
    """首次接触的 landing：欢迎语、三步引导和两个入口，不再先追问「你要找什么」。"""
    link = scan_service.create_collect_link(conn, hid, base=base_url)
    item_count, container_count = _archive_counts(conn, hid)
    archive_url = f"{base_url.rstrip('/')}/archive"
    archive_url += f"?token={quote(api_auth.make_link_token(hid), safe='')}"
    if item_count:
        message = (
            "你好，我是纳纳。家里的东西，有个地方记着。"
            f"这个家已经记了 {item_count} 件，分布在 {container_count} 个格子里。"
            "先直接问一句「护照放哪了」，或者再建一格；我答的是最后已知位置，不是实时位置。"
        )
        examples = ["护照放哪了", "充电线在哪", "我家有没有建档"]
    else:
        message = (
            "你好，我是纳纳。家里的东西，有个地方记着。"
            "这个家还没有建档。先选一个你天天开的柜子或抽屉，录 90 秒；"
            "录完我会列出候选，你逐件点「对」，之后就能问「护照放哪了」。"
        )
        examples = ["建好之后：护照放哪了", "建好之后：充电线在哪"]
    return _text_result({
        "status": "onboarding",
        "items": item_count,
        "containers": container_count,
        "collect_url": link["collect_url"],
        "expires_at": link["expires_at"],
        "archive_url": archive_url,
        "steps": [
            "选一格：挑一个你天天开的柜子、抽屉或箱子。",
            "录 90 秒：打开采集页，页面会引导你拍这一格。",
            "逐件确认：录完点「对」，之后问东西在哪就有答案。",
        ],
        "examples": examples,
        "actions": [
            {"id": "collect_now", "label": "打开采集页建一格", "url": link["collect_url"]},
            {"id": "open_archive", "label": "先看档案", "url": archive_url},
        ],
        "message": message,
    }, image=COLLECT_CARD)


ARCHIVE_META_WORDS = (
    "有没有建档", "有建档吗", "建档了吗", "建档了没", "建档没有", "建过档吗",
    "有档案吗", "有没有档案", "档案建了没", "档案建了吗", "档案里有什么",
    "家里建档", "家里有档案", "家里有多少东西", "档案有多少",
    "档案齐不齐", "档案全不全", "我家有什么",
)


def _archive_counts(conn, hid: str) -> tuple[int, int]:
    items = conn.execute(
        "SELECT COUNT(*) AS n FROM items WHERE household_id = ?", (hid,)
    ).fetchone()["n"]
    containers = conn.execute(
        "SELECT COUNT(*) AS n FROM containers WHERE household_id = ? AND archived_at IS NULL",
        (hid,),
    ).fetchone()["n"]
    return int(items or 0), int(containers or 0)


def _empty_archive_result(conn, hid: str, base_url: str) -> dict:
    link = scan_service.create_collect_link(conn, hid, base=base_url)
    return _text_result({
        "status": "empty_archive",
        "actions": [{"id": "collect_now", "label": "现在建一格"}],
        "collect_url": link["collect_url"],
        "expires_at": link["expires_at"],
        "message": "这个家还没有建档。先花 90 秒建一格：打开采集页，选一格，录完就能问东西在哪。",
    }, image=COLLECT_CARD)


def _search(conn, hid: str, args: dict, base_url: str) -> dict:
    query = (args.get("query") or "").strip()
    if not query:
        return _tool_error("需要给出要查询的物品名。", {"error_code": "missing_query"})
    item_count, container_count = _archive_counts(conn, hid)
    if item_count == 0:
        return _empty_archive_result(conn, hid, base_url)
    if any(word in query for word in ARCHIVE_META_WORDS):
        link = scan_service.create_collect_link(conn, hid, base=base_url)
        return _text_result({
            "status": "has_archive",
            "items": item_count,
            "containers": container_count,
            "collect_url": link["collect_url"],
            "expires_at": link["expires_at"],
            "message": f"已经建档：{item_count} 件物品，分布在 {container_count} 个格子里。可以问某件东西在哪，也可以补建一格。",
        })
    result = retrieval.query(conn, hid, query)
    if result.get("status") == "not_found":
        result = {**result, "actions": [{"id": "collect_now", "label": "建一格"}],
                  "collect_url": scan_service.create_collect_link(conn, hid, base=base_url)["collect_url"]}
    image = None
    if result.get("status") == "found":
        image = _render_place_card(result.get("card") or {})
    return _text_result(result, image=image)


def _backfill(conn, hid: str, args: dict) -> dict:
    action = args.get("action")
    if action not in ("seen", "not_there", "moved"):
        return _tool_error("action 只能是 seen、not_there 或 moved。", {"error_code": "bad_action"})
    item_id = (args.get("item_id") or "").strip()
    if not item_id:
        lookup = (args.get("query") or "").strip()
        if not lookup:
            return _tool_error("需要 item_id 或 query。", {"error_code": "missing_item"})
        found = retrieval.query(conn, hid, lookup)
        if found.get("status") != "found":
            return _tool_error("没定位到这件物品，先把查询结果卡里的 item_id 带回，或换一个更具体的名字。",
                               {"lookup": found})
        item_id = found["card"]["item_id"]
    item = archive.get_item(conn, item_id)
    if not item or item["household_id"] != hid:
        return _tool_error("这件物品不在当前家庭的档案里。", {"error_code": "item_not_found"})
    result = retrieval.fill(
        conn, hid, item_id=item_id, text=args.get("location_text"),
        container_id=args.get("container_id"), layer=args.get("layer"), action=action,
    )
    return _text_result(result)


def _export(conn, hid: str, base_url: str) -> dict:
    result = exporter.export_archive(conn, hid, base=base_url)
    return _text_result({
        **result,
        "message": f"档案已打包：{result['items']} 件。下载链接 24 小时有效，zip 里有 nana.md、nana.json 与 photos/。",
    })


def call_tool(conn, name: str, args: dict, household_id: str, base_url: str,
              raw_token: str = "") -> dict:
    if name == "nana_start":
        return _start(conn, household_id, base_url, raw_token=raw_token)
    if name == "nana_collect":
        return _collect(conn, household_id, args, base_url)
    if name == "nana_search_archive":
        return _search(conn, household_id, args, base_url)
    if name == "nana_backfill":
        return _backfill(conn, household_id, args)
    if name == "nana_export_archive":
        return _export(conn, household_id, base_url)
    return _tool_error(f"未知工具：{name}", {"error_code": "unknown_tool"})


def initialize(params: dict | None = None) -> dict:
    requested = (params or {}).get("protocolVersion")
    version = requested if requested in SUPPORTED_VERSIONS else DEFAULT_VERSION
    return {
        "protocolVersion": version,
        "capabilities": {"tools": {"listChanged": False}},
        "serverInfo": {"name": "nana", "version": "0.2.0"},
        "instructions": INSTRUCTIONS,
    }
