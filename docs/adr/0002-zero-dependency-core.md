# ADR-0002：核心零第三方依赖

- 状态：已采纳（2026-12-30）
- 影响：`pyproject.toml`、全部核心模块、测试与 CI

## 背景

目标环境是本机或小型服务器，希望 `git clone` 后无需解决依赖即可运行与测试；同时公网部署面越小越好，少一个依赖就少一份供应链风险。常见需求（TOML 解析、HTTP 客户端/服务端、HMAC、哈希、线程池）在 Python 3.11+ 标准库里都已有稳定实现。

## 决策

1. 运行期 `dependencies = []`；配置与宪章使用 TOML（`tomllib` 只读解析，写出由模板/序列化函数完成）；技能 front matter 同样用 TOML。
2. HTTP 客户端用 `urllib.request` 封装为 `HttpClient`，可注入 `FakeHttp`；webhook 服务用 `http.server.ThreadingHTTPServer`。
3. 测试用 `unittest`，不引入 pytest。
4. 只有飞书「事件加密」需要 AES，作为可选依赖 `xiaomai[crypto]`（`cryptography`），缺失时在运行时给出明确中文报错；开发期依赖只有 `ruff` 与 `cryptography`。
5. 放弃 YAML：需要额外依赖，而 TOML 足以表达配置、宪章与技能元数据。

## 后果

- 好处：零安装即可 `PYTHONPATH=src python3 -m unittest`；部署包体小；没有依赖版本冲突。
- 代价：没有现成 Web 框架的便利（路由、中间件需自己写少量代码）；TOML 的嵌套表达力弱于 YAML（当前结构够用）。
- 约束：新增运行期依赖必须在 PR 中说明理由并更新本 ADR 与 `docs/code-style.md`。
