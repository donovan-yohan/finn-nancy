# Remote API CLI

`fn api` is a small HTTP client for an existing Finn Nancy deployment. It needs no SQLite file, writable database mount, SSH session or assistant runtime on the server. It does not load application settings or a repository `.env`.

## Connection

Set `FN_API_URL` to the application origin and privately provide `FN_API_KEY` with the raw token for a [named API client](API_CLIENT_ACCESS.md) or the existing server `API_TOKEN`. Do not set `FN_API_KEY` to the token's digest. Do not pass the key as a command argument, place it in a URL, or paste it into chat. Prefer HTTPS over the private tailnet. HTTP is supported for explicitly trusted local/private deployments; it is not encrypted.

There are no per-key permission scopes or app logins in this household MVP. A valid key accesses the same endpoints as the trusted frontend. Responses expose server-generated request IDs and `api` caller provenance for troubleshooting, not individual identity.

## Queries and workflows

Start with `fn api GET /api/help` for the running build's [finance agent guide](../app/api/finance_agent_guide.md) and OpenAPI path. The guide covers the daily bookkeeping sequence, readback, and when to stop; it does not grant permission to make changes.

```sh
fn api GET '/api/finance/transactions?date_from=2026-06-01&date_to=2026-06-30&limit=50'
fn api GET /api/finance/categories
fn api GET /connections/data/feed
fn api GET /connections/data/plan/7
fn api POST /connections/data/decision/7 --data reviewed-decision.json
fn api POST /actions/12/approve --form
fn api POST /actions/12/revert --form
```

`--url` optionally overrides `FN_API_URL`. The key remains environment-only.

## Discover a task

The version 3 guide includes a `workflows` object. For example, run
`fn api GET /api/help | jq '.data.workflows.compare_months'`. Each entry
provides a first read (`start`), a map of method and path to instructions
(`operations`), and the result to check (`verify`). `handoff` names steps
that require a person, a particular device, or browser state. These are
alternatives, not a sequence of commands to execute automatically.

Use `interface` to choose a client. JSON and scalar URL-encoded forms work
with `fn api`. For repeated fields, multipart uploads, or binary responses,
use a direct HTTP client on the configured origin. Some existing forms still
return HTML. Inspect the current choices and revision before submitting those
forms. A route in this index is not a promise of a JSON response, permission
to write, or proof that a provider is enabled.

### Compare two closed months

1. Run `fn api GET /api/period-statements/2026-06/compare`. The final month
   must be `YYYY-MM` and have a preceding calendar month (400 otherwise).
2. Read `currency`, `previous`, and `selected`. Each month has `income_cents`,
   `net_money_out_cents`, `close`, `exceptions`, and `evidence_path`. Both
   `income_change_cents` and `net_money_out_change_cents` subtract the previous
   month from the selected one. Acknowledged exceptions remain unresolved.
3. Fetch the returned `evidence_path` with the same origin and bearer.
   Inspect `snapshot` for the actor, time and reason. `exceptions` includes
   the acknowledgements recorded at close, not later decisions. Within
   `statement`, match `household.income.evidence.row_ids` or
   `household.net_money_out.evidence.row_ids` to `rows[].row_id`. Keep split
   rows distinct. This is the full frozen report, not a new live calculation.
   Use direct HTTP for reports above the CLI response limit of 4,000,000 bytes.

If either close is missing, invalid, or in a different currency, comparison
returns 409 without totals. A pin also returns 409 if that month reopens or
its snapshot changes. Request a fresh comparison rather than following a
replacement snapshot silently. Neither request changes the ledger.

## Send requests

For first-time bank history against an existing ledger, use [Initial history reconciliation](INITIAL_RECONCILIATION.md). It covers mapping, staged overlap decisions, ambiguous/legacy-only history and category apply/report/undo without direct SQL writes.

`--data FILE` reads one JSON object, bounded to 1,000,000 input bytes. `--data -` reads it from stdin. Normal mode sends JSON without changing explicit booleans or nulls. `--form` sends scalar fields using the frontend's form encoding; null fields are omitted and nested objects/arrays are refused. Use each route's actual field names and current fingerprint/operation key. This generic client does not invent a second financial writer or bypass route validation.

## Activity and follow-up

```sh
fn api GET '/api/activity?month=2026-06&mode=all&contributors=1'
fn api GET '/api/activity?month=2026-06&triage=flagged'
fn api GET '/api/activity?month=2026-06&triage=wrong'
fn api POST /api/activity/review --data activity-review.json
```

Use `next_cursor` with the same filters to continue returned `rows`. The monthly
`spending_cents` is the sum of `contribution_cents` in the selected mode/cohort,
not a sum of original source amounts. Omit `contributors` to see noncontributing
evidence and its reasons. `mode=confirmed` selects recognized or independently
approved/reconciled eligible evidence, never Plaid classification on its own.
For triage, `prior_revision_follow_up` retains flags/disputes from source versions
no longer shown as current; the old revision is not write authority. If linked
evidence still has a current Activity row, the result includes its local ID and
source references. Continue history with `prior_revision_next_cursor` as
`history_before`, independently of the ordinary row cursor.

The review JSON object accepts only `activity_id`, `revision`, `month`,
`expected_event_id` (copy `review_event_id`, including `0`), `action`, and a
caller-chosen `operation_key`. Actions are `recognize`, `unrecognize`, `flag`,
`unflag`, `wrong`, and `undo_wrong`. Flagging need not change recognition and
never changes spending. `wrong` excludes a row from provisional spending only;
the ledger, source evidence and official reports remain unchanged. A successful
receipt describes what that exact request saved. If receipt delivery is
uncertain, resend the same fields with the same operation key; do not change the
key, action or revision. For a stale-state response reload the current row,
review the newer facts, and send a new deliberate operation if still appropriate.
Read-only workspaces and closed periods refuse new review events. On a private
non-loopback deployment, configure `PLAID_ORIGIN` to the exact trusted browser
origin **even if Plaid is disabled**. Without it, statements and other evidence
remain visible, but browser review is read-only. A validated bearer retains its
normal authority. Plaid's private purchase marker alone is not enough: without
an independently supplied merchant or trustworthy local classification, the
row stays visible but does not contribute.

## Output and retries

Output is one JSON object with:

- `status_code`: actual HTTP status;
- `request_id`: server correlation ID, if provided;
- `caller`: server caller provenance, if provided;
- `data`: decoded JSON, text for HTML/text responses, or null for an empty body.

HTTP 400+ and local/transport failures exit 1. HTTP redirects are returned without following them, including normal 303 frontend success redirects. Inspect the result or issue a deliberate subsequent read; the client does not replay a mutation. A timeout or connection failure reports an uncertain outcome: inspect current server state and reuse a documented operation key where supported before deciding to retry.

The client disables ambient proxies and redirects, uses no automatic connection retries, bounds response bodies to 4,000,000 bytes and uses normal TLS certificate verification. It rejects credential-bearing base URLs and endpoints that attempt to select another authority. Do not put secrets in query strings or application payloads merely because transport authentication is private.

## Limits

This is a generic HTTP/form adapter, not a promise that all endpoints return JSON or have dedicated friendly commands. The older `fn finance --db ...` commands remain local-database tools; `fn api` is the remote path. Use [Read-only financial SQL](FINANCIAL_SQL.md) for bounded queries via `/api/finance/query`, not direct storage access or SQL writes. Uploaded binary files, downloaded binary exports and persistent browser/chat cookies are not implemented by this command. Provider Link completion is still server-verified and account holders must perform institution login/authorization themselves.
