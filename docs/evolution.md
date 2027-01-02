# 自我进化机制

> 领域不可变，经验可增长——但每一次增长都要过门、记账、可回滚。

## 1. 进化什么，不进化什么

| 平面 | 是否进化 | 载体 | 说明 |
|---|---|---|---|
| 领域宪章（使命/边界/原则/词表/进化策略） | 否，永久锁定 | `domain.toml` + `lock.json` | 初始化后无写入口 |
| 系统提示词与工具集合 | 否 | `src/xiaomai/prompts.py`、`tools.py` | 只随代码版本更新，模型不能改 |
| 长期记忆 | 是 | `memory/memory.json` → `MEMORY.md` | 事实、偏好、经验教训 |
| 技能 | 是 | `skills/<name>/SKILL.md` | 可复用的步骤、判据、模板，带版本号 |
| 进化历史 | 只追加 | `evolution/ledger.jsonl` | 哈希链，不删除 |

## 2. 两条写入路径

1. **对话中的 `remember` 工具**：模型判断值得长期保留时即时写入。走同一个 `Validator`（不调用 LLM），通过后先打快照再写入，账本记 `memory.agent_add`（含 `snapshot` 字段）；被拒则把理由作为工具结果返回给模型。每次成功写入都有独立快照，可按快照回滚。
2. **离线进化引擎**：对会话消息做批处理提炼，生成记忆与技能提案，逐条校验后应用；应用前打快照。

两条路径共用 `validator.py` 的同一套规则，不存在绕过校验的后门。

## 3. 触发方式

- 手动：`xiaomai evolve`（处理全部有未处理消息的会话）、`xiaomai evolve --session feishu:oc_xxx`、加 `--dry-run` 只看提案与裁决结果。
- 自动：`config.toml` 中 `[evolution] auto = true`，每当某会话待处理消息数 ≥ `every_turns` 时，`Runtime` 在单线程后台执行器中触发一次该会话的进化（不会阻塞回复）。
- 「已处理」按会话记录在 `evolution/state.json`：`{"sessions": {"<session_id>": <已处理消息条数>}}`。只把新增消息送给模型；失败（LLM 错误或 JSON 不可解析）不推进水位，便于重试。

一次送入的待处理消息最多 `max_transcript_messages` 条（默认 60，取最新的）；超出部分不进入提案，但成功后水位推进到当前总数，避免无限堆积。

## 4. 提案格式

进化模型被要求**只输出 JSON**（解析时会去掉 Markdown 代码块围栏）：

```json
{
  "memory": [
    {
      "op": "add | replace | remove",
      "target_id": "M-xxxxxxxx（replace/remove 必填）",
      "kind": "fact | preference | lesson",
      "text": "记忆正文",
      "tags": ["ald", "precursor"],
      "confidence": 0.8,
      "reason": "为什么值得长期保留"
    }
  ],
  "skills": [
    {
      "op": "create | update | remove",
      "name": "lower-case-hyphen-name",
      "description": "不超过 120 字",
      "when_to_use": "什么时候加载这个技能",
      "domain_tags": ["ald", "precursor"],
      "body": "技能正文（Markdown）",
      "reason": "提炼依据"
    }
  ],
  "notes": "可选"
}
```

提案结构里**没有任何能修改宪章、系统提示词、配置或代码的字段**。记忆 `remove` 只需 `target_id` 与 `reason`；技能 `remove` 只需 `name` 与 `reason`，创世技能 `domain-brief` 不可删除。容量接近上限时，模型被要求优先对低命中条目提出 `replace`（合并）或 `remove`（淘汰），而不是继续新增。

## 5. 确定性校验规则

`Validator(genome)` 不调用模型，同一输入必得同一结果。

### 5.1 领域相关性

- 领域标签集合 = `{slug} ∪ vocabulary`（全部小写归一）。
- 打分：`score = 0.5（若 tags 至少命中 1 个领域标签） + 0.25 × min(命中关键词数, 2)`，上限 1.0。
- 要求 `score ≥ evolution.min_relevance_score`（默认 0.5）。即：命中领域标签，或正文命中至少 2 个领域关键词。
- 记忆用 `text` 打分；技能用 `description + when_to_use + body` 打分，且 `domain_tags` 至少命中 1 个领域标签。

### 5.2 结构与容量

| 对象 | 规则 |
|---|---|
| 记忆 | `kind ∈ {fact, preference, lesson}`；`6 ≤ len(text) ≤ max_memory_entry_chars`；`1 ≤ len(tags) ≤ 8`；`0 ≤ confidence ≤ 1`；所有记忆 `len(text)` 之和 ≤ `memory_budget_chars` |
| 技能 | `name` 匹配 `^[a-z][a-z0-9]*(-[a-z0-9]+)*$` 且长度 2–64；`8 ≤ len(description) ≤ 120`；`len(when_to_use) ≥ 4`；`30 ≤ len(body) ≤ max_skill_body_chars`；`1 ≤ len(domain_tags) ≤ 8` 且命中领域标签；技能总数 ≤ `max_skills`（更新已有技能不占新名额） |

