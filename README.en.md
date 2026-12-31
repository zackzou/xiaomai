# 小麦 (xiaomai)

> **A domain-locked, self-evolving agent framework.** One instance serves exactly one domain; the
> domain is locked at initialization and can never be changed. Memory and skills grow inside that
> boundary — auditable, hash-chained, rollback-able.
>
> Feishu (Lark) + WeChat Official Account channels · zero third-party runtime dependencies · Python ≥ 3.11

[中文 README](README.md) · [Architecture](docs/architecture.md) · [Design](docs/design.md) · [Evolution](docs/evolution.md) · [Code style](docs/code-style.md) · [Deployment](docs/deployment.md)

[![CI](https://github.com/zackzou/xiaomai/actions/workflows/ci.yml/badge.svg)](https://github.com/zackzou/xiaomai/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

## Why

Generic agents drift into general-purpose assistants: ask them a few off-topic questions and their
memory and skills start accumulating noise. `xiaomai` makes the domain the genome:

- **Immutable domain genome.** At `init`, `domain.toml` (mission, in/out-of-scope lists, principles,
  vocabulary, evolution policy) is hashed and HMAC-signed into `lock.json`. Every start verifies the
  hash, the signature and a hash-chained ledger. No CLI flag, tool, HTTP route or evolution proposal
  can modify it; a new domain means a new instance directory.
- **Bounded self-evolution.** Only memory and skills evolve. Both the in-conversation `remember` tool
  and the offline/auto evolution engine pass the same deterministic validator (domain relevance,
  size/capacity limits, credential and self-modification scans, dedupe). Accepted and rejected items
  are appended to a hash-chained ledger; a snapshot is taken before every write (evolution run or
  `remember`) and can be rolled back.
- **Feishu + WeChat Official Account.** Feishu event subscription (token/signature verification,
  URL challenge, encrypted events, event dedupe, async reply) and WeChat Official Account callback
  (signature + timestamp window, MsgId dedupe, passive XML reply, customer-service fallback on timeout).
- **Zero runtime dependencies.** Python standard library only; `cryptography` is optional and only
  needed for encrypted Feishu events.
- **Honest security model.** Tamper-evidence against accidents and prompt-driven writes, not
  immutability against someone who owns the machine (documented in ADR-0001).

## Quick start

```bash
git clone https://github.com/zackzou/xiaomai.git
cd xiaomai
python3 -m venv .venv && . .venv/bin/activate
pip install -e ".[crypto]"            # crypto optional

cp examples/domains/ic-materials/domain.toml /tmp/my-domain.toml
# edit /tmp/my-domain.toml first — the domain is locked once initialized

xiaomai --home ~/.xiaomai init --domain /tmp/my-domain.toml
xiaomai --home ~/.xiaomai verify
export XIAOMAI_LLM_API_KEY=...        # any OpenAI-compatible endpoint
xiaomai --home ~/.xiaomai chat "Hello, what is your domain boundary?"
xiaomai --home ~/.xiaomai evolve --dry-run
```

No install needed to test or smoke:

```bash
make test     # stdlib unittest, temporary instances, no network
make smoke    # offline smoke: init → verify → tamper check → chat → evolve → /health + /metrics → eval → backup/restore → rollback
```

## CLI and layout

`xiaomai init | verify | status | chat | evolve [--dry-run] [--session ID] [--rollback SNAPSHOT] | prune [--keep N] | capacity [--json] | eval --set FILE [--top-k N] [--answers] [--baseline FILE] [--output FILE] [--no-save] [--json] | backup [--output FILE] | restore --from FILE [--to DIR] | serve`

Instance directory (default `~/.xiaomai`):

```
domain.toml      locked domain genome       lock.json      sha256 + HMAC lock
config.toml      model, channels, auto-evolve switch
memory/          memory.json + MEMORY.md + usage.json (hit counts, not in budget)
skills/          <name>/SKILL.md (TOML front matter) + .usage.json
sessions/        JSONL transcripts
evolution/       ledger.jsonl (hash chain) · state.json · snapshots/ · evals/
```

Snapshots are pruned automatically to the latest `snapshot_keep` (default 20, set in
`config.toml [evolution]`); `xiaomai prune --keep N` prunes manually.

Evaluation, capacity and operations:
`xiaomai eval --set examples/evals/ic-materials.jsonl` runs a deterministic golden-set evaluation
(memory recall, skill hit rate; `--answers` additionally calls the configured model);
`xiaomai capacity` reports budget use, hit counts and low-value candidates;
`GET /metrics` exports Prometheus text metrics; `xiaomai backup` / `restore` create and verify
tar.gz archives with a SHA-256 sidecar.

Channels: Feishu custom app + bot → subscribe `im.message.receive_v1` → `https://<host>/webhooks/feishu`.
WeChat Official Account → server URL `https://<host>/webhooks/wechat`, plaintext/compatible mode
(AES message mode is rejected in 0.1.x). The server binds `127.0.0.1:8765` by default; expose it via
an HTTPS reverse proxy or tunnel. Setup details are in [docs/deployment.md](docs/deployment.md) (Chinese).

## Known limits (0.1.0)

- Out-of-domain requests are refused by prompt-level rules; no separate content classifier yet.
- Feishu supports **webhook event subscription** only (long-connection mode and WeCom are roadmap).
- WeChat supports plaintext/compatible callback mode only; unofficial personal-account bridges are
  intentionally out of scope.
- Channel adapters are tested against protocol fixtures and a local fake HTTP layer; **no live
  Feishu/WeChat credentials were used for end-to-end verification** (no credentials ship in this repo).
- `eval` checks deterministic retrieval by default; only `--answers` calls the model. The bundled
  8-case golden set is a template, not a domain benchmark.
- `/metrics` is process-local and resets on restart; `backup`/`restore` are offline full-instance
  operations, not scheduled incremental backups.

## Docs

Architecture, detailed design, evolution rules, code style, deployment guide and three ADRs live in
[docs/](docs/). Most documents are written in Chinese; code identifiers, docstrings and commits are
in English.

## Contributing

Issues and pull requests are welcome. Read [CONTRIBUTING.md](CONTRIBUTING.md),
[CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) and [SECURITY.md](SECURITY.md) first; report vulnerabilities
through GitHub private vulnerability reporting, never as a public issue. Citation metadata lives in
[CITATION.cff](CITATION.cff).

## License

[MIT](LICENSE)
