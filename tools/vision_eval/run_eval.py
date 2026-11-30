#!/usr/bin/env python3
"""纳纳 · 视觉识别评测台（v1）

一句话：同一批帧、同一套提示词，横向跑多个模型，只量四个数——
件数召回、名称命中、框是否合理、单格花费与耗时。

用法（在 nana/ 目录下）：
    /tmp/nanaenv/bin/python tools/vision_eval/run_eval.py --all
    /tmp/nanaenv/bin/python tools/vision_eval/run_eval.py --provider glm-4.6v-flash --frames 16

加一个模型只要往 providers.json 里加一条，不需要改代码。
没配 api_key_env 的候选会被跳过，不算失败。
"""
from __future__ import annotations

import argparse
import base64
import csv
import difflib
import io
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path

EVAL_DIR = Path(__file__).resolve().parent
ROOT = EVAL_DIR.parents[1]          # nana/
sys.path.insert(0, str(ROOT))

import httpx                          # noqa: E402
from PIL import Image                 # noqa: E402

STRICT = 0.75
LOOSE = 0.45

COLORS = ["浅灰", "灰", "黑", "藏蓝", "卡其", "军绿", "橄榄绿", "粉", "红白", "棕",
          "米", "白", "橙", "绿", "蓝", "红", "黄", "紫", "银", "金", "透明"]


def load_prompt(mode: str = "coord") -> str:
    """复用线上提示词，保证评测和生产一致。"""
    from app.recognition import SYSTEM_PROMPT, grid_prompt
    return grid_prompt() if mode == "grid" else SYSTEM_PROMPT


def encode(path: Path, max_side: int = 768) -> str:
    img = Image.open(path).convert("RGB")
    img.thumbnail((max_side, max_side))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=70)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()


def pick(frames: list[Path], n: int) -> list[Path]:
    """按等间隔取帧——和生产里 _pick_frames 的规则一致。"""
    if len(frames) <= n:
        return list(frames)
    step = len(frames) / n
    return [frames[int(i * step)] for i in range(n)]


def extract_json(text: str) -> dict:
    text = (text or "").strip()
    if text.startswith("```"):
        body = text.split("```")
        text = body[1] if len(body) > 1 else text.strip("`")
        if text.lstrip().startswith("json"):
            text = text.lstrip()[4:]
    i, j = text.find("{"), text.rfind("}")
    if i >= 0 and j > i:
        text = text[i:j + 1]
    return json.loads(text)


def color_of(name: str) -> str | None:
    for c in COLORS:
        if c in name:
            return "灰" if c == "浅灰" else c
    return None


def name_score(gt: str, pred: str) -> float:
    a, b = re.sub(r"[\s·（）()【】\[\],，.。]", "", gt.lower()), re.sub(r"[\s·（）()【】\[\],，.。]", "", pred.lower())
    s = difflib.SequenceMatcher(None, a, b).ratio()
    ca, cb = color_of(a), color_of(b)
    if ca and cb:
        s += 0.30 if ca == cb else -0.15
    elif ca or cb:
        s -= 0.03
    if a == b:
        s = 1.0
    return round(max(0.0, min(1.0, s)), 3)


def match(gt_items, pred_items):
    """贪心一对一匹配，返回 (matched, 漏报, 多报)。"""
    pairs = []
    for i, g in enumerate(gt_items):
        for j, p in enumerate(pred_items):
            pairs.append((name_score(g["name"], p["name"]), i, j))
    pairs.sort(reverse=True)
    used_g, used_p, matched = set(), set(), []
    for s, i, j in pairs:
        if i in used_g or j in used_p:
            continue
        if s < LOOSE:
            break
        used_g.add(i)
        used_p.add(j)
        matched.append({"gt": gt_items[i]["name"], "pred": pred_items[j]["name"], "score": s})
    return matched, [g["name"] for i, g in enumerate(gt_items) if i not in used_g], \
        [p["name"] for j, p in enumerate(pred_items) if j not in used_p]


