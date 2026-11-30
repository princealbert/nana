"""用真实 API Key 打一次视觉识别，打印耗时、token 与单格成本。

用法：
    export ARK_API_KEY=...            # 或写进 .env
    python scripts/check_vision.py    # 默认取已有扫描帧
    python scripts/check_vision.py --frames a.jpg b.jpg
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import config, recognition  # noqa: E402

# 按模型取价（元/百万 tokens，输入 ≤32k 段）
PRICES = {
    "doubao-seed-2-1-lite": (0.8, 2.7),
    "doubao-seed-2-0-lite": (0.6, 3.6),
    "doubao-seed-2-0-mini": (0.2, 2.0),
    "doubao-seed-2-1-pro": (6.0, 30.0),
}


def price_of(model: str) -> tuple[float, float]:
    for prefix, p in PRICES.items():
        if model.startswith(prefix):
            return p
    return (0.8, 2.7)


def _load_env() -> None:
    env = Path(__file__).resolve().parent.parent / ".env"
    if not env.exists():
        return
    for line in env.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def pick_frames(explicit: list[str]) -> list[Path]:
    if explicit:
        return [Path(p) for p in explicit]
    scans = sorted(config.SCAN_DIR.glob("*/frames"))
    for d in reversed(scans):
        frames = sorted(d.glob("*.jpg"))
        if frames:
            return frames
    raise SystemExit("没有可用帧，请先跑一次建档，或用 --frames 指定图片")


def main() -> None:
    _load_env()
    # config 在 import 时就定型了，这里按 .env 覆盖一次
    config.VISION_API_KEY = os.environ.get("ARK_API_KEY") or os.environ.get("NANA_VISION_API_KEY", "")
    config.VISION_MODEL = os.environ.get("NANA_VISION_MODEL", config.VISION_MODEL)
    config.VISION_KEYFRAMES = int(os.environ.get("NANA_VISION_KEYFRAMES", config.VISION_KEYFRAMES))
    config.VISION_THINKING = os.environ.get("NANA_VISION_THINKING", config.VISION_THINKING)
    ap = argparse.ArgumentParser()
    ap.add_argument("--frames", nargs="*", default=[])
    ap.add_argument("--container", default="衣柜左格")
    args = ap.parse_args()

    if not config.VISION_API_KEY:
        raise SystemExit("缺少 ARK_API_KEY：去 https://console.volcengine.com/ark 创建，写进 .env 或环境变量")
    frames = pick_frames(args.frames)
    print(f"模型：{config.VISION_MODEL}  关键帧：{config.VISION_KEYFRAMES}  可用帧：{len(frames)}")

    out = config.DATA_DIR / "tmp" / "vision-check"
    out.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    try:
        items, meta = recognition.detect_vision(frames, {"name": args.container, "type": "柜"}, out)
    except Exception as exc:  # noqa: BLE001
        raise SystemExit(f"调用失败：{type(exc).__name__}: {exc}")
    cost_s = time.time() - t0
    usage = meta.get("usage", {}) or {}
    pin = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
    pout = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
    pin_price, pout_price = price_of(config.VISION_MODEL)
    cost = pin * pin_price / 1_000_000 + pout * pout_price / 1_000_000

    print(f"耗时 {cost_s:.1f}s，识别 {len(items)} 件，帧 {meta.get('frames')} 张")
    print(f"tokens 输入 {pin} / 输出 {pout}，本格约 {cost:.4f} 元")
    for it in items[:8]:
        print(f"  - {it['name']}（{it['category']}，第 {it['layer']} 层，{it['confidence']:.2f}）")


if __name__ == "__main__":
    main()
