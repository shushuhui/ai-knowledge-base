# github-trending 触发评测

把「技能自动触发正确率 > 90%」变成可运行、可复核的指标。

## 文件

| 文件 | 作用 |
| --- | --- |
| `trigger_cases.json` | 13 正例 + 13 负例，人工标注 `should_trigger` |
| `evaluate_trigger.py` | 读取 `SKILL.md` 的 `description`，逐例判定并算指标 |
| `tests/test_evaluate_trigger.py` | 数据集、判定与指标的单测 |

## 运行

离线冒烟（关键词代理，**不代表真实模型触发率**）：

```bash
python evals/github-trending/evaluate_trigger.py --judge heuristic
```

正式指标（语义判定，需 DeepSeek / OpenAI 兼容接口）：

```bash
# 需环境变量 LLM_API_KEY；可选 LLM_BASE_URL / LLM_MODEL
python evals/github-trending/evaluate_trigger.py --judge llm
```

只看指标 JSON：

```bash
python evals/github-trending/evaluate_trigger.py --judge llm --json
```

单测：

```bash
python -m unittest discover -s evals/github-trending/tests -v
```

## 指标

正类 = 应触发。输出字段：

- `accuracy`：全部判定正确率。
- `precision`：判为触发中真正该触发的比例。
- `recall`：该触发中被判出的比例。
- `f1`：precision / recall 调和平均。
- `tp/fp/fn/tn`：混淆矩阵。

默认阈值 `0.9`：`accuracy < 0.9` 时退出码为 `1`；`--no-gate` 可关闭门禁。

## 口径与诚实说明

- `--judge llm` 是**正式指标**：它模拟模型「读技能描述 → 决定是否加载」的过程。
- `--judge heuristic` 只是离线关键词代理，用于无密钥环境冒烟；它的高分**不能**当作真实触发率。
- 更严格的验证应接入真实 OpenCode 触发日志：记录每次是否加载技能，再与本数据集对齐。
- 数据集是本仓库维护的最小子集，覆盖显式技能名、采集意图、AI 关键词，以及「提到 GitHub 但不是采集」等易混负例。

## 新增样例

在 `trigger_cases.json` 的 `cases` 数组追加：

```json
{"id": "pos-14", "prompt": "用户原话", "should_trigger": true, "note": "为什么"}
```

要求：`id` 唯一；正负例都要有；prompt 用真实口语，不要只堆关键词。
