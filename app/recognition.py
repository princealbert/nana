"""识别流水线：分片合并 → 1fps 抽帧 → 视觉检测 → 候选。

视觉模型不在这里自研，只做适配：ark / openai 兼容接口，或者 demo（用于
没有 API Key 时把界面与流程跑通，候选会显式标记 demo=true）。
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

from . import config, db

DEMO_CATALOG: dict[str, list[tuple[str, str]]] = {
    "柜": [
        ("冬季羽绒服", "衣物"), ("夏凉被", "衣物"), ("四件套", "家纺"), ("羊毛衫", "衣物"),
        ("围巾", "衣物"), ("手套", "衣物"), ("真空收纳袋", "杂物"), ("樟脑丸", "杂物"),
        ("干燥剂", "杂物"), ("备用枕套", "家纺"), ("行李箱", "杂物"), ("旧相册", "纪念品"),
        ("备用衣架", "杂物"), ("防尘罩", "杂物"),
    ],
    "抽屉": [
        ("护照", "证件"), ("身份证复印件", "证件"), ("房产证", "证件"), ("户口本", "证件"),
        ("银行卡", "证件"), ("备用钥匙", "杂物"), ("保险单据", "文件"), ("水电发票", "文件"),
        ("针线包", "工具"), ("备用电池", "电器"), ("创可贴", "药品"), ("老花镜", "杂物"),
    ],
    "箱": [
        ("冬被", "家纺"), ("厚外套", "衣物"), ("毛衣", "衣物"), ("热水袋", "杂物"),
        ("电暖器说明书", "文件"), ("旧书包", "衣物"), ("圣诞装饰", "纪念品"), ("棉拖鞋", "衣物"),
        ("毛毯", "家纺"), ("保暖内衣", "衣物"),
    ],
    "架": [
        ("专业书", "书籍"), ("小说", "书籍"), ("笔记本", "文具"), ("文件夹", "文件"),
        ("相框", "纪念品"), ("充电线", "电器"), ("移动硬盘", "电器"), ("蓝牙音箱", "电器"),
        ("台灯", "电器"), ("收纳盒", "杂物"), ("水杯", "杂物"), ("日历", "文具"),
        ("备用灯泡", "杂物"), ("工具盒", "工具"),
    ],
    "挂钩": [
        ("雨伞", "杂物"), ("帆布包", "衣物"), ("帽子", "衣物"), ("钥匙串", "杂物"),
        ("围裙", "衣物"), ("购物袋", "杂物"), ("口罩", "杂物"), ("跳绳", "运动"),
    ],
    "台面": [
        ("电饭煲", "厨房"), ("空气炸锅", "厨房"), ("调料架", "厨房"), ("砧板", "厨房"),
        ("刀具", "厨房"), ("咖啡机", "厨房"), ("水壶", "厨房"), ("保鲜盒", "厨房"),
        ("洗碗布", "厨房"), ("厨房秤", "厨房"),
    ],
    "缝隙": [
        ("拖鞋架", "杂物"), ("除尘掸", "工具"), ("备用垃圾袋", "杂物"), ("拖把", "工具"),
        ("洗衣液", "清洁"), ("衣架挂钩", "杂物"),
    ],
}

DEMO_LAYERS = [1, 1, 2, 2, 2, 3]


def merge_chunks(paths: list[Path], out_dir: Path) -> Path | None:
    if not paths:
        return None
    suffix = paths[0].suffix or ".webm"
    target = out_dir / f"raw{suffix}"
    with open(target, "wb") as fh:
        for p in paths:
            with open(p, "rb") as src:
                while True:
                    block = src.read(1024 * 1024)
                    if not block:
                        break
                    fh.write(block)
    return target


def extract_frames(video: Path, out_dir: Path, fps: float = None, max_frames: int = None) -> list[Path]:
    fps = fps or config.FRAME_FPS
    max_frames = max_frames or config.MAX_FRAMES
    out_dir.mkdir(parents=True, exist_ok=True)
    pattern = str(out_dir / "frame_%03d.jpg")
    cmd = [
        config.FFMPEG_BIN, "-hide_banner", "-loglevel", "error", "-y",
        "-i", str(video),
        "-vf", f"fps={fps},scale='min(1280,iw)':-2",
        "-frames:v", str(max_frames),
        "-q:v", "3",
        pattern,
    ]
    try:
        subprocess.run(cmd, check=True, capture_output=True, timeout=300)
    except Exception:
        return []
    return sorted(out_dir.glob("frame_*.jpg"))


def _placeholder_frame(path: Path, container_name: str) -> Path:
    from PIL import Image, ImageDraw

    img = Image.new("RGB", (720, 540), (246, 244, 239))
    draw = ImageDraw.Draw(img)
    draw.rectangle([24, 24, 696, 516], outline=(200, 195, 185), width=2)
    draw.text((48, 60), f"{container_name}", fill=(90, 85, 78))
    draw.text((48, 100), "demo frame", fill=(150, 145, 138))
    img.save(path, quality=82)
    return path


def _apply_scale(bbox, size, scale):
    """按某种坐标约定换算成 0–1；不裁剪，留给 plausibility 判断。"""
    w, h = size
    x1, y1, x2, y2 = [float(v) for v in bbox]
    if scale == "unit":
        kx = ky = 1.0
    elif scale == "deca":          # 0–10（模型把百分比写成 5.8 这种）
        kx = ky = 10.0
    elif scale == "k1000":         # 0–1000（Seed / Qwen 系列常见）
        kx = ky = 1000.0
    else:                          # 真像素
        kx, ky = float(w), float(h)
    nx1, nx2 = sorted((x1 / kx, x2 / kx))
    ny1, ny2 = sorted((y1 / ky, y2 / ky))
    return nx1, ny1, nx2, ny2


def _plausible(nb) -> bool:
    nx1, ny1, nx2, ny2 = nb
    if nx2 - nx1 < 0.02 or ny2 - ny1 < 0.02:
        return False
    return -0.02 <= nx1 and nx2 <= 1.02 and -0.02 <= ny1 and ny2 <= 1.02


def _bbox_area(nb) -> float:
    return max(0.0, (nb[2] - nb[0]) * (nb[3] - nb[1]))


_SCALES = ("unit", "deca", "k1000", "pixel")


def choose_scale(boxes: list, default: str = "unit") -> str:
    """兼容旧调用：一次回答里多数框用同一种约定时，按落在画面内的框数量投票。"""
    if not boxes:
        return default
    best, best_n = default, -1
    for scale in _SCALES:
        n = sum(1 for b, s in boxes if _plausible(_apply_scale(b, s, scale)))
        if n > best_n:
            best, best_n = scale, n
    return best


def normalize_bbox(bbox: list | None, size: tuple[int, int], scale: str = "auto") -> list[float] | None:
    """把模型给的框统一成 0–1 归一化坐标；判不出来就返回 None（宁可不画框，也不画错框）。

    模型不会稳定遵守「四个数都小于 1」的约定：同一次回答里可能混用 0–1、0–10、
    0–1000 和像素。所以按框逐个试四种约定，只接受「落在画面内、面积合理」的那个；
    几种都成立时，优先取面积更像单件物品的那一种。
    """
    if not bbox or len(bbox) != 4:
        return None
    try:
        if scale == "auto":
            options = []
            for sc in _SCALES:
                nb = _apply_scale(bbox, size, sc)
                if not _plausible(nb):
                    continue
                area = _bbox_area(nb)
                plausible_area = 0.003 <= area <= 0.92
                options.append((0 if plausible_area else 1, _SCALES.index(sc), nb))
            if not options:
                return None
            nx1, ny1, nx2, ny2 = sorted(options)[0][2]
        else:
            nx1, ny1, nx2, ny2 = _apply_scale(bbox, size, scale)
        nx1, ny1 = max(0.0, min(1.0, nx1)), max(0.0, min(1.0, ny1))
        nx2, ny2 = max(0.0, min(1.0, nx2)), max(0.0, min(1.0, ny2))
        if nx2 - nx1 < 0.02 or ny2 - ny1 < 0.02:
            return None
        return [round(nx1, 4), round(ny1, 4), round(nx2, 4), round(ny2, 4)]
    except Exception:
        return None


def _thumb(frame: Path, out_path: Path, bbox: list | None = None,
           normalized: bool = False) -> Path:
    from PIL import Image

    out_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        img = Image.open(frame)
    except Exception:
        img = Image.new("RGB", (400, 300), (240, 238, 232))
    w, h = img.size
    try:
        if normalized:
            x1, y1, x2, y2 = [float(v) for v in (bbox or [])]
        else:
            x1, y1, x2, y2 = [float(v) for v in (bbox or [])]
            if max(x1, y1, x2, y2) > 1.5:
                x1, x2, y1, y2 = x1 / w, x2 / w, y1 / h, y2 / h
        x1, x2 = sorted((x1, x2))
        y1, y2 = sorted((y1, y2))
        left, right = max(0, min(w - 1, int(x1 * w))), max(1, min(w, int(x2 * w)))
        top, bottom = max(0, min(h - 1, int(y1 * h))), max(1, min(h, int(y2 * h)))
        if right - left >= 8 and bottom - top >= 8:
            img = img.crop((left, top, right, bottom))
    except Exception:
        pass
    img.thumbnail((480, 480))
    img.convert("RGB").save(out_path, quality=84)
    return out_path


def _confidence(seed: str, low: float, high: float) -> float:
    h = int(hashlib.md5(seed.encode("utf-8")).hexdigest()[:8], 16)
    span = int((high - low) * 100)
    return round(low + (h % (span + 1)) / 100, 2)


def _candidate_id(index: int) -> str:
    return f"cd_{index + 1:02d}"


def detect_demo(frames: list[Path], container: dict, out_dir: Path) -> list[dict]:
    catalog = DEMO_CATALOG.get(container["type"], DEMO_CATALOG["柜"])
    fallback_frame = frames[0] if frames else _placeholder_frame(out_dir / "frame_000.jpg", container["name"])
    layer_hint = container.get("hint") or ""
    candidates = []
    for idx, (name, category) in enumerate(catalog):
        layer = DEMO_LAYERS[idx % len(DEMO_LAYERS)]
        conf = _confidence(container["id"] + name, 0.70, 0.86)
        thumb_path = out_dir / "candidates" / f"{_candidate_id(idx)}.jpg"
        _thumb(frames[idx % len(frames)] if frames else fallback_frame, thumb_path)
        candidates.append({
            "candidate_id": _candidate_id(idx),
            "name": name,
            "category": category,
            "layer": layer,
            "confidence": conf,
            "thumb": str(thumb_path),
            "demo": True,
            "note": layer_hint,
        })
    return candidates


SYSTEM_PROMPT = """你是家庭收纳识别助手。输入是同一收纳格的多帧画面。
只报出你能明确看到的物品，不要根据常识补全看不见的东西。
输出严格 JSON：{"items":[{"name":"中文标准名","category":"衣物/证件/文件/药品/电器/书籍/文具/厨房/家纺/工具/纪念品/杂物","layer":1-3,"confidence":0.5-0.95,"frame_index":0,"bbox":[x1,y1,x2,y2]}]}
layer 用 1/2/3 表示画面中的上/中/下层，判断不了就给 2。
bbox 用整帧的 0–1 相对坐标，格式 [左上x,左上y,右下x,右下y]，四个数都必须小于 1，例如 [0.12,0.34,0.56,0.78]（不要给 0–1000 或像素值）；不确定位置就不给 bbox，不要猜。
每个物品只出现一次，名称要具体（如“冬季羽绒服”，不要“衣服”）。
最多 25 件，少于 8 件就只报你确实看到的。"""


GRID_COLS, GRID_ROWS = 4, 4          # 4×4，格号 A1–D4
_GRID_ALPHA = 120                      # 叠加线太重会挡物件细节


def grid_prompt() -> str:
    return """你是家庭收纳识别助手。输入是同一收纳格的多帧画面，画面上叠了 4×4 的浅色格线，列用 A–D、行用 1–4 编号（左上角是 A1，右下角是 D4）。
