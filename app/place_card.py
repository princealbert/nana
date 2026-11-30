"""把查询结果渲染成一张带品牌的位置卡（PNG）。

为什么用图片而不是图表的文本语法：对话流里能渲染什么由客户端决定，
但“能显示图片”几乎是所有 Agent 的底线能力。图片的品牌色、字体、
插画完全由我们自己控制，不会因为换一个客户端就变样。

零模型调用：纯 Pillow 绘制，一次几毫秒。
"""

from __future__ import annotations

import os
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

W, H = 1080, 1350
MARGIN = 88

BG = (248, 242, 231)
INK = (46, 33, 26)
SUB = (140, 116, 98)
ACCENT = (169, 71, 47)
LINE = (229, 215, 195)
TRACK = (233, 221, 203)

# (路径, 常规字重索引, 粗体字重索引)。找不到中文字体就不出图，交给文本兜底。
_FONTS = [
    ("/System/Library/Fonts/Hiragino Sans GB.ttc", 0, 2),
    ("/System/Library/Fonts/STHeiti Medium.ttc", 1, 1),
    ("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc", 0, 1),
    ("/usr/share/fonts/opentype/noto/NotoSansCJKsc-Regular.otf", 0, 0),
    ("/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc", 0, 1),
    ("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc", 0, 0),
    ("/usr/share/fonts/truetype/arphic/uming.ttc", 0, 0),
    ("C:/Windows/Fonts/msyh.ttc", 0, 0),
]


def _font(size: int, bold: bool = False):
    for path, regular, heavy in _FONTS:
        if not os.path.exists(path):
            continue
        try:
            return ImageFont.truetype(path, size, index=heavy if bold else regular)
        except Exception:
            continue
    return None


def cjk_ready() -> bool:
    """确认这台机器有中文字体，没有就别硬出图（会显示方块）。"""
    return _font(40, False) is not None


def _fit(text: str, size: int, bold: bool, max_width: int):
    """字号从大到小找一个能放下的。"""
    for s in range(size, 23, -4):
        f = _font(s, bold)
        if f is None:
            return _font(size, bold), text
        if f.getlength(text) <= max_width:
            return f, text
    return _font(size, bold), text


def _ellipsis(text: str, font, max_width: int) -> str:
    if font.getlength(text) <= max_width:
        return text
    while text and font.getlength(text + "…") > max_width:
        text = text[:-1]
    return text + "…"


def _circle_avatar(path: Path, size: int) -> Image.Image | None:
    try:
        src = Image.open(path).convert("RGBA")
    except Exception:
        return None
    side = min(src.size)
    left = (src.width - side) // 2
    top = (src.height - side) // 2
    src = src.crop((left, top, left + side, top + side)).resize((size, size), Image.LANCZOS)
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, size, size), fill=255)
    src.putalpha(mask)
    return src


def _confidence_text(card: dict) -> tuple[str, float]:
    conf = card.get("confidence") or {}
    score = float(conf.get("score") or 0.0)
    level = conf.get("level") or "未知"
    return level, max(0.0, min(1.0, score))


def render_found_card(card: dict, out_path: Path, brand_dir: Path | None = None) -> Path:
    """渲染 found 状态的卡片。调用方负责确认字体可用。"""
    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)

    # —— 页眉：头像 + 品牌 ——
    avatar_size = 112
    if brand_dir:
        avatar = _circle_avatar(Path(brand_dir) / "logo.png", avatar_size)
        if avatar:
            img.paste(avatar, (MARGIN, 84), avatar)

    tx = MARGIN + avatar_size + 28
    f_brand = _font(34, True)
    f_tag = _font(24, False)
    d.text((tx, 100), "纳纳", font=f_brand, fill=INK)
    d.text((tx, 152), "家里东西记在哪", font=f_tag, fill=SUB)

    d.line((MARGIN, 268, W - MARGIN, 268), fill=LINE, width=2)

    # —— 物品名 ——
    title = card.get("title") or "这件东西"
    d.text((MARGIN, 322), "在", font=_font(28, False), fill=SUB)
    f_title, title = _fit(title, 96, True, W - MARGIN * 2)
    d.text((MARGIN - 4, 368), title, font=f_title, fill=INK)

    # —— 位置层级 ——
    location = card.get("location") or ""
    parts = [p.strip() for p in location.split(">") if p.strip()]
    y = 520
    for i, part in enumerate(parts):
        last = i == len(parts) - 1
        f = _font(44 if last else 32, last)
        color = INK if last else SUB
        part = _ellipsis(part, f, W - MARGIN * 2 - 40)
        step_h = 78 if last else 54
        if not last:  # 连接线只画到下一级，末尾不留尾巴
            d.line((MARGIN + 10, y + 22, MARGIN + 10, y + step_h + 12), fill=LINE, width=3)
        d.ellipse((MARGIN + 4, y + 14, MARGIN + 16, y + 26), fill=ACCENT if last else LINE)
        d.text((MARGIN + 44, y), part, font=f, fill=color)
        y += step_h
        if y > 830:
            break

    # —— 可信度 ——
    y += 34
    level, score = _confidence_text(card)
    d.text((MARGIN, y), "可信度", font=_font(24, False), fill=SUB)
    bar_y = y + 44
    bar_w = W - MARGIN * 2 - 250
    d.rounded_rectangle((MARGIN, bar_y, MARGIN + bar_w, bar_y + 14), 7, fill=TRACK)
    if score > 0:
        d.rounded_rectangle((MARGIN, bar_y, MARGIN + int(bar_w * score), bar_y + 14), 7, fill=ACCENT)
    label = f"{level} {score:.2f}"
    f_lab = _font(26, True)
    d.text((W - MARGIN - f_lab.getlength(label), y - 2), label, font=f_lab, fill=INK)

    # —— 依据 ——
    last = card.get("last_confirm") or {}
    when = (last.get("at") or "")[:10]
    source = last.get("source_label") or ""
    basis = "上次确认：" + " · ".join(x for x in [when or "无记录", source] if x)
    d.text((MARGIN, bar_y + 44), _ellipsis(basis, _font(24, False), W - MARGIN * 2), font=_font(24, False), fill=SUB)

    # —— 怎么走 ——
    steps = card.get("path") or []
    sy = bar_y + 116
    if steps:
        d.text((MARGIN, sy), "怎么走", font=_font(24, True), fill=SUB)
        sy += 46
        for i, step in enumerate(steps[:3], 1):
            f = _font(28, False)
            d.text((MARGIN, sy), f"{i}", font=_font(26, True), fill=ACCENT)
            d.text((MARGIN + 38, sy - 2), _ellipsis(step, f, W - MARGIN * 2 - 50), font=f, fill=INK)
            sy += 50

    # —— 页脚 ——
    d.line((MARGIN, H - 110, W - MARGIN, H - 110), fill=LINE, width=2)
    d.text((MARGIN, H - 82), "只给最后已知位置，不承诺实时", font=_font(22, False), fill=SUB)
    mark = "nana"
    f_mark = _font(24, True)
    d.text((W - MARGIN - f_mark.getlength(mark), H - 84), mark, font=f_mark, fill=ACCENT)

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path, "PNG", optimize=True)
    return out_path
