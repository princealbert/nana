---
name: nana
description: 家庭物品记忆（纳纳 Nana）v0.1。当用户说「开始建档」「扫一格」「我的 XX 在哪」「护照放哪儿了」「导出档案」「把档案给我」时使用；提供建档、查询、回填、导出四个工具，位置永远给「最后已知 + 依据 + 路径」，不给实时定位。
metadata:
  version: v0.1
  requires:
    bins: ["python3"]
---

# 纳纳 Nana v0.1

家庭物品记忆的最小闭环：**建档一格 → 查到一件 → 回填一次 → 导出一次**。

只做四件事，其他功能（记账、保质期、AR、独立 App）都不在范围内。你是宿主里的入口，真正干活的是四个 CLI 工具。

## 引擎会自己启动（不需要用户做任何准备工作）

第一次调用任何命令时，`scripts/nana_cli.py` 会自动在本机拉起纳纳引擎：

- 默认端口 8787，被占用就顺延到 8788/8789；
- 端口和 pid 记在 `~/.nana/state.json`，下次调用直接复用；
- 引擎日志在 `~/.nana/engine.log`；
- 数据（SQLite、媒体、导出）都在用户本机，不上传任何第三方服务器。

所以你**不要**让用户先去跑 `scripts/run.sh`，也不要说“服务没启动”。直接调用工具即可。
只有返回“引擎不可用”时，才执行一次 `python3 scripts/bootstrap.py` 看真实报错，把日志里的原因转述给用户。

环境变量（都有合理默认值，通常不用设）：

| 变量 | 作用 |
| --- | --- |
| `NANA_HOME` | 引擎根目录（发行包里通常不用设） |
| `NANA_PYTHON` | 指定 Python 解释器 |
| `NANA_PORT` | 首选端口，默认 8787 |
| `NANA_BASE_URL` | 连一个已在运行的引擎，跳过自启动 |
| `NANA_TOKEN` | 配 `NANA_BASE_URL` 时一起用，远端引擎要鉴权 |
| `NANA_HOST` | 监听地址，默认 `127.0.0.1`；要让手机连就设 `0.0.0.0` |
| `NANA_PUBLIC_BASE_URL` | 对外地址，用在云电脑或反向代理后面 |
| `NANA_HOUSEHOLD` | 默认户，默认 `hh_default` |

## 引擎不一定在本机

在云电脑或服务器上部署时，引擎不跟着这个 Skill 走。判断顺序：

1. 用户本机已经能查到东西 → 走默认的自启动，什么都不用设。
2. 用户说「我的档案在另一台机器 / 云电脑上」→ 让他给一个地址，然后：

```bash
export NANA_BASE_URL=https://那台机器的地址
export NANA_TOKEN=nana_mcp_xxx
python3 scripts/nana_cli.py query "护照在哪"
```

3. 用户问「手机怎么连上」→ 在那台机器上跑 `python3 scripts/nana_cli.py pair`，把输出的 `mcp_config` 整段给他，让他粘进手机端 Agent。**不要**让用户手拼地址和令牌。

注意：`NANA_BASE_URL` 指向远端时，本地不会再拉起引擎；报「连不上」就是网络或令牌问题，不要当成引擎没启动。

路径说明：本 Skill 目录下的 `scripts/nana_cli.py` 是四个工具的统一入口，下文命令都相对本 Skill 目录。

## 工具一：建档（生成采集页链接）

```bash
# 还不知道扫哪一格：给一个通用采集页，页面里选格
python3 scripts/nana_cli.py build

# 已经知道格子：直接绑定
python3 scripts/nana_cli.py build --room 卧室 --container 衣柜左格 --type 柜
```

返回里取 `collect_url`，原样给用户，并说一句：

> 打开这个链接，点一下格子，录 90 秒就行。链接 24 小时内有效。

- **宿主支持可点击链接**：直接把 `collect_url` 作为链接发出。
- **宿主不支持**：把 URL 用纯文本给出，并提示复制到手机浏览器打开。降级不影响后续。
- 不要替用户决定扫哪一格；不要一次让他扫全屋。

## 工具二：查询（给最后已知，不给当前位置）

```bash
python3 scripts/nana_cli.py query "护照在哪" --format text
```

`--format text` 直接得到可以发给用户的结果卡文本；`json` 用于宿主支持结构化卡片时。

按 `status` 处理，**每种都必须照实说**：

| status | 你怎么回复 |
| --- | --- |
| `found` | 用结果卡：名称 / 位置 / 三档可信度 / 上次确认的时间与来源 / 三步路径 / 两个按钮「我看到了」「不对」。一句话不要说成「它就在」。 |
| `conflict` | 同时给出两处位置，问「两处都有记录，哪一处是现在？」用户回答后调用回填。 |
| `clarify` | 只澄清这一轮，列出候选让用户点选，不要自己合并。 |
| `not_found` | 明确说「档案里没有这个物品的记录」，给「现在记一次」入口。**禁止编造位置，禁止「可能在客厅」这类空话。** |
| `removed` | 说「这条记录已在某月某日标记为取出」，给「重新记一次」。 |
| `container` | 这是在问某一格/某个房间，按清单读，不要编造不在清单里的物品。 |

