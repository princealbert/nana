"""位置卡与引导卡的冒烟测试。

两张图都走「出不了就静默降级」的路径，出错不会报错、只会没图，
所以必须有测试盯着，否则字体或布局改了也没人知道。

没有中文字体的机器（干净的 CI 容器）直接跳过：出图是可选能力，
文本结果才是主路径。
"""
from __future__ import annotations

from pathlib import Path

import pytest

from app.guide_card import render_guide
from app.place_card import cjk_ready, render_found_card

ROOT = Path(__file__).resolve().parents[1]
BRAND = ROOT / "app" / "static" / "brand"

CARD = {
    "title": "护照",
    "location": "书房 > 书桌右手第二个抽屉",
    "confidence": {"level": "较可信", "score": 0.6},
    "last_confirm": {"source_label": "旧档案导入", "at": "2026-11-21T09:00:00+08:00"},
    "path": ["进书房", "找到书桌右手第二个抽屉", "打开查看"],
}

pytestmark = pytest.mark.skipif(not cjk_ready(), reason="本机没有中文字体，出图属于可选能力")


def test_render_found_card(tmp_path):
    out = render_found_card(CARD, tmp_path / "card.png", BRAND)
    assert out.exists()
    assert out.stat().st_size > 10_000, "图太小，八成是画空了"
    from PIL import Image

    with Image.open(out) as im:
        assert im.size == (1080, 1350)


def test_render_guide(tmp_path):
    out = render_guide(tmp_path / "guide.png", BRAND)
    assert out.exists()
    assert out.stat().st_size > 10_000
    from PIL import Image

    with Image.open(out) as im:
        assert im.size == (1080, 1350)


def test_card_survives_thin_payload(tmp_path):
    """档案字段缺一半时也不能抛异常，否则整次查询会被一张图带崩。"""
    out = render_found_card({"title": "剪刀"}, tmp_path / "thin.png", BRAND)
    assert out.exists()


def test_card_survives_oversized_text(tmp_path):
    """长名字、深层级、越界可信度都不能画崩。

    物品名是用户自己敲的，「奶奶留下的那个带红双喜字的搪瓷缸子」这种长度很正常，
    靠 _fit 自动缩字号接住；位置层级超过三级时循环会主动截断。
    score 本该在 0~1，但脏数据里出现过 1.7，看 _confidence_text 有没有 clamp 住。
    """
    card = {
        "title": "奶奶留下的那个带红双喜字的搪瓷缸子和它的一整套盖子",
        "location": "二楼 > 储物间 > 靠窗那排铁架子 > 第三层 > 右边的纸箱",
        "confidence": {"level": "大概记得", "score": 1.7},
        "last_confirm": {"source_label": "很久以前录的", "at": "2025-03-01"},
        "path": ["上二楼", "进储物间", "走到靠窗的铁架子", "找第三层", "翻右边纸箱"],
    }
    out = render_found_card(card, tmp_path / "long.png", BRAND)
    assert out.exists()
    assert out.stat().st_size > 10_000

    # 负数分数同样不能画出反向的进度条或直接抛异常
    card["confidence"]["score"] = -3
    assert render_found_card(card, tmp_path / "neg.png", BRAND).exists()
