# 详细设计

> 对应 0.1.0 实现。架构全景见 [architecture.md](architecture.md)，进化细则见 [evolution.md](evolution.md)。

## 1. 设计约束

1. **运行期零第三方依赖**：只用 Python ≥ 3.11 标准库（`tomllib`、`urllib.request`、`http.server`、`sqlite` 不用、`hmac`、`hashlib`、`threading`）。
2. **可选依赖只有两个**：`cryptography`（解密飞书加密事件，缺失时明确报错并跳过该模式）、`ruff`（开发期 lint）。
3. **数据格式**：配置与领域宪章用 TOML；锁、记忆、账本、快照用 JSON/JSONL；技能用 `SKILL.md` + `+++` 包裹的 TOML front matter。
4. **所有外部输入都是不可信的**：webhook 请求体、LLM 返回的 JSON、环境变量；都要验签/限长/校验后再用。
5. **写文件一律原子替换**：同目录临时文件 + `fsync` + `os.replace`；密钥文件权限 `0600`。

## 2. 数据模型

### 2.1 `domain.toml`（初始化后不可变）

| 字段 | 类型 | 约束 | 说明 |
|---|---|---|---|
| `version` | int | ≥ 1 | 宪章格式版本 |
| `name` | str | 1–80 字 | 领域名称，进入提示词 |
| `slug` | str | `^[a-z][a-z0-9-]{1,40}$` | 稳定标识，也是领域标签之一 |
| `mission` | str | ≥ 10 字 | 领域使命 |
| `principles` | list[str] | 至少 1 项 | 工作原则 |
| `vocabulary` | list[str] | 至少 1 项 | 领域关键词，用于相关性打分 |
| `metrics` | list[str] | 可空 | 领域成效指标（展示用） |
| `scope.in_scope` | list[str] | 至少 1 项 | 范围内主题 |
| `scope.out_of_scope` | list[str] | 至少 1 项 | 范围外主题 |
| `evolution.memory_budget_chars` | int | 500–200000，默认 6000 | 全部记忆正文总字数上限 |
| `evolution.max_skills` | int | 1–500，默认 40 | 技能数量上限 |
| `evolution.min_relevance_score` | float | 0–1，默认 0.5 | 准入相关性阈值 |
| `evolution.max_memory_entry_chars` | int | 20–10000，默认 400 | 单条记忆正文上限 |
| `evolution.max_skill_body_chars` | int | 100–100000，默认 8000 | 技能正文上限 |

缺必填字段、类型不对、取值越界均在 `init` 时报 `ConfigError`（不产生任何文件）。

### 2.2 `lock.json`

```json
{
  "format": 1,
  "algorithm": "sha256",
  "genome_version": 1,
  "domain_hash": "<sha256(domain.toml 原始字节) 的十六进制>",
  "locked_at": "2026-12-30T16:00:00Z",
  "signature": "<HMAC-SHA256(key=instance_key 原始字节, msg=domain_hash 字符串) 十六进制>"
}
```

- `.instance_key`：`secrets.token_hex(32)` + 换行，权限 `0600`。
- 校验必须同时通过：字节哈希一致 + HMAC 常量时间比对 + 账本链校验。
- `domain.toml` 的**任何字节变化**（包括空白）都会导致校验失败，这是有意为之。

### 2.3 `config.toml`

```toml
[llm]
provider = "openai-compatible"   # 目前仅支持该值
base_url = "https://api.openai.com/v1"
model = "gpt-4o-mini"
api_key_env = "XIAOMAI_LLM_API_KEY"
temperature = 0.3
max_tokens = 1200
timeout_s = 60
json_mode = false                # true 时附带 response_format={"type":"json_object"}

[agent]
history_messages = 20            # 进入提示词的历史消息条数（用户+助手各计 1）
max_tool_rounds = 4

[evolution]
auto = false
every_turns = 6                  # 待处理消息数达到该值自动触发（消息条数，非轮数）
max_transcript_messages = 60
snapshot_keep = 20               # 自动保留最近 N 份快照，更旧的自动删除

[server]
host = "127.0.0.1"
port = 8765

[channels.feishu]
enabled = false
app_id_env = "FEISHU_APP_ID"
app_secret_env = "FEISHU_APP_SECRET"
verification_token_env = "FEISHU_VERIFICATION_TOKEN"
encrypt_key_env = "FEISHU_ENCRYPT_KEY"

[channels.wechat]
enabled = false
token_env = "WECHAT_TOKEN"
app_id_env = "WECHAT_APP_ID"
app_secret_env = "WECHAT_APP_SECRET"
reply_timeout_s = 4.0
```

