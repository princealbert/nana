from __future__ import annotations

import re
import uuid
from datetime import datetime, timedelta, timezone

TZ = timezone(timedelta(hours=8))


def now() -> datetime:
    return datetime.now(TZ).replace(microsecond=0)


def iso(dt: datetime | None = None) -> str:
    dt = dt or now()
    return dt.replace(microsecond=0).isoformat()


def parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ)
    return dt


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:8]}"


def normalize(text: str) -> str:
    """去掉标点、空白与常见问句外壳，用于名称匹配。"""
    if not text:
        return ""
    text = text.strip().lower()
    text = re.sub(r"[？?。！!，,、：:；;\"'（）()\[\]【】<>《》\s]+", "", text)
    for filler in ("帮我找一下", "帮我找", "我想找", "我的", "我那个", "放在哪里", "在哪里", "在哪儿", "放哪儿", "放哪了", "在哪", "哪里", "哪儿", "找一下", "请问", "一下"):
        text = text.replace(filler, "")
    return text


def bigrams(text: str) -> set[str]:
    text = normalize(text)
    if len(text) <= 1:
        return {text} if text else set()
    return {text[i:i + 2] for i in range(len(text) - 1)}


def jaccard(a: str, b: str) -> float:
    ba, bb = bigrams(a), bigrams(b)
    if not ba or not bb:
        return 0.0
    return len(ba & bb) / len(ba | bb)


def short(text: str, limit: int = 24) -> str:
    text = (text or "").replace("\n", " ").strip()
    return text[:limit]


def human_ago(dt: datetime | None) -> str:
    if not dt:
        return "无记录"
    delta = now() - dt
    minutes = int(delta.total_seconds() // 60)
    if minutes < 1:
        return "刚刚"
    if minutes < 60:
        return f"{minutes}分钟前"
    hours = minutes // 60
    if hours < 24:
        return f"{hours}小时前"
    days = hours // 24
    if days < 30:
        return f"{days}天前"
    return f"{days // 30}个月前"
