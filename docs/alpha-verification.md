# 纳纳 Alpha 交付验收记录

版本：`0.2.0` ｜ 日期：2026-11-22 ｜ 本地服务：`http://127.0.0.1:8787`

## 结论

代码侧 Alpha 改造已完成，后端能力、六屏 H5、宿主对话卡与十事件埋点均已落地，真实库已原地迁移并重启服务。自动化验收 **31 passed**，含 MCP 五工具、401 鉴权、跨户隔离与空档案首次场景。

未完成的是依赖真实设备和真实用户的验收门：Mate 20 / Mate 40 双机型实拍、五户连续用满 14 天。本文中的截图是 Chrome 360 逻辑宽度模拟，不替代真机结论。

## R1–R10 落地

| 项 | 实现 |
| --- | --- |
| R1 断点续拍 | IndexedDB 每 5 秒写 `{seconds, parts, state}`，同步 `POST /api/scans/{id}/heartbeat`；重进读取 `capture_state`，给「继续 / 重拍 / 直接识别」 |
| R2 一格撤回 | `POST /api/scans/{id}/retake` 只清本次片段/候选；确认页右上「重拍这一格」走底部 sheet；档案页可删除整格，旧物品归档不删除 |
| R3 档案编辑 | `PATCH /api/items/{id}` 改名 ≤12 字、换容器/层、标记已移除；写人工事件，`edit_version` 递增；`GET/PATCH /api/containers/{id}` 提供格子详情与编辑 |
| R4 手动补录 | `POST /api/scans/{id}/manual` 一屏最多 5 件；名称必填、层可选、每件可拍一张（≤6MB）；写「手动新增」事件 |
| R5 回填两键 | 结果卡「我看到了 / 不在了」都为 outline；「不在了」写移除事件并返回最近三个容器 |
| R6 五类错误 | 相机/麦克风、断网、识别失败/低置信、宿主回传失败、存储/额度满均有「发生了什么 + 你能做什么」；权限拒绝给设置指引 + 手动记 |
| R7 首次三句话 | 首页首访提示条 + 引导 sheet，含三个点；下滑/跳过消失，localStorage 7 天不重复 |
| R8 导出 | `POST /api/exports/jobs` 异步打包，轮询显示「正在打包 done/total」；zip 含 `nana.md`、`nana.json`、`photos/` |
| R9 十事件 | `app_events` 白名单表；`POST /api/events`、`GET /api/events/summary`；不存查询原文与原图 |
| R10 真机适配 | safe-area、44px 按钮、12/16px 字号、reduced-motion、底部固定操作区；320/360/390 无横向滚动 |

## 视觉与图形

- 纸签设计系统：纸底 `#F3EDE1`、卡面 `#FBF7EF`、陶土 `#A9502F`、苔绿 `#4E6754`，2px/4px 圆角，Songti 标题。
- `static/icons.svg` 20+ 线性 symbol，覆盖扫、格、搜、箱、导出、加、对、错、相机、对焦、缩放、对话、发送、返回、时钟、定位、房间、锁、关闭、停止、箭头、删除、编辑、图片。
- 宿主对话流三卡：扫完卡、结果卡、空卡；结果卡两键都不做实心，避免误点改写事件。

## 本轮手测反馈修正

- 确认页失败提示从页面顶部改为固定在屏幕底部、操作栏上方的提示条；滚动到任何位置都能看到，点「知道了」收起。
- 「确认落库」增加忙碌态与错误返回处理；后端返回 `status=error` 时不再无声，改显示原因。
- 候选缩略图从 `object-fit: cover` 改为完整显示；点缩略图进入全屏查看，可再点放大，并显示模型框选的原始位置。
- 识别候选现在保存 `frame / frame_index / bbox`，新扫描可在原帧上标出模型框；旧扫描没有框时明确标「候选图」。
- 逐件确认写清「已选 N / 总数；只存点过对的，没点的不入档」，并新增 A1b 用例锁定该机制。
- 确认页与完成页增加「查看这次录的原片」；服务端 `raw.*` 仍按 7 天保留，底部 sheet 内可播放、下载。
- 档案物品照片可点开全屏并 1x/2x 放大；档案里的格子名进入独立详情页，可编辑名称、房间、类型、备注，或直接重扫这一格。

## 录制先预览再开始

