# 纳纳（Nana）v0.2 Alpha · 一次识别失败也不会废掉整份档案

本地可运行的 Alpha：**建档一格 → 查到一件 → 回填一次 → 导出一次**，并补齐断点续拍、重拍取代、档案编辑、手动补录、五类错误出路、异步导出与十事件埋点，并把公网入口与 API 鉴权封住。41 条验收用例通过。

Alpha 不追功能数量，只看四道门：五户用满 14 天、3 户能查、无崩溃无丢数据、每户至少成功导出一次。界面继续沿用纸签系统，图标、宿主对话卡与六屏状态已落到真实 H5。

不做独立 App、不做定期扫场、不承诺实时位置。位置永远给「最后已知 + 依据 + 三步路径」。

![首页](docs/screenshots/alpha/home.png)
![选格](docs/screenshots/alpha/collect-pick.png)
![候选确认](docs/screenshots/alpha/collect-confirm.png)
![完成页](docs/screenshots/alpha/collect-done.png)
![档案](docs/screenshots/alpha/archive.png)
![档案图片放大](docs/screenshots/alpha/archive-photo.png)
![格子详情](docs/screenshots/alpha/container.png)
![格子编辑](docs/screenshots/alpha/container-edit.png)
![宿主结果卡](docs/screenshots/alpha/host-result.png)

## 快速开始

```bash
cd nana
bash scripts/run.sh
```

服务默认在 `http://127.0.0.1:8787`。应用页与 `/api/*` 现在默认要求 token 或签名 cookie；先签发一个 token，再用私有登录链接打开：

```bash
python scripts/mcp_token.py issue --household hh_default --label "本机浏览器" --output data/mcp_token.txt
# 浏览器打开（token 不打印到终端）：
python - <<'PY'
from pathlib import Path
print("http://127.0.0.1:8787/archive?token=" + Path("data/mcp_token.txt").read_text().strip())
PY
```

打开后服务会换成一个 HttpOnly 签名 cookie 并跳回 `/archive`。采集页链接本身就是私有凭证，打开时也会写入同一个 cookie，页面里的 API 调用才能继续。

开发环境已建好独立的 conda 环境 `nana`（Python 3.12），不复用 Agent 内置 runtime：

```bash
python -m pip install -r requirements.txt
```

检查服务：`curl http://127.0.0.1:8787/health`。

### 把已有 `home_storage_wiki` 导进来（可选）

```bash
python scripts/import_wiki.py --dry-run   # 先看会读进什么
python scripts/import_wiki.py
```

只读旧目录，不修改原文件；导入物品的置信度按 0.60（推测）计算。导出包里仍会生成一份兼容旧目录的 `wiki/rooms|containers|items`。

## 手机上用（必须 HTTPS）

手机浏览器只在安全上下文里给摄像头。局域网 `http://192.168.x.x:8787` 会被直接降级成「选一段视频」，所以走一条 HTTPS 隧道：

```bash
bash scripts/run.sh        # 一个窗口
bash scripts/tunnel.sh     # 另一个窗口，打印 https://xxx.trycloudflare.com
```

隧道走 Cloudflare 的 HTTP2（QUIC 在国内上行常被压到 20KB/s，HTTP2 实测 370KB/s）。临时 quick tunnel 会把地址写进 `data/tunnel_url.txt`，服务拼采集链接、导出链接时自动用它。

正式发布不要用 quick tunnel：地址会变、Mac 睡眠会断。把固定地址写进 `.env` 的 `NANA_PUBLIC_BASE_URL=https://你的域名`，服务启动时会先探测 `/health`；探测不通就不生成公网链接，也不会把旧地址发出去。要长期在线，用 Cloudflare 命名隧道（`cloudflared tunnel create` + 自己的域名）或一台常开的云主机。

### 能不能直接托管到插件平台

- **EdgeOne Pages / IGA Pages**：静态站点和前端框架托管。这条链需要 Python、ffmpeg 抽帧和可写 SQLite，放不进去。
- **CloudBase 云托管**：能跑 Docker，但官方明确「容器无法持久化存储文件」，SQLite、视频分片、照片会在发布或缩容时丢。要上就得把档案迁到 CloudBase 数据库 + 云存储，属于 v0.2 的活。
- **结论**：Alpha 用「本机 + HTTPS 隧道」最省事；真要 7×24 在线，租一台常开云主机跑同一个 Docker 镜像，比改造现有存储结构便宜得多。

## 四件事怎么走

### 1. 建档：一格 90 秒

```bash
cd skill
python scripts/nana_cli.py build                                  # 通用采集页，页面里选格
python scripts/nana_cli.py build --room 卧室 --container 衣柜左格 --type 柜
```

