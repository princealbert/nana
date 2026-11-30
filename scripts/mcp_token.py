#!/usr/bin/env python3
"""纳纳 MCP token 管理。

用法：
  python scripts/mcp_token.py issue --household hh_default --label 豆包
  python scripts/mcp_token.py issue --household hh_default --output data/mcp_token.txt
  python scripts/mcp_token.py list
  python scripts/mcp_token.py revoke --id mt_xxx
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import archive, db, mcp_auth  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(prog="mcp_token")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("issue", help="签发一个绑定家庭的 MCP token")
    p.add_argument("--household", default="hh_default")
    p.add_argument("--label", default="")
    p.add_argument("--output", help="把原文写进这个文件（权限 600）")

    p = sub.add_parser("list", help="列出现有 token（不显示原文）")
    p.add_argument("--household")

    p = sub.add_parser("revoke", help="停用一个 token")
    p.add_argument("--id", required=True)

    args = parser.parse_args()
    db.init_db()
    with db.get_conn() as conn:
        if args.command == "issue":
            row = conn.execute("SELECT id FROM households WHERE id = ?", (args.household,)).fetchone()
            if not row:
                if args.household == "hh_default":
                    archive.ensure_household(conn)
                else:
                    print(f"家庭不存在：{args.household}", file=sys.stderr)
                    return 1
            out = mcp_auth.issue_token(conn, args.household, args.label)
            if args.output:
                path = Path(args.output).expanduser()
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(out["token"] + "\n", encoding="utf-8")
                path.chmod(0o600)
                out["output"] = str(path)
                print(json.dumps(out, ensure_ascii=False, indent=2))
                print(f"token 已写入 {path}（权限 600）", file=sys.stderr)
            else:
                print(json.dumps(out, ensure_ascii=False, indent=2))
            return 0
        if args.command == "list":
            print(json.dumps(mcp_auth.list_tokens(conn, args.household), ensure_ascii=False, indent=2))
            return 0
        if args.command == "revoke":
            print(json.dumps(mcp_auth.revoke_token(conn, args.id), ensure_ascii=False, indent=2))
            return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
