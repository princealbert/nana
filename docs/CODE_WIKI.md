# 纳纳（Nana）Code Wiki

> 版本：v0.2 Alpha · 本地可运行的家庭物品收纳索引系统。
> 本文档面向开发者：从整体架构到每个模块、每张表、每条接口，给出可对照源码的结构化说明。

---

## 1. 项目概述

纳纳回答的是「家里某样东西最后放在哪」这一件事，核心闭环只有四步：

1. **建档**：选一格 → 手机录 90 秒 → 视觉模型列候选 → 逐件点「对」落库。
2. **查询**：问一句「护照在哪」，返回最后已知位置 + 三档可信度 + 上次确认依据 + 三步路径。
3. **回填**：找到那一刻点「我看到了」/「不在了」/「它现在在别处」，写一条事件。
4. **导出**：十秒拿到一份能自己打开的档案 zip（md + json + photos + wiki 兼容目录）。

产品铁律（直接落到代码里）：

- **物品不持有位置字段**：`items` 表没有 `container`/`layer` 列，当前位置永远由最新事件推导。
- **事件只追加**：不修改、不删除历史；取走写「取出」，改判写「移动」，重拍没看到的写「归档」。
- **给最后已知，不给当前位置**：不做实时定位、不做定期扫场。
- **不写脏数据**：识别失败 / 画面过暗 / 解析不出容器，一律降级到手动录入，自由文本不直接落库。
- **一户一档、一户一人**：所有写操作递增 `households.version`；MCP token 绑家庭，工具参数不收 `household_id`。

对外暴露三类入口：本机浏览器的 H5 页面（`/`、`/collect/{token}`、`/archive` 等）、REST API（`/api/*`）、以及给宿主（豆包等）调用的 MCP Streamable HTTP 端点（`/mcp`）。

---

## 2. 技术栈与依赖

| 类别 | 选型 | 说明 |
|---|---|---|
| 语言 | Python 3.12 | 独立 conda 环境 `nana`，不复用 Agent runtime |
| Web 框架 | FastAPI `>=0.110,<1.0` + uvicorn[standard] | ASGI，单文件入口 `app.api:app` |
| 数据库 | SQLite（WAL 模式） | 单文件 `data/nana.db`，无外部依赖 |
| 图像处理 | Pillow `>=10.0` | 抽帧缩略图、清单图生成、照片裁切 |
| 视频处理 | ffmpeg（系统二进制） | 分片合并、1fps 抽帧、缩放 |
| HTTP 客户端 | httpx `>=0.27` | 调用方舟 / OpenAI 兼容视觉接口 |
| 表单上传 | python-multipart `>=0.0.9` | 视频分片上传 |
| 测试 | pytest `>=8.0` + FastAPI TestClient | 29 条验收用例全过 |
| 前端 | 原生 HTML/CSS/JS | **无构建步骤**，6 个静态页面 + 共用 `nana.css` |
| 隧道 | cloudflared | 把本机 8787 映射成公网 HTTPS，手机才能用摄像头 |
| 视觉模型 | 火山方舟 `doubao-seed-2-1-lite` | OpenAI 兼容接口；可切换 demo/openai/host |

完整依赖见 [requirements.txt](../requirements.txt)。

---

## 3. 整体架构

### 3.1 分层

```
┌─────────────────────────────────────────────────────────────┐
│  接入层                                                      │
│  H5 静态页(home/collect/archive/container/host/usage)        │
│  REST API /api/*   ·   MCP Streamable HTTP /mcp              │
├─────────────────────────────────────────────────────────────┤
│  协议适配层  api.py  ·  mcp_server.py  ·  mcp_auth.py        │
├─────────────────────────────────────────────────────────────┤
│  业务服务层                                                  │
│  scan_service（建档流水线）  recognition（视觉识别）          │
│  retrieval（查询/回填）      exporter（导出）                 │
│  metrics（指标）  usage（用量记账）  observability（埋点）    │
├─────────────────────────────────────────────────────────────┤
│  领域层  archive.py（户/房间/容器/物品/事件 + 位置推导）      │
├─────────────────────────────────────────────────────────────┤
│  基础设施  db.py（SQLite/schema/迁移）  config.py  util.py   │
└─────────────────────────────────────────────────────────────┘
```

`api.py` 是唯一的依赖中枢：它 import 所有业务模块，把 HTTP 请求分发下去；模块之间**不互相通过 api 调用**，而是直接 import（如 `scan_service` import `archive`、`recognition`、`usage`、`retrieval.log_metric`）。

### 3.2 核心数据流（建档 → 查询 → 回填 → 导出）

```
手机 H5 collect.html
   │  录制 90s，MediaRecorder 分片，每 5s IndexedDB + /heartbeat
   ▼
POST /api/scans/{id}/chunks   ──► scan_service.add_chunk  ──► data/media/scans/{id}/chunks/
   │
POST /api/scans/{id}/finish   ──► scan_service.finish_scan → run_processing（后台线程）
   │                                                  │
   │                                                  ▼
   │                          recognition.merge_chunks → extract_frames(ffmpeg) → detect
   │                                                  │  (demo|ark|openai|host)
   │                                                  ▼
   │                          scans.candidates（JSON） + data/media/scans/{id}/frames/
   │
前端轮询 GET /api/scans/{id}  ──► 拿到候选流，逐件确认
   │
POST /api/scans/{id}/confirm  ──► scan_service.confirm_scan
   │                              ├─ 新格：_write_candidate → archive.upsert_item + add_event
   │                              └─ 重扫：写 pending_changes，等用户 apply 后归档旧结果
   ▼
archive 表：items / events / containers / rooms

POST /api/query  ──► retrieval.query
   │  对所有物品 score_item（归一化 + Jaccard + 别名 + 品类）
   │  命中 → archive.card（位置 + 置信度 + 路径 + 动作）
   │  冲突 / 澄清 / 已移除 / 已归档 / 未命中 各有分支
   ▼
POST /api/fill   ──► retrieval.fill → archive.add_event（确认/移动/移除）

POST /api/exports(/jobs) ──► exporter.export_archive
   │  生成 nana.md / nana.json / photos/ / wiki/ → 打 zip → data/exports/{id}.zip
   ▼
GET /d/{export_id}  ──► FileResponse 下载（24h 有效）
```

### 3.3 模块依赖关系

```
api.py ──► archive, config, db, exporter, mcp_auth, mcp_server,
           metrics, observability, recognition, scan_service, retrieval, usage

mcp_server.py ──► archive, config, exporter, retrieval, scan_service
scan_service.py ──► archive, config, db, recognition, usage, retrieval(log_metric)
retrieval.py  ──► archive, util
recognition.py ──► config, db, archive(延迟 import)
exporter.py   ──► archive, config, db, retrieval(log_metric)
metrics.py    ──► archive, db, util
usage.py      ──► config, util
observability.py ──► util
mcp_auth.py   ──► util
db.py         ──► config
archive.py    ──► util
config.py     ──► (仅标准库)
util.py       ──► (仅标准库)
```

