# 部署与渠道接入

## 1. 安装

```bash
git clone https://github.com/zackzou/xiaomai.git
cd xiaomai
python3 -m venv .venv && . .venv/bin/activate
pip install -e ".[crypto]"        # crypto 可选：只有飞书事件开启加密时才需要
```

要求 Python ≥ 3.11；核心无第三方运行依赖。

## 2. 初始化实例

领域宪章一旦初始化就不可更改，**先改宪章，再 init**：

```bash
cp examples/domains/ic-materials/domain.toml /tmp/my-domain.toml
# 按需编辑 /tmp/my-domain.toml：名称、使命、scope、principles、vocabulary、[evolution]
xiaomai --home ~/.xiaomai init --domain /tmp/my-domain.toml
xiaomai --home ~/.xiaomai verify
```

想换领域时不要改旧实例，用新目录重新初始化即可。默认实例路径也可用环境变量 `XIAOMAI_HOME` 指定。

## 3. 配置

编辑 `~/.xiaomai/config.toml`，密钥只放环境变量：

```bash
export XIAOMAI_LLM_API_KEY=...        # 模型密钥
export FEISHU_APP_ID=...              # 启用飞书时需要
export FEISHU_APP_SECRET=...
export FEISHU_VERIFICATION_TOKEN=...
export FEISHU_ENCRYPT_KEY=...         # 可选：飞书后台开启事件加密时
export WECHAT_TOKEN=...               # 启用公众号时需要
export WECHAT_APP_ID=...
export WECHAT_APP_SECRET=...
```

模型走 OpenAI 兼容接口，改 `[llm]` 的 `base_url` 与 `model` 即可（DeepSeek、通义、vLLM、Ollama 等）。

先做一次自检与对话：

```bash
xiaomai --home ~/.xiaomai status
xiaomai --home ~/.xiaomai chat "你好，介绍一下你的领域边界"
xiaomai --home ~/.xiaomai evolve --dry-run
```

## 4. 飞书接入（事件订阅 · Webhook 模式）