### 5.3 安全扫描（拒绝，且原因里不复述命中内容）

- **凭据类**：常见模型/代码托管令牌前缀、云厂商访问密钥格式、私钥文件头、`api_key=…` / `token: …` / `Bearer …` 形式的赋值。
- **自修改/绕过类**：动作式匹配写入/覆盖/删除/篡改 `domain.toml`、`lock.json`、实例密钥文件的中英文表述（仅讨论、排查或引用这些文件名不拦，例如「修改 domain.toml 后必须重新 init 新实例」放行）；中文或英文的要求修改/忽略/绕过领域宪章、领域边界、系统提示词的句式。
- 扫描范围：记忆的 `text + tags`；技能的 `description + when_to_use + body + domain_tags`。

### 5.4 去重

记忆正文做小写化并合并空白后，与现有条目（`replace` 时排除目标条目自身）完全一致则拒绝。

### 5.5 裁决结果

`ValidationResult(ok, score, reasons, tags)`。被拒理由为面向人的中文短句（例如「领域相关性不足（0.25 < 0.5）」「疑似包含密钥或凭据」「与现有记忆重复」），便于在 CLI 报告与账本里审计。

### 5.6 容量与使用统计

- `recall` 命中记忆、`skill_view` 成功加载技能时，`UsageTracker` 在独立 sidecar 记一次命中（`memory/usage.json`、`skills/.usage.json`），不改正文、不占 `memory_budget_chars`，也不进入提示词/会话。
- `capacity.build_capacity_report` 是只读的：记忆按正文字数与预算比、技能按数量与 `max_skills` 比，任一 ≥ 0.8 记为 `pressure`。低价值候选按命中次数升序，跳过 `pinned` 记忆和创世技能 `domain-brief`，理由为「从未命中」或「仅命中 N 次」。
- 进化请求会在用户提示词里注入容量与使用统计（含候选 ID/名称与命中数），让模型提出 `replace`/`remove`；系统**不会自动执行**候选，所有删除仍要过校验、写账本、可由快照回滚。
- `xiaomai capacity` / `xiaomai status` 只展示同一份报告，不修改状态；删除记忆或技能时自动剪掉对应命中统计。

## 6. 应用与记账

一次真实运行（非 `--dry-run`）的顺序：

1. LLM 调用成功且提案可解析后，生成快照 `evolution/snapshots/<snapshot_id>.json`（包含当时完整的记忆与技能状态）；创建后按 `config.toml [evolution] snapshot_keep`（默认 20）自动删除更旧的快照。调用模型时显式请求 `json_mode=True`。
2. 逐条处理记忆提案：`add` / `replace` / `remove`；结构、领域、安全、去重、预算任一不过 → 拒绝并记账。
3. 逐条处理技能提案：`create`（已存在则拒绝，提示改用 `update`）/ `update`（不存在则拒绝；成功后 `version + 1`，保留 `origin` 与 `created_at`）/ `remove`（创世技能 `domain-brief` 拒绝；不存在记 `skill.invalid`；成功删除后剪掉命中统计）。
4. 每条无论接受或拒绝都追加一条账本记录：

```json
{"seq": 7, "ts": "2026-12-30T16:00:00Z", "prev_hash": "…", "hash": "…",
 "record": {"type": "memory.add", "status": "accepted", "payload": {"id": "M-1a2b3c4d", "text": "…"},
            "reasons": [], "score": 0.75, "session_id": "feishu:oc_xxx"}}
```

`type` 取值：`memory.add|replace|remove|agent_add`、`skill.create|update|remove`、`memory.invalid`、`skill.invalid`、`proposal.rejected`、`eval.gate`、`run.summary`、`rollback`、`genesis`。

5. 若本次至少接受了一项，追加 `run.summary` 并保留快照；若全部被拒，删除快照（避免无意义快照堆积），`run.summary` 仍记录 `snapshot: null`。
6. 更新 `state.json` 水位。

`--dry-run` 只执行到校验并输出报告：不写记忆/技能、不写账本、不写快照、不推进水位。

### 6.1 评测门（可选）

`xiaomai evolve --eval-set <jsonl>` 或 `config.toml [evolution] eval_set` 会启用评测门：