只报出你能明确看到的物品，不要根据常识补全看不见的东西。
输出严格 JSON：{"items":[{"name":"中文标准名","category":"衣物/证件/文件/药品/电器/书籍/文具/厨房/家纺/工具/纪念品/杂物","layer":1-3,"confidence":0.5-0.95,"frame_index":0,"grid":"B2"}]}
grid 填物品主要所在的那一格，跨两格写成 "B2,B3"；**不要给 bbox、不要算坐标**。
layer 用 1/2/3 表示画面中的上/中/下层，判断不了就给 2。
每个物品只出现一次，名称要具体（如“冬季羽绒服”，不要“衣服”）。
最多 25 件，少于 8 件就只报你确实看到的。"""


def _grid_overlay(path: Path, out_path: Path, max_side: int = 768) -> Path:
    """在帧上叠 4×4 格线与角标；只画细线和小字，尽量不挡东西。"""
    from PIL import Image, ImageDraw, ImageFont

    img = Image.open(path).convert("RGB")
    img.thumbnail((max_side, max_side))
    w, h = img.size
    out_path.parent.mkdir(parents=True, exist_ok=True)
    draw = ImageDraw.Draw(img, "RGBA")
    font = None
    for cand_font in ("/System/Library/Fonts/Supplemental/Songti.ttc",
                      "/System/Library/Fonts/Hiragino Sans GB.ttc",
                      "/Library/Fonts/Arial Unicode.ttf"):
        try:
            font = ImageFont.truetype(cand_font, max(14, w // 32))
            break
        except Exception:
            continue
    for c in range(1, GRID_COLS):
        x = w * c / GRID_COLS
        draw.line([(x, 0), (x, h)], fill=(255, 255, 255, _GRID_ALPHA), width=2)
        draw.line([(x, 0), (x, h)], fill=(30, 28, 24, 90), width=1)
    for r in range(1, GRID_ROWS):
        y = h * r / GRID_ROWS
        draw.line([(0, y), (w, y)], fill=(255, 255, 255, _GRID_ALPHA), width=2)
        draw.line([(0, y), (w, y)], fill=(30, 28, 24, 90), width=1)
    if font:
        for r in range(GRID_ROWS):
            for c in range(GRID_COLS):
                tag = f"{chr(ord('A') + c)}{r + 1}"
                x = w * c / GRID_COLS + 8
                y = h * r / GRID_ROWS + 6
                draw.rectangle([x - 3, y - 2, x + 40, y + 24], fill=(255, 255, 255, 26))
                draw.text((x, y), tag, font=font, fill=(255, 255, 255, 235))
                draw.text((x + 1, y + 1), tag, font=font, fill=(30, 28, 24, 230))
    img.save(out_path, quality=82)
    return out_path


def grid_to_bbox(value) -> list[float] | None:
    """把 "B2" / "B2,C3" 之类换成 0–1 的框；无法解析返回 None。"""
    import re
    if not value:
        return None
    cells = re.findall(r"([A-Da-d])\s*([1-4])", str(value))
    if not cells:
        return None
    xs, ys = [], []
    for col, row in cells:
        ci = ord(col.upper()) - ord("A")
        ri = int(row) - 1
        xs += [ci / GRID_COLS, (ci + 1) / GRID_COLS]
        ys += [ri / GRID_ROWS, (ri + 1) / GRID_ROWS]
    return [round(min(xs), 4), round(min(ys), 4), round(max(xs), 4), round(max(ys), 4)]


def _encode_image(path: Path, max_side: int = 768) -> str:
    from io import BytesIO

    from PIL import Image

    img = Image.open(path).convert("RGB")
    img.thumbnail((max_side, max_side))
    buf = BytesIO()
    img.save(buf, format="JPEG", quality=70)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()


def _pick_frames(frames: list[Path], count: int) -> list[Path]:
    if len(frames) <= count:
        return frames
    step = len(frames) / count
    return [frames[int(i * step)] for i in range(count)]


def _extract_json(text: str) -> dict:
    text = (text or "").strip()
    if text.startswith("```"):
        text = text.split("```")[1] if "```" in text[3:] else text.strip("`")
        if text.startswith("json"):
            text = text[4:]
    start, end = text.find("{"), text.rfind("}")
    if start >= 0 and end > start:
        text = text[start:end + 1]
    return json.loads(text)


def detect_vision(frames: list[Path], container: dict, out_dir: Path) -> tuple[list[dict], dict]:
    import httpx

    from app import model_pool

    cand = model_pool.resolve(household_id=container.get("household_id"))
    if not cand.get("api_key"):
        raise RuntimeError("模型池里没有可用 key（检查 data/model_pool.json 的 api_key_env 与 ARK_API_KEY 等）")
    box_mode = (os.environ.get("NANA_BBOX_MODE") or getattr(config, "VISION_BBOX_MODE", "coord")).lower()
    picked = _pick_frames(frames, config.VISION_KEYFRAMES)
    if not picked:
        return [], {"error": "no_frames"}

    if box_mode == "grid":
        sent = [_grid_overlay(f, out_dir / "gridded" / f.name) for f in picked]
        prompt = grid_prompt()
        tail = "请识别格内物品，用格号说明每件在哪一格。"
    else:
        sent = picked
        prompt = SYSTEM_PROMPT
        tail = "请识别格内物品。"

    content = [{"type": "text", "text": f"这是「{container['name']}」（{container['type']}）。{tail}"}]
    for i, frame in enumerate(sent):
        content.append({"type": "text", "text": f"第 {i} 帧："})
        content.append({"type": "image_url", "image_url": {"url": _encode_image(frame)}})
    payload = {
        "model": cand["model"],
        "messages": [
            {"role": "system", "content": prompt},
            {"role": "user", "content": content},
        ],
        "temperature": 0.1,
    }
    if config.VISION_THINKING:
        payload["thinking"] = {"type": config.VISION_THINKING}
    headers = {"Authorization": f"Bearer {cand['api_key']}", "Content-Type": "application/json"}
    base = cand["base_url"].rstrip("/")
    resp = httpx.post(f"{base}/chat/completions", json=payload, headers=headers,
                      timeout=config.VISION_TIMEOUT)
    resp.raise_for_status()
    text = resp.json()["choices"][0]["message"]["content"]
    try:
        data = _extract_json(text)
    except Exception:
        # 偶发引号/截断导致 JSON 不合法，用 json_object 模式重打一次
        retry = dict(payload, temperature=0, response_format={"type": "json_object"})
        resp = httpx.post(f"{base}/chat/completions", json=retry, headers=headers,
                          timeout=config.VISION_TIMEOUT)
        resp.raise_for_status()
        text = resp.json()["choices"][0]["message"]["content"]
        data = _extract_json(text)
    raw_items = data.get("items", [])[:25]

    from PIL import Image

    def _fi(item) -> int:
        try:
            return min(max(int(item.get("frame_index") or 0), 0), len(picked) - 1)
        except Exception:
            return 0

    _sizes: dict[Path, tuple[int, int]] = {}

    def _size(path: Path) -> tuple[int, int]:
        if path not in _sizes:
            with Image.open(path) as im:
                _sizes[path] = im.size
        return _sizes[path]

    candidates = []
    for idx, item in enumerate(raw_items):
        name = str(item.get("name", "")).strip()
        if not name:
            continue
        fi = _fi(item)
        frame = picked[fi]
        conf = round(min(0.85, max(0.50, float(item.get("confidence") or 0.7))), 2)
        if box_mode == "grid":
            bbox = grid_to_bbox(item.get("grid"))
        else:
            try:
                bbox = normalize_bbox(item.get("bbox"), _size(frame))
            except Exception:
                bbox = None
        thumb_path = out_dir / "candidates" / f"{_candidate_id(idx)}.jpg"
        _thumb(frame, thumb_path, bbox, normalized=True)
        layer = item.get("layer")
        try:
            layer = min(3, max(1, int(layer)))
        except Exception:
            layer = 2
        candidates.append({
            "candidate_id": _candidate_id(idx),
            "name": name,
            "category": str(item.get("category") or "杂物")[:12],
            "layer": layer,
            "confidence": conf,
            "thumb": str(thumb_path),
            "frame": str(frame),
            "frame_index": fi,
            "bbox": bbox,
            "grid": item.get("grid"),
            "demo": False,
        })
    usage = resp.json().get("usage", {})
    request_id = resp.headers.get("x-request-id") or resp.json().get("id")
    return candidates, {
        "usage": usage, "frames": len(picked), "request_id": request_id,
        "model_id": cand["id"], "model": cand["model"], "provider": "pool",
        "bbox_mode": box_mode,
        "boxes_ok": sum(1 for c in candidates if c["bbox"]),
    }


def detect(frames: list[Path], container: dict, out_dir: Path) -> tuple[list[dict], dict]:
    provider = config.VISION_PROVIDER
    if provider == "demo":
        return detect_demo(frames, container, out_dir), {"provider": "demo"}
    if provider in ("ark", "openai"):
        return detect_vision(frames, container, out_dir)
    return [], {"provider": provider, "note": "视觉关闭，走手动录入"}


def make_checklist_image(conn, scan: dict, items: list[dict], suggestions: list[str], out_path: Path) -> Path:
    """生成这一格的清单图（人可保存、可转发）。"""
    from PIL import Image, ImageDraw, ImageFont

    W, H = 1080, 1350
    img = Image.new("RGB", (W, H), (250, 248, 243))
    draw = ImageDraw.Draw(img)
    font_path = None
    for candidate in (
        "/System/Library/Fonts/Hiragino Sans GB.ttc",
        "/System/Library/Fonts/Supplemental/Songti.ttc",
        "/Library/Fonts/Arial Unicode.ttf",
        "/System/Library/Fonts/PingFang.ttc",
    ):
        try:
            ImageFont.truetype(candidate, 20)
            font_path = candidate
            break
        except Exception:
            continue
    try:
        title_font = ImageFont.truetype(font_path, 52)
        body_font = ImageFont.truetype(font_path, 32)
        small = ImageFont.truetype(font_path, 26)
    except Exception:
        title_font = body_font = small = ImageFont.load_default()

    container = archive_container(conn, scan["container_id"])
    room = container["room_name"] if container else ""
    name = container["name"] if container else "这一格"
    draw.text((64, 60), f"{room} · {name}", font=title_font, fill=(38, 36, 33))
    draw.text((64, 130), f"{len(items)} 件物品 · 纳纳整理清单", font=small, fill=(120, 115, 106))
    draw.line([(64, 176), (W - 64, 176)], fill=(210, 204, 192), width=2)

    y = 210
    ordered = sorted(items, key=lambda x: (x.get("layer") or 0, x["name"]))
    two_col = len(ordered) > 12
    col_x = [64, 560]
    per_col = (len(ordered) + 1) // 2 if two_col else len(ordered)
    row_h = 48 if two_col else 58
    for idx, item in enumerate(ordered):
        col = idx // per_col if two_col else 0
        row = idx % per_col if two_col else idx
        x = col_x[col]
        y = 210 + row * row_h
        layer = item.get("layer")
        label = f"第{layer}层" if layer else "待定"
        size = small if two_col else body_font
        draw.text((x, y), f"· {item['name']}", font=size, fill=(45, 43, 39))
        draw.text((x + 420, y + 2), label, font=small, fill=(140, 134, 124), anchor="ra")
    y = max(210 + per_col * row_h + 40, 900)
    draw.line([(64, y), (W - 64, y)], fill=(210, 204, 192), width=2)
    draw.text((64, y + 28), "可以更好一点", font=small, fill=(120, 115, 106))
    for i, tip in enumerate(suggestions[:3]):
        draw.text((64, y + 72 + i * 44), f"· {tip}", font=small, fill=(70, 66, 60))
    draw.text((64, H - 70), "由纳纳生成 · 位置靠事件维护，不靠反复拍摄", font=small, fill=(160, 154, 144))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path)
    return out_path


def archive_container(conn, cid: str) -> dict | None:
    from . import archive

    return archive.container_view(conn, cid)