- 所有密钥只以「环境变量名」形式出现在配置里；值的读取在真正用到时（LLM 调用、构造渠道）进行，缺失即报 `ConfigError`。
- 字段缺失用默认值填充；未知字段忽略并保留在原始字典里（向前兼容）。
- 模型 base URL 去掉末尾 `/` 后拼接 `/chat/completions`。

### 2.4 记忆

`memory/memory.json`：

```json
{
  "version": 1,
  "updated_at": "2026-12-30T16:00:00Z",
  "entries": [
    {
      "id": "M-1a2b3c4d",
      "kind": "fact",
      "text": "……",
      "tags": ["ald", "precursor"],
      "confidence": 0.8,
      "pinned": false,
      "source": "agent | evolution | manual",
      "created_at": "…",
      "updated_at": "…"
    }
  ]
}
```

- `id = "M-" + uuid4().hex[:8]`；`kind ∈ fact | preference | lesson`；`tags` 小写去重且非空；`confidence ∈ [0, 1]`。
- 预算：`sum(len(e.text))` ≤ `memory_budget_chars`，在 `add` / `replace` 时检查，超限抛 `ValidationError`。
- `memory/MEMORY.md` 由 `render_markdown()` 在每次写操作后重写，只读展示用途。
- 召回 `search(query, limit)`：查询切分为 ASCII 词与中文二元组；命中 tag 计 2 分，命中正文按出现计 1 分，乘 `(0.5 + 0.5 × confidence)`；`pinned` 条目优先，再按分数降序、时间倒序取前 `limit`。`pinned` 条目在 `MEMORY.md` 标「置顶」、在提示词里标 `pinned`。

### 2.5 技能

`skills/<name>/SKILL.md`：

```markdown
+++
name = "ald-precursor-selection"
description = "为给定工艺窗口挑选 ALD 前驱体的检查清单"
when_to_use = "用户询问 ALD 前驱体选型、蒸气压或热稳定性对比时"
domain_tags = ["ald", "precursor"]
version = 2
origin = "evolved"
created_at = "2026-12-30T16:00:00Z"
updated_at = "2026-12-31T09:00:00Z"
+++

正文（Markdown）
```

- front matter 以行首 `+++` 开始和结束，用 `tomllib.loads` 解析；写入时字符串/列表按 JSON 风格转义（合法 TOML）。
- `origin ∈ genesis | evolved | manual`；`create` 写入 `version=1`；`update` 时 `version += 1`，保留 `origin` 与 `created_at`。
- 技能索引只返回 `name`、`description`、`when_to_use`；正文按名读取。
- 领域标签校验：`domain_tags` 至少一个命中 `{slug} ∪ vocabulary`（小写比较）。
- 数量上限 `max_skills` 只约束新建。

### 2.6 账本与状态

- `evolution/ledger.jsonl` 每行：`{"seq": int, "ts": str, "prev_hash": str, "hash": str, "record": object}`；`hash = sha256(canonical_json({"seq","ts","prev_hash","record"}))`；`canonical_json` 为 `sort_keys=True, separators=(",", ":"), ensure_ascii=False`；第 0 条 `prev_hash` 为 64 个 `0`。
- 校验规则：seq 从 0 连续递增；`prev_hash` 等于上一条 `hash`；重新计算的 `hash` 等于记录值；空行/坏 JSON 直接报 `LedgerIntegrityError`。
- 账本缺失视为完整性失败（`init` 一定写入 `genesis`，所以正常实例不会缺失）。
- `evolution/state.json`：`{"sessions": {"<session_id>": <processed_message_count>}}`。
- 会话文件 `sessions/<safe>-<sha256(session_id)[:16]>.jsonl`，每行 `{"ts", "role": "user|assistant", "content"}`；`safe` 为把非 `[A-Za-z0-9_.-]` 字符替换为 `_` 并截断到 48 字符。

