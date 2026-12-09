# Contributing

Thanks for considering a contribution to `bankfetch-mcp`.

## Development setup

Requires [uv](https://docs.astral.sh/uv/). Python 3.15 is picked up from `.python-version`.

```bash
uv sync
```

## Before opening a PR

```bash
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run pytest
```

All four must pass; `pytest` also enforces a coverage floor of 85 %. CI runs the same checks plus
`hadolint`, Trivy scans of the repository and of the built image, and a Docker build with a smoke
test.

## Rules

- **Tests are offline.** Never contact a bank or Scalable endpoint from tests or CI; use `respx`
  and synthetic fixtures (`user@example.invalid`, fake tokens). No real data in the repo.
- **No secrets in logs, exceptions or test output.**
- **Licensing.** The project is GPL-2.0-only. The Hanseatic and AMEX providers are ports of
  SyncusGnampfus (GPL-2.0) and keep their header line. Do not copy code from Apache-2.0 or
  source-available projects; protocol facts are fine.
- Amounts are `Decimal`, never `float`. Negative means money out for every bank.
- Mark anything not confirmed against the real service `UNVERIFIED` in the code and in
  `docs/banks.md`.

## Adding a bank

1. Copy `src/bankfetch/providers/_template.py` to `<name>.py` and fill in `INFO` (name, label,
   config defaults, secret keys, one line on the login). Modules are discovered automatically;
   `init`, `config` and `fetch` pick the new bank up.
2. Implement `fetch(ctx)`: log in with `ctx.client()`, ask for codes via `ctx.prompter`, poll app
   approvals with `ctx.wait_for`, start at `ctx.since_for(slug)` and return one `AccountData` per
   account. Set `Txn.id` only if the bank has stable ids; otherwise leave it empty and the runner
   hashes the row.
3. Add tests with `respx` against synthetic responses (`tests/test_template.py` shows the shape).
4. Add a short section to `docs/banks.md`: login flow and what is still `UNVERIFIED`.

## Commits

Plain, descriptive commit messages without type prefixes. Releases are cut by pushing a `v*` tag,
which triggers the image build and the GitHub Release.
