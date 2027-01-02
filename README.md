# 小麦 · xiaomai

> **领域锁定、有界自我进化的智能体框架** —— 一个实例只服务一个领域，领域初始化后不可更改；记忆与技能在领域约束下持续生长，可审计、可回滚。
>
> 打通飞书、微信公众号与个人微信 iLink Bot · 核心零第三方依赖 · Python ≥ 3.11

[English](README.en.md) · [架构设计](docs/architecture.md) · [详细设计](docs/design.md) · [自我进化](docs/evolution.md) · [代码规范](docs/code-style.md) · [部署接入](docs/deployment.md)

[![CI](https://github.com/zackzou/xiaomai/actions/workflows/ci.yml/badge.svg)](https://github.com/zackzou/xiaomai/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

## 它是什么

`xiaomai` 借鉴 Hermes 一类通用智能体的基本结构（代理循环、工具调用、长期记忆、渐进披露的技能、渠道适配），但把范围收窄到一个明确的点：**领域不可变，经验可进化**。

- **领域是基因**。初始化时写入领域宪章（使命、范围内外清单、工作原则、领域词表、进化策略），随即计算哈希并用实例密钥做 HMAC 签名，写入 `lock.json`。之后任何一次启动都先校验哈希、签名与哈希链账本；**没有任何命令、工具、路由或进化提案能修改它**。换领域只能新建实例。
- **进化只发生在记忆与技能**。对话里模型可用 `remember` 即时写入记忆；离线/定时进化引擎从会话中提炼记忆与技能提案。两条路径都过同一个确定性校验器（领域相关性、长度、容量、凭据扫描、自修改扫描、去重），每次变更写入哈希链账本，应用前打快照、可回滚。
- **可度量、可运维**。`xiaomai eval` 用 JSONL golden set 做确定性评测（记忆召回、技能命中、`--answers` 回答检查），`xiaomai capacity` 看容量与命中统计、让进化提出合并/淘汰候选，`/metrics` 导出 Prometheus 文本指标，`xiaomai backup` / `restore` 做带 SHA-256 校验的备份恢复。
- **三个渠道**。飞书开放平台事件订阅（验签/挑战/加密事件/去重/异步回复）、微信公众号服务器回调（签名校验 + 时间窗、MsgId 去重、被动回复、超时转客服消息），以及个人微信 iLink Bot 长轮询（`[channels.weixin]`，实例内保存 `context_token` 与同步游标）。
- **零第三方运行依赖**。只需 Python 标准库；`cryptography` 仅在你开启飞书事件加密时才需要。
- **诚实的安全边界**。防的是误改、提示注入写记忆、事后掩盖；不是对抗拥有整机权限的人（文档里写明了）。

## 架构一览

```mermaid
flowchart LR
    F[飞书 Webhook] --> S[WebhookServer]
    W[微信公众号 Webhook] --> S
    S --> R[Runtime]
    R --> A[Agent 循环 + 工具]
    A --> M[记忆 MemoryStore]
    A --> K[技能 SkillStore]
    A --> L[LLM 客户端]
    E[EvolutionEngine] --> V[Validator]
    E --> M
    E --> K
    E --> L
    E --> G[哈希链账本 + 快照]
    D[领域宪章 domain.toml · 已锁定] -. 启动校验 / 约束 .-> R
    D -. 约束 .-> V
```

完整模块职责、时序与威胁模型见 [docs/architecture.md](docs/architecture.md)。

## 快速开始

```bash
git clone https://github.com/zackzou/xiaomai.git
cd xiaomai
python3 -m venv .venv && . .venv/bin/activate
pip install -e ".[crypto]"            # crypto 可选

cp examples/domains/ic-materials/domain.toml /tmp/my-domain.toml
# 按需编辑 /tmp/my-domain.toml 后初始化——域名锁定，之后不可改

xiaomai --home ~/.xiaomai init --domain /tmp/my-domain.toml
xiaomai --home ~/.xiaomai verify

export XIAOMAI_LLM_API_KEY=...        # 任意 OpenAI 兼容接口；改 config.toml 的 base_url/model
xiaomai --home ~/.xiaomai chat "你好，你的领域边界是什么？"
xiaomai --home ~/.xiaomai evolve --dry-run
xiaomai --home ~/.xiaomai evolve --eval-set evals/golden.jsonl
```

不装依赖也可以直接跑测试和全链路冒烟：

```bash
make test     # 标准库 unittest，全程临时实例、不联网
make smoke    # 离线冒烟：init → verify → 篡改检测 → chat → evolve → /health + /metrics → eval → backup/restore → rollback
```

## 配置与运行

实例目录（默认 `~/.xiaomai`）布局：

```
domain.toml      领域宪章（不可变）      lock.json     哈希 + HMAC 锁
config.toml      运行配置（模型、渠道、自动进化开关）
memory/          memory.json + MEMORY.md + usage.json（命中统计，不计入预算）
skills/          <name>/SKILL.md（TOML front matter）+ .usage.json
sessions/        会话 JSONL
evolution/       ledger.jsonl（哈希链）· state.json · snapshots/ · evals/
```

CLI 共 11 个命令：`init` / `verify` / `status` / `chat` / `evolve`（`--dry-run`、`--session`、`--eval-set`、`--eval-answers`、`--rollback`）/ `prune`（`--keep N`）/ `capacity`（`--json`）/ `eval`（`--set`、`--top-k`、`--answers`、`--baseline`、`--output`、`--no-save`、`--json`）/ `backup`（`--output`）/ `restore`（`--from`、`--to`）/ `serve`。

### 渠道

- **飞书**：企业自建应用 + 机器人 → 事件订阅 `im.message.receive_v1` → 请求地址 `https://<域名>/webhooks/feishu`。步骤见 [docs/deployment.md](docs/deployment.md#4-飞书接入事件订阅--webhook-模式)。
- **微信公众号**：基本配置 → 服务器 URL `https://<域名>/webhooks/wechat`，明文/兼容模式（v0.1 不支持安全模式 AES 消息体）。步骤见 [docs/deployment.md](docs/deployment.md#5-微信公众号接入)。
- 服务默认只监听 `127.0.0.1:8765`，公网访问请走 HTTPS 反向代理或隧道（文档给了 Caddy 与 cloudflared 示例）。

## 自我进化是怎么工作的

1. 触发：`xiaomai evolve`，或 `config.toml` 里 `[evolution] auto = true` 时每积累 `every_turns` 条待处理消息自动在后台跑一次。
2. 模型读取「领域宪章 + 现有记忆 + 技能索引 + 容量与使用统计 + 新增对话」，只输出 JSON 提案（记忆 add/replace/remove、技能 create/update/remove）。
3. 确定性校验器逐条裁决：相关性打分（领域标签 0.5 + 关键词每个 0.25，上限 1.0，默认阈值 0.5）、结构/字数/容量、凭据与自修改扫描、归一化去重；创世技能 `domain-brief` 不可删除。
4. 应用前打快照；接受与拒绝都进账本（分数、理由、会话、时间）；成功后推进水位，失败不推进。快照默认只保留最近 20 份（`config.toml [evolution] snapshot_keep`），也可用 `xiaomai prune --keep N` 手动清理。
5. 可选评测门：`xiaomai evolve --eval-set <jsonl>`（或 `config.toml [evolution] eval_set`）先在评测集上跑 baseline，应用候选后再跑一次；只有至少一项指标提升且没有任何指标回退才保留，否则从快照回滚并把候选记入账本。默认只跑确定性检索指标；加 `--eval-answers` 才会额外调用模型检查回答词。
6. 不满意就 `xiaomai evolve --rollback <snapshot-id>` 整体回退。

`recall` / `skill_view` 会更新独立的命中统计 sidecar（不写正文、不占领域字数预算）；`xiaomai capacity` 显示容量占比与从未命中/低命中候选，进化提示词会把候选交给模型提出 `replace`/`remove`，**不会自动删除**，置顶记忆也跳过淘汰。

细则、提案 schema、失败模式见 [docs/evolution.md](docs/evolution.md)。

## 评测、指标与备份

```bash
# 离线评测：默认只测确定性检索，不调模型、不写命中统计、不改会话
xiaomai --home ~/.xiaomai eval --set examples/evals/ic-materials.jsonl

# 额外调用模型检查预期/禁用词，并与基线逐项对比
xiaomai --home ~/.xiaomai eval --set examples/evals/ic-materials.jsonl \
  --answers --baseline ~/.xiaomai/evolution/evals/eval-<时间戳>.json

# 容量巡检 / 命中统计
xiaomai --home ~/.xiaomai capacity

# 带 SHA-256 校验的备份与恢复（恢复到新目录或空目录）
xiaomai --home ~/.xiaomai backup --output /backup/xiaomai.tar.gz
xiaomai restore --from /backup/xiaomai.tar.gz --to /srv/xiaomai-restored
```

`GET /metrics` 以 Prometheus 文本格式导出运行指标（记忆/技能/账本计数、命中合计、容量压力、请求计数等，不含密钥）。评测集字段与六项指标定义见 [examples/evals/README.md](examples/evals/README.md)。

## 项目结构

```
src/xiaomai/
├── cli.py          # init / verify / status / chat / evolve / prune / capacity / eval / backup / restore / serve
├── config.py       # config.toml、环境变量读取、InstancePaths
├── domain.py       # 领域宪章解析、加锁、校验
├── memory.py       # 记忆存储、预算、召回、渲染、命中统计
├── skills.py       # 技能存储、索引、版本、命中统计
├── usage.py        # 命中统计 sidecar（记忆/技能共用）
├── capacity.py     # 容量报告与低价值候选（只读）
├── validator.py    # 确定性准入校验
├── evolution.py    # 提案 → 校验 → 应用 → 快照/回滚
├── evaluation.py   # golden set 加载、离线评测、报告对比
├── backup.py       # tar.gz 备份、SHA-256 校验、安全恢复
├── metrics.py      # Prometheus 文本指标渲染
├── ledger.py       # 哈希链账本
├── agent.py        # 代理循环与系统提示词
├── tools.py        # recall / skill_view / remember
├── llm.py          # OpenAI 兼容客户端
├── http.py         # 标准库 HTTP 客户端封装
├── server.py       # WebhookServer（stdlib，/health + /metrics）
├── runtime.py      # 组装、路由、自动进化
└── channels/       # base.py · feishu.py · wechat.py
tests/              # unittest 单测 + 真实 socket 端到端
scripts/smoke.py    # 真实 HTTP 冒烟（mock LLM）
docs/               # 架构、设计、进化、代码规范、部署、ADR
examples/domains/   # 领域宪章示例（集成电路材料）
examples/evals/     # golden set 示例与字段说明
```

## 边界与未验证项（0.1.0）

- 领域外请求靠系统提示词约束拒绝；0.1 没有独立的内容分类器。
- 飞书只支持 **Webhook 事件订阅**模式（需要公网 HTTPS 回调）；长连接模式与企业微信适配在路线图中。加密事件需要 `xiaomai[crypto]`。
- 微信公众号只支持**明文/兼容模式**。个人微信通过腾讯 iLink Bot 长轮询接入（需自备 bot token 并设置 `WEIXIN_TOKEN` / `WEIXIN_BASE_URL`）；Wechaty、hook 类非官方协议不接入。
- 渠道协议用官方文档的报文夹具与本地模拟 HTTP 验证，**没有用真实飞书应用/公众号凭据做过线上联调**（仓库不含任何凭据）。第一次真实接入请对照 [docs/deployment.md](docs/deployment.md) 逐步操作。
- 本地磁盘的绝对防篡改不在承诺范围内；机制提供的是可发现性（见 [ADR-0001](docs/adr/0001-domain-genome-lock.md)）。
- 默认 `eval` 只评确定性检索，不判断回答质量；`--answers` 才调用配置的模型。评测集需要按领域自行准备，示例 8 题只作模板。
- `/metrics` 为进程内累计值（重启清零），`backup` 是离线整目录快照，不做增量或定时调度；恢复要求目标目录不存在或为空。

## 文档

| 文档 | 内容 |
|---|---|
| [docs/architecture.md](docs/architecture.md) | 定位、原则、架构图、核心流程、领域不可变六道锁、威胁模型、扩展点、路线图 |
| [docs/design.md](docs/design.md) | 数据模型、存储布局、模块接口、渠道协议、错误类型、CLI 规范、并发、测试策略 |
| [docs/evolution.md](docs/evolution.md) | 进化范围、触发、提案格式、校验规则、账本与回滚、失败模式 |
| [docs/code-style.md](docs/code-style.md) | Python 代码规范、类型、边界、错误处理、安全、测试、提交与评审 |
| [docs/deployment.md](docs/deployment.md) | 安装、初始化、配置、飞书/公众号接入、公网暴露、评测巡检、备份迁移 |
| [docs/adr/](docs/adr/) | 三份架构决策记录：领域锁、零依赖、有界进化 |

## 参与贡献

欢迎 Issue 与 PR。开始前请阅读 [CONTRIBUTING.md](CONTRIBUTING.md)、[CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) 与 [SECURITY.md](SECURITY.md)；安全漏洞请使用 GitHub 私密漏洞报告，不要开公开 Issue。引用本项目时见 [CITATION.cff](CITATION.cff)。

## License

[MIT](LICENSE)
