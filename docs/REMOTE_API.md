# Remote API CLI

`fn api` is a small HTTP client for an existing Finn Nancy deployment. It needs no SQLite file, writable database mount, SSH session or assistant runtime on the server. It does not load application settings or a repository `.env`.

## Connection

Set `FN_API_URL` to the application origin and privately provide `FN_API_KEY` with the raw token for a [named API client](API_CLIENT_ACCESS.md) or the existing server `API_TOKEN`. Do not set `FN_API_KEY` to the token's digest. Do not pass the key as a command argument, place it in a URL, or paste it into chat. Prefer HTTPS over the private tailnet. HTTP is supported for explicitly trusted local/private deployments; it is not encrypted.

There are no per-key permission scopes or app logins in this household MVP. A valid key accesses the same endpoints as the trusted frontend. Link completion and schedule changes require the corresponding client binding. Responses expose server-generated request IDs and `api` caller provenance for troubleshooting, not individual identity.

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

Guides from version 3 include a `workflows` object. For example, run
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

Guide version 5 adds record-specific checks for [balance adjustments](RECONCILIATION_API.md),
[category suggestion jobs](BACKLOG_API.md) and [email alerts](EMAIL_ALERTS.md).
For [goal plan changes](GOALS_API.md), submit only the offered `plan_forms`
with their `plan_revision`. Check each operation's instructions for the body
format. A workflow can include both JSON requests and form submissions.

### Guide or resume setup

Guide version 11 adds `workflows.setup`. First run `fn api GET /api/help` from
that agent using its own privately provisioned client. Verify 200 and `caller=api`.
This checks access without reading the ledger. A browser visit does not verify
an agent. For disabled access (503), a rejected client (401), or a connection
failure, stop and ask the operator to check provisioning, that client's key, or
the private service respectively. Do not request keys in chat.

Explain the client's broad read and write access. Confirm how models, memory,
tools and delegated agents handle data. Ask permission to read setup, agree on
a goal and month, then run `fn api GET '/api/setup?month=2026-04'` with the
chosen month. Supply one `month=YYYY-MM` and no other parameters. There is no
wizard state. The keyed read reflects saved household records, including
changes made manually in Manage.

- `home_state` is `fresh`, `resume`, or `ready` for local records. An active
  account suffices even in an empty month. This does not certify the roster,
  bank access, statement evidence, or a clean close. Capture can come first.
- In `steps`, `accounts` and `members` count active IDs. `member_names` counts
  identities that need names, including inactive recovery rows. Statement steps
  count affected active account IDs. `statement_policy` counts unknown policies,
  `statement_review` flags unknown saved requirements or a changed policy ID,
  `statement_preparation` counts known plans not yet saved, and
  `statement_evidence` counts unreconciled required snapshots. These sets can
  overlap. Inspect `statements` for each plan, snapshot and lifecycle.
- `next_step` is a suggested key or null. Ask one decision at a time for the
  chosen goal. Follow the step's `workflow` and GET `readback` for current inputs.
  Stop for `read_only`, period locks, stale choices, or missing authority. Future
  months support planning, not Close. Preparation affects inactive accounts too.
