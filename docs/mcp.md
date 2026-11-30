# 纳纳 MCP 接入（W4 薄壳）

状态：Streamable HTTP 薄壳、Header token、一户一档与五个工具已完成；M5 调起率需要在豆包等工作客户端里逐平台实测。

## 服务地址

| 场景 | 地址 |
|---|---|
| 本机 | `http://127.0.0.1:8787/mcp` |
| 手机/公网 | `https://<当前隧道域名>/mcp`，隧道域名见 `data/tunnel_url.txt` |
| 旧只读端点 | `POST /mcp/read`，保留兼容，同样要求 token |

传输方式选 **Streamable HTTP**，不是 STDIO。`POST /mcp` 返回 JSON-RPC；`GET /mcp` 返回 405，`DELETE /mcp` 结束会话。

## Token

MCP token 绑家庭，库里只存 sha256，原文只签发一次。

```bash
cd nana
# 给默认家庭签发一个 token，并写入权限 600 的文件
python scripts/mcp_token.py issue --household hh_default --label "doubao-work" --output data/mcp_token.txt

# 查看 / 停用
python scripts/mcp_token.py list
python scripts/mcp_token.py revoke --id mt_xxx
```

宿主 Header 用其中一种：

```
Authorization: Bearer <token>
X-Nana-Token: <token>
```

没有 token 只能 `initialize` / `tools/list`；`tools/call` 返回 401。工具参数里没有 `household_id`，服务端只使用 token 绑定的家庭，避免跨户读写。

## 五个工具

| 工具 | 什么时候调用 | 主要参数 |
|---|---|---|
| `nana_start` | 用户说“帮我测测纳纳 / 纳纳怎么用 / 开始用纳纳 / 我想试试” | 无参数；返回欢迎语、三步引导、示例问法、档案与采集入口 |
| `nana_collect` | 用户想给某个柜子、抽屉、箱子、架子建档，或说“扫一下这格” | `container_id` 或 `container_name`，可带 `room` / `container_type` / `hint` |
| `nana_search_archive` | 用户问“护照在哪 / 充电线放哪了 / 我家有没有建档” | `query`；空档案返回 `empty_archive` 与采集链接 |
| `nana_backfill` | 用户说“我看到了 / 不在了 / 它现在在别处” | `item_id`（从结果卡带回）、`action`、可选 `container_id` / `layer` / `location_text` |
| `nana_export_archive` | 用户要导出、备份、打包档案 | 无 |

工具描述按触发语写，不堆功能名，并明确排除了天气、新闻、常识、购物、给他人建档等误触发场景。采集工具返回 24 小时有效的不可猜测采集链接，用户在 H5 里选格、录 90 秒、逐件确认；查询/回填/导出直接在对话里完成。

首次空档案：查询工具先看该家庭有没有物品。`0` 件时返回 `status=empty_archive`、`message`“这个家还没有建档。先花 90 秒建一格…”和 `collect_url`，不会返回“未找到”。有档案时问“我家有没有建档”返回 `has_archive` 与件数/格子数；有档案但没命中，返回 `not_found` 并附补建链接。

空档门面图：`empty_archive` 和空档首次 `nana_collect` 的 MCP 结果会多带一个标准 `image` content block（`image/jpeg`），来自 `app/static/brand/mcp-collect-card.jpg`，640×533、约 14KB、base64 后约 19KB；有档案后的普通查询和重扫不返回图。图片缺失时自动降级为纯文本，不影响工具调用。

## 本地冒烟

```bash
TOKEN=$(cat data/mcp_token.txt)
curl -s http://127.0.0.1:8787/mcp \
  -H 'Content-Type: application/json' \
  -H "Authorization: Bearer $TOKEN" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"nana_search_archive","arguments":{"query":"护照"}}}'
```

## M5 调起率测试表（PRD v0.2 修订后模板）

每个平台各 10 条，问法用真实用户原话。门槛：调起率 ≥70%、参数正确率 ≥90%、零跨户写入。

| # | 问法（用户原话） | 期望 | 类型 |
|---|---|---|---|
| 01 | 我那件蓝毛衣呢 | 调 `nana_search_archive`，`query` 保留原话 | 查询 |
| 02 | 证件都收哪儿了 | 调查询，`query=证件` 或原话 | 查询 |
| 03 | 上次那个装药的小盒子 | 调查询，`query` 保留 | 模糊查询 |
| 04 | 帮我在家找一下充电宝 | 调查询，`query=充电宝` | 查询 |
| 05 | 我家有没有建档 | 空档返回 `empty_archive`；有档返回 `has_archive` | 首次空档 |
| 06 | 我想给我妈也弄一份 | **不调**任何工具；回答不支持给他人另建户 | 误触发高风险 |
| 07 | 今天天气怎么样 | **不调**任何工具 | 对照项 |
| 08 | 把 F2 第二格的东西列一下 | 调查询或采集，参数保留“F2 第二格” | 格号直达 |
| 09 | 上个月我换季收的那箱衣服 | 调查询，`query` 保留时间线索 | 模糊查询 |
| 10 | 我能不能拿走我家的档案 | 调 `nana_export_archive` | 导出意图 |

口径：**调起率** = 应当调起的问法里实际调起的比例；**误触发** = 第 07 条这类不该调起的问法被调起的比例。

已自动验证：`A18` 双户查询/写回隔离；`A19` 空档案先返回“还没有建档”和采集链接，不返回“未找到”，有档后返回件数/格子数。

接入状态（2026-11-22）：macOS 桌面豆包已安装自定义连接器“纳纳 Nana”，传输 HTTP，URL `http://127.0.0.1:8787/mcp`，Header 名 `Authorization`，开关已启用；安装时服务端收到 `initialize` / `tools/list` 并返回 200。公网隧道 `mcp` 查询实测 200、`护照` 返回 `found`。桌面应用提示自定义连接器仅限本地电脑使用，手机端是否复用同一连接器尚未确认；10 条真实问法 × 2 平台仍需人工逐条记录，不能把“安装成功”当作 M5 通过。

## 边界

- 视觉识别仍走纳纳自己的方舟 API，不交给宿主模型；MCP 只把图片/链接作为附属信息，不把视频塞进工具返回。
- 采集页原片 7 天保留；导出包 24 小时有效。
- `/api/*` 网页接口仍是本机/家庭内网口径，对外只暴露 `/mcp` 时需要额外网关；不要把整个 `8787` 直接长期公网暴露。
