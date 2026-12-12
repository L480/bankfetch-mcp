# Security Policy

## Supported versions

Only the latest published release (image tags `latest` / `X.Y.Z`) is supported with security
fixes. There is no LTS branch.

## Reporting a vulnerability

Please **do not** open a public GitHub issue for security vulnerabilities. Report privately via
[GitHub Security Advisories](https://github.com/L480/bankfetch-mcp/security/advisories/new).

Expect an initial response within a few days.

## Threat model of a deployment

bankfetch handles bank credentials and financial data. The deployment, not just the code, is part
of the security surface:

- **The config file holds the bank credentials**, encrypted with AES-256-GCM under a key derived
  from the master password with scrypt (N=131072, r=8, p=1, random 16-byte salt, new nonce per
  write, header fields as AAD). A weak master password weakens everything; there is no recovery.
  Mode `0600` in a `0700` directory, written atomically.
- **The database is plaintext financial data.** Protect the output directory and every backup of it.
- **Scalable: no token persistence.** `sc` runs with a throwaway home in RAM (`/dev/shm`) that is
  deleted after the run; a broker token never stays on the host.
- **Provider state** (Hanseatic device token, AMEX device ids) lives inside the encrypted config.
- **No secrets in output.** `--debug` redacts authorization headers, cookies, tokens, passwords
  and OTPs, in `last-run.log` as well, and scrubs the configured login values (login ID, user,
  password) literally from the trace and the log; the trace still contains transaction data, do
  not share it unreviewed. The log is `0600` like the database.
- **The container is hardened by default**: non-root user (UID 2416), read-only root file system,
  no capabilities, `no-new-privileges`. Writable paths are `/config`, `/data`, `/tmp` and the
  optional rules folder.
- **MCP over stdio (`bankfetch mcp --stdio`)** needs no token: nothing listens, the client
  spawns the process. Mount `/data` read-only.
- **MCP server (`bankfetch mcp`).** Static bearer token (`BANKFETCH_MCP_TOKEN`, at least 32
  characters, compared in constant time; the server refuses to start without it), meant to sit
  behind a gateway that adds the header; no OAuth. `/healthz` is the only unauthenticated path and
  returns `ok`. Anyone holding the token reads all transactions of all accounts, so keep it out of
  logs and rotate it like a password. The container needs neither `/config` nor write access:
  mount `/data` read-only. The database is opened `mode=ro` with `query_only`, the `query` tool
  allows one `SELECT`/`WITH` statement under a SQLite authorizer (no writes, `ATTACH`, `PRAGMA`),
  calls stop after 30 s and results are capped. `Host` headers are checked against
  `BANKFETCH_MCP_ALLOWED_HOSTS` (DNS-rebinding protection). With `--rules-dir` the server writes
  only `categorization.db`, through fixed parameterized statements on its own connection (SQLite
  authorizer, no `ATTACH`); `bankfetch.db` stays `mode=ro` and can stay a `:ro` mount. Anyone with
  the token can change categorization (audited, append-only log) but not transactions.
  Do not publish the port; the token is sent in clear text unless TLS terminates in front of it.
- The Scalable CLI binary is downloaded at image build time and verified against the vendor's
  minisign signature and SHA256SUMS; the build fails if either check fails.
