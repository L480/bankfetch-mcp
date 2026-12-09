# Banks

Every bank runs independently: a failure leaves its accounts untouched and does not stop the others.
Marked **UNVERIFIED**: written from upstream code/docs, never run against the real service.

## Hanseatic Bank

Port of SyncusGnampfus (`hanseatic/*`, GPL-2.0), cross-checked against the protocol notes of
hanseatic-csv-exporter (facts only).

Flow: sign-in page (client credentials from the page) -> client_credentials token ->
`hbSCACustomPassword` -> if an `id_token` comes back: poll the SCA status (app approval) or ask the
SMS TAN -> token again (with `DEVICETOKEN`, stored in `state`) -> accounts -> `transactionsEnriched`
paging. `moreWithSCA` (older history) triggers a second approval, then paging restarts at page 1.

Deviations / UNVERIFIED: `PUT activateCreditCards` is not sent (side effects unknown, the
exporter works without). Newest-first page order (early stop at `since`); foreign amount parsing
(`"14,50 USD"`); currency code table (978 EUR, 840 USD, 826 GBP, 756 CHF, else the number);
accounts without a matching `customerNumber` fall back to all accounts.

## American Express (DE)

Port of SyncusGnampfus (`amex/*`): Android-app-style HTTP login (`loginsummary`), 2FA via
`functions.americanexpress.com` (e-mail/SMS code by `otp_order`, default `ES`), final web login,
optional trusted-device registration (`device_id`/`instance_id` kept in `state`, later runs skip
2FA), pending items from the timeline, booked items per statement period.

Card tokens come from the inline `__INITIAL_STATE__` of the activity page (verified 2026-12-08) and
are cached in `state`; `amex.cards` overrides them by hand. A supplementary card is fetched with its
main card's token; AMEX returns all cards of the account, so rows are split by `suppIndex` (main = 0,
supplementary n = position in the main card's `supplementary_accounts`, 1-based); unmapped indexes go
to the main card.

Open risks: TLS/bot fingerprinting (upstream uses Conscrypt; httpx may be rejected with 403, a
`curl_cffi` impersonation would be the fallback and is deliberately not added). UNVERIFIED:
currency (assumed EUR), statement period order (newest first) and date format, `trust` key (config, default true).

## C24

Endpoint facts from moneyfornothing, no stored credential. QR login: `GET /api/qrtoken/generate/` ->
QR in the terminal -> poll `POST /api/qrtoken/status/` (rotation, `web_login_uuid`) -> 6-digit code
-> `POST /api/web-login/complete/` -> bearer token. Then accounts, pockets, `POST
/api/v3/transactions/search/` (limit 30, `pagination.more`). Giro and each pocket = own account.

UNVERIFIED: values of the `x-c24-*` headers (random UUID/timestamp sent), token refresh
(`/api/web-login/refresh/`), giro transactions (no fixture upstream), pending
(`preliminary: true`) rows, closed-state names, booking date from the `Buchungsdatum` detail,
poll interval (2 s), transaction `type` used as description fallback.

## Scalable Capital

Runs the official `sc` as a subprocess with a throwaway `HOME`/`XDG_*` in `/dev/shm` (fallback
`$TMPDIR`) and `session_backend = "file"`; `sc login --local-read-only` (device code, the terminal
is passed through), fetch, `sc logout`, directory removed in a `finally`. No token outlives the run.
Config: `scalable.sc_path`, optional `scalable.overnight` (default true).

Accounts: `cash-account` (`sc broker transactions`, cash + trades with `isin`/`quantity`),
`overnight` (`sc overnight transactions`). Multiple portfolios: `cash-account-<id4>`.

UNVERIFIED: amount sign (the JSON seems to carry unsigned amounts; sign derived from
`side`/transaction type: BUY, SAVINGS_PLAN, WITHDRAW*, FEE, TAX, *OUT negative), status mapping
(CREATED/REQUESTED/PENDING/PARTIAL_FILLED/CANCEL_REQUESTED = pending, CANCELLED/EXPIRED/REJECTED
skipped), `--from-time` semantics, `last_event_datetime` as booking date. Crypto transactions
(`crypto.items`) and fixed-term accounts are not exported.

## Troubleshooting

`last-run.log` in the output directory holds the error details of the last run. Run with `--debug` to add the redacted HTTP trace. AMEX `LOGON1001` means wrong credentials; other `LOGON*` codes are shown together with the server's message texts (upstream knows only `LOGON1001`).