def bbox_checks(pred_items, picked=None):
    """先按线上同一套规则把原始框换算成 0–1，再判断是否合理。"""
    from app.recognition import normalize_bbox
    picked = picked or []
    sizes = {}
    raw_pairs = []
    for p in pred_items:
        b = p.get("bbox")
        fi = min(max(int(p.get("frame_index") or 0), 0), max(0, len(picked) - 1)) if picked else 0
        if not b or len(b) != 4 or not picked:
            continue
        if fi not in sizes:
            sizes[fi] = Image.open(picked[fi]).size
        raw_pairs.append((b, sizes[fi]))
    ok = oob = dup = tiny = huge = 0
    boxes = []
    for p in pred_items:
        b = p.get("bbox")
        fi = min(max(int(p.get("frame_index") or 0), 0), max(0, len(picked) - 1)) if picked else 0
        if not b or len(b) != 4 or not picked:
            continue
        nb = normalize_bbox(b, sizes[fi])
        if nb is None:
            oob += 1
            continue
        x1, y1, x2, y2 = nb
        if max(x1, y1, x2, y2) > 1.01 or min(x1, y1, x2, y2) < -0.01 or x2 <= x1 or y2 <= y1:
            oob += 1
            continue
        area = (x2 - x1) * (y2 - y1)
        ok += 1
        if area < 0.005:
            tiny += 1
        if area > 0.6:
            huge += 1
        # 只在名字也几乎相同时才算重复框：格号协议下同一格放几件东西是正常的
        for prev in boxes:
            ix = max(0, min(x2, prev[2]) - max(x1, prev[0]))
            iy = max(0, min(y2, prev[3]) - max(y1, prev[1]))
            u = area + (prev[2] - prev[0]) * (prev[3] - prev[1]) - ix * iy
            if u > 0 and ix * iy / u > 0.9 and name_score(p.get("name", ""), prev[4]) > 0.85:
                dup += 1
                break
        boxes.append((x1, y1, x2, y2, p.get("name", "")))
    return {"boxes": ok, "oob": oob, "dup": dup, "tiny": tiny, "huge": huge}


def call_model(cand, prompt, picked, container, timeout=90):
    key = os.environ.get(cand["api_key_env"], "").strip()
    if not key:
        return None, {"skipped": f"未设置 {cand['api_key_env']}"}
    content = [{"type": "text", "text": f"这是「{container['name']}」（{container['type']}）。请识别格内物品。"}]
    for i, f in enumerate(picked):
        content.append({"type": "text", "text": f"第 {i} 帧："})
        content.append({"type": "image_url", "image_url": {"url": encode(f)}})
    payload = {
        "model": cand["model"],
        "messages": [{"role": "system", "content": prompt}, {"role": "user", "content": content}],
        "temperature": 0.1,
    }
    if cand.get("extra", {}).get("thinking"):
        payload["thinking"] = {"type": cand["extra"]["thinking"]}
    t0 = time.time()
    r = httpx.post(f"{cand['base_url'].rstrip('/')}/chat/completions", json=payload,
                   headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                   timeout=timeout)
    dt = time.time() - t0
    r.raise_for_status()
    body = r.json()
    text = body["choices"][0]["message"]["content"]
    try:
        data = extract_json(text)
    except Exception:
        retry = dict(payload, temperature=0, response_format={"type": "json_object"})
        r = httpx.post(f"{cand['base_url'].rstrip('/')}/chat/completions", json=retry,
                       headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                       timeout=timeout)
        r.raise_for_status()
        body = r.json()
        text = body["choices"][0]["message"]["content"]
        data = extract_json(text)
    items = []
    for it in (data.get("items") or [])[:25]:
        n = str(it.get("name", "")).strip()
        if n:
            items.append({"name": n, "category": it.get("category"), "bbox": it.get("bbox"),
                          "grid": it.get("grid"),
                          "layer": it.get("layer"), "confidence": it.get("confidence")})
    usage = body.get("usage") or {}
    pin = int(usage.get("prompt_tokens") or 0)
    pout = int(usage.get("completion_tokens") or 0)
    cost = pin / 1e6 * float(cand.get("price_in", 0)) + pout / 1e6 * float(cand.get("price_out", 0))
    return items, {"sec": round(dt, 1), "prompt_tokens": pin, "completion_tokens": pout,
                   "cost": round(cost, 4), "text": text}