注意几处**延迟 import**（避免循环依赖）：
- `recognition.archive_container` 内部 `from . import archive`。
- `scan_service.create_scan / confirm_scan / manual_entry / apply_pending` 内部 `from .retrieval import log_metric`。
- `exporter.export_archive / delete_archive` 内部 `from .retrieval import log_metric`。
- `archive.find_container_by_name` 内部 `from .util import normalize`。

---

## 4. 目录结构

```
nana/
├── app/                          # 后端包
│   ├── __init__.py               # 空
│   ├── api.py                    # HTTP + MCP 入口（全部路由）
│   ├── archive.py                # 领域层：户/房间/容器/物品/事件 + 位置推导
│   ├── scan_service.py           # 建档流水线：采集/分片/识别/确认/重扫/手动
│   ├── recognition.py            # 抽帧 + 视觉模型适配(demo/ark/openai/host) + 清单图
│   ├── retrieval.py              # 查询打分 + 冲突/澄清 + 回填解析
│   ├── exporter.py               # md/json/photos/wiki 导出 + 异步任务 + 删档
│   ├── metrics.py                # PRD 第 9 节六个指标
│   ├── usage.py                  # 视觉用量记账、成本折算、预算告警、CSV
│   ├── observability.py          # 十事件埋点（白名单、丢原文）
│   ├── mcp_server.py             # MCP 协议适配 + 五工具编排
│   ├── mcp_auth.py               # MCP token 签发/校验/吊销（sha256 存库）
│   ├── db.py                     # SQLite schema、原地迁移、连接上下文
│   ├── config.py                 # 运行时配置（环境变量）
│   ├── util.py                   # 时区/ID/归一化/Jaccard/human_ago
│   └── static/                   # 前端（无构建）
│       ├── home.html             # 首页：建档入口 + 最近格子 + 统计
│       ├── collect.html          # 采集页：录制/分片/候选确认/手动补录/续拍
│       ├── archive.html          # 档案页：搜索/列表/照片放大/导出/编辑
│       ├── container.html        # 格子详情页：改名称/房间/类型/备注 + 重扫
│       ├── host.html             # 宿主对话卡预览页
│       ├── usage.html            # 用量看板页
│       ├── nana.css              # 纸签风格共用样式
│       └── brand/                # 品牌门面图（mcp-collect-card.jpg 等）
├── skill/
│   ├── SKILL.md                  # 豆包 Skill 行为说明
│   └── scripts/nana_cli.py       # 十命令 CLI（stdlib only）
├── scripts/
│   ├── run.sh                    # 启动 uvicorn
│   ├── restart.sh                # 优雅重启（SIGTERM 等请求收尾）
│   ├── tunnel.sh                 # cloudflared HTTPS 隧道
│   ├── mcp_token.py              # MCP token 管理
│   ├── check_vision.py           # 真实视觉调用冒烟 + 成本打印
│   └── import_wiki.py            # 导入旧 home_storage_wiki
├── tests/
│   ├── conftest.py               # 临时 DATA_DIR、demo 视觉、同步识别、ffmpeg 测试视频
│   ├── test_acceptance.py        # A1–A19 + R9 + 指标/置信度（主验收）
│   ├── test_host_channel.py      # 宿主视觉通道端到端
│   └── test_usage.py             # 用量计价/汇总/预算/CSV
├── docs/
│   ├── mcp.md                    # MCP 接入说明
│   └── alpha-verification.md     # Alpha 验收记录
├── data/                         # 运行时数据（已 gitignore）
│   ├── nana.db                   # SQLite
│   ├── media/scans/{id}/         # 原始视频分片、抽帧、候选缩略图、清单图
│   ├── media/photos/             # 每件一张缩略图 {item_id}.jpg
│   ├── exports/                  # 导出 zip
│   ├── tunnel_url.txt            # 当前公网隧道地址
│   └── mcp_token.txt             # 当前 MCP token（权限 600）
├── .env / .env.example           # 视觉模型配置
├── requirements.txt
└── README.md
```

---

## 5. 后端模块详解

### 5.1 `config.py` — 运行时配置

全部路径与开关都可通过环境变量覆盖，测试与本地运行互不干扰。

| 配置项 | 环境变量 | 默认 | 说明 |
|---|---|---|---|
| `DATA_DIR` | `NANA_DATA_DIR` | `ROOT/data` | 数据根目录 |
| `DB_PATH` | — | `DATA_DIR/nana.db` | SQLite 文件 |
| `MEDIA_DIR` / `SCAN_DIR` / `PHOTO_DIR` / `EXPORT_DIR` | — | `data/media` 等 | 各素材目录 |
| `PUBLIC_BASE_URL` | `NANA_PUBLIC_BASE_URL` | 空 | 留空则跟随请求 Host（隧道自动适配） |
| `BASE_URL_FILE` | — | `data/tunnel_url.txt` | 隧道脚本写入，服务优先用它拼链接 |
| `VISION_PROVIDER` | `NANA_VISION_PROVIDER` | `demo` | `demo`/`ark`/`openai`/`host`/`none` |
| `VISION_MODEL` | `NANA_VISION_MODEL` | `doubao-seed-2-1-lite-260915` | 视觉模型 |
| `VISION_BASE_URL` | `NANA_VISION_BASE_URL` | `https://ark.cn-beijing.volces.com/api/v3` | |
| `VISION_API_KEY` | `ARK_API_KEY` 或 `NANA_VISION_API_KEY` | 空 | |
| `VISION_KEYFRAMES` | `NANA_VISION_KEYFRAMES` | `8` | 每格送模型的关键帧数 |
| `VISION_THINKING` | `NANA_VISION_THINKING` | `disabled` | 关掉深度思考省钱 |
| `VISION_TIMEOUT` | `NANA_VISION_TIMEOUT` | `60` | 秒 |
| `DAILY_BUDGET_CNY` | `NANA_DAILY_BUDGET` | `2.0` | 每日视觉预算（元），0 不限 |
| `FRAME_FPS` / `MAX_FRAMES` | `NANA_FRAME_FPS` / `NANA_MAX_FRAMES` | `1` / `90` | ffmpeg 抽帧参数 |
| `SCAN_SECONDS` | — | `90` | 录制时长（秒） |
| `FFMPEG_BIN` | `NANA_FFMPEG` | `ffmpeg` | ffmpeg 路径 |
| `RAW_MEDIA_TTL_DAYS` | — | `7` | 原始视频保留天数 |
| `TICKET_TTL_HOURS` | — | `24` | 采集链接 / scan token 有效期 |
| `EXPORT_TTL_HOURS` | — | `24` | 导出包下载有效期 |

### 5.2 `db.py` — 数据库

- `connect()` → 打开 SQLite，设 `row_factory=Row`，开 `journal_mode=WAL`、`foreign_keys=ON`，`timeout=30`。
- `init_db()` → 建目录（`DATA/MEDIA/SCAN/PHOTO/EXPORT`）→ `executescript(SCHEMA)` → `_migrate(conn)`。
- `_migrate(conn)` → **原地升级旧库**：只加列/加表，不重建不清数据。当前迁移项：`scans.capture_state`、`scans.replace_mode`、`scans.error_code`、`items.edit_version`、`containers.archived_at`。
- `get_conn()` → 上下文管理器：yield 连接，正常退出 `commit()`，异常 `rollback()`，最终 `close()`。**所有写操作都走这个上下文**，保证事务一致。

