# 代码规范

> 适用于 `src/xiaomai/`、`tests/`、`scripts/`。提交前跑 `make check`（lint + 单测 + 冒烟）。

## 1. 语言与依赖

- Python ≥ 3.11；语法上限以 `pyproject.toml` 的 `target-version = "py311"` 为准，不使用 3.12+ 才有的特性（如 `type X = ...`）。
- 运行期只用标准库。新增运行期依赖需要在 PR 描述里写明理由并同步修改本文件与 `docs/adr/`。
- 可选依赖只能按需导入（函数内部 `try: import cryptography`），缺失时给出可操作的中文报错，不影响核心功能。

## 2. 格式（ruff 统一）

- 4 空格缩进；行宽 ≤ 100；UTF-8；LF 换行；文件末尾留一个换行。
- `ruff` 规则集：`E`、`F`、`I`（导入排序）、`UP`（pyupgrade）、`B`（bugbear）、`SIM`（简化）；`E501` 由格式化器保证，不额外忽略其它规则。必要时用 `# noqa: <code>` 并附一句原因，能改代码就不加 noqa。
- 导入分三组，组间空行：标准库 → 第三方（可选依赖）→ 本项目。禁止通配符导入。
- 字符串优先双引号；需要插值时用 f-string；多行文本用括号包裹的隐式拼接，不写超长单行。

## 3. 类型

- 所有公开函数、方法、数据类字段必须有类型标注；模块首行 `from __future__ import annotations`。
- 数据结构用 `@dataclass`（不可变数据用 `frozen=True`）；接口用 `typing.Protocol`；避免裸 `Any`，只在 JSON 边界（`dict[str, Any]`）出现并立即窄化。
- 集合类型写 `list[str]` / `dict[str, object]`，不写 `List` / `Dict`。
- 可空返回值显式写 `X | None`；不用可变默认参数。

## 4. 命名

| 对象 | 约定 | 例 |
|---|---|---|
| 模块/包 | 小写、单词 | `validator.py`、`channels/feishu.py` |
| 类 | PascalCase | `MemoryStore`、`DomainLockError` |
| 函数/变量 | snake_case，动词开头 | `validate_memory`、`render_for_prompt` |
| 常量 | UPPER_SNAKE | `DEFAULT_CONFIG_TOML`、`MAX_BODY_BYTES` |
| 私有成员 | 单下划线前缀 | `_read_entries`、`_decrypt_feishu` |
| 技能名 | 小写连字符，2–64 字符 | `ald-precursor-selection` |
| 会话 ID | `<channel>:<chat_id>` | `feishu:oc_xxx` |

## 5. 模块边界

- 依赖方向：`cli` / `server` → `runtime` → `agent` / `evolution` → `memory` / `skills` / `validator` / `ledger` / `llm`。低层模块不得反向导入高层。
- `usage.py` 仅依赖 `util` / `errors`；`capacity.py` 只读 `memory`/`skills` 与 `usage`；`evaluation.py` 只在函数内调用传入的 `Runtime`；`backup.py` 依赖 `domain`/`config`/`errors`；`metrics.py` 只渲染传入的字典，不直接读存储。
- `domain.py`、`memory.py`、`skills.py`、`validator.py` 不导入 `agent`、`evolution`、`channels`、`server`、`cli`。
- `channels/*` 只依赖 `channels/base.py`、`config.py`、`errors.py`、`http.py`，不直接调用 `Agent`；入站消息经 `dispatcher` 回调交给 `Runtime`。
- 提示词全部集中在 `prompts.py`，其它模块不内联长提示词。
- 模块导入时不做 I/O、不读环境变量、不发网络请求。
- 不用模块级可变全局状态；单例式对象（Store、Ledger）通过构造函数注入。

## 6. 错误处理

- 自定义异常统一继承 `XiaomaiError`（定义在 `errors.py`）；捕获时只捕获具体类型，禁止裸 `except:` 与吞掉异常。
- 面向用户的错误消息用中文、说清「哪里错了 + 怎么办」；不拼接密钥、token、请求头或整个响应体。
- 边界处转换异常：LLM 的 `HttpRequestError` → `LLMError`；渠道发送失败 → `ChannelError`；HTTP 处理线程兜底记录日志并返回固定错误。
- 工具处理器抛出的异常由 `ToolRegistry.call` 转成 `{"error": "..."}` 字符串，不中断代理循环。
- 后台线程必须捕获异常并 `logger.exception`，不允许静默死亡。

## 7. 安全与数据

- 密钥、token、密码只能从环境变量读取；配置与日志里只出现变量名。不得写入仓库、测试夹具或错误信息。
- 所有 webhook 输入先验签/校验 token，再解析；请求体限 1 MiB；XML/JSON 解析异常按 400 处理。
- 写文件用 `util.atomic_write_text` / `atomic_write_bytes`；密钥类文件权限 `0600`。
- 对账本、锁文件的校验失败必须显式抛出，不允许「修复后继续」。
- 日志用 `logging.getLogger("xiaomai.<module>")`；`print` 只允许出现在 `cli.py` 的命令输出里。

## 8. 测试

- 框架：标准库 `unittest`；文件名 `test_*.py`，类 `XxxTest`，方法 `test_开头`；每个测试自建临时实例，不共享状态、不访问网络。
- 外部依赖用注入替身：`FakeLLM`（脚本化响应队列，线程安全）、`FakeHttp`（记录请求并按键返回 `HttpResponse`）、`FakeExecutor` 不需要——直接用真实线程池并 `close()` 等待。
- 每个 bug 修复先补一个会失败的用例；每个新校验规则至少一个通过用例 + 一个拒绝用例。
- 断言拒绝时检查原因关键字（如「领域相关性」「密钥」），不只断言 `ok is False`。
- 测试不依赖当前时间的具体值；需要时间断言时只检查格式或排序。
- 不 mock 标准库文件系统；用 `tempfile.TemporaryDirectory` 跑真实读写。

## 9. 文档与注释

- 模块顶部写 1–3 行英文 docstring 说明职责；公开类/函数写简短英文 docstring（做什么、返回什么、抛什么）。
- 注释解释「为什么」，不复述代码；涉及安全或不变量的地方必须写清约束（如「domain.toml 字节变化即失败，这是有意为之」）。
- 面向用户的文本（提示词、CLI 输出、错误消息）与仓库文档用中文；代码标识符、docstring、注释、提交信息用英文。
- 行为、配置字段、CLI 变更必须同步更新 `docs/`；改数据格式同时更新 `docs/design.md` 与示例。

## 10. 提交与评审

提交信息遵循 Conventional Commits：`feat:`、`fix:`、`docs:`、`test:`、`refactor:`、`chore:`；祈使句、≤ 72 字符、说明「为什么」而非罗列文件。PR 描述写清：改了什么、怎么验证、未验证的部分。

评审清单：

- [ ] 没有新增运行期依赖 / 没有把密钥写进文件或日志
- [ ] 领域锁定路径没有被打开新的写入口（宪章、锁、校验器规则）
- [ ] 外部输入都经过验签/限长/类型校验
- [ ] 新增/修改行为有对应测试，`make check` 通过
- [ ] 文档与实现一致（命令、字段、默认值、错误消息）