def evaluate(cand, prompt, frames, container, gt_items, n_frames, out_dir, bbox_mode='coord'):
    picked = pick(frames, n_frames)
    items, meta = call_model(cand, prompt, picked, container)
    if items is None:
        return {"id": cand["id"], "label": cand["label"], "status": "skipped", "note": meta["skipped"]}
    if bbox_mode == "grid":
        from app.recognition import grid_to_bbox
        bad_grid = 0
        for it in items:
            if it.get("bbox") is None:
                it["bbox"] = grid_to_bbox(it.get("grid"))
                if it["bbox"] is None:
                    bad_grid += 1
    else:
        bad_grid = 0
    matched, missing, extra = match(gt_items, items)
    strict_n = sum(1 for m in matched if m["score"] >= STRICT)
    box = bbox_checks(items, picked)
    row = {
        "id": cand["id"], "label": cand["label"], "status": "ok",
        "frames": len(picked), "pred_n": len(items), "gt_n": len(gt_items),
        "recall_loose": round(len(matched) / max(1, len(gt_items)), 3),
        "recall_strict": round(strict_n / max(1, len(gt_items)), 3),
        "precision_loose": round(len(matched) / max(1, len(items)), 3),
        "missing": missing, "extra": extra, "bad_grid": bad_grid,
        "matched": matched, "box": box,
        **{k: meta[k] for k in ("sec", "prompt_tokens", "completion_tokens", "cost")},
    }
    raw = out_dir / f"{datetime.now():%Y%m%d-%H%M%S}-{cand['id']}.json"
    raw.write_text(json.dumps({"row": row, "raw_text": meta["text"]}, ensure_ascii=False, indent=2), encoding="utf-8")
    return row


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--provider", action="append", default=[], help="候选 id，可重复；默认全部")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--gt", default=str(EVAL_DIR / "gt" / "ct_83fa953f.json"))
    ap.add_argument("--frames", type=int, default=8)
    ap.add_argument("--tag", default="")
    ap.add_argument("--repeat", type=int, default=1, help="同一模型重复跑几次（模型有随机性，单次没意义）")
    ap.add_argument("--bbox-mode", choices=["coord", "grid"], default="coord",
                    help="框协议：coord=让模型算坐标；grid=叠 4×4 格号让模型选格子")
    args = ap.parse_args()

    os.environ["NANA_BBOX_MODE"] = args.bbox_mode
    gt = json.loads(Path(args.gt).read_text(encoding="utf-8"))
    container = {"name": gt["name"], "type": gt["type"], "hint": gt.get("hint", "")}
    frame_dir = (EVAL_DIR / "gt" / gt["frame_dir"]).resolve()
    frames = sorted(frame_dir.glob("*.jpg"))
    if not frames:
        sys.exit(f"找不到帧：{frame_dir}")
    gt_items = gt["items"]
    prompt = load_prompt(args.bbox_mode)
    cands = json.loads((EVAL_DIR / "providers.json").read_text(encoding="utf-8"))["candidates"]
    if args.provider:
        cands = [c for c in cands if c["id"] in args.provider]
    runs = EVAL_DIR / "runs"
    runs.mkdir(exist_ok=True)

    rows = []
    for c in cands:
        got = []
        for k in range(max(1, args.repeat)):
            try:
                r = evaluate(c, prompt, frames, container, gt_items, args.frames, runs, args.bbox_mode)
            except Exception as exc:                  # noqa: BLE001
                r = {"id": c["id"], "label": c["label"], "status": "error", "note": str(exc)[:160]}
            got.append(r)
            print(f"  · {c['id']} #{k + 1} {r['status']}", flush=True)
        if all(g["status"] != "ok" for g in got):
            rows.append(got[0])
            continue
        ok = [g for g in got if g["status"] == "ok"]
        miss_all = set(ok[0]["missing"]).intersection(*[set(g["missing"]) for g in ok[1:]])
        miss_any = set().union(*[set(g["missing"]) for g in ok])
        rows.append({
            "id": c["id"], "label": c["label"], "status": "ok", "runs": len(ok),
            "frames": ok[0]["frames"],
            "pred_n": f"{min(g['pred_n'] for g in ok)}–{max(g['pred_n'] for g in ok)}",
            "gt_n": len(gt_items),
            "recall_loose": sum(g["recall_loose"] for g in ok) / len(ok),
            "recall_strict": sum(g["recall_strict"] for g in ok) / len(ok),
            "precision_loose": sum(g["precision_loose"] for g in ok) / len(ok),
            "missing": sorted(miss_all), "missing_any": sorted(miss_any - miss_all),
            "extra": sorted(set().union(*[set(g["extra"]) for g in ok])),
            "box": {k2: max(g["box"][k2] for g in ok) for k2 in ("boxes", "oob", "dup", "tiny", "huge")},
            "sec": round(sum(g["sec"] for g in ok) / len(ok), 1),
            "prompt_tokens": ok[0]["prompt_tokens"],
            "completion_tokens": ok[0]["completion_tokens"],
            "cost": round(sum(g["cost"] for g in ok) / len(ok), 4),
            "cost_total": round(sum(g["cost"] for g in ok), 4),
        })

    ok = [r for r in rows if r["status"] == "ok"]
    if not ok:
        print("\n没有任何候选跑通。先 export 至少一个 API Key，例如：")
        print("  export ZHIPU_API_KEY=xxx   # open.bigmodel.cn 控制台")
        print("  export DASHSCOPE_API_KEY=xxx  # bailian.console.aliyun.com")
        return

    # ---- 对照表 ----
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    md = [f"# 纳纳 · 视觉识别对照表 {stamp}（框协议 {args.bbox_mode}）",
          f"\n样本：`{gt['container_id']}` {gt['name']}（{gt['hint']}），共 {len(frames)} 帧，取 {args.frames} 帧；"
          f"标准答案 {len(gt_items)} 件。宽松命中阈值 {LOOSE}，严格 {STRICT}。\n",
          "| 模型 | 件数 | 召回(松) | 召回(严) | 精准 | 框 | 耗时 | tokens(入/出) | 花费 |",
          "| --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    for r in ok:
        b = r["box"]
        md.append(f"| {r['label']} | {r['pred_n']} | {r['recall_loose']:.0%} | {r['recall_strict']:.0%} | "
                  f"{r['precision_loose']:.0%} | {b['boxes']}框/{b['oob']}越界/{b['dup']}重/{b['tiny']}过小 | "
                  f"{r['sec']}s | {r['prompt_tokens']}/{r['completion_tokens']} | ¥{r['cost']:.4f} |")
    for r in ok:
        md.append(f"\n### {r['label']}（{r['id']}）")
        md.append(f"\n共跑 {r['runs']} 次，单次花费 ¥{r['cost']:.4f}，合计 ¥{r['cost_total']:.4f}")
        md.append(f"\n每次都漏 {len(r['missing'])}：{'、'.join(r['missing']) or '无'}")
        md.append(f"\n有时漏 {len(r['missing_any'])}：{'、'.join(r['missing_any']) or '无'}")
        md.append(f"\n多报 {len(r['extra'])}：{'、'.join(r['extra']) or '无'}")
        pairs_txt = "；".join("{}→{} ({})".format(m["gt"], m["pred"], m["score"]) for m in (r.get("matched") or [])[:8])
        md.append("\n命中质量：" + (pairs_txt or "无"))
    report = EVAL_DIR / "report.md"
    report.write_text("\n".join(md), encoding="utf-8")

    csv_path = runs / "metrics.csv"
    new = not csv_path.exists()
    with csv_path.open("a", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=["ts", "tag", "id", "frames", "pred_n", "gt_n", "recall_loose",
                                           "recall_strict", "precision_loose", "box_ok", "box_oob",
                                           "box_dup", "sec", "cost", "missing", "extra"])
        if new:
            w.writeheader()
        for r in ok:
            w.writerow({"ts": stamp, "tag": args.tag, "id": r["id"], "frames": r["frames"],
                        "pred_n": r["pred_n"], "gt_n": r["gt_n"], "recall_loose": r["recall_loose"],
                        "recall_strict": r["recall_strict"], "precision_loose": r["precision_loose"],
                        "box_ok": r["box"]["boxes"], "box_oob": r["box"]["oob"], "box_dup": r["box"]["dup"],
                        "sec": r["sec"], "cost": r["cost"],
                        "missing": "|".join(r["missing"]), "extra": "|".join(r["extra"])})
    print(f"\n报告：{report}\n累计数据：{csv_path}")


if __name__ == "__main__":
    main()