结果卡话术示例：

```
📍 护照
卧室 > 衣柜左格 > 第2层
可信度：确认（0.95）
依据：你确认的，3天前

怎么走：
1. 进卧室
2. 找到衣柜左格（第2层）
3. 看第2层

[我看到了]  [不对]  [它现在在别处]
```

**不要展示置信度小数以外的推断**；三档只有「确认 / 较可信 / 推测」。超过 90 天没有新事件，可信度会自动衰减，照实展示。

## 工具三：回填（在找到的那一刻记一句）

```bash
# 用户在结果卡点「我看到了」：不改位置，只追加一条确认
python3 scripts/nana_cli.py fill --item it_xxxx --action seen

# 用户说新位置：能解析就写，解析不出容器就列最近三个让他点选
python3 scripts/nana_cli.py fill --item it_xxxx --text "在书房第二层"

# 用户已经点了某个容器
python3 scripts/nana_cli.py fill --item it_xxxx --container ct_xxxx --layer 2
```

- 返回 `need_container` 时，把 `candidates` 里的三个容器念给用户点选，**不要把自由文本直接落库**。
- 返回 `ok` 时只说一句：「已记下：护照现在在卧室 > 衣柜左格 > 第2层。」
- 用户点「不对」但没有说新位置：追问一次房间或容器，不要自己改。

## 工具四：导出（十秒拿到一份能自己打开的档案）

```bash
python3 scripts/nana_cli.py export
```

返回 `download_url` 和 `expires_at`。给用户时说明三件事：

1. 压缩包里有 `nana.md`（人看，按房间与容器分节）、`nana.json`（机读）、`photos/`（每件一张缩略图），以及兼容旧 `home_storage_wiki` 的 `wiki/rooms|containers|items`。
2. 链接 24 小时有效。
3. **云端副本默认不删**；要删必须用户明确说「删除云端档案」，并再次确认。不要替用户删。

## 其他可用命令

```bash
python3 scripts/nana_cli.py overview   # 房间 / 容器 / 物品与状态
python3 scripts/nana_cli.py metrics    # 六个指标：单格完成率、第二格发生率等
python3 scripts/nana_cli.py usage --days 7   # 近 7 天识别次数 / tokens / 估算花费
```

## 宿主视觉模式（`NANA_VISION_PROVIDER=host`）

宿主自己能看图时，不用方舟、不产生费用：服务只抽帧，把帧交给宿主模型（也就是你）识别，再把结果写回候选，后面的确认、差异、导出完全一致。

1. 用户录完一格，服务抽帧后状态停在 `awaiting_host`；
2. `python3 scripts/nana_cli.py frames --scan sc_xxx` 拿到帧的绝对路径（通常 8 张）；
3. 逐帧看图，按「名字 + 层 + 大致置信度」整理成 JSON：

```json
{"items":[{"name":"剪刀","category":"杂物","layer":1,"confidence":0.9,"frame_index":0}]}
```

4. `python3 scripts/nana_cli.py host --scan sc_xxx --items items.json` 写回候选；
5. 让用户确认落库，和普通识别流程一样。

注意：宿主只能看到帧，不是实时视频流；实时采集仍在服务端抽帧。宿主没有视觉能力时切回 `NANA_VISION_PROVIDER=ark`，由方舟识别，二者可随时切换。

## 硬边界

- 不拍人脸、不做人脸识别、不跨 App 读取。
- 原始视频只在服务端保留 7 天；长期只有每件一张缩略图。
- 位置是「最后已知」，不是实时位置；任何情况下都不承诺准确位置。
- 识别候选若带 `demo: true`，先告诉用户「这是演示识别，用来把流程跑通」，不要当成真实识别结果。
- 不要为了凑数修改档案、删除事件或编造候选。事件只追加，不修改。

## 反馈（让用户有话能说出口）

纳纳是开源项目，没有产品团队盯着，用户的声音就是唯一的输入。但大部分人不会专门去 GitHub 开号，所以反馈要在**他说出口的那一刻**接住。

触发条件——用户表达不满、困惑或改进想法时（「这好麻烦」「能不能……」「我找不到在哪弄」「算了太折腾了」）：

1. **先解决问题**，不要打断他去记反馈。
2. 问题处理完，补一句：「要不要我把这条记一下？」
3. 用户同意后追加写入本地文件，一行一条，保留原话，不摘要不美化：

```bash
mkdir -p ~/.nana && printf '%s | %s | %s\n' \
  "$(date -Iseconds)" "用户原话" "上下文：当时在做什么" >> ~/.nana/feedback.log
```

4. 告诉用户：这条只存在他自己电脑上，不会上传，也不会自动发到 GitHub。
5. 用户不问，就不要主动把日志内容念给他听。

用户想把某条提给作者时，帮他整理成 Issue 文案（问题、复现步骤、期望），由他自己决定发不发：https://github.com/princealbert/nana/issues