- After explicit approval follow the [served setup guide](../app/api/finance_agent_guide.md#guide-household-setup).
  Verify exact IDs and fields after any result, including a lost response.
  `GET /api/setup/members/{member_id}` verifies a known name even if the person
  no longer appears in Connections. For account creates compare before and after
  IDs, not names alone. Never retry blindly. Reload the same setup month to resume.

### Choose automatic staging for one bank

Guide version 13 adds `POST /connections/data/auto-sync`. With the member’s
approval, read `GET /connections/data/overview` on their dedicated client.
Match the connection and member. Check `auto_sync.can_edit` and, to turn it on,
`can_enable`. Use the JSON fields and revisions in `workflows.connections`.
Saving does not grant consent, map accounts, call the bank or book a transaction.

After any response or timeout, read that connection again. Check the revision,
preference and interval, then `state`, `blocker`, `next_attempt_at` and `outcome`.
A saved preference can be blocked. Resolve stale choices with the member before
resubmitting. For a `403`, use the currently paired client or ask the operator about
[pairing](PLAID_SETUP.md#restore-access-to-schedule-settings). Do not relink.

After a sync, `auto_sync.attempt_unsaved=true` means the server could not
persist the latest attempt. Its retry delay can be lost on restart. Report
the storage problem to the operator rather than repeating the request.

### Choose an account and import a statement

Use [Manage](MANAGE_API.md) at `GET /api/manage?month=YYYY-MM` to check the
account, effective statement policy, and prepared requirement. Guide version 12
adds `POST /manage/cardholders` to register primary and supplementary cards
against one existing credit account. Read Manage again before naming a card.
Match the row ID, account and role as well as the last four digits.

For CSV, OFX, or QFX, start with [structured imports](STRUCTURED_IMPORT_API.md)
at `GET /api/structured-imports`. Preview stores the original. `action=import`
requests immediate confirmation of a clean new file. Keep the import ID from
the redirect, then check the exact saved result. Use Upload for PDFs.

For verified household totals, use `GET /api/finance/month?month=YYYY-MM`.
Read [monthly report](MONTHLY_REPORT.md) for scope, paged contributors,
balances and the keyed display-label commands. These live results do not
replace a frozen period statement or include provisional Activity rows.

After intake, use `GET /api/finance/coverage?month=YYYY-MM`. Verify
`posting.sources` on transaction detail before any manual match or booking.
[Reconciliation](VALIDATED_INTAKE.md) can already have recorded the posting.

### Review an upload and close the month

1. Follow the [capture acknowledgement](CAPTURE_API.md) to the exact
   [document review](REVIEW_API.md). Use `GET /api/review` for pending work.
2. Use `GET /api/reconcile/decisions?month=YYYY-MM` for [statement decisions](RECONCILIATION_API.md).
   Verify the chosen line with its `readback` URL after each form submission.
3. Read [Close](CLOSE_API.md) at `GET /api/close/{month}`. Review the scope,
   required evidence, and confirmations before submitting an authorized action.

### Manage household choices over JSON

Look for these task IDs in `data.workflows` on the connected server:

| Task | First read | Reference |
| --- | --- | --- |
| `saved_views` | `GET /api/activity/views` | [Search privately or save and reopen shared filters](API_SAVED_VIEWS.md) |
| `planning` | `GET /api/category-targets` | [Review spending and plan a one-month target](API_CATEGORY_TARGETS.md) |
| `account_groups` | `GET /api/account-groups` | [Manage group membership and inspect statement balances](ACCOUNT_GROUPS_API.md) |

Use the JSON paths from the served workflow. These POSTs require a single
`application/json` object of at most 16,384 bytes without query parameters or
duplicate fields. `413` indicates an oversized body and `415` an unsupported
media type. A successful preview is not a saved change.

For [Processing and Approvals](QUEUES_API.md), start at `GET /api/queues/processing`
or `GET /api/queues/approvals`. Check each detail before acting. These queues
use form decisions, not JSON commands. An edited approval needs separate
authorization even when it uses the same URL as an unchanged approval.

For [Insights](INSIGHTS_API.md), use `GET /api/insights?month=YYYY-MM`.
Read existing text through `GET /api/insights/summary?month=YYYY-MM`.
Neither read sends a digest to the inference endpoint.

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

Use direct HTTP for [receipt uploads and retries](CAPTURE_API.md) and
[Activity original downloads](ACTIVITY_ORIGINALS_API.md). The CLI does not
preserve binary payloads.

For first-time bank history against an existing ledger, use [Initial history reconciliation](INITIAL_RECONCILIATION.md). It covers mapping, staged overlap decisions, ambiguous/legacy-only history and category apply/report/undo without direct SQL writes.

`--data FILE` reads one JSON object, bounded to 1,000,000 input bytes. `--data -` reads it from stdin. The client rejects repeated field names, including nested fields, before sending anything. Normal mode sends JSON without changing explicit booleans or nulls. `--form` sends scalar fields using the frontend's form encoding; null fields are omitted and nested objects/arrays are refused. Use each route's actual field names and current fingerprint/operation key. This generic client does not invent a second financial writer or bypass route validation.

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

### Record a transaction

Check `GET /api/finance/transactions` for a prior booking. Choose an active
account from `GET /api/manage`, a category from `GET /api/finance/categories`,
and a flow from `GET /api/activity/views` (`flow_kinds`). Stop if the choice
is ambiguous. Do not infer flow from the sign.

Send JSON to `POST /api/transactions` with `posted_on`, `description`,
`account_id`, signed `amount_cents`, `flow_kind`, and a stable `external_id`.
Use the category name as `category`. With `flow_kind=unknown`, an expense
category requires negative cents and an income category requires positive
cents. If the sign conflicts, JSON returns `422` without booking. Review the
flow and category rather than changing the sign or switching to `/txn/new`.
That browser form can treat the amount as a magnitude. For example, `12.34`
with `unknown` and an expense category records a debit in the browser.

A keyed form rejects a conflicting sign (`422`) when the flow is unknown
or the amount starts with `+` or `-`. A bare `12.34` with `purchase` still
means a debit. Use JSON for signed cents.

Unknown JSON fields, including `category_id`, return `422`. Missing or
unmatched names still fall back to Uncategorized. Check `category_fallback`,
then verify the account, category, flow, and signed split at
`GET /api/finance/transactions/{transaction_id}`. Never repeat an uncertain
request with a new `external_id`.

With `READ_ONLY=true`, `POST /api/transactions` and `POST /api/ingest` return
`403`. The MCP server omits write tools, and the shared writers refuse held
calls. Neither a bearer nor an advertised tool grants permission to write.

### Verify a transaction edit

`GET /api/finance/transactions/{transaction_id}` returns `edit.href`, `edit.fields`
and `edit.blocked_by` alongside the transaction and splits. This describes the
ordinary editor, not authority to change the ledger. Proposal-only clients
still use category proposals. Stop if the link is null or the month is closed.

Use the complete `edit.href`, including `txn_pin`. The pin identifies the
transaction and splits you inspected. For an explicitly authorized deletion,
change only the last path segment from `edit` to `delete`. Keep the query.
An ID alone cannot protect against a replaced or edited transaction. On
`409`, reread and reassess instead of retrying with a new pin.

For an authorized correction use `fn api POST` with `--form --data -`. Send
`posted_on`, `description`, `counterparty` and `notes`. Preserve their current
values unless changing them. An opening entry or multi-split transaction only
offers those four fields. When offered, submit `amount` in signed major units
and `category_id` together. Omit `flow_kind` unless changing it explicitly.
The form does not check `state_digest`. Check the current state before acting,
then read the transaction again and verify the date, text, signed amount, flow
and each split. A redirect alone is not confirmation. Never retry blindly.

## Planning and funding

Use [Budget](BUDGET_API.md) for the usual category amount and selected
month’s actual spending. [Goals](GOALS_API.md) covers linked transactions,
funding previews, and applying a reviewed allocation. Neither replaces
ledger reconciliation or month-end signoff.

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
