#!/usr/bin/env python3
"""把纳纳组装成一个可独立分发的 Skill 包。

输出：dist/nana-skill/
  SKILL.md                 宿主读的操作手册
  scripts/nana_cli.py      工具入口（自动拉起引擎）
  scripts/bootstrap.py     引擎引导器
  engine/app/              引擎代码
  engine/scripts/          引擎侧工具（令牌签发等）
  engine/requirements.txt  依赖
  README.md                给安装的人看

用法：python3 scripts/build_skill.py [--out dist/nana-skill]
"""
from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKIP_DIRS = {"__pycache__", ".pytest_cache", ".git", "node_modules"}
SKIP_FILES = {".DS_Store"}


def copy_tree(src: Path, dst: Path) -> None:
    dst.mkdir(parents=True, exist_ok=True)
    for item in src.iterdir():
        if item.name in SKIP_DIRS or item.name in SKIP_FILES:
            continue
        target = dst / item.name
        if item.is_dir():
            copy_tree(item, target)
        elif item.suffix == ".pyc":
            continue
        else:
            shutil.copy2(item, target)


README = """# 纳纳 Nana · 家庭物品记忆

一个装在 Agent 里的技能：给柜子编号、录 90 秒、以后问一句就能找到东西。

## 安装

1. 把整个 `nana-skill/` 目录放进你的 Agent 技能目录；
2. 准备一个 Python 3.10+ 环境，安装引擎依赖：

```bash
python3 -m pip install -r engine/requirements.txt
```

3. 需要抽帧时还要有 `ffmpeg`（macOS：`brew install ffmpeg`）。

不需要申请服务器、域名或账号。第一次使用会自动在本机启动引擎（默认 8787），
数据全部留在本机 `engine/data/`。

## 直接用

```bash
python3 scripts/nana_cli.py query "护照在哪" --format text
```

## 数据在哪

- 档案：`engine/data/nana.db`
- 媒体：`engine/data/media/`
- 导出：`engine/data/exports/`

导出永久免费，随时可以把整份档案带走。
"""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(ROOT / "dist" / "nana-skill"))
    args = ap.parse_args()
    out = Path(args.out).resolve()

    if out.exists():
        shutil.rmtree(out)

    copy_tree(ROOT / "skill", out)
    # engine 只带运行所需：app 代码 + 引擎侧脚本 + 依赖清单
    copy_tree(ROOT / "app", out / "engine" / "app")
    (out / "engine" / "scripts").mkdir(parents=True, exist_ok=True)
    for name in ("mcp_token.py",):
        src = ROOT / "scripts" / name
        if src.is_file():
            shutil.copy2(src, out / "engine" / "scripts" / name)
    if (ROOT / "requirements.txt").is_file():
        shutil.copy2(ROOT / "requirements.txt", out / "engine" / "requirements.txt")
    if (ROOT / ".env.example").is_file():
        shutil.copy2(ROOT / ".env.example", out / "engine" / ".env.example")

    (out / "README.md").write_text(README, "utf-8")

    size = sum(f.stat().st_size for f in out.rglob("*") if f.is_file())
    files = sum(1 for f in out.rglob("*") if f.is_file())
    print(f"已生成：{out}")
    print(f"文件 {files} 个，共 {size / 1024:.0f} KB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