- 选格后不再直接开录：先打开镜头，画面稳定后底部出现「开始录制」；计时、`MediaRecorder`、每 5 秒 `saveMeta` 都从点按这一下开始。
- 续拍「继续」同样先进预览，按钮上方显示「已收到 N 秒，点一下接着录」；不点不重新计时。
- 相机不可用或豆包内置浏览器镜头被锁时，仍走原来的文件兜底，不出现开始按钮。
- 截图用 Chrome 假摄像头验证交互，相机画面为示意图：

![录制页开始按钮](screenshots/alpha/rec-start.png)

## 采集页封面

- 首次打开采集页先显示 `static/brand/collect-cover.jpg` 2.6 秒，数据接口未返回就继续等；点任意处或右下「轻触跳过」可直接进入选格。
- 同一标签页只显示一次，后续从完成页/重扫返回不再打断；`?cover=1` 可强制用于演示和截图。
- 封面是 1170×2532 JPEG（124KB），纸底、人物头像、纳纳字标和一句 slogan；不使用授权页整图，避免「授权并开始」误导。

![采集页封面](screenshots/alpha/collect-cover.png)

## 自动化验收

```bash
cd nana
python -m pytest -q
# 41 passed, 1 warning
```

新增/更新覆盖：

- A9 按 Alpha 口径改为「旧结果归档，不删除」。
- A10 heartbeat 续拍状态跨会话可读。
- A11 重拍取代旧结果、旧照片仍在、不进查询。
- A12 改名/换层 3 秒内生效。
- A13 手动补 5 件后转已确认。
- A14「不在了」写移除事件 + 三候选容器。
- A15 200 件异步导出 <10 秒，zip 内有 `nana.md`。
- A16 权限拒绝有设置指引与手动记出路。
- A17 档案物品照片可点开放大；格子有独立详情页，可改名称/房间/类型/备注。
- A18 MCP `initialize` / `tools/list` / 五工具；无 token 401；别家 token 查不到默认户物品、写不进默认户；导出可下载。
- A19 空档案查询返回 `empty_archive` 与 24h 采集链接，文案为“还没有建档，先花 90 秒建一格”，不报“未找到”；建档后“我家有没有建档”返回 `has_archive` 与件数/格子数。
- 豆包内置浏览器镜头兜底：变焦范围按 1x/百分比/0..1 归一化复位，连续对焦重试；仍被锁在长焦时自动改走“用系统相机拍”，不再卡在不可缩放不可对焦的页面镜头。
- 真机记录（2026-11-22）：豆包内置浏览器一打开采集页就进入系统相机兜底；华为机型上“相册/系统相机”两个入口都落到资源管理器，未直接拉起相机。选择 50.4MB 视频后实际上传成功，约 3 分 33 秒，抽 20 帧、18 个候选；页面当时没有进度且出现过超时提示。已改为 5MB 分片 + XHR 百分比进度，待真机复测。
- 同次真机候选 `sc_f01ebe06`（衣柜）的模型 bbox 偏移，缩略图裁切不准；原视频和抽帧已在本机保留，待修框选后再重裁，不需要重拍。
- 档案页搜索已改：查询先去掉「放哪了 / 在哪里 / 帮我找」等问句外壳，再做精确、包含、别名、同义词、编辑距离和 bigram 相似度评分；结果页只显示命中物品，按匹配度置顶，不再带出其他格子。
- R9 十事件白名单与原文丢弃。

## v0.4 公网入口与鉴权（R16–R20）

