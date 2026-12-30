# Contributing

Thanks for considering a contribution. 小麦（xiaomai）is deliberately small: a domain-locked,
self-evolving agent framework with Feishu and WeChat channels. Please keep changes inside that scope.

## Ground rules

- **The domain genome is immutable after init.** Do not add CLI flags, tools, HTTP routes, config
  keys or evolution proposal fields that can modify `domain.toml`, `lock.json`, `.instance_key`,
  the system-prompt rules, or the validator rules at runtime.
- **Runtime stays dependency-free** (Python ≥ 3.11 standard library). Optional extras must be
  imported lazily with an actionable error when missing.
- **No secrets in the repo, tests, logs or error messages.** Keys come from environment variables only.
- Read [docs/code-style.md](docs/code-style.md) before writing code; behavior changes require
  matching updates in `docs/`.

## Development

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"          # ruff + cryptography (optional AES for Feishu encrypted events)

make test                         # stdlib unittest suite (no network)
make smoke                        # real-HTTP end-to-end smoke against a local mock LLM
make lint                         # ruff check .
```

Run a single test:

```bash
PYTHONPATH=src python3 -m unittest tests.test_evolution -v
```

## Pull requests

`main` is protected: work on a branch in this repository (forks are for outside contributors),
keep CI green on Python 3.11/3.12/3.13, and get one approving review before merging. Force pushes
and branch deletion are disabled.

1. One logical change per PR; keep unrelated refactors out.
2. New behavior or bug fix comes with a test (for validator rules: one accepting and one rejecting case).
3. If you touch storage formats, CLI output or config keys, update `docs/design.md` and the example
   domain/README as needed.
4. Commit messages follow [Conventional Commits](https://www.conventionalcommits.org/)
   (`feat:`, `fix:`, `docs:`, `test:`, `refactor:`, `chore:`), imperative mood, ≤ 72 chars.
5. In the PR description state: what changed, how it was verified, and what was **not** verified
   (e.g. live Feishu/WeChat callbacks require credentials).

## Code of conduct

By participating you agree to the [Code of Conduct](CODE_OF_CONDUCT.md). Report unacceptable
behavior to the maintainer as described there.

## Reporting security issues

Do not open a public issue for vulnerabilities; see [SECURITY.md](SECURITY.md).
