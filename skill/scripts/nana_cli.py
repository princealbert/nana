#!/usr/bin/env python3
"""纳纳 Skill 的四个工具入口（stdlib only，不依赖宿主）。

用法：
  nana_cli.py build --room 卧室 --container 衣柜左格 --type 柜
  nana_cli.py query "护照在哪"
  nana_cli.py fill --item it_xxx --action seen
  nana_cli.py fill --item it_xxx --text "在书房第二层"
  nana_cli.py export
  nana_cli.py usage --days 7
  nana_cli.py frames --scan sc_xxx
  nana_cli.py host --scan sc_xxx --items items.json
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

HOUSEHOLD = os.environ.get("NANA_HOUSEHOLD", "hh_default")
_BASE: str | None = None
_TOKEN: str = ""


def local_token() -> str:
    """从本机引擎根目录读令牌；没有就签一个。拿不到返回空串。"""
    try:
        import bootstrap

        root = bootstrap.find_engine_root()
        if root:
            return bootstrap.read_token(root)
    except Exception:
        pass
    return ""


def _explain(exc: Exception) -> str:
    """把启动失败的原始异常翻成「出了什么事 + 下一步做什么」。

    Agent 会把这段原样转给用户，所以不能只丢一个 ModuleNotFoundError
    或 Connection refused 出去——用户看不懂，也不知道该敲什么。
    这三种是实际遇到过的：依赖没装、端口被上一份进程占着、引擎起不来。
    """
    text = str(exc) or exc.__class__.__name__
    if isinstance(exc, ModuleNotFoundError) or "No module named" in text:
        return (
            f"缺依赖（{text}）。在纳纳目录执行 "
            "python3 -m pip install -r requirements.txt 后重试。"
        )
    if "Address already in use" in text or "Errno 48" in text:
        return (
            f"端口 8787 被占用了（{text}）。可能已经有一份纳纳在跑，"
            "先执行 lsof -ti:8787 | xargs kill 再重试。"
        )
    if "Connection refused" in text or "Errno 61" in text:
        return f"引擎没能起来（{text}）。执行 python3 scripts/bootstrap.py 看启动日志。"
    return f"{exc.__class__.__name__}：{text}。执行 python3 scripts/bootstrap.py 看启动日志。"


def base_url() -> str:
    """惰性解析：显式指定 > 自动探测/拉起本地引擎。"""
    global _BASE, _TOKEN
    if _BASE:
        return _BASE
    explicit = os.environ.get("NANA_BASE_URL")
    if explicit:
        _BASE = explicit.rstrip("/")
        _TOKEN = os.environ.get("NANA_TOKEN", "") or local_token()
        return _BASE
    try:
        import bootstrap
        _BASE, info = bootstrap.ensure()
        _TOKEN = info.get("token") or ""
    except Exception as exc:  # 引擎起不来时也要给出可读原因
        print(f"纳纳引擎不可用：{_explain(exc)}", file=sys.stderr)
        _BASE = "http://127.0.0.1:8787"
    return _BASE


def call(method: str, path: str, body: dict | None = None) -> dict:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    base_url()
    headers = {"Content-Type": "application/json"} if data else {}
    if _TOKEN:
        headers["x-nana-token"] = _TOKEN
    req = urllib.request.Request(base_url() + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "ignore")
        return {"ok": False, "status": "error", "http_status": exc.code, "message": detail}
    except urllib.error.URLError as exc:
        return {
            "ok": False, "status": "error",
            "message": f"纳纳引擎没连上（{base_url()}）。可执行 python3 scripts/bootstrap.py 查看启动日志。",
            "detail": str(exc),
        }


def fmt_text_card(result: dict) -> str:
    status = result.get("status")
    if status == "found":
        card = result["card"]
        last = card.get("last_confirm") or {}
        lines = [
            f"📍 {card['title']}",
            card["location"],
            f"可信度：{card['confidence']['level']}（{card['confidence']['score']:.2f}）",
            f"依据：{last.get('source_label', '无')}，{last.get('at', '')[:10] or '无记录'}",
            "",
            "怎么走：",
        ]
        lines += [f"{i + 1}. {s}" for i, s in enumerate(card.get("path") or [])]
        lines += ["", "[我看到了]  [不对]  [它现在在别处]"]
        if card.get("alternatives"):
            lines.append("")
            lines.append("其他相近记录：" + "、".join(a["title"] for a in card["alternatives"]))
        return "\n".join(lines)
    if status == "conflict":
        lines = [f"📍 {result['title']}", "两处都有记录，哪一处是现在？"]
        for i, opt in enumerate(result.get("options", []), 1):
            lines.append(f"{i}. {opt['location']}（{opt['confidence']}）")
        return "\n".join(lines)
    if status == "clarify":
        return "\n".join([result.get("message", ""), *[f"- {o['label']}" for o in result.get("options", [])]])
    if status == "not_found":
        return result.get("message", "档案里没有这个物品的记录。")
    if status == "removed":
        return result.get("message", "")
    if status == "container":
        lines = [result.get("message", "")]
        for item in result.get("items", []):
            layer = f"第{item['layer']}层" if item.get("layer") else "位置待定"
            lines.append(f"- {item['name']}（{layer}，{item['confidence']['level']}）")
        return "\n".join(lines)
    if status == "ok":
        return result.get("message", "已记录。")
    return result.get("message") or json.dumps(result, ensure_ascii=False)


def cmd_build(args) -> dict:
    if args.container_id:
        return call("POST", "/api/scans", {
            "household_id": HOUSEHOLD, "container_id": args.container_id,
        })
    if args.container:
        return call("POST", "/api/scans", {
            "household_id": HOUSEHOLD,
            "room": args.room or "储物间",
            "container_name": args.container,
            "container_type": args.type or "柜",
            "hint": args.hint,
        })
    return call("POST", "/api/collect-links", {"household_id": HOUSEHOLD})


def _render_card(card: dict) -> str | None:
    """把查询结果画成位置卡。没有中文字体就安静返回 None，由文本兜底。"""
    try:
        import time

        import bootstrap

        root = bootstrap.find_engine_root()
        if not root:
            return None
        sys.path.insert(0, str(root))
        from app.place_card import cjk_ready, render_found_card

        if not cjk_ready():
            return None
        out = Path.home() / ".nana" / "cards" / f"card-{int(time.time() * 1000)}.png"
        return str(render_found_card(card, out, root / "app" / "static" / "brand"))
    except Exception:
        return None


def cmd_query(args) -> dict:
    result = call("POST", "/api/query", {"household_id": HOUSEHOLD, "text": args.text})
    if getattr(args, "card", False) and result.get("status") == "found":
        path = _render_card(result.get("card") or {})
        if path:
            result["card_image"] = path
    return result


def cmd_fill(args) -> dict:
    body = {"household_id": HOUSEHOLD, "item_id": args.item, "action": args.action}
    if args.text:
        body["text"] = args.text
    if args.container:
        body["container_id"] = args.container
    if args.layer is not None:
        body["layer"] = args.layer
    return call("POST", "/api/fill", body)


def cmd_export(_args) -> dict:
    return call("POST", "/api/exports", {"household_id": HOUSEHOLD})


def cmd_overview(_args) -> dict:
    return call("GET", f"/api/archive?household_id={HOUSEHOLD}")


def cmd_metrics(_args) -> dict:
    return call("GET", f"/api/metrics/summary?household_id={HOUSEHOLD}")


def cmd_usage(args) -> dict:
    result = call("GET", f"/api/usage?days={args.days}&household_id={HOUSEHOLD}")
    result["csv"] = f"{base_url()}/api/usage.csv?days={args.days}"
    result["dashboard"] = f"{base_url()}/usage"
    return result


def cmd_frames(args) -> dict:
    return call("GET", f"/api/scans/{args.scan}/frames")


def cmd_host(args) -> dict:
    with open(args.items, "r", encoding="utf-8") as fh:
        payload = json.load(fh)
    items = payload.get("items") if isinstance(payload, dict) else payload
    return call("POST", f"/api/scans/{args.scan}/host-candidates", {"items": items})


def cmd_health(_args) -> dict:
    return call("GET", "/health")


def guess_lan_url(port: int) -> str | None:
    """探测本机在局域网里的地址；探测不到返回 None。"""
    import socket

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        ip = sock.getsockname()[0]
    except OSError:
        return None
    finally:
        sock.close()
    if not ip or ip.startswith("127.") or ip.startswith("169.254."):
        return None
    return f"http://{ip}:{port}"


def cmd_pair(args) -> dict:
    """生成一段可直接粘贴的 MCP 配置，省得用户手拼地址和令牌。"""
    from urllib.parse import urlparse

    base = base_url()
    port = urlparse(base).port or int(os.environ.get("NANA_PORT", "8787"))
    host = os.environ.get("NANA_HOST", "")
    try:
        import bootstrap

        state = bootstrap.load_state()
        host = state.get("host") or host
        port = int(state.get("port") or port)
    except Exception:
        pass

    token = args.token or _TOKEN or os.environ.get("NANA_TOKEN", "")

    public = (args.public_url or os.environ.get("NANA_PUBLIC_URL") or "").rstrip("/")
    note = ""
    if public:
        url = public
        note = "用的是你给的对外地址。"
    elif host in ("0.0.0.0", "::"):
        lan = guess_lan_url(port)
        if lan:
            url = lan
            note = "引擎已对外开放，这是局域网地址，手机连同一个 WiFi 才能用。"
        else:
            url = f"http://127.0.0.1:{port}"
            note = "探测不到局域网地址，先确认这台机器连着网络。"
    else:
        url = f"http://127.0.0.1:{port}"
        note = "引擎只监听本机，手机连不上。要用手机访问，先设 NANA_HOST=0.0.0.0 重启引擎。"

    result = {
        "ok": bool(token) and not note.startswith("引擎只监听本机"),
        "mcp_endpoint": f"{url}/mcp",
        "note": note,
        "how_to": "把 mcp_config 整段粘进手机端 Agent 的 MCP 配置，或照着改 mobile/mcp.json。",
        "warning": "令牌等价于你家档案的钥匙，不要贴到公开的地方。",
        "mcp_config": {
            "mcpServers": {
                "nana": {
                    "type": "http",
                    "url": f"{url}/mcp",
                    "headers": {"x-nana-token": token},
                }
            }
        },
    }
    if not token:
        result["ok"] = False
        result["note"] = (note + " " if note else "") + "没读到令牌，可用 --token 显式传入。"
    return result


def main() -> int:
    parser = argparse.ArgumentParser(prog="nana")
    parser.add_argument("--base-url", default=None, help="覆盖 NANA_BASE_URL")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("build", help="建档：生成 24 小时采集页链接")
    p.add_argument("--room")
    p.add_argument("--container")
    p.add_argument("--type", default="柜")
    p.add_argument("--hint")
    p.add_argument("--container-id")
    p.set_defaults(func=cmd_build)

    p = sub.add_parser("query", help="查询：给最后已知位置")
    p.add_argument("text")
    p.add_argument("--format", choices=["json", "text"], default="json")
    p.add_argument("--card", action="store_true", help="额外生成一张位置卡 PNG，路径放在 card_image")
    p.set_defaults(func=cmd_query)

    p = sub.add_parser("fill", help="回填：确认看到或改判位置")
    p.add_argument("--item", required=True)
    p.add_argument("--text")
    p.add_argument("--container")
    p.add_argument("--layer", type=int)
    p.add_argument("--action", choices=["seen", "moved"], default="moved")
    p.add_argument("--format", choices=["json", "text"], default="json")
    p.set_defaults(func=cmd_fill)

    p = sub.add_parser("export", help="导出：md + json + photos")
    p.set_defaults(func=cmd_export)

    p = sub.add_parser("overview", help="档案概览")
    p.set_defaults(func=cmd_overview)

    p = sub.add_parser("metrics", help="指标汇总")
    p.set_defaults(func=cmd_metrics)

    p = sub.add_parser("usage", help="用量：近 N 天调用次数/tokens/估算花费")
    p.add_argument("--days", type=int, default=30)
    p.set_defaults(func=cmd_usage)

    p = sub.add_parser("frames", help="宿主视觉：取这一格的抽帧路径")
    p.add_argument("--scan", required=True)
    p.set_defaults(func=cmd_frames)

    p = sub.add_parser("host", help="宿主视觉：回写你看出来的清单")
    p.add_argument("--scan", required=True)
    p.add_argument("--items", required=True, help="JSON 文件：[{name,layer,frame_index,confidence}]")
    p.set_defaults(func=cmd_host)

    p = sub.add_parser("health", help="检查服务")
    p.set_defaults(func=cmd_health)

    p = sub.add_parser("pair", help="配对：生成可直接粘贴的手机端 MCP 配置")
    p.add_argument("--public-url", default=None, help="对外地址，如 http://192.168.3.32:8787，或云电脑给的域名")
    p.add_argument("--token", default=None, help="一般不用传，默认读本机 data/mcp_token.txt")
    p.set_defaults(func=cmd_pair)

    args = parser.parse_args()
    if args.base_url:
        global _BASE, _TOKEN
        _BASE = args.base_url.rstrip("/")
        _TOKEN = os.environ.get("NANA_TOKEN", "") or _TOKEN
        if not _TOKEN:  # 指向本机时，令牌就在本地，直接读，省得用户手抄
            try:
                import bootstrap

                root = bootstrap.find_engine_root()
                if root:
                    _TOKEN = bootstrap.read_token(root)
            except Exception:
                pass
    result = args.func(args)
    if getattr(args, "format", "json") == "text" and result.get("status") not in ("error", None, False):
        print(fmt_text_card(result))
    elif result.get("status") == "error" and result.get("message"):
        print(result["message"], file=sys.stderr)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 1
    else:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