## 3. 模块接口

### 3.1 `domain.py`

```python
@dataclass(frozen=True) class Scope: in_scope: tuple[str, ...]; out_of_scope: tuple[str, ...]
@dataclass(frozen=True) class EvolutionPolicy: ...  # 2.1 的五个字段
@dataclass(frozen=True) class DomainGenome:
    version, name, slug, mission, principles, vocabulary, metrics, scope, evolution
    tags -> frozenset[str]   # {slug} ∪ 小写 vocabulary
    to_summary() -> str      # 供提示词/CLI 使用的宪章摘要

parse_genome(toml_text: str) -> DomainGenome            # 结构/取值校验，失败抛 ConfigError
init_instance(home: Path, domain_path: Path) -> dict    # 加锁并初始化全部目录；已存在锁则抛 DomainLockError
verify_instance(home: Path) -> DomainGenome             # 哈希 + HMAC + 账本，失败抛 DomainLockError
read_lock(paths: InstancePaths) -> dict
```

`init_instance` 中途失败会清理本次写入：新目录整体删除；已存在目录只删除本次新增的文件与新建子目录，保留原有文件，清理后可直接重跑 `init`。

### 3.2 `config.py` / `paths.py`

```python
@dataclass(frozen=True) class InstancePaths:   # at(root) 构造；含全部文件路径属性；ensure_dirs() 建目录
@dataclass class Config: llm, agent, evolution, server, channels  # from_dict / load_config(path)
DEFAULT_CONFIG_TOML: str                       # init 时写入的完整默认配置
required_env(name: str, purpose: str) -> str   # 缺失抛 ConfigError
optional_env(name: str) -> str
```

### 3.3 `memory.py` / `skills.py`

```python
class MemoryStore:
    __init__(paths, budget_chars, slug)
    list() -> list[MemoryEntry]; get(id) -> MemoryEntry | None; texts() -> list[str]
    add(kind, text, tags, confidence, source, pinned=False) -> MemoryEntry
    replace(id, *, kind=None, text=None, tags=None, confidence=None, source=None) -> MemoryEntry
    remove(id) -> None
    search(query, limit=5) -> list[MemoryEntry]
    render_markdown() -> str; render_for_prompt() -> str; total_chars() -> int
    export_state() -> dict; import_state(state) -> None

class SkillStore:
    __init__(skills_dir, genome)
    list() -> list[Skill]; get(name) -> Skill | None; exists(name) -> bool
    create(skill) -> Skill; update(name, *, description, when_to_use, domain_tags, body) -> Skill
    delete(name) -> None
    index_for_prompt() -> str; search(query, limit=5) -> list[Skill]
    export_state() -> list[dict]; import_state(skills) -> None
```

两个 Store 都是线程安全的（可重入锁），写操作原子落盘。运行时 `Runtime` 给 `MemoryStore`、`SkillStore`、`SessionStore` 与 `EvolutionEngine` 注入同一把实例级 `RLock`，保证跨对象的快照→应用与 `remember` 不会交错。

### 3.4 `validator.py`

```python
@dataclass(frozen=True) class ValidationResult: ok: bool; score: float; reasons: tuple[str, ...]; tags: tuple[str, ...]
class Validator:
    relevance(text: str, tags: Sequence[str]) -> float
    validate_memory(kind, text, tags, confidence, existing_texts=()) -> ValidationResult
    validate_skill(name, description, when_to_use, domain_tags, body) -> ValidationResult
```

规则见 [evolution.md](evolution.md) §5。校验器不读写存储、不调 LLM。

### 3.5 `evolution.py`

