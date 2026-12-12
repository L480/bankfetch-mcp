<h1 align="center">bankfetch-mcp</h1>

<p align="center">
Ask Claude about your money without giving it your bank login.<br>
bankfetch pulls transactions from your banks into a local SQLite file;<br>
over MCP the model only ever sees those transactions, read-only.
</p>

<p align="center">
<a href="https://github.com/L480/bankfetch-mcp/actions/workflows/ci.yml"><img src="https://github.com/L480/bankfetch-mcp/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
<a href="LICENSE"><img src="https://img.shields.io/badge/license-GPL--2.0-blue" alt="License"></a>
</p>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/sankey-dark.png">
  <img src="docs/assets/sankey-light.png" alt="Sankey diagram of a year of income, spending and savings that Claude built from bankfetch-mcp demo data">
</picture>
<p align="center"><sub>A Claude artifact built from the prompt below. Fictional demo data.</sub></p>

> Show me where this year's money went as a Sankey, without the shared household account.

Or ask: *"Which subscriptions did I pay in the last 90 days?"*, *"How much went to Deutsche Bahn
per month?"*, *"Did the hotel refund on the AMEX ever arrive?"*

## Banks

Every bank is one Python file, so any bank with a web or app login can be added. Built so far:

| Bank | Accounts | Login |
|---|---|---|
| C24 | giro + every pocket | QR code + code from the C24 app |
| American Express (DE) | every card, supplementary cards separately | password + e-mail/SMS code |
| Hanseatic Bank | every credit card | password + app approval or SMS TAN |
| Scalable Capital | cash account incl. trades, overnight | official [`sc` CLI](https://github.com/ScalableCapital/scalable-cli), device code |

Missing yours? [Request it](../../issues/new?template=bank_request.yml) or
[add it](CONTRIBUTING.md#adding-a-bank).

## Quick start

Try it on demo data, no bank login needed:

```bash
mkdir ~/bankfetch-data   # on Linux also: sudo chown 2416:2416 ~/bankfetch-data (the container's UID)
docker run --rm -v ~/bankfetch-data:/data ghcr.io/l480/bankfetch-mcp demo
```

Connect Claude Code:

```bash
claude mcp add bankfetch -- docker run -i --rm -v ~/bankfetch-data:/data:ro ghcr.io/l480/bankfetch-mcp mcp --stdio
```

or Claude Desktop (`claude_desktop_config.json`):

```json
{ "mcpServers": { "bankfetch": { "command": "docker", "args": [
  "run", "-i", "--rm", "-v", "/Users/you/bankfetch-data:/data:ro",
  "ghcr.io/l480/bankfetch-mcp", "mcp", "--stdio"] } } }
```

Your own data: delete the demo `bankfetch.db`, create `~/bankfetch-config` the same way, then

```bash
alias bankfetch='docker run -it --rm -v ~/bankfetch-config:/config -v ~/bankfetch-data:/data ghcr.io/l480/bankfetch-mcp'
bankfetch init     # pick banks, enter logins, set a master password; re-run to add/remove banks
bankfetch fetch    # whenever you want fresh data
bankfetch account describe c24/pocket-household "Shared household account with my partner"
```

<img src="docs/assets/init.png" width="482" alt="bankfetch init: master password, then a checkbox list of banks">

Account descriptions are how Claude knows what "without the household account" means.

## Refreshing

<img src="docs/assets/fetch.png" width="560" alt="A bankfetch fetch run with 2FA prompts and the summary table">

One master password, one 2FA approval per bank, then every account is merged into the database:

- Only the gap is fetched: from the newest booked transaction minus 14 days (`overlap_days`).
  `--full` refetches everything, `--since` picks a start date.
- Pending transactions are replaced on every run, booked ones are updated when the bank changes
  them, nothing is deleted. History keeps growing past the 90 days some banks show.
- A failing bank leaves its accounts untouched and doesn't stop the others.

The AMEX card above, the day after:

```diff
  2026-12-06  booked   -74.75  Amazon.de
- 2026-12-08  pending  -86.55  Amazon.de
+ 2026-12-10  booked   -86.55  Amazon.de   value date 2026-12-08
+ 2026-12-10  booked  -412.80  Lufthansa
+ 2026-12-10  pending  -23.40  Uber
```

## MCP tools

`list_accounts`, `search_transactions` (date, text, amount, status, category and account
filters), `summarize` (per month, account, category or counterparty) and `query` (one read-only
`SELECT`). The [categorization tools](#categorization-rules) are listed below.

For remote clients, `bankfetch mcp` without `--stdio` serves Streamable HTTP on port 8000 behind a
bearer token (`BANKFETCH_MCP_TOKEN`, 32+ characters); see `bankfetch-mcp` in
[`compose.yaml`](compose.yaml). `bankfetch export csv <dir>` writes one CSV per account.

## Categorization rules

Let Claude sort your transactions into your own categories once, as rules that also cover future
transactions; a scheduled task keeps them current.

> Categorize my transactions: one rule per merchant, e.g. REWE → Groceries. List the ones you
> weren't sure about.

Opt-in with a writable folder (`chown` it to UID 2416 like the data folder):

```bash
claude mcp add bankfetch -- docker run -i --rm -v ~/bankfetch-data:/data:ro \
  -v ~/bankfetch-rules:/rules ghcr.io/l480/bankfetch-mcp mcp --stdio --rules-dir /rules
```

Rules, per-transaction overrides and an append-only audit log live in `categorization.db`;
`bankfetch.db` is never touched. The view `categorized` resolves every transaction (override, then
the matching rule with the lowest priority number, else `Uncategorized`) and names its `source`
(`override`, `rule:<id>` or `none`); `query` can read it. Tools: `categorization_unassigned`
(optionally grouped by counterparty), `categorization_test_rule` (dry run),
`categorization_upsert_rule`, `categorization_deactivate_rule`, `categorization_list_rules`,
`categorization_set_override` and `categorization_delete_override`. Without `--rules-dir` only the
read-only ones are offered and everything stays `Uncategorized`.

`categorization.db` is the only copy of your rules: back it up with the data folder. It uses a
rollback journal, so a plain file copy is consistent while no write is in flight; for a live copy
use `sqlite3 categorization.db ".backup copy.db"`.

## Security

- Bank logins live in an encrypted config (scrypt + AES-256-GCM), unlocked only while you run
  `fetch`. The MCP server never gets it, so neither does the model.
- The MCP server opens `bankfetch.db` read-only; `query` rejects writes, `ATTACH` and `PRAGMA`.
  With `--rules-dir` it also writes `categorization.db`, nothing else.
- The database is plaintext, so protect the folder and its backups. Whatever Claude reads goes to
  your model provider like any other chat content.

More in [SECURITY.md](SECURITY.md); bank protocol notes in [docs/banks.md](docs/banks.md).

## License

GPL-2.0-only. The Hanseatic and AMEX providers are ports of
[gnampf1/SyncusGnampfus](https://github.com/gnampf1/SyncusGnampfus). C24 endpoint facts from
ahef-xyz/moneyfornothing, Hanseatic protocol cross-checked against
ChristianKuehnel/hanseatic-csv-exporter.
