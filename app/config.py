"""纳纳 v0.1 运行时配置。

所有路径都可以通过环境变量覆盖，测试与本地运行互不干扰。
"""
import os
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
ROOT_DIR = APP_DIR.parent

DATA_DIR = Path(os.environ.get("NANA_DATA_DIR", ROOT_DIR / "data")).expanduser()
STATIC_DIR = APP_DIR / "static"

DB_PATH = DATA_DIR / "nana.db"
MEDIA_DIR = DATA_DIR / "media"
EXPORT_DIR = DATA_DIR / "exports"
SCAN_DIR = MEDIA_DIR / "scans"
PHOTO_DIR = MEDIA_DIR / "photos"

TZ_OFFSET_HOURS = 8
# 固定的公网地址写在这里（或 .env 的 NANA_PUBLIC_BASE_URL）；
# 留空表示跟随请求 Host（手机经隧道访问时自动用公网域名）。
PUBLIC_BASE_URL = os.environ.get("NANA_PUBLIC_BASE_URL", "").rstrip("/")
# 启动时探测公网地址是否可达；测试里跳过，避免打 testserver。
SKIP_PUBLIC_PROBE = os.environ.get("NANA_SKIP_PUBLIC_PROBE", "").strip() == "1"
PUBLIC_PROBE_TIMEOUT = float(os.environ.get("NANA_PUBLIC_PROBE_TIMEOUT", "3"))
# 隧道脚本会把当前公网地址写进这个文件，服务优先用它拼链接
BASE_URL_FILE = DATA_DIR / "tunnel_url.txt"

# 视觉识别：demo / ark / openai / none
VISION_PROVIDER = os.environ.get("NANA_VISION_PROVIDER", "demo").lower()
VISION_MODEL = os.environ.get("NANA_VISION_MODEL", "doubao-seed-2-1-lite-260915")
VISION_BASE_URL = os.environ.get("NANA_VISION_BASE_URL", "https://ark.cn-beijing.volces.com/api/v3")
VISION_API_KEY = os.environ.get("ARK_API_KEY") or os.environ.get("NANA_VISION_API_KEY", "")
VISION_TIMEOUT = float(os.environ.get("NANA_VISION_TIMEOUT", "60"))
VISION_KEYFRAMES = int(os.environ.get("NANA_VISION_KEYFRAMES", "8"))
# Seed 2.x 支持深度思考；列清单不需要，关掉省钱省时（设为空则不发这个字段）
VISION_THINKING = os.environ.get("NANA_VISION_THINKING", "disabled")
# 框协议：coord=让模型算坐标；grid=画面叠 4×4 格号，让模型选格子
VISION_BBOX_MODE = os.environ.get("NANA_BBOX_MODE", "coord").lower()

# 每天视觉识别的预算（元），超过就告警；设为 0 表示不限
DAILY_BUDGET_CNY = float(os.environ.get("NANA_DAILY_BUDGET", "2.0"))

FRAME_FPS = float(os.environ.get("NANA_FRAME_FPS", "1"))
MAX_FRAMES = int(os.environ.get("NANA_MAX_FRAMES", "90"))
SCAN_SECONDS = 90

FFMPEG_BIN = os.environ.get("NANA_FFMPEG", "ffmpeg")

RAW_MEDIA_TTL_DAYS = 7
TICKET_TTL_HOURS = 24
EXPORT_TTL_HOURS = 24