```python
@dataclass class MemoryProposal: op, target_id, kind, text, tags, confidence, reason
@dataclass class SkillProposal:  op, name, description, when_to_use, domain_tags, body, reason
@dataclass class Proposal: memory: list[MemoryProposal]; skills: list[SkillProposal]; notes: str
@dataclass class EvolutionReport: status, sessions, accepted, rejected, snapshot, message  # to_dict()

class EvolutionEngine:
    run(session_id=None, dry_run=False) -> EvolutionReport
    rollback(snapshot_id: str) -> EvolutionReport
    pending(session_id: str) -> int                  # 待处理消息条数
    has_pending(session_id: str) -> bool
```

- 解析 LLM 输出：去掉 ``` 围栏，取第一个 `{` 到最后一个 `}`，`json.loads`；`memory`/`skills` 必须存在且为列表，条目不合法则整批判非法（`invalid_shape`）；`memory`/`skills` 可为空数组。调用模型时显式传 `json_mode=True`。
- 提案中的 `confidence` 默认 0.7，越界在 Validator 拒绝；`tags`/`domain_tags` 非列表则视为空表。
- 快照 ID：`<UTC 紧凑时间>-<4 位随机十六进制>`，如 `20261230T160000Z-a1b2`。
- 快照保留：每次创建快照后按 `[evolution] snapshot_keep`（默认 20）自动删除更旧的快照；也可用 `xiaomai prune --keep N` 手动清理。

### 3.6 `agent.py` / `tools.py` / `llm.py`

```python
class LLM(Protocol):
    def chat(messages, *, tools=None, temperature=None, max_tokens=None, json_mode=False) -> LLMResponse
@dataclass class ToolCall: id, name, arguments  # arguments 为 JSON 字符串
@dataclass class LLMResponse: content: str; tool_calls: list[ToolCall]
class OpenAICompatLLM:  # base_url, model, api_key_env, temperature, max_tokens, timeout_s, json_mode, http
    @classmethod from_config(llm_cfg, http) -> OpenAICompatLLM

@dataclass class ToolSpec: name, description, parameters(dict), handler
class ToolRegistry: register(spec); specs() -> list[dict]; call(name, arguments: str) -> str

class Agent:
    __init__(genome, memory, skills, llm, config, validator, ledger, sessions)
    system_prompt(now: str, channel: str | None = None) -> str
    reply(session_id: str, text: str, channel: str | None = None) -> str
```

- `Agent.reply`：历史取最近 `history_messages` 条 → 调 LLM → 若返回 `tool_calls` 则逐个执行（同名工具多次调用按顺序），把 assistant(tool_calls) 与 tool 结果追加进本次消息列表后继续；超过 `max_tool_rounds` 轮仍有工具调用则再请求一次并**不带工具**，强制收敛为文本。最终文本追加写入会话（先 user 后 assistant）。
- 工具结果一律为字符串：`recall` 返回 `{"matches":[{id,kind,text,tags,confidence}]}`；`skill_view` 返回正文（成功）或 `{"error":"…"}`；`remember` 返回 `{"stored":"M-…","snapshot":"…"}` 或 `{"error":"…"}`；未知工具/参数非 JSON 对象返回 `{"error":"…"}`。
- `remember` 成功前先调用 `EvolutionEngine.create_snapshot()`，处理器追加账本 `memory.agent_add`（`source="agent"`，`payload.snapshot` 记快照 ID）。
- `OpenAICompatLLM.chat`：POST `{base_url}/chat/completions`，body 含 `model`、`messages`、`temperature`、`max_tokens`，有工具时含 `tools`；非 2xx 或响应结构不符抛 `LLMError`（错误信息不含请求头/密钥）。密钥在调用时从 `api_key_env` 读取，缺失抛 `ConfigError`。

### 3.7 `channels/base.py`

```python
@dataclass class InboundMessage: channel, message_id, chat_id, user_id, text
@dataclass class WebhookResponse: status, headers, body; json(...)/text(...) 类方法

class WebhookChannel(ABC):
    name: str
    dispatcher: Callable[[InboundMessage], str] | None
    def handle_http(method, headers: Mapping[str,str], body: bytes) -> WebhookResponse
    def send(inbound, text: str) -> None
    def close() -> None
