"""签发 / 查看 / 撤回内测邀请码。

用法：
  python tools/invite.py new --label 小周搬家 --days 14 --uses 1 [--household hh_xxx] [--new-household]
  python tools/invite.py list
  python tools/invite.py revoke NANA-XXXXXX
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import db, invites  # noqa: E402


def cmd_new(a):
    with db.get_conn() as conn:
        if a.household:
            inv = invites.create(conn, label=a.label or "内测", days=a.days, uses=a.uses,
                                 household=a.household, new_household=False)
        else:
            inv = invites.create(conn, label=a.label or "内测", days=a.days, uses=a.uses)
            print(f"为她新开一户：{inv['household_id']}（4 个默认房间，0 件东西）")
        print(f"{inv['code']}    {inv['label']}    {inv['days']} 天 · 一码一人    户 {inv['household_id']}")
        print("给她的话：打开链接，起个名字就进屋。这个名字 + 码，以后就是登录凭证。")
        print(f"入口：/i/{inv['code']}")


def cmd_list(a):
    with db.get_conn() as conn:
        rows = invites.listing(conn)
        if not rows:
            print("还没有邀请码。")
            return
        for r in rows:
            if not r["active"]:
                flag = "已撤回"
            elif r.get("username"):
                flag = "已领"
            elif r["uses"] >= r["max_uses"]:
                flag = "已用完"
            else:
                flag = "待领"
            who = (r.get("username") or "-")
            print(f"{r['code']}  {flag:6}  {r['label'] or '-':10}  {who:8}  "
                  f"{r['days']} 天  {r['household_id']}  建 {r['created_at'][:16]}"
                  + (f"  末次 {r['last_used_at'][:16]}" if r.get("last_used_at") else ""))


def cmd_revoke(a):
    with db.get_conn() as conn:
        ok = invites.revoke(conn, a.code)
    print("已撤回" if ok else "没找到这个码")


p = argparse.ArgumentParser()
sub = p.add_subparsers(dest="cmd", required=True)
n = sub.add_parser("new")
n.add_argument("--label", default="")
n.add_argument("--days", type=int, default=14)
n.add_argument("--uses", type=int, default=1)
n.add_argument("--household", default=None)
n.add_argument("--new-household", action="store_true")
n.set_defaults(fn=cmd_new)
sub.add_parser("list").set_defaults(fn=cmd_list)
r = sub.add_parser("revoke")
r.add_argument("code")
r.set_defaults(fn=cmd_revoke)

a = p.parse_args()
a.fn(a)