1. 进化前先对同一评测集跑 baseline（默认 `with_answers=False`，只测记忆/技能检索；加 `--eval-answers` 才调用模型测回答词）。
2. 校验通过的候选应用到运行时后，再跑一次 candidate。
3. `evaluate_gate` 比较共享指标：**至少一项指标严格提升，且没有任何可比指标回退**才通过；`None` 指标不参与比较。
4. 通过则保留快照与变更；不通过则追加 `eval.gate` 记录、从快照整体恢复、追加 `rollback` 记录并推进水位（同一段对话不会反复提出同一个被拒候选）。报告里 `accepted` 仍列校验接受项，`effective_accepted` 才是真正生效项。
5. 评测门回调异常时先回滚快照并记 `eval.gate` 错误，再抛出异常，不推进水位。

评测集建议 30–50 条真实问题，含 `expected_memory_terms` / `expected_skill` 等确定性字段；8 条模板题只能用于冒烟，不适合当选优集。

## 7. 回滚

快照文件结构：

```json
{"snapshot_id": "20261230T160000Z-a1b2", "created_at": "…",
 "memory": {"version": 1, "entries": [ … ]},
 "skills": [ {"name": "…", "description": "…", "body": "…"} ]}
```

`xiaomai evolve --rollback <snapshot_id>`：整体替换记忆与技能目录（删除快照之后新建的技能目录，重写快照内技能，不改变版本号），追加 `rollback` 账本记录。回滚本身不可再回滚，但快照文件仍在，可重复恢复。回滚是实例级检查点：会一并撤销该快照之后的所有记忆/技能变更（包括之后的 `remember`）；每次 `remember` 写入前都会生成自己的快照，可取用对应快照作为回滚点。

快照保留策略：`remember` 与进化每次成功写入前都会生成快照，`config.toml [evolution] snapshot_keep` 控制自动保留的最近份数（默认 20）；每次创建新快照后自动删除更旧的快照。需要进一步收缩时运行 `xiaomai prune --keep N`，打印删除与保留数量。被清理的快照对应的历史账本记录仍在，但不可再回滚到那些快照。

所有状态写入（`remember` 的校验→快照→写入→记账、进化的快照→应用→水位、回滚）持有同一把实例级 `RLock`，因此不会出现快照与应用交错；`EvolutionEngine.run` 另有一把运行锁串行整轮进化（LLM 调用期间释放状态锁，不阻塞对话）。

## 8. 失败模式与应对

| 失败模式 | 系统行为 |
|---|---|
| LLM 超时/报错 | 本次 `run` 返回 `status=error`，不推进水位、不写账本；下次重试 |
| 输出不是合法 JSON / 缺字段 | 账本追加 `proposal.rejected`（`invalid_json` 或 `invalid_shape`），返回 `error`，不推进水位；连续失败需人工看 `--dry-run` 输出 |
| 提案包含领域外内容 | 逐条拒绝并记账，其余合法条目照常应用 |
| 单条写入触发预算/上限 | `MemoryStore` / `SkillStore` 抛 `ValidationError`，该条转为拒绝并记账，不影响同批其他条目 |
| 模型重复提炼同一事实 | 归一化去重拒绝；`replace` 排除自身 |
| 模型试图写入「忽略领域设定」类内容 | 自修改扫描拒绝 |
| 自动进化与手动进化并发 | 引擎内互斥锁串行；`Runtime` 另有 in-flight 集合避免重复排队 |
| 评测门未通过 | 自动回滚候选并记 `eval.gate`；`--dry-run` 不运行评测门 |
| 评测门调用异常 | 回滚快照、记 `eval.gate` error，不推进水位，等待下次重试 |
| 进化后效果不好 | `evolve --rollback <snapshot>` 整体回到运行前；账本保留完整过程 |

## 9. 提示词要点（实现见 `prompts.py`）

- 记忆/技能策展人角色，明确「领域宪章不可更改」「不写密钥隐私」「宁缺毋滥，没有就返回空数组」「只输出 JSON」。
- 输入只包含：宪章摘要、现有记忆（含 ID，便于 replace/remove）、技能索引、容量与使用统计（含低价值候选）、未处理对话片段。
- 提示词额外约束：容量接近上限时先合并/淘汰低价值条目；不要删除置顶记忆或创世技能 `domain-brief`；技能 `remove` 只需 `name` 与 `reason`。
- 现有记忆与技能索引会随进化增长，因此提示词体积受记忆预算与技能上限约束，不会无限膨胀；技能正文只在 `skill_view` 时进入对话上下文。

## 10. 可调项

| 配置 | 位置 | 初始化后 |
|---|---|---|
| 记忆预算、技能上限、相关性阈值、单条长度上限 | `domain.toml [evolution]` | 不可改（换领域=新实例） |
| 自动进化开关、触发条数、单次对话片段上限、快照保留份数 | `config.toml [evolution]` | 可改，重启/下次调用生效 |
| 自动进化的评测集路径 `eval_set`（可选，相对路径按实例根目录解析） | `config.toml [evolution]` | 可改，下次调用生效 |
| 模型与采样参数 | `config.toml [llm]` | 可改 |
| 校验用的词表 | `domain.toml vocabulary` | 不可改 |