```

`server.build_channels` 负责构造已启用的渠道并把 `dispatcher` 设为 `runtime.handle_message(...)`。请求头名称一律按小写查找。

### 3.8 渠道设计

#### 飞书（`channels/feishu.py`）

- 端点：`POST /webhooks/feishu`。构造时要求 `app_id`、`app_secret`、`verification_token` 三个环境变量非空，否则 `ConfigError`。
- 验签：配置了 `encrypt_key` 时校验 `X-Lark-Signature = sha256(timestamp + nonce + encrypt_key + body_str)`，并要求 `X-Lark-Request-Timestamp` 在 ±300 秒内；否则仅校验 token。`url_verification` 的 `token` 必须等于 `verification_token`，通过返回 `{"challenge": ...}`，否则 401。
- 加密事件：body 为 `{"encrypt": "<base64>"}` 时用 `AES-256-CBC`（key = sha256(encrypt_key)，iv 为密文前 16 字节，PKCS#7 去填充）解密，依赖可选包 `cryptography`；未安装或解密失败抛 `ChannelError`（HTTP 500，日志记录原因）。
- 事件：`header.event_type == "im.message.receive_v1"`，且 `event.sender.sender_type == "user"`，`event.message.message_type == "text"`；正文从 `event.message.content` 的 JSON 取 `text`，去掉 `@_user_\d+` 提及。按 `header.event_id`（缺省用 `message_id`）做去重（内存表上限 2048）。
- 响应：校验通过即返回 200 `{"code": 0}`，把分发与回复交给后台线程池（默认 2 线程），不阻塞飞书回调。`close()` 等待在途任务结束。
- 发送：`tenant_access_token` 缓存（提前 300 秒刷新）；优先 `POST /open-apis/im/v1/messages/{message_id}/reply`，无 `message_id` 时 `POST /open-apis/im/v1/messages?receive_id_type=chat_id`；`msg_type="text"`，`content=json.dumps({"text": text})`；响应 `code != 0` 抛 `ChannelError`。文本超 8000 字符截断并加 `…`。

#### 微信公众号（`channels/wechat.py`）

- 端点：`/webhooks/wechat`。构造时要求 `token`、`app_id`、`app_secret` 环境变量非空。仅支持明文/兼容模式：查询参数 `encrypt_type=aes` 时返回 400 并记录日志。
- 签名：`sha1("".join(sorted([token, timestamp, nonce])))` 与 `signature` 常量时间比较，且 `timestamp` 必须在当前时间 ±300 秒内；不通过返回 403。
- `GET`：校验通过返回 `echostr` 纯文本。
- `POST`：解析 XML（`ToUserName`、`FromUserName`、`CreateTime`、`MsgType`、`Content`、`MsgId`）。有 `MsgId` 时先查有界内存 LRU（上限 2048）：重复消息直接返回 `success`，不再分发/调用 LLM；新消息才继续处理。非 `text` 类型直接返回被动回复「目前只支持文字消息。」；空内容不回复。
- 处理：提交线程池并等待 `reply_timeout_s`（默认 4.0 秒）。按时完成 → 返回被动回复 XML；超时 → 立即返回 `success`，任务完成后的回调再调用客服消息接口把答复补发（需要公众号具备客服消息权限，且用户 48 小时内有互动）。
- 发送：`access_token` 缓存（提前 300 秒刷新），`POST /cgi-bin/message/custom/send?access_token=…`，body `{"touser": openid, "msgtype": "text", "text": {"content": text}}`；`errcode != 0` 抛 `ChannelError`。正文按 UTF-8 截断到 2000 字节并加 `…`。
- 被动回复 XML 中的 `Content` 做 CDATA 安全处理（`]]>` 拆分转义）。

### 3.9 `llm.py` / `http.py`

```python
@dataclass class HttpResponse: status: int; headers: dict[str,str]; body: bytes; json() -> object; text() -> str
class HttpClient:
    def __init__(user_agent=None, *, max_response_bytes=4 * 1024 * 1024)
    def request(method, url, *, headers=None, json_body=None, data=None, timeout=30) -> HttpResponse