SCHEMA 定义了 13 张表，详见第 6 节。

### 5.3 `util.py` — 通用工具

| 函数 | 签名 | 说明 |
|---|---|---|
| `now()` | `→ datetime` | 东八区当前时间，微秒归零 |
| `iso(dt=None)` | `→ str` | ISO 格式字符串 |
| `parse_dt(value)` | `→ datetime\|None` | 解析 ISO，无时区则补东八区 |
| `new_id(prefix)` | `→ str` | `{prefix}_{uuid4.hex[:8]}`，如 `it_ab12cd34` |
| `normalize(text)` | `→ str` | 去标点/空白/常见问句外壳（「帮我找」「在哪里」等），小写 |
| `bigrams(text)` | `→ set[str]` | 二元字符集合（用于相似度） |
| `jaccard(a, b)` | `→ float` | 二元组 Jaccard 相似度 |
| `short(text, limit=24)` | `→ str` | 截断到 N 字 |
| `human_ago(dt)` | `→ str` | 「刚刚 / N分钟前 / N小时前 / N天前 / N个月前」 |

### 5.4 `archive.py` — 领域层（核心）

档案领域的唯一真相源。关键约束：**物品不持有位置，位置由最新事件推导**。

#### 常量

- `ROOM_PRESETS`：默认六房间（客厅/卧室/厨房/书房/卫生间/储物间），`ensure_household` 时自动建。
- `CONTAINER_TYPES = ["柜","抽屉","箱","架","挂钩","台面","缝隙"]`。
- `GRID_PRESETS`：六类常见格预设（入户柜/厨房吊柜/…），采集页选格用。
- `EVENT_TYPES = ["看到","放入","移动","取出","移除","推断","确认","手动新增","归档"]`。
- `SOURCE_BASE`：各来源基础置信度 — `user 0.95 / scan 0.80 / inference 0.50 / import 0.60 / manual 0.95 / host 0.85`。
- `SOURCE_LABEL`：来源中文标签（「你确认的」「扫描识别」…）。
- `REMOVED_TYPES = ("取出","移除")`；`ARCHIVED_STATE = "已归档"`。

#### 置信度规则

- `band(score)` → `≥0.9 确认 / ≥0.6 较可信 / <0.6 推测`。
- `decayed_confidence(base, at)` → 超过 90 天无新事件，每 30 天 `-0.1`，最低 0。

#### 家庭 / 房间 / 容器

| 函数 | 说明 |
|---|---|
| `ensure_household(conn, name="我的家", hid="hh_default")` | 不存在则建户 + 六默认房间；返回户 dict |
| `get_household(conn, hid)` | 取户，不存在则 `ensure_household` |
| `touch(conn, hid)` | `households.version += 1`，所有写操作调用 |
| `resolve_room(conn, hid, name, create=True)` | 按名找房（精确 → 包含 → 新建） |
| `create_container(conn, hid, name, ctype, room, hint, capacity)` | 同名未归档则复用（`created:False`），否则新建 |
| `update_container(conn, hid, cid, name, ctype, room, hint)` | 改格名/房间/类型/备注；名校验（≤20字、不重名） |
| `delete_container(conn, hid, cid)` | 删整格：格内物品逐条写「归档」事件，容器设 `archived_at`，**照片和事件保留** |
| `container_view(conn, cid)` | 容器 + 房间名/楼层 join 视图 |
| `list_containers(conn, hid, room=None)` | 未归档容器，按 `last_scan_at` 倒序 |
| `find_container_by_name(conn, hid, name)` | 回填时列候选容器（精确 1.0 / 包含 0.8 / 房间命中 0.4） |

#### 物品 / 事件

| 函数 | 说明 |
|---|---|
| `upsert_item(conn, hid, name, aliases, category, photo)` | 同名合并别名；新建默认 `state='在档'`、`category='杂物'` |
| `get_item` / `list_items` | 取物品 / 列户内全部物品 |
| `add_event(conn, hid, item_id, etype, container_id, layer, source, confidence, note, at)` | **追加事件**的唯一入口；按类型改物品状态：取出/移除→`已移除`，归档→`已归档`，置信度<0.6→`待确认`，否则→`在档` |
| `latest_event(conn, item_id, etype_exclude=REMOVED+归档)` | 最新一条有效事件（排除移除/归档） |
| `last_removal` / `last_archived` / `recent_events(days=7)` | 历史查询 |
| `edit_item(conn, hid, item_id, name, container_id, layer, state, source)` | 改名（≤12字，旧名进别名，`edit_version++`）/ 换层 / 标记移除；每次编辑追加一条人工事件 |
| `snapshot(conn, item)` | 物品查询视图：位置 + 置信度 + 上次确认 + 三步路径 + 状态 |
| `card(conn, item, alternatives)` | 查询结果卡（含 `actions`：我看到了 / 不在了） |
| `container_items(conn, cid)` | 格内当前物品：由每件最新事件推导，归档/移除/待确认不进 |
| `recent_containers(conn, hid, exclude_id, limit=3)` | 回填「不在了」时给三个最近容器 |

#### 冲突检测

`detect_conflict(conn, item_id, days=7)`：同一物品 7 天内 ≥2 个不同容器、置信度差 `<0.2` 的事件 → 返回 `{primary, secondary}`。用户回答后写一条带「冲突确认」备注的事件，之后矛盾不再重复打扰；**旧事件保留**。

#### 位置视图

- `location_of_event(conn, event)` → `{room, container, container_id, container_type, hint, layer}`。
- `location_text(loc)` → `房间 > 容器 > 第N层`。
- `path_steps(loc)` → 三步路径 `["进卧室", "找到衣柜（玄关处）", "看第2层"]`。

### 5.5 `scan_service.py` — 建档流水线

整个「扫一格」的状态机与编排都在这里。

#### scan 状态机

```
created ──(上传分片)──► uploading ──(finish)──► processing
   │                                              │
   │                                ┌─────────────┼──────────────┐
   │                                ▼             ▼              ▼
   │                            awaiting_host  ready          failed/empty
   │                                │             │
   │                          (host 回写候选)      ├─ 新格 confirm ──► confirmed
   │                                │             └─ 重扫 confirm ──► pending_change ──apply──► confirmed
   │                                ▼
   └─ retake/reset ──► created（清掉本次，旧档案不动）
```

#### 关键函数