返回 `collect_url`，24 小时有效。H5 页面：选格（六类常见格 + 自定义）→ 开镜头预览、点「开始录制」→ 90 秒录制（0/15/35/60/85 秒五段语音提示）→ 分片上传 → 候选卡片流（对 / 不对 / 改名 / 这一屏全对）→ 落库 + 清单图 + 一条规则建议。

- 断点续拍：每 5 秒把录制秒数与分片写进 IndexedDB，并同步服务端 `capture_state`；强杀重进会看到「上次拍到 40 秒 · 继续 / 重拍 / 直接识别」。
- 断网：已上传分片保留，重进页面可选「用已录的片段识别」或「重新录一遍」。
- 画面过暗/不可读：不写脏数据，直接降级到「手动记五件」；一屏最多五件，名称必填、层可选、每件可拍一张。
- 同一格重扫：差异进入「待确认变更」，确认后新结果取代旧结果；没看到的旧记录写「归档」，不再参与查询，但照片和事件都保留。
- 重拍/删格：确认页右上「重拍这一格」只丢本次结果；档案页可删除整格，旧记录同样只归档不删除。
- 档案看图：物品照片点开全屏，点图片在 1x / 2x 间切换。
- 格子详情：点档案里的格子名进入 `/container/{id}`，可改名称、房间、类型、备注，也可从这一格直接重扫。

### 2. 查询：给最后已知，不给当前位置

```bash
python scripts/nana_cli.py query "护照在哪" --format text
```

输出包括：物品名、房间 > 容器 > 第几层、三档可信度（确认 / 较可信 / 推测）、上次确认的时间与来源、三步路径、两个动作「我看到了 / 不在了」。

未命中时最多一轮澄清，然后给「现在记一次」入口；**不会出现「可能在客厅」这类猜测**。点「不在了」会写一条移除事件，并给最近三个容器供点选，不会让模型猜新位置。

### 3. 回填：在找到的那一刻记一句

```bash
python scripts/nana_cli.py fill --item it_xxxx --action seen          # 我看到了，不改位置
python scripts/nana_cli.py fill --item it_xxxx --text "在书房第二层"   # 改判位置
```

解析不出唯一容器时返回最近三个容器让用户点选，**自由文本不直接落库**。

### 4. 导出：十秒拿到能自己打开的档案

```bash
python scripts/nana_cli.py export
```

压缩包包含 `nana.md`（按房间/容器分节）、`nana.json`（字段与 PRD 一致，含全量事件）、`photos/`（每件一张缩略图），以及 `wiki/` 兼容目录。下载链接 24 小时有效；云端副本默认不删，删除需要显式 `confirm=true` 并二次确认。

## 关键规则

| 规则 | 实现 |
| --- | --- |
| 物品不持有位置 | `items` 表没有 container/layer 字段，位置一律由最新事件推导 |
| 事件只追加 | 不修改、不删除；取走写「取出」，改判写「移动」 |
| 置信度 | 用户确认 0.95；扫描 0.70–0.85；推断 0.50；导入 0.60 |
| 衰减 | 超过 90 天无新事件，每 30 天 -0.1 |
| 三档展示 | ≥0.9 确认；0.6–0.9 较可信；<0.6 推测 |
| 冲突 | 7 天内两处记录且置信度差 <0.2，同时展示两处并问「哪一处是现在」 |
| 冲突后不重复打扰 | 用户回答后写一条带「冲突确认」备注的看到事件，旧事件保留 |
| 原始视频 | 保留 7 天，启动时清理；长期只留每件缩略图 |
| 户与并发 | 一户一人；所有写操作递增 `households.version` |

## 验收对照（`pytest` 41 条全过）

```bash
python -m pytest -q     # 1.04s
```