```

- `urllib.request` 实现；HTTP 4xx/5xx 不抛异常而是返回 `HttpResponse`（由调用方判断）；连接失败/超时抛 `HttpRequestError`。
- 不跟随 3xx 重定向：遇到重定向直接抛 `HttpRequestError`，避免 `Authorization` 等敏感请求头被转发到其他主机。
- 响应体上限 4 MiB（`HttpClient(max_response_bytes=...)` 可调），超限抛 `HttpRequestError`，不会无限读入内存。
- 默认头 `User-Agent: xiaomai/<version>`；`json_body` 自动 `Content-Type: application/json; charset=utf-8`。测试用 `FakeHttp` 实现同一 `request` 方法注入。

### 3.10 `runtime.py` / `server.py`

```python
class Runtime:
    @classmethod open(home: Path, *, llm=None, http=None) -> Runtime   # 校验领域与账本后组装
    handle_message(channel, chat_id, user_id, text) -> str             # web 入口：异常兜底为固定致歉
    chat(text, session_id="cli:local") -> str                          # CLI 入口：异常向上抛
    evolve(session_id=None, dry_run=False) -> EvolutionReport
    rollback(snapshot_id) -> EvolutionReport
    status() -> dict
    wait_for_evolution(timeout=None) -> None
    close() -> None

class WebhookServer:
    __init__(runtime, channels: dict[str, WebhookChannel] | None = None, http=None)
    start() -> tuple[str, int]      # 绑定并后台线程 serve_forever，返回实际地址与端口
    serve_forever() -> None         # 前台阻塞（CLI serve）
    close() -> None                 # 停服务、关渠道线程池、关 Runtime