| 函数 | 说明 |
|---|---|
| `create_scan(conn, hid, room, container_name, container_type, hint, container_id, base)` | 建/取容器 → 判断 `staged`（有物品则 `rescan` 否则 `new`）→ 建 scan 记录（24h token）→ 写 `scan_started` 指标 → 返回 `scan_payload` |
| `create_collect_link(conn, hid, base)` | 生成不绑定格子的通用采集链接（24h） |
| `resolve_collect(conn, token)` | token 解析：优先匹配 scan，再匹配 collect_link；过期抛 `ValueError` |
| `claim_collect(conn, token, ...)` | 通用链接选格后转成正式 scan |
| `add_chunk(conn, scan_id, part, upload_path, size)` | 分片落盘 `chunks/part_NNNN.webm`，`ON CONFLICT` 更新；触发 heartbeat；磁盘 <50MB 时 api 层拒 507 |
| `heartbeat(conn, scan_id, seconds, parts, state)` | 每 5 秒写 `capture_state`（只存元数据，不存画面） |
| `chunk_list(conn, scan_id)` | 列分片 |
| `finish_scan(conn, scan_id)` | 无分片 → `failed/no_chunks`；否则置 `processing`，api 层调 `run_processing` |
| `run_processing(scan_id)` | `NANA_SYNC_RECOGNITION=1` 同步（测试用），否则守护线程异步跑 `process_scan` |
| `process_scan(scan_id)` | 识别流水线：merge_chunks → extract_frames →（host 模式置 `awaiting_host` 返回）→ `recognition.detect` → 记 usage → 有候选置 `ready`，无候选置 `empty/low_confidence`，异常置 `failed/recognize_failed`。**任何失败都降级到手动，不写脏数据** |
| `confirm_scan(conn, scan_id, decisions, all_ok)` | 逐件确认：新格直接 `_write_candidate` 落库 + 生成清单图；重扫写 `pending_changes` 等用户 apply |
| `apply_pending(conn, pending_id)` | 应用待确认变更：新结果落库，没看到的旧结果写「归档」（`replace=True` 时） |
| `manual_entry(conn, scan_id, items, note)` | 手动记五件：一屏≤5件，名称必填≤12字，每件可带 dataURL 照片（≤6MB） |
| `retake_scan` / `reset_scan` | 重拍：清本次分片/帧/候选/清单，状态回 `created`，旧档案不动 |
| `scan_frames(conn, scan_id)` | 宿主视觉模式：返回抽好的帧路径 + URL 给 Agent |
| `apply_host_candidates(conn, scan_id, items)` | 宿主模型看完帧后回写候选，走同一套确认/差异流程 |
| `scan_payload(scan, container, base)` | 统一把 scan 组装成前端/MCP 需要的结构（candidates 带 thumb_url/frame_url） |
| `public_media(path)` | 把磁盘绝对路径转成 `/media/...` URL（必须在 MEDIA_DIR 内） |
| `build_suggestions(items)` | 生成收纳建议（超 25 件分层、单层满 8 件分区等，最多 3 条） |
| `cleanup_expired()` | 启动时调用：原始视频超 7 天删目录、导出包超 24h 删 |
| `_write_candidate(conn, scan, cand, name, source)` | 候选落库：upsert_item + 保存照片缩略图 + add_event（手动/确认） |
| `_diff(conn, container_id, candidates)` | 重扫差异：`added`（新看到）+ `missing`（旧记录这次没看到） |
| `_data_url_to_file(data_url, target)` | base64 照片解码落盘，校验格式与 ≤6MB |

### 5.6 `recognition.py` — 视觉识别

不自研模型，只做适配与图像处理。

