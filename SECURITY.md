# Security Policy

## Supported versions

| Version | Supported |
|---|---|
| 0.1.x | yes |

## Reporting a vulnerability

Please use GitHub's private vulnerability reporting ("Security" → "Report a vulnerability") on this
repository. Do not open a public issue, and do not include real credentials or personal data.

Include: affected version, reproduction steps, impact, and a suggested fix if you have one.
We aim to acknowledge within 7 days.

## Security model (summary)

- **Domain lock** — `domain.toml` is hashed and HMAC-signed at init and verified on every start;
  the ledger is a hash chain and its genesis `domain_hash` is cross-checked against `lock.json`.
  This is tamper *evidence* for a local instance, not protection against someone who owns the
  machine and deletes the whole directory.
- **Secrets** — model keys and channel credentials are read from environment variables named in
  `config.toml`; never stored in the instance directory except the local signing key
  (`.instance_key`, mode 0600).
- **Webhooks** — Feishu: verification token plus optional request signature with a ±300 s timestamp
  window, encrypted events (`xiaomai[crypto]`), and bounded in-memory `event_id` dedupe. WeChat
  Official Account: `sha1` signature with a ±300 s timestamp window, bounded in-memory `MsgId`
  dedupe, plaintext/compatible mode only (AES message mode is rejected in 0.1.x).
- **Exposure** — the server binds `127.0.0.1` by default. Put it behind an HTTPS reverse proxy or
  tunnel; do not expose the plain HTTP port directly to the internet.
- **Evolution writes** — every memory/skill write (agent tool or offline evolution) passes the
  deterministic validator: domain relevance, size/capacity limits, credential and
  self-modification pattern scans, dedupe. All decisions are appended to the hash-chained ledger.
- **Prompt injection** — the system prompt pins domain rules, no tool can modify the genome or
  configuration, and durable writes are gated. Out-of-domain requests are refused by prompt-level
  rules; there is no content classifier in 0.1.x.