```

- 路由：`GET /health`（200 JSON：`status`、`version`、`domain`、`domain_hash` 前 12 位、`channels`、`uptime_s`）；`GET/POST /webhooks/feishu`；`GET/POST /webhooks/wechat`；其余 404 JSON；请求体上限 1 MiB，超限 413。
- 渠道抛出的异常在 HTTP 层捕获，记日志，返回 500 `{"error":"internal error"}`，不返回堆栈。
- `port = 0` 时由系统分配，`start()` 返回实际端口（测试用）。

## 4. 错误类型

| 异常 | 触发场景 | CLI 表现 |
|---|---|---|
| `ConfigError` | 宪章字段非法、缺环境变量、配置结构错误 | 打印 `错误：…`，退出码 1 |
| `DomainLockError` | 未初始化、重复初始化、哈希/HMAC 不符 | 同上；`serve` 拒绝启动 |
| `ValidationError` | 记忆/技能结构或预算不满足（含工具调用被拒） | 工具结果里返回；进化里记为拒绝 |
| `StoreError` | 存储文件损坏、技能文件格式错误 | 退出码 1 |
| `LedgerIntegrityError` | 账本断裂、缺失、非法行 | 退出码 1 |
| `LLMError` | LLM HTTP 非 2xx、超时、响应结构错误 | `chat` 退出码 1；`handle_message` 返回致歉 |
| `HttpRequestError` | 通用 HTTP 连接失败 | 由调用方转为 `LLMError` / `ChannelError` |
| `ChannelError` | 渠道验签失败、加解密失败、发送 API 报错 | HTTP 层转 4xx/5xx 或记录日志 |

## 5. CLI 规范

全局参数：`--home DIR`（默认 `$XIAOMAI_HOME` 或 `~/.xiaomai`）。

| 命令 | 参数 | 行为 |
|---|---|---|
| `init` | `--domain FILE` | 校验并锁定领域，创建目录、配置、记忆/技能存储、创世技能、创世账本；输出路径与完整指纹 |
| `verify` | — | 校验领域锁与账本链；输出领域名、完整指纹、账本条数；失败退出 1 |
| `status` | — | 只读汇总：领域、记忆条数/字数/预算、技能数与名称、会话数、账本头哈希、模型、渠道开关 |
| `chat` | `TEXT...`、`--session ID` | 单次对话，打印回复；默认会话 `cli:local` |
| `evolve` | `--session ID`、`--dry-run`、`--rollback SNAPSHOT_ID` | 运行一轮进化或回滚；打印逐条接受/拒绝与快照 ID |
| `prune` | `--keep N` | 清理旧快照，只保留最近 N 份（默认读取 `config.toml [evolution] snapshot_keep`）；打印删除数与剩余数 |
| `serve` | — | 前台启动 webhook 服务；打印监听地址；`Ctrl-C` 正常退出 |

退出码：0 成功；1 业务/校验失败；2 参数错误（argparse 默认）；130 键盘中断。

## 6. 并发模型

- 进程模型：单进程多线程。`WebhookServer` 用 `ThreadingHTTPServer`，每个请求一线程。
- 每个渠道自带 `ThreadPoolExecutor(max_workers=2)` 处理耗时任务（飞书全异步；微信等 4 秒）。
- `MemoryStore`、`SkillStore`、`SessionStore` 共享同一把实例级 `RLock`，`Ledger` 另有自己的追加锁；文件写入原子替换。
- `EvolutionEngine.run` 用运行锁串行整轮进化（LLM 调用在状态锁之外，不阻塞对话）；快照→应用→记账与回滚在状态锁内完成；`remember` 在同一把状态锁内完成校验→快照→写入→记账。
- LLM 客户端与 HTTP 客户端无共享可变状态（除 token 缓存的锁）。

## 7. 测试策略

全部用标准库 `unittest`，不访问外网、不读真实 `~/.xiaomai`；每个用例使用 `tempfile.TemporaryDirectory` 与示例宪章初始化独立实例。

| 层 | 文件 | 关键断言 |
|---|---|---|
| 领域锁 | `test_domain.py` | 初始化产物齐全；改宪章字节、改 lock 哈希、改签名、删 key、删账本均失败；替换另一领域的合法账本因创世 `domain_hash` 不一致失败；重复 init 拒绝；坏宪章拒绝 |
| 存储 | `test_memory.py`、`test_skills.py` | 增改删、预算、持久化、渲染、召回；技能往返、版本递增、上限、领域标签 |
| 校验器 | `test_validator.py` | 打分公式、阈值、长度/标签/置信度、密钥扫描、自修改扫描、去重 |
| 进化 | `test_evolution.py` | 混合提案（合法 + 越界 + 密钥 + 重复 + 改领域）逐条裁决；水位推进与跳过；dry-run 零副作用；坏 JSON；预算拒绝；快照回滚 |
| 代理 | `test_agent.py` | 提示词含宪章/记忆/技能；工具调用循环；`remember` 通过（带快照、可按快照回滚）与拒绝；工具轮次上限；历史裁剪与会话落盘；状态锁共享 |
| LLM/HTTP | `test_llm.py` | 请求头/体字段、工具 schema、响应解析、非 2xx 转 `LLMError`、缺密钥报 `ConfigError`；真实本地服务器验证拒绝重定向（不转发 Authorization）与响应体大小上限 |
| 提示词/工具函数 | `test_prompts.py`、`test_util.py` | 提示词包含领域宪章/记忆/技能/渠道与进化约束；时间、哈希、规范 JSON、原子写入、标签/分词/截断 |
| 渠道 | `test_feishu.py`、`test_wechat.py` | 挑战、token/签名校验、时间窗过期拒绝、加密事件（有 `cryptography` 时）、事件解析与去重、回复 API 调用；微信签名、echostr、MsgId 重复只分发一次、XML 往返、超时转客服消息 |
| 服务与端到端 | `test_server.py`、`test_e2e.py` | `/health`、404/405/413；真实 socket 起服务，模拟微信与飞书回调走完「回消息 → 自动/手动进化 → 记忆增长 → verify 通过」 |

验收门槛（本地与 CI 相同）：`ruff check .` 通过、全部单测通过（有 `cryptography` 时包含加密事件用例）、`scripts/smoke.py` 用真实 HTTP 打 mock LLM 跑通 `init → chat（工具调用）→ evolve → verify → serve /health → rollback → 篡改检测`。

## 8. 决策记录

- [ADR-0001 领域宪章初始化即锁定](adr/0001-domain-genome-lock.md)
- [ADR-0002 核心零第三方依赖](adr/0002-zero-dependency-core.md)
- [ADR-0003 有界进化：记忆 + 技能 + 账本](adr/0003-bounded-evolution.md)