| 编号 | 覆盖点 |
| --- | --- |
| A1 | 单格建档：≥8 候选、≤3 分钟、全程点选；原片与候选原帧可回看 |
| A1b | 逐件确认：只写点过「对」的候选，其余不入档 |
| A2 | 无片段 / 坏视频 → failed，不写脏数据，可手动记五件 |
| A3 | 分片续录、直接识别、重置重录 |
| A4 | 查询命中：位置、三档、上次确认、三步路径，≤5 秒 |
| A5 | 未命中明确说没有，不猜测 |
| A6 | 冲突双位置 → 用户选择 → 旧事件保留 |
| A7 | 「在书房第二层」解析不出容器 → 列三个候选，不落库 |
| A8 | 200 件导出 <10 秒、zip 结构正确、删除需确认 |
| A9 | 重扫差异进待确认，确认前档案不变，确认后新结果落库、旧结果归档 |
| A10 | 强杀重进续拍：heartbeat 写入的秒数/分片在新会话仍可读 |
| A11 | 重拍取代：旧结果归档、不进查询、旧照片仍在且可访问 |
| A12 | 改名/换层 3 秒内生效，`edit_version` 递增 |
| A13 | 手动补 5 件后格状态转「已确认」 |
| A14 | 「不在了」写移除事件 + 返回三个候选容器 |
| A15 | 200 件异步导出 ≤10 秒，进度可轮询，zip 内有 `nana.md` |
| A16 | 相机权限被拒有原因、设置指引与「先手动记五件」出路 |
| A17 | 档案物品照片可点开放大；格子有独立详情页，可改名称/房间/类型/备注 |
| A18 | MCP 两户隔离：A 户 token 查不到、也写不进 B 户 |
| A19 | MCP 首次空档案：查物品返回 `empty_archive` 与 90 秒建格入口，不报「未找到」；建档后元问题返回件数与格子数 |

指标按 PRD 第 9 节给出六个数（`GET /api/metrics/summary`），并附带当日十事件计数；结构化事件走 `POST /api/events`、`GET /api/events/summary`，只存事件名、格号、时长与错误码，不存查询原文和原图。其中「查询命中率」先用返回 `found/conflict/container` 做代理口径，真实 Top-3 命中要靠「我看到了」回执校准。

## 宿主能力 W0：四项怎么实测

| 依赖 | 验证动作 | 不通过时 |
| --- | --- | --- |
| Skill 返回可点击链接 | 发一条测试消息，看返回体能否带 `collect_url` 链接 | 纯文本给短链，用户复制到浏览器 |
| 结构化结果卡 | 用 `query --format json` 的 card 字段发一条卡片消息 | `--format text` 分段消息，功能不减 |
| 用户标识与服务端存储 | 两次会话读写同一条记录 | 一次性会话令牌 + 本机存储 |
| 视频上传时长/体积 | 真机传 3 段 90 秒、不同光线的视频 | 前端压 720p、10 秒一片；再不行改连拍 12 张 |

当前实现已经按「不通过」的降级路径工作：链接可以纯文本给、结果卡有文本版、存储落在本机 SQLite、上传失败还有文件选择。

## 接真实视觉模型（火山方舟）

`Doubao-Seed-1.6-vision` 已经下线（调用直接返回 `InvalidEndpointOrModel.NotFound`），换成 **`Doubao-Seed-2.1-lite`（`doubao-seed-2-1-lite-260915`）**：原生支持文本/图片/视频/音频，1M 上下文，输入 0.8 元/百万 tokens、输出 2.7 元/百万 tokens —— 输出比 1.6-vision 的 8 元便宜近三倍，正好适合「看图列清单」这种输出多、输入少的活。

备选：`doubao-seed-2-0-lite-260428`（LTS，输入 0.6 / 输出 3.6）、`doubao-seed-2-1-pro-260915`（更强，输入 6 / 输出 30）。

两步：

1. 控制台 <https://console.volcengine.com/ark> → 左下角「开通管理」→ 搜 `2.1-lite` → 「开通服务」（免费开通，但**必须实名认证**）；
2. 左下角「API Key 管理」建 Key（直达 <https://ark.volcengine.com/region:cn-beijing/apikey>），写进 `.env`：

```bash
NANA_VISION_PROVIDER=ark
ARK_API_KEY=你的key
NANA_VISION_MODEL=doubao-seed-2-1-lite-260915
NANA_VISION_THINKING=disabled   # 关掉深度思考，列清单不需要推理链
```

验证真实调用并打印成本：

```bash
python scripts/check_vision.py
```

实测（8 帧 720p、演示视频 12 秒）：输入 10,466 tokens、输出 747 tokens，**单格约 0.010 元**，端到端 11 秒识别出 10 件。`NANA_VISION_KEYFRAMES` 可调，帧数直接决定这格成本。识别为空或全部低分走手动录入，不写脏数据；也支持任意 OpenAI 兼容接口（`NANA_VISION_PROVIDER=openai`）。

## 模型用量监控（每次识别花了多少）

每识别一格，服务会把这次调用的输入/输出 tokens、帧数、耗时、估算金额和方舟 `request_id` 记进 `usage_log`，可以按天、按模型看，也能导出 CSV 对账。

