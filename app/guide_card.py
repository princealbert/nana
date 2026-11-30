"""上手引导卡：新用户第一次用，发一张图比发一段字省事。

和位置卡共用一套配色与字体，保证同一套视觉语言。
"""
from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw

from .place_card import ACCENT, BG, INK, LINE, SUB, _circle_avatar, _font

W, H = 1080, 1350
MARGIN = 88

STEPS = [
    ("站到柜子前", "让纳纳给这一格编号，手机扫一下拿到采集链接"),
    ("边放边录 90 秒", "说一句「这格放的是护照」，剩下的它自己记"),
    ("以后问一句", "问「护照在哪」，直接给位置和可信度"),
]


def _wrap(text: str, font, max_width: int) -> list[str]:
    """按实际字宽折行，中文以字为单位，够用。"""
    lines: list[str] = []
    cur = ""
    for ch in text:
        if font.getlength(cur + ch) <= max_width:
            cur += ch
        else:
            lines.append(cur)
            cur = ch
    if cur:
        lines.append(cur)
    return lines


def render_guide(out_path: Path, brand_dir: Path | None = None) -> Path:
    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)

    avatar_size = 112
    if brand_dir:
        avatar = _circle_avatar(Path(brand_dir) / "logo.png", avatar_size)
        if avatar:
            img.paste(avatar, (MARGIN, 84), avatar)

    tx = MARGIN + avatar_size + 28
    d.text((tx, 100), "纳纳", font=_font(34, True), fill=INK)
    d.text((tx, 152), "家里的东西，记一次就够", font=_font(24, False), fill=SUB)

    d.line((MARGIN, 268, W - MARGIN, 268), fill=LINE, width=2)

    d.text((MARGIN, 318), "三步上手", font=_font(68, True), fill=INK)
    d.text((MARGIN, 414), "第一次只花 90 秒", font=_font(26, False), fill=SUB)

    y = 540
    body_x = MARGIN + 88
    body_w = W - MARGIN - body_x
    for i, (title, desc) in enumerate(STEPS, start=1):
        r = 30
        d.ellipse((MARGIN, y, MARGIN + r * 2, y + r * 2), fill=ACCENT)
        num = str(i)
        f_num = _font(32, True)
        nb = d.textbbox((0, 0), num, font=f_num)
        d.text((MARGIN + r - (nb[2] - nb[0]) / 2, y + r - (nb[3] - nb[1]) / 2 - 6),
               num, font=f_num, fill=(255, 255, 255))

        d.text((body_x, y + 2), title, font=_font(36, True), fill=INK)
        f_desc = _font(26, False)
        y_text = y + 62
        for line in _wrap(desc, f_desc, body_w):
            d.text((body_x, y_text), line, font=f_desc, fill=SUB)
            y_text += 40
        y += 200

    d.line((MARGIN, 1206, W - MARGIN, 1206), fill=LINE, width=2)
    d.text((MARGIN, 1236), "档案只存在你自己的机器上，不上云", font=_font(24, False), fill=SUB)
    f_mark = _font(26, True)
    mark = "nana"
    mb = d.textbbox((0, 0), mark, font=f_mark)
    d.text((W - MARGIN - (mb[2] - mb[0]), 1236), mark, font=f_mark, fill=ACCENT)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path, "PNG", optimize=True)
    return out_path