- R16 已落地：`/api/archive`、`/api/items`、`/api/events`、`/api/exports`、`/api/usage` 无 token / 无签名 cookie 一律 401；响应体只有 `detail`，不含 household、items、photo 字段。A 户 token 带 `?household_id=B` 或 body 写 B 户，返回 403。
- 旁路一起封了：`/api/containers`、`/api/query`、`/api/fill`、`/api/exports/jobs`、`/api/metrics/summary`、`/api/scans/*`、`/media/*` 和所有应用页都要求 token 或签名 cookie；`/health` 只保留版本与视觉提供方，不再返回户名。
- 浏览器 cookie：`/collect/{token}` 打开即写 `nana_session`（HttpOnly、SameSite=Lax、12 小时、HMAC 签名，不含 token 原文）；`/archive?token=...`、`/auth/session?token=...` 校验后 303 跳回站内页面。
- R17 已落地：`website/index.html` 的 nav / hero / channel / final CTA 全部指向 `#apply`，不再出现 `trycloudflare`、`/archive`、`/collect/`；最终区旧的“扫码打开采集页”二维码已移除，改成内测群卡。
- R18 部分落地：`NANA_PUBLIC_BASE_URL` 写配置；启动探测 `/health`，不可达则 `_base` 返回 503，不生成公网链接。未配置时读 `data/tunnel_url.txt`，按 30 秒缓存实时探测，隧道断了不再发出死链接。临时 quick tunnel 仍可在本地自用，但正式发布必须填固定域名，才能在重启后保持地址不变。
- R19 已落地：公网页不再引用真实档案截图，四步样张改成纯 CSS 演示卡片；真实截图移到 `docs/screenshots/private/`，不随 `website/` 部署。公网文案去掉「MCP / 宿主 Agent / HTTPS 隧道」等内部词。
- R20 已落地：页脚删除 `docs/CODE_WIKI.md` 与 `https://github.com` 占位；全站只剩页内锚点和已存在的 `apply-group-card.png`。
- 真实服务复测（2026-11-23 07:36，重启后）：`/health` 不含 household；匿名 `/api/archive` 与 `/archive` 均 401；真实 token 取档案 200（84 件 / 19 格 / 7 房间）；`/archive?token=` 303 换签名 cookie 后页面 200；MCP `nana_start` 的 `archive_url` 只带短时 link token、不含 MCP token 原文，带 cookie 打开 200；`collect_url` 打开写 cookie 后 `/api/archive` 200；公网 HTTPS 下 Set-Cookie 带 `Secure`。
- 本轮修复：`_base` 原来只信 `tunnel_url.txt`，隧道已断仍会发死链接；现按 30 秒缓存实时探 `/health`，不可达返回 503，并补两条 R18 测试。
- 新增测试：`tests/test_security.py` 覆盖匿名五接口 401、匿名页面 401、跨户 403、采集链接写 cookie、私有 link token、匿名媒体 401、公网页无应用/占位链接、不可达隧道/不可达配置地址 503；当前 41 passed。

## 真实服务验证

- 迁移前备份：`data/nana.db.bak-alpha-20261122-094541`
- 原地新增表 `app_events`、`export_jobs` 与列 `scans.capture_state / replace_mode / error_code`、`items.edit_version`、`containers.archived_at`
- `/health`：`{"ok":true,"version":"0.2.0","vision_provider":"ark"}`
- 真实异步导出 `ej_d5aa784c`：62 件，`done`，zip 内含 `nana.md` 与 `photos/`
- 手机临时 HTTPS 入口：`https://genius-nancy-cooler-long.trycloudflare.com`（Cloudflare 快速隧道，重启会变；以 `data/tunnel_url.txt` 为准）
- MCP：`POST /mcp` 已重启生效；`initialize` 200、`tools/list` 五工具、无 token 401；真实 token 已签发到 `data/mcp_token.txt`（权限 600，原文不回显）；查询「护照」返回 `found`；经隧道 `/mcp` 查询 200。

## 截图

- `docs/screenshots/alpha/home.png`
- `docs/screenshots/alpha/collect-pick.png`
- `docs/screenshots/alpha/collect-confirm.png`
- `docs/screenshots/alpha/collect-error.png`
- `docs/screenshots/alpha/collect-done.png`
- `docs/screenshots/alpha/archive.png`
- `docs/screenshots/alpha/host-result.png`
- `docs/screenshots/alpha/notice.png`
- `docs/screenshots/alpha/confirm-selected.png`
- `docs/screenshots/alpha/candidate-viewer.png`
- `docs/screenshots/alpha/video-sheet.png`
- `docs/screenshots/alpha/done.png`
- `docs/screenshots/alpha/collect-camera-fallback.png`（390×844 模拟豆包 UA + 假摄像头，非真机）
- `docs/screenshots/alpha/collect-cover.png`（390×844 移动模拟，采集页封面）
- `docs/screenshots/alpha/rec-start.png`（390×844 移动模拟 + 假摄像头，录制页开始按钮）
- `docs/screenshots/alpha/recording.png`（点按后开始计时与提前结束）