- 确认页逐件确认，只落点过「对」的；点缩略图可看原帧并放大，点「查看这次录的原片」可回放 7 天内的原始视频。
- 页面：<http://127.0.0.1:8787/usage>（手机上把域名换成隧道地址，如 `https://xxx.trycloudflare.com/usage`）
- 接口：`GET /api/usage?days=30`、`GET /api/usage.csv?days=30`
- 命令行：`python3 scripts/nana_cli.py usage --days 7`
- 预算：`.env` 里 `NANA_DAILY_BUDGET=2.0`（元/天），用到 80% 变黄、超了变红；设 0 关闭

计价按方舟公开价（2.1-lite 输入 0.8 / 输出 2.7 元每百万 tokens），属**估算口径**：不含缓存命中折扣、套餐抵扣，也不含失败重试产生的费用。真实账单以控制台「用量统计 / 账单」为准。

账号级真实用量（全部模型、所有调用方）在方舟 OpenAPI `GetInferenceUsage` 里，**只认 AccessKey/SecretKey 的 HMAC 签名，API Key 调不了**；控制台 <https://console.volcengine.com/ark> →「用量统计」可直接看，T+1 账单在「费用中心」。需要接进本页时，在 `.env` 配 `ARK_ACCESS_KEY` / `ARK_SECRET_KEY`，我再把对账接口接上。

## MCP（W4 薄壳：五个工具 + 一户一档）

`POST /mcp` 是 Streamable HTTP 主入口，暴露 `nana_start` / `nana_collect` / `nana_search_archive` / `nana_backfill` / `nana_export_archive`。`tools/call` 必须带 `Authorization: Bearer <token>` 或 `X-Nana-Token`；token 绑家庭，工具参数不收 `household_id`。旧 `POST /mcp/read` 保留兼容，也已改为必须带 token。

```bash
cd nana
python scripts/mcp_token.py issue --household hh_default --label "doubao-work" --output data/mcp_token.txt
```

接入地址、五个工具、curl 冒烟和 M5 五平台 10 问测试表见 [`docs/mcp.md`](docs/mcp.md)。当前隧道地址见 `data/tunnel_url.txt`；`GET /mcp` 返回 405，`DELETE /mcp` 结束会话。

`nana_search_archive` 在家庭物品数为 0 时返回 `empty_archive`，带 24 小时 `collect_url`，文案引导「先花 90 秒建一格」，不把首次使用误报成未找到；有档案时问「我家有没有建档」返回 `has_archive`、件数与格子数。工具描述写了负向边界，降低天气、新闻、给父母另建一户等误触发。

## 已知限制

- 普通 `/api/*`、应用页（`/`、`/archive`、`/usage`、`/host`、`/container/*`）和 `/media/*` 已统一要求 token 或签名 cookie。浏览器用私有链接换 cookie；采集页打开即写 cookie。MCP 的 `/mcp` 仍用 Header token；没有 token 时只能 `initialize` / `tools/list`，`tools/call` 返回 401。
- 公网静态主页在 `website/`，按钮只指向「申请内测」，不再指向采集页或档案页；页脚不再留源码/技术文档占位链接。
- 手机浏览器调用摄像头要求 HTTPS（localhost 除外）。局域网调试时页面会降级为「选视频文件」，功能不受影响。豆包内置浏览器把镜头锁在长焦且页面调不回来时，采集页会自动改走「用系统相机拍」，避开不能缩放/对焦的页面镜头。系统相机选出的大视频按 5MB 分片上传并显示百分比，单段失败可从断点继续。
- 家庭共享、多户代管、付费订阅不在 Alpha；MCP 五工具已可用，五平台调起率仍按 M5 实测。
- 五户内测的指标口径已经埋好，但样本数据需要真实跑 W4 才有意义。

## 目录

```
nana/
├── app/
│   ├── api.py              # HTTP + 采集页 + MCP
│   ├── archive.py          # 户/房间/容器/物品/事件与置信度
│   ├── scan_service.py     # 建档、分片、候选、重扫差异、手动录入
│   ├── recognition.py      # 抽帧、demo/ark/openai 适配、清单图
│   ├── retrieval.py        # 查询排序、冲突、回填解析
│   ├── exporter.py         # md + json + photos + wiki 兼容
│   ├── metrics.py          # PRD 第 9 节六个指标
│   └── static/collect.html # 手机采集页（无构建步骤）
├── skill/
│   ├── SKILL.md            # 豆包 Skill：四个工具与话术
│   └── scripts/nana_cli.py # 四工具 CLI（stdlib only）
├── scripts/
│   ├── run.sh
│   └── import_wiki.py
├── tests/                  # A1–A17 / R1–R10
└── data/                   # SQLite、片段、缩略图、导出包（已 gitignore）
```