1. 在[飞书开放平台](https://open.feishu.cn/app)创建企业自建应用，开启「机器人」能力。
2. 「权限管理」添加：`im:message`（接收单聊消息）、`im:message:send_as_bot`（以应用身份发消息）、`im:message:group_at_msg`（如需群聊 @ 机器人）。
3. 「事件与回调」→ 事件配置 → 请求地址填 `https://<你的公网域名>/webhooks/feishu`，订阅事件 `im.message.receive_v1`。
   - 订阅校验要求服务已启动且 `FEISHU_APP_ID` / `FEISHU_APP_SECRET` / `FEISHU_VERIFICATION_TOKEN` 已设置。
   - 建议同时开启「事件加密」并设置 `FEISHU_ENCRYPT_KEY`（需要安装 `xiaomai[crypto]`）；不开启时仅靠 verification token 校验来源，安全性较弱。
4. 在 `config.toml` 把 `[channels.feishu] enabled = true`，重启 `xiaomai serve`，再在飞书后台完成「保存并验证」后发布版本。

服务端行为：收到事件先校验再立即返回 200，实际回复由后台线程通过飞书 API 发出，因此不要求 3 秒内产出答案。仅处理文字消息与用户发送的消息（忽略机器人自己和其他应用的消息）。

## 5. 微信公众号接入

1. 注册并设置[微信公众号](https://mp.weixin.qq.com/)（订阅号或服务号均可，客服消息兜底需要认证服务号；未认证时只适合 5 秒内能答完的场景）。
2. 「设置与开发」→ 基本配置：记录 AppID、AppSecret，设置服务器 URL `https://<你的公网域名>/webhooks/wechat`、Token（与 `WECHAT_TOKEN` 一致）、消息加解密方式选**明文模式**或**兼容模式**（v0.1 不支持安全模式/AES 消息体）。
3. 把服务器 IP 加入 IP 白名单（调用 `access_token` 与客服消息接口需要）。
4. 设置 `WECHAT_APP_ID` / `WECHAT_APP_SECRET` / `WECHAT_TOKEN`，`config.toml` 中 `[channels.wechat] enabled = true`，重启服务后回公众号后台点「提交」完成验证。

行为：微信要求 5 秒内响应，服务最多等 `reply_timeout_s`（默认 4 秒）——按时完成走被动回复 XML；超时先回 `success`，答复生成后通过客服消息接口补发。回复正文按 UTF-8 截断到 2000 字节。

## 5.1 个人微信 iLink Bot 接入

1. 准备一个腾讯 iLink Bot 身份（`ilink_bot_id`、bot token、base_url；bot 需与对端微信先建立会话）。
2. 设置 `WEIXIN_TOKEN` / `WEIXIN_BASE_URL` / `WEIXIN_ACCOUNT_ID` / `WEIXIN_ALLOWED_USERS`（允许的对端 user id，逗号分隔；留空则不限制）。
3. `config.toml` 中开启 `[channels.weixin] enabled = true`，启动 `xiaomai serve`。无需公网回调：服务用 `ilink/bot/getupdates` 长轮询收消息，用 `ilink/bot/sendmessage` 回消息。
4. 同步游标与对端 `context_token` 存在实例目录 `weixin/` 下；换目录/迁移实例时一起带走。

注意：同一 bot token 只能有一个轮询进程；与其它智能体共用 token 会互相抢消息。

## 6. 启动服务与公网暴露

```bash
xiaomai --home ~/.xiaomai serve      # 默认 127.0.0.1:8765
curl -s http://127.0.0.1:8765/health
curl -s http://127.0.0.1:8765/metrics | head
```

`/health` 返回 JSON 探活信息；`/metrics` 返回 Prometheus 文本（`xiaomai_up`、记忆/技能/账本计数、命中合计、容量压力、按路由与状态码的请求数等），不包含密钥或会话正文，指标为进程内累计值、重启清零。灰度或线上排障时建议把 `/metrics` 接到已有 Prometheus/抓取器，或将输出按时间落盘采样。

服务默认只监听回环地址，**不要**直接监听 `0.0.0.0` 暴露到公网。用反向代理或隧道提供 HTTPS 后把公网地址填到飞书/微信后台：

- Caddy（自动证书）示例：

  ```
  agent.example.com {
      reverse_proxy 127.0.0.1:8765
  }
  ```

- 无域名/临时调试：`cloudflared tunnel --url http://127.0.0.1:8765`（或其它隧道工具），把分配到的 HTTPS 地址拼上 `/webhooks/feishu`、`/webhooks/wechat`。临时地址会变，每次变化都要回平台后台更新。
- 反向代理需保留原始请求体与请求头（飞书验签依赖原始 body 字符串）。

常驻运行可交给 systemd / launchd / supervisor；定时进化可用 cron 每小时执行一次 `xiaomai --home ~/.xiaomai evolve`，或直接开启 `config.toml` 的 `[evolution] auto = true`。

## 7. 备份、恢复与迁移

需要一起备份的是整个实例目录；`.instance_key` 与 `lock.json` 必须与 `domain.toml` 成对保存，缺任何一个都无法通过校验。推荐用内置命令生成带校验和的归档：

```bash
# 备份前会先 verify_instance；归档输出到实例目录之外（默认实例目录旁）
xiaomai --home ~/.xiaomai backup --output /backup/xiaomai-20261231.tar.gz
# 产物：/backup/xiaomai-20261231.tar.gz 与同名 .sha256

# 恢复：目标目录必须不存在或为空；校验和、路径安全与 verify_instance 通过后才落盘
xiaomai restore --from /backup/xiaomai-20261231.tar.gz --to /srv/xiaomai-restored
xiaomai --home /srv/xiaomai-restored verify
```

说明：

- 归档包含实例内全部文件（含 `memory/usage.json`、`skills/.usage.json`、`evolution/evals/`、快照与账本）。
- 恢复时若存在同名 `.sha256` 则必须匹配，否则拒绝；没有 `.sha256` 时仍会做结构与领域锁校验，并在输出里标 `未提供 .sha256，已做结构与领域锁校验`。不要手工解包覆盖正在运行的实例；先恢复到新目录验证后再切换。
- 迁移机器时把实例目录或归档拷过去，确认 `.instance_key` 权限为 `0600`，并设置好全部环境变量（`XIAOMAI_LLM_API_KEY`、渠道凭据等）。
- `backup` 是离线整目录快照，不做增量与定时调度；可用 cron 定期执行并另行轮转旧归档。

## 8. 上线后的评测与容量巡检

```bash
# 默认只评确定性检索，不调用模型、不写命中统计、不改会话
xiaomai --home ~/.xiaomai eval --set examples/evals/ic-materials.jsonl

# 额外调用模型检查预期/禁用词，并与上次报告对比差值
xiaomai --home ~/.xiaomai eval --set examples/evals/ic-materials.jsonl \
  --answers --baseline ~/.xiaomai/evolution/evals/eval-<时间戳>.json

# 查看记忆预算占比、技能数量占比、从未命中条目与低价值候选
xiaomai --home ~/.xiaomai capacity
```

- 评测报告默认保存在 `evolution/evals/eval-*.json`，记录 `meta.model` 与 `meta.domain_hash`；换模型或换领域后，旧基线仅作参考。
- 示例评测集只有 8 题，是格式模板；请按自己的领域补充 `expected_memory_ids` / `expected_memory_terms` / `expected_skill` / 回答预期与禁用词。
- `capacity` 只读，不会自动删除任何记忆或技能；删除/合并仍由 `evolve` 提案、校验、记账与快照回滚完成。容量占比 ≥ 0.8 时提示词会建议模型先合并/淘汰低价值条目。