| 函数 / 常量 | 说明 |
|---|---|
| `DEMO_CATALOG` | 七类格的演示候选清单（无 API Key 时跑通用） |
| `merge_chunks(paths, out_dir)` | 二进制拼接分片为 `raw.webm`/`raw.mp4` |
| `extract_frames(video, out_dir, fps, max_frames)` | ffmpeg 1fps 抽帧，缩放宽≤1280，`frame_NNN.jpg`；失败返回 `[]` |
| `normalize_bbox(bbox, size)` | 把模型框统一成 0–1 归一化坐标；像素坐标自动换算；过小框返回 None |
| `_thumb(frame, out_path, bbox, normalized)` | 按 bbox 裁切生成候选缩略图（480px），无框用整帧 |
| `detect_demo(frames, container, out_dir)` | demo 模式：从 `DEMO_CATALOG` 取候选，置信度用 md5 确定性散布 0.70–0.86，标 `demo:true` |
| `SYSTEM_PROMPT` | 给视觉模型的系统提示：只报看得到的、严格 JSON、layer 1/2/3、bbox 0–1 坐标、最多 25 件 |
| `_pick_frames(frames, count)` | 均匀抽取 N 帧（≤总数则全取） |
| `_extract_json(text)` | 容错解析模型返回的 JSON（去 ```json 包裹、取最外层花括号） |
| `detect_vision(frames, container, out_dir)` | 调方舟/OpenAI 兼容 `/chat/completions`：多模态（文本 + 图）；JSON 解析失败自动用 `response_format=json_object` 重试；返回 `(candidates, {usage, frames, request_id})` |
| `detect(frames, container, out_dir)` | 按 `VISION_PROVIDER` 分支：demo→`detect_demo`；ark/openai→`detect_vision`；其他→空（走手动） |
| `make_checklist_image(conn, scan, items, suggestions, out_path)` | 生成 1080×1350 清单图（PIL 手绘，含房间·格名、物品分层列表、收纳建议、品牌脚）；字体优先 PingFang/Hiragino |
| `archive_container(conn, cid)` | 延迟 import archive 取容器视图 |

### 5.7 `retrieval.py` — 查询与回填

#### 查询匹配

`score_item(q, item)` 是匹配核心，分数层级：

| 条件 | 分数 |
|---|---|
| `q == 物品名`（归一化后） | 1.0 |
| `q` 命中别名精确 | 0.97 |
| 物品名包含 / 被包含 | 0.90 |
| 别名包含 | 0.85 |
| 品类命中 | 0.70 |
| Jaccard ≥ 0.34 | `0.45 + 0.5*j` |
| 其他 | 0（不命中） |

排序键：`(匹配分, 有效置信度, 事件时间)` 倒序。

#### `query(conn, hid, text)` 状态分支

返回 `status` 决定前端/MCP 行为：

- `found`：命中，返回 `card`（位置 + 置信度 + 路径 + 动作 + 相近 3 条）+ `speech`。
- `conflict`：7 天内两处置信度接近，返回两处 `options` 让用户选。
- `clarify`：匹配分 <0.6 且与第二名差 <0.06，给最多 3 个相近物品选。
- `removed`：物品标记「已移除」，明确说没有位置，给「重新记一次」。
- `archived`：被重拍归档的旧记录，提示重扫。
- `container`：没命中物品但命中了容器名，列该格物品。
- `not_found`：都不命中 → `_fallback_location_or_missing`：先看是不是问容器/房间，否则明确说「没有记录」，**绝不猜测**，给「现在记一次」入口。

#### 回填

- `parse_layer(text)`：解析「第N层 / 上层 / 中层 / 下层」（支持中文数字）。
- `parse_location(conn, hid, text)`：从自由文本解析房间 + 容器；解析不出唯一容器时返回 `need_container` + 最近 3 候选，**不落库**。
- `fill(conn, hid, item_id, text, container_id, layer, action)`：
  - `not_there` → 写「移除」事件 + 返回 3 个最近容器供点选。
  - `seen` 无位置 → `need_container`；有位置 → 写「确认」事件。
  - `moved` 或带位置 → 解析出唯一容器才写「移动」（同位置写「确认」），带「冲突确认」备注。
- `log_metric(conn, name, hid, payload)`：写 `metrics` 表（query/fill 等指标原始数据）。
- `speech_for(card)`：生成口播文案。

### 5.8 `exporter.py` — 导出

| 函数 | 说明 |
|---|---|
| `export_archive(conn, hid, base, progress)` | 同步打包：写 `nana.json`（户/容器/物品/全量事件）→ `nana.md`（按房间/容器分节表格）→ `wiki/` 兼容目录（rooms/containers/items 的 frontmatter md）→ 复制每件照片 → 打 zip 到 `data/exports/{eid}.zip` → 写 `exports` 表（24h 过期）→ 写 `export` 指标 |
| `create_job` / `start_job` / `run_job` / `get_job` | 异步导出任务：`export_jobs` 表带 `done/total` 进度，守护线程打包，前端轮询显示「正在打包 87/200」 |
| `get_export(conn, eid)` | 取导出包记录 |
| `delete_archive(conn, hid)` | 删云端档案：清 events/items/containers/rooms + 删照片 + 清扫描目录，递增 version；本地导出包不删 |
| `_json_archive` / `_md` / `_wiki_files` | 三种格式的内容生成器 |
| `_slug(name)` / `ROOM_SLUG` | wiki 文件名英文 slug 映射 |

zip 结构：`nana.md`、`nana.json`、`photos/{item_id}.jpg`、`wiki/rooms/*.md`、`wiki/containers/*.md`、`wiki/items/*.md`。

### 5.9 `metrics.py` — 六个指标

`summary(conn, hid)` 按 PRD 第 9 节计算：

| 指标 | 口径 | 目标 |
|---|---|---|
| `single_grid_completion` | 已确认落库的格 / 已开始的格 | 0.70 |
| `second_grid_rate` | 完成首格后 7 天内再扫一格的户占比 | 0.50 |
| `query_hit_rate` | 返回 found/conflict/container/removed 的查询占比（代理口径） | 0.60 |
| `fill_rate` | 每 10 次查询产生的新事件数 | 3.0 |
| `export_rate` | 建档用户中导出过的比例 | 0.40 |
| `revisit_30d` | 首格 30 天后仍有查询的户数（观察值） | 无目标 |

原始数据来自 `metrics` 表（`retrieval.log_metric` / `scan_service` / `exporter` 写入），附带 `counts` 汇总。

### 5.10 `usage.py` — 视觉用量记账

| 函数 | 说明 |
|---|---|
| `price_of(model)` | 按模型前缀取价（元/百万 tokens），未知走默认 `(0.8, 2.7)` |
| `cost_of(model, in, out)` | 折算成本 |
| `record(conn, ...)` | 每次识别写一条 `usage_log`（tokens/帧数/耗时/成本/request_id） |
| `summary(conn, days, household_id)` | 按天/模型汇总：总调用、总成本、今日预算（80% 黄、超了红）、`by_day`、`by_model`、最近 20 条 |
| `csv_bytes(conn, days)` | 导出带 BOM 的 CSV（Excel 兼容） |
| `prune(conn, days=365)` | 清理 1 年前的用量记录 |

价格表（元/百万 tokens）：`2-1-lite (0.8/2.7)`、`2-0-lite (0.6/3.6)`、`2-0-mini (0.2/2.0)`、`2-1-pro (6.0/30.0)`。

### 5.11 `observability.py` — 十事件埋点

`EVENT_NAMES` 白名单 12 个事件：`screen_open / grid_select / record_start / record_end / recognize_result / confirm_finish / manual_add / query_answer / backfill_click / export_job / error_shown / session_end`。

`PAYLOAD_KEYS` 白名单只允许 `screen/grid_id/container_id/scan_id/duration_ms/error_code/count/status/action/item_id/source/progress/total/parts/seconds/mode/export_id/session_id/app_version` —— **`text`/`image`/`photo`/`query` 等原文一律丢弃**，字符串截断 160 字。

- `record_events(conn, events, hid)`：批量入库，单次最多 50 条；非白名单跳过计数。
- `summary(conn, day)`：当日事件计数、错误码分布、会话数、隐私声明。
- `ERROR_CODES`：`camera_permission / microphone_permission / offline / recognize_failed / low_confidence / host_return_failed / storage_full / quota_full / no_chunks / upload_failed / export_failed`。

### 5.12 `mcp_server.py` — MCP 协议适配

Streamable HTTP 薄壳，只做协议适配与工具编排，档案读写走现有服务。

- `SUPPORTED_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18")`，默认 `2025-03-26`。
- `INSTRUCTIONS`：给宿主的工具调度说明（何时调哪个工具、负向边界）。
- `TOOLS`：五个工具的 JSON Schema（`nana_start / nana_collect / nana_search_archive / nana_backfill / nana_export_archive`），描述按触发语写并明确排除误触发场景。
- `initialize(params)` → 返回协议版本、能力、`serverInfo`、`instructions`。
- `call_tool(conn, name, args, household_id, base_url)` → 分发到 `_start / _collect / _search / _backfill / _export`。
- `_text_result / _tool_error`：统一 MCP 结果格式（`content` text + 可选 image block + `structuredContent` + `isError`）。
- 空档案 / 首次采集会附带 `app/static/brand/mcp-collect-card.jpg` 的 image block；文件缺失静默降级纯文本。
- `_search` 特殊处理：0 件 → `empty_archive`；命中 `ARCHIVE_META_WORDS`（「有没有建档」等）→ `has_archive`；未命中 → `not_found` 附补建链接。

### 5.13 `mcp_auth.py` — MCP 鉴权

一户一 token，库里只存 sha256，原文只签发一次。

| 函数 | 说明 |
|---|---|
| `issue_token(conn, household_id, label)` | 生成 `nana_mcp_<token_urlsafe(24)>`，存 `token_hash` + `prefix`(前16)，返回原文 |
| `resolve_token(conn, raw)` | 去 `Bearer ` 前缀 → sha256 查 `active=1` → 更新 `last_used_at` → 返回 token dict（含 `household_id`）；无则 None |
| `list_tokens(conn, household_id)` | 列 token（不含原文） |
| `revoke_token(conn, token_id)` | 置 `active=0` |

### 5.14 `api.py` — HTTP 入口

FastAPI 应用 `app = FastAPI(title="纳纳 Nana v0.2 Alpha", version="0.2.0", lifespan=lifespan)`。

`lifespan`：`db.init_db()` → `archive.ensure_household()` → `scan_service.cleanup_expired()`（吞异常不阻塞启动）。

CORS 全开（`*`）。挂载 `/static`。`_base(request)` 拼公网链接优先级：`PUBLIC_BASE_URL` > `tunnel_url.txt` > 请求 Host（智能判断本地 http / 公网 https）。

完整路由见第 8 节。

---

## 6. 数据模型

13 张表（SCHEMA 在 `db.py`），全部用文本 ID（`new_id` 生成），时间存 ISO 字符串。

| 表 | 关键字段 | 用途 |
|---|---|---|
| `households` | `id, name, version, updated_at` | 家庭；写操作递增 version |
| `rooms` | `id, household_id, name, floor, created_at` | 房间 |
| `containers` | `id, household_id, room_id, name, type, hint, parent_id, capacity, last_scan_at, created_at, archived_at` | 格子（容器）；`archived_at` 软删 |
| `items` | `id, household_id, name, aliases(JSON), category, state, photo, created_at, edit_version` | 物品；**无位置字段**；`state` 在档/已移除/已归档/待确认 |
| `events` | `id, household_id, item_id, type, container_id, layer, at, source, confidence, note` | 位置事件（只追加）；索引 `(item_id, at)` |
| `scans` | `id, household_id, container_id, token, created_at, expires_at, status, staged, candidates(JSON), diff, confirmed_at, frame_dir, checklist, message, capture_state, replace_mode, error_code` | 采集会话 |
| `chunks` | `id(自增), scan_id, part, path, bytes, at` | 视频分片；唯一索引 `(scan_id, part)` |
| `pending_changes` | `id, scan_id, container_id, payload(JSON), status, created_at` | 重扫待确认变更 |
| `collect_links` | `token(PK), household_id, scan_id, created_at, expires_at` | 通用采集链接 |
| `exports` | `id, household_id, path, created_at, expires_at` | 导出包记录 |
| `usage_log` | `id(自增), at, household_id, scan_id, provider, model, input_tokens, output_tokens, image_count, latency_ms, cost_cny, request_id, note` | 视觉用量；索引 `at` |
| `metrics` | `id(自增), household_id, name, payload(JSON), at` | 指标原始事件 |
| `app_events` | `id(自增), household_id, session_id, name, scan_id, container_id, duration_ms, error_code, payload(JSON), at` | 十事件埋点；索引 `(name, at)`、`session_id` |
| `mcp_tokens` | `id, household_id, label, token_hash(UNIQUE), prefix, created_at, last_used_at, active` | MCP token；只存 hash |
| `export_jobs` | `id, household_id, status, total, done, export_id, error, created_at, updated_at` | 异步导出任务进度 |

迁移（`_migrate`，只加列）：`scans.capture_state`、`scans.replace_mode`、`scans.error_code`、`items.edit_version`、`containers.archived_at`。

---

## 7. 领域规则速查

| 规则 | 实现位置 |
|---|---|
| 物品不持有位置 | `items` 表无 container/layer；位置由 `latest_event` 推导 |
| 事件只追加 | `add_event` 是唯一写入口，无 update/delete |
| 置信度来源 | `archive.SOURCE_BASE`（user 0.95 / scan 0.80 / host 0.85 / import 0.60 / inference 0.50） |
| 衰减 | `decayed_confidence`：>90 天每 30 天 -0.1 |
| 三档展示 | `band`：≥0.9 确认 / 0.6–0.9 较可信 / <0.6 推测 |
| 冲突 | `detect_conflict`：7 天内两处、置信度差 <0.2；用户答后写「冲突确认」备注，不再打扰 |
| 重拍取代 | `apply_pending`：新结果落库，没看到的旧结果写「归档」，照片事件保留 |
| 原始视频 TTL | 7 天，`cleanup_expired` 启动时清理 |
| 采集链接 TTL | 24 小时 |
| 导出包 TTL | 24 小时 |
| 一户一版本 | `touch` 每次写递增 `households.version` |
| 预算告警 | `usage.summary`：今日成本 ≥80% 预算 `warn`，超了 `over_budget` |

---

## 8. HTTP API 清单

### 8.1 页面路由

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/` | 首页 home.html |
| GET | `/usage` | 用量看板 usage.html |
| GET | `/archive` | 档案页 archive.html |
| GET | `/container/{container_id}` | 格子详情页 container.html |
| GET | `/host` | 宿主卡片预览 host.html |
| GET | `/collect/{token}` | 采集页 collect.html（校验 token） |
| GET | `/d/{export_id}` | 下载导出 zip |
| GET | `/media/{path:path}` | 素材文件（路径穿越校验，必须在 MEDIA_DIR 内） |

### 8.2 REST API（`/api/*`）

档案与编辑：

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/archive` | 档案概览（户/房间/容器/物品 + 计数） |
| GET | `/api/containers/{id}` | 格子详情 + 格内物品 |
| PATCH | `/api/containers/{id}` | 改格名/房间/类型/备注 |
| DELETE | `/api/containers/{id}?confirm=true` | 删整格（需 confirm） |
| PATCH | `/api/items/{id}` | 改名/换层/标记移除（edit_version++） |
| DELETE | `/api/households/{hid}/archive?confirm=true` | 删云端档案（需 confirm） |

建档流水线：

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/scans` | 建 scan（需 container_name 或 container_id） |
| POST | `/api/collect-links` | 建通用采集链接 |
| GET | `/api/collect/{token}` | 解析采集链接（scan 或 link） |
| POST | `/api/collect/{token}/claim` | 通用链接选格转正式 scan |
| GET | `/api/scans/{id}` | scan 状态 + 候选 |
| GET | `/api/tokens/{token}/scan` | 按 token 取 scan + 分片数 |
| POST | `/api/scans/{id}/heartbeat` | 上报录制秒数/分片（每 5s） |
| POST | `/api/scans/{id}/chunks` | 上传视频分片（multipart，part + file） |
| POST | `/api/scans/{id}/finish` | 结束录制，触发识别 |
| POST | `/api/scans/{id}/retry` | 用已传片段重跑识别 |
| POST | `/api/scans/{id}/retake` | 重拍（清本次，旧档不动） |
| POST | `/api/scans/{id}/reset` | 重置（同 retake） |
| POST | `/api/scans/{id}/confirm` | 确认候选（decisions 或 all_ok） |
| POST | `/api/scans/{id}/manual` | 手动记五件 |
| GET | `/api/scans/{id}/frames` | 宿主视觉：取抽帧 |
| POST | `/api/scans/{id}/host-candidates` | 宿主视觉：回写候选 |
| POST | `/api/pending/{id}/apply` | 应用重扫待确认变更 |

查询与回填：

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/query` | 查询（`{text}`） |
| POST | `/api/fill` | 回填（`item_id` + `action` + 可选位置） |

导出与指标：

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/exports` | 同步导出 |
| POST | `/api/exports/jobs` | 异步导出任务 |
| GET | `/api/exports/jobs/{id}` | 导出任务进度 |
| GET | `/api/metrics/summary` | 六个指标 + 今日事件 |
| GET | `/api/usage?days=30` | 用量汇总 |
| GET | `/api/usage.csv?days=30` | 用量 CSV |
| GET | `/api/storage` | 磁盘剩余 |
| POST | `/api/events` | 上报十事件（白名单） |
| GET | `/api/events/summary` | 当日事件汇总 |
| GET | `/api/grid-presets` | 选格预设 + 录制提示 |
| GET | `/health` | 健康检查 |

### 8.3 MCP（`/mcp`，Streamable HTTP）

JSON-RPC over POST：

| method | 鉴权 | 说明 |
|---|---|---|
| `initialize` | 否 | 协议握手，返回 `Mcp-Session-Id` header |
| `notifications/initialized` | 否 | 202 |
| `tools/list` | 否 | 列五工具 |
| `tools/call` | **是**（Bearer / X-Nana-Token） | 调工具，token 绑户 |
| `ping` | 否 | {} |
| `resources/list` / `prompts/list` | 否 | 空数组 |
| 其他 | — | `-32601 unsupported method` |

- `GET /mcp` → 405；`DELETE /mcp` → 204（结束会话）。
- 旧只读端点 `POST /mcp/read` 保留兼容（`nana_search_archive` / `nana_archive_overview`），同样要求 token。
- 无 token 时 `tools/call` 返回 401（`-32001`）。

---

## 9. 前端页面

无构建步骤，原生 HTML/CSS/JS，共用 [nana.css](../app/static/nana.css)（纸签风格：米白底、暖橙强调、圆角卡片）。每个页面自带 `sid()`/`track()`/`esc()`/`api()` 基础函数，通过 `fetch('/api/events')` 上报十事件。

| 页面 | 职责 | 关键函数 |
|---|---|---|
| [home.html](../app/static/home.html) | 首页：建档入口、最近格子、统计、首访引导 | `startScan()` 生成采集链接、`renderRecent()`、`load()` |
| [collect.html](../app/static/collect.html) | 采集页核心：选格 → 录制 → 分片上传 → 候选确认 → 手动补录 → 断点续拍 | `boot()`、`startRecord()`（MediaRecorder）、`uploadPart()`（分片重试 6 次）、`saveMeta()`/`readMeta()`（IndexedDB 每 5s）、`openCandidate()`、`confirm`、`manualFallback()`、`tuneCamera()`（豆包浏览器镜头锁长焦时的对焦/缩放处理）、`showErrorState()`（相机权限/存储满等降级手动） |
| [archive.html](../app/static/archive.html) | 档案页：搜索、按房间/容器折叠、照片放大（1x/2x）、物品编辑、删格、异步导出 | `load()`、`scoreItem()`（前端本地过滤，复用后端同口径）、`renderSearch()`、`openPhoto()`/`toggleViewerZoom()`、`editItem()`/`saveEdit()`、`startExport()`/`pollJob()` |
| [container.html](../app/static/container.html) | 格子详情：物品列表、编辑格名/房间/类型/备注、从此格重扫 | `load()`、`fillForm()`、`saveEdit()`、`scanAgain()` |
| [host.html](../app/static/host.html) | 宿主对话卡预览：模拟查询卡与回填动作（真实宿主由 Agent 渲染同套卡） | `loadScanCard()`、`ask()`、`answer()`、`moveTo()` |
| [usage.html](../app/static/usage.html) | 用量看板：调用次数、tokens、成本、按天/模型图表、预算告警 | 拉 `/api/usage` 渲染 |

采集页关键交互（对应后端验收 A1–A17）：
- 录制态 0/15/35/60/85 秒五段语音提示（`speak()`）。
- 每 5 秒 `heartbeat` + IndexedDB 写 `capture_state`，强杀重进显示「上次拍到 N 秒 · 继续/重拍/直接识别」（A10）。
- 视频分片上传失败自动重试 6 次；系统相机选出的大视频按 5MB 分片，显示百分比，单段失败可断点续。
- 候选流支持「对 / 不对 / 改名 / 这一屏全对」；点缩略图看原帧并放大（`openViewer`/`toggleViewerZoom`）。
- 相机权限被拒（`NotAllowedError`/`SecurityError`）→ 显示原因 + 设置指引 + 「先手动记五件」出路（A16）。
- 豆包内置浏览器镜头锁长焦 → `tuneCamera` 尝试调焦/缩放，失败改走系统相机。

---

## 10. CLI：`skill/scripts/nana_cli.py`

**stdlib only**（只用 `urllib`/`argparse`/`json`），不依赖宿主，通过 `NANA_BASE_URL`（默认 `http://127.0.0.1:8787`）调后端。

| 命令 | 说明 | 示例 |
|---|---|---|
| `build` | 建档：生成采集链接 | `nana_cli.py build --room 卧室 --container 衣柜左格 --type 柜` |
| `query` | 查询 | `nana_cli.py query "护照在哪" --format text` |
| `fill` | 回填 | `nana_cli.py fill --item it_xxx --action seen` / `--text "在书房第二层"` |
| `export` | 导出 | `nana_cli.py export` |
| `overview` | 档案概览 | |
| `metrics` | 指标汇总 | |
| `usage` | 用量（近 N 天） | `nana_cli.py usage --days 7` |
| `frames` | 宿主视觉取帧 | `nana_cli.py frames --scan sc_xxx` |
| `host` | 宿主视觉回写候选 | `nana_cli.py host --scan sc_xxx --items items.json` |
| `health` | 检查服务 | |

`--format text` 时 `fmt_text_card` 把结果卡格式化成纯文本（位置/可信度/依据/三步路径/动作）。环境变量 `NANA_HOUSEHOLD` 指定家庭（默认 `hh_default`）。

---

## 11. 运维脚本

| 脚本 | 说明 |
|---|---|
| [run.sh](../scripts/run.sh) | 启动：找 conda `nana` 环境 → 加载 `.env` → `uvicorn app.api:app --host 0.0.0.0 --port $PORT`（默认 8787） |
| [restart.sh](../scripts/restart.sh) | 优雅重启：SIGTERM 等在跑请求收尾（最多 10s），不行才 kill -9；nohup 后台拉起，轮询 `/health` 确认 |
| [tunnel.sh](../scripts/tunnel.sh) | cloudflared 快速隧道：`--protocol http2`（国内上行比 QUIC 快），`caffeinate -i` 防 Mac 睡眠断；地址写 `data/tunnel_url.txt`，断了 5s 重连 |
| [mcp_token.py](../scripts/mcp_token.py) | token 管理：`issue/list/revoke`；`--output` 写文件并 chmod 600 |
| [check_vision.py](../scripts/check_vision.py) | 真实视觉冒烟：取最近 scan 的帧调 `detect_vision`，打印耗时/tokens/单格成本；`--frames` 可指定图片 |
| [import_wiki.py](../scripts/import_wiki.py) | 导入旧 `home_storage_wiki`：解析 frontmatter（name/room/container/location），`--dry-run` 先看；只读旧目录不改原文件；置信度 0.60 |

---

## 12. 测试

[pytest](../tests) + FastAPI TestClient，29 条验收全过（`python -m pytest -q`，约 1 秒）。

[conftest.py](../tests/conftest.py) 的关键隔离：
- 临时 `NANA_DATA_DIR`（`tempfile.mkdtemp`），不污染真实库。
- `NANA_VISION_PROVIDER=demo`：不调真实模型，用确定性候选。
- `NANA_SYNC_RECOGNITION=1`：识别同步执行，测试可立即断言。
- `NANA_PUBLIC_BASE_URL=http://testserver`：链接断言稳定。
- 自动找 ffmpeg，生成 6 秒 `testsrc` 测试视频（`video_bytes` fixture）。

| 文件 | 覆盖 |
|---|---|
| [test_acceptance.py](../tests/test_acceptance.py) | A1 单格建档（≥8 候选、≤3 分钟）、A1b 部分确认只写选中、A2 坏视频不写脏数据+手动、A3 分片续录/重置、A4 查询命中（≤5s、三档、路径）、A5 未命中不猜测、A6 冲突双位置→选择→旧事件保留、A7 回填解析不出容器不落库、A8 200 件导出<10s+删除需 confirm、A9 重扫进待确认、A10 强杀续拍 capture_state 跨会话、A11 重拍取代旧结果归档不删照片、A12 改名换层<3s+edit_version、A13 手动补 5 件、A14 不在了写移除+三候选、A15 异步导出轮询、A16 相机权限出路、A17 照片放大+格子编辑页、A18 MCP 五工具+鉴权+双户隔离、A19 空档案首次返回 empty_archive、R9 十事件白名单丢原文、指标六键、置信度衰减分档 |
| [test_host_channel.py](../tests/test_host_channel.py) | 宿主视觉端到端：抽帧→awaiting_host→Agent 回写候选→确认落库；空清单拒 400 |
| [test_usage.py](../tests/test_usage.py) | 计价匹配方舟公开价、汇总、预算告警超支、CSV 带 BOM |

---

## 13. 运行方式

### 13.1 本地启动

```bash
cd nana
# 一次性：建 conda 环境装依赖
/opt/homebrew/Caskroom/miniconda/base/envs/nana/bin/python -m pip install -r requirements.txt
# 启动
bash scripts/run.sh        # http://127.0.0.1:8787
curl http://127.0.0.1:8787/health
```

### 13.2 手机上用（必须 HTTPS）

手机浏览器只在安全上下文给摄像头，局域网 http 会降级成「选视频文件」。走 Cloudflare 隧道：

```bash
bash scripts/run.sh        # 窗口 1
bash scripts/tunnel.sh     # 窗口 2，打印 https://xxx.trycloudflare.com
```

隧道地址写入 `data/tunnel_url.txt`，服务拼采集/导出链接时自动用它，**无需改配置**。手机扫码或打开链接即可录制。

### 13.3 接真实视觉模型（火山方舟）

`.env` 配置（参考 [.env.example](../.env.example)）：

```bash
NANA_VISION_PROVIDER=ark
ARK_API_KEY=你的key
NANA_VISION_MODEL=doubao-seed-2-1-lite-260915
NANA_VISION_THINKING=disabled
NANA_VISION_KEYFRAMES=8        # 每格送模型的帧数，直接决定成本
NANA_DAILY_BUDGET=2.0          # 元/天，0 关闭
```

验证：`python scripts/check_vision.py`（8 帧 720p 单格约 0.010 元）。也支持任意 OpenAI 兼容接口：`NANA_VISION_PROVIDER=openai` + `NANA_VISION_BASE_URL` + `NANA_VISION_API_KEY`。

### 13.4 MCP 接入

```bash
python scripts/mcp_token.py issue --household hh_default --label "doubao-work" --output data/mcp_token.txt
```

宿主连接器配置：URL `http://127.0.0.1:8787/mcp`（或隧道地址），Header `Authorization: Bearer <token>`（也接受 `X-Nana-Token`）。冒烟：

```bash
TOKEN=$(cat data/mcp_token.txt)
curl -s http://127.0.0.1:8787/mcp -H 'Content-Type: application/json' \
  -H "Authorization: Bearer $TOKEN" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"nana_search_archive","arguments":{"query":"护照"}}}'
```

### 13.5 导入旧档案（可选）

```bash
python scripts/import_wiki.py --dry-run   # 先看会读进什么
python scripts/import_wiki.py
```

### 13.6 运行测试

```bash
python -m pytest -q
```

---

## 14. 配置项速查（`.env`）

```bash
# 视觉识别
NANA_VISION_PROVIDER=ark          # demo | ark | openai | host | none
ARK_API_KEY=                      # 或 NANA_VISION_API_KEY
NANA_VISION_MODEL=doubao-seed-2-1-lite-260915
NANA_VISION_BASE_URL=https://ark.cn-beijing.volces.com/api/v3
NANA_VISION_THINKING=disabled
NANA_VISION_KEYFRAMES=8
NANA_VISION_TIMEOUT=60
NANA_DAILY_BUDGET=2.0             # 元/天，0 不限

# 路径与链接（可选）
NANA_DATA_DIR=                    # 默认 data/
NANA_PUBLIC_BASE_URL=             # 留空跟随 Host / 隧道
NANA_FFMPEG=ffmpeg
```

服务启动时 `run.sh` 自动 `source .env`。

---

## 15. 已知限制与安全边界

- `/api/*` 与网页是本机/家庭内网口径，**没有登录**；对外只暴露 `/mcp` 时需要额外网关，不要把整个 8787 长期公网暴露。
- MCP 已有 Header token，但无 token 仍可 `initialize` / `tools/list`（`tools/call` 返回 401）。
- 手机摄像头要求 HTTPS；豆包内置浏览器镜头锁长焦时采集页会改走系统相机。
- 一户一人；家庭共享、多户代管、付费订阅不在 Alpha。
- 视觉成本是估算口径（不含缓存折扣/套餐抵扣/失败重试），真实账单以方舟控制台为准。
- 原始视频保留 7 天（启动清理），长期只留每件缩略图；导出包 24 小时有效，云端副本默认不删。
- SQLite + 本地文件存储，不适合直接放进 EdgeOne Pages / CloudBase 云托管（无持久化）；要 7×24 在线需常开云主机跑同一镜像。

---

## 16. 关键源码索引

| 关注点 | 位置 |
|---|---|
| 全部路由 | [api.py](../app/api.py) |
| 物品不持位置 / 事件追加 / 冲突检测 | [archive.py](../app/archive.py)（`add_event`、`latest_event`、`detect_conflict`、`snapshot`） |
| 建档状态机 | [scan_service.py](../app/scan_service.py)（`create_scan`→`finish_scan`→`process_scan`→`confirm_scan`→`apply_pending`） |
| 视觉模型调用 | [recognition.py](../app/recognition.py)（`detect_vision`、`SYSTEM_PROMPT`） |
| 查询打分与状态分支 | [retrieval.py](../app/retrieval.py)（`score_item`、`query`） |
| 导出格式 | [exporter.py](../app/exporter.py)（`_md`、`_json_archive`、`_wiki_files`） |
| 数据库 schema 与迁移 | [db.py](../app/db.py) |
| MCP 五工具 | [mcp_server.py](../app/mcp_server.py)（`TOOLS`、`call_tool`） |
| MCP 鉴权 | [mcp_auth.py](../app/mcp_auth.py) |
| 十事件埋点白名单 | [observability.py](../app/observability.py)（`EVENT_NAMES`、`PAYLOAD_KEYS`） |
| 采集页前端交互 | [collect.html](../app/static/collect.html) |
| 验收用例 | [test_acceptance.py](../tests/test_acceptance.py) |
