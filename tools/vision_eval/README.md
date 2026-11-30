# 纳纳 · 视觉识别评测台

回答一个问题：**「识别不准」到底是模型不行、采样不行，还是我们自己的解析写错了。**

同一批帧、同一套提示词（直接 import 线上 `app.recognition.SYSTEM_PROMPT`），横向跑多个模型，
只量四个数：件数召回、名称命中、框是否合理、单格花费与耗时。

## 跑法

```bash
cd nana/
set -a && . ./.env && set +a          # 至少带上 ARK_API_KEY

# 只跑基线，重复三次（模型有随机性，单次数字没意义）
python tools/vision_eval/run_eval.py --provider doubao-seed-2.1-lite --repeat 3

# 跑全部候选（没配 key 的自动跳过）
python tools/vision_eval/run_eval.py --all --frames 8

# 换采样密度做 A/B
python tools/vision_eval/run_eval.py --provider glm-4.6v --frames 16 --tag frames16
```

输出：`report.md`（同批对照表）、`runs/metrics.csv`（累计，可做曲线）、`runs/*.json`（原始回答，便于复盘画框）。

## 加一个模型

只改 `providers.json`，不用动代码：

```json
{
  "id": "qwen3-vl-plus",
  "label": "通义 Qwen3-VL-Plus",
  "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
  "model": "qwen3-vl-plus",
  "api_key_env": "DASHSCOPE_API_KEY",
  "price_in": 1, "price_out": 10
}
```

所有候选都走 OpenAI 兼容的 `/chat/completions`，所以 base_url + model + 单价三行就够。

## 标准答案

`gt/ct_83fa953f.json` 取自衣柜那一格已确认的 18 件。**那份答案本身要人工复核一遍**：
模型漏掉、但画面里确实存在的东西，加进去并把 `source` 改成 `manual`，
否则你测的是「和上次模型的一致性」，不是「和真实的一致」。

## 两个已知的度量口径

- 名称匹配是**贪心一对一 + 编辑距离**，并对颜色词单独加权（只差颜色不算命中）。
  `LOOSE=0.45`、`STRICT=0.75` 各报一列，因为中文物名很难只有一种说法。
- 框只做**合理性检查**（越界 / 过小 / 重复），不做 IoU——我们的承诺是「大概在哪儿」，
  「框紧贴边缘」不是验收标准。
