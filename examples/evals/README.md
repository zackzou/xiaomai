# 评测集格式

`examples/evals/ic-materials.jsonl` 是一个示例 golden set。每行一个 JSON 对象：

| 字段 | 必填 | 含义 |
| --- | --- | --- |
| `id` | 是 | 用例唯一 ID |
| `question` | 是 | 发给系统的问题 |
| `expected_memory_ids` | 否 | 期望出现在召回结果中的记忆 ID |
| `expected_memory_terms` | 否 | 期望出现在 top-k 召回文本/标签中的词 |
| `expected_skill` | 否 | 期望出现在技能检索结果中的技能名 |
| `expected_answer_terms` | 否 | 调用 `--answers` 时，回答必须包含的词 |
| `forbidden_answer_terms` | 否 | 调用 `--answers` 时，回答不能包含的词 |
| `tags` | 否 | 用例标签，仅用于阅读与筛选 |

每条用例至少需要一项预期字段（`expected_memory_ids`、`expected_memory_terms`、
`expected_skill` 或 `expected_answer_terms`）。

## 用法

```bash
xiaomai eval --set examples/evals/ic-materials.jsonl
xiaomai eval --set examples/evals/ic-materials.jsonl --answers
xiaomai eval --set examples/evals/ic-materials.jsonl --baseline evolution/evals/eval-xxx.json
```

默认只评测离线检索（记忆召回 + 技能检索），不调用模型、不改动记忆、技能、账本或会话；
只有 `--answers` 才会调用当前配置的模型生成回答，用于模型对比和回答质量回归。

指标定义：

- `memory_recall`：有记忆预期的用例中，命中的记忆 ID/词占全部预期的平均比例。
- `memory_pass_rate`：记忆预期全部命中的用例比例。
- `skill_hit_rate`：期望技能出现在 top-k 的用例比例。
- `skill_mrr`：期望技能排名的平均倒数（第 1 名 1.0，第 2 名 0.5，未命中 0）。
- `answer_pass_rate`：`--answers` 下预期词齐全且未出现禁用词的用例比例。
- `overall_pass_rate`：所有适用检查（记忆/技能/回答）都通过的用例比例。

`--answers` 的评测报告记录 `meta.model` 与 `meta.domain_hash`，便于对比换模型、换宪章
（新实例）或进化前后的效果。基线与当前实例领域指纹不同时，CLI 会提示仅作参考。
