# Review a closing month with a household key

Use the [remote client](REMOTE_API.md) on the configured household origin.
Read `data.workflows.close_month` for the current form paths and confirmations.

```sh
fn api GET /api/help
fn api GET /api/close/2026-06
```

Use one non-future `YYYY-MM` in the path, without a query string. A bad month
returns 400 instead of selecting another month. This bearer-only, `no-store`
read does not prepare the month, create a period, or record a decision.

## Check the obligations

1. Check `month`, `close_state`, `locked`, and `current_snapshot_id`. A
   `snapshot_reference_id` without a current snapshot refers to history.
   If `read_only` is true, stop after inspection.
2. Inspect the live `statement_matrix` by `account_id`. Check `materialized`,
   `expectation_id`, `requirement_state`, `lifecycle_state`, `blocking`, and
   the document, line, and unresolved line counts. If `statement_setup_required`
   is true, review account policies before saving the requirements. Use the
   offered `prepare` path with `confirm_prepare=1` only when authorized.
   Reload the month. Do not waive a requirement just because evidence is missing.
3. Compare the live `checklist` with `exceptions`. A planning warning is not a
   close decision. Bank feed review can block sign-off even with no exceptions.
   For each exception, check its type, subject, reason, `affected_ids`, signed
   `amount_cents`, and `evidence`. A zero amount can indicate no single amount.
   The response omits raw snapshots, ledger notes, and operator evidence notes.
   For a `balance_assertion` with `evidence_gap`, read `exceptions[].evidence.blocked_by`.
   If the evidence is insufficient, stop rather than guessing.
4. Use `evidence_href` for browser inspection, not as a write path. A May debit
   can belong to a June statement. If the June reconciliation page has no row,
   Close links to the statement review or document summary when available.
   A missing link or decision form does not clear the exception. A document
   rerun covers the whole document.

## Record or withdraw a review

Use only the current `allowed_actions` paths on the month or the relevant row.
An empty object offers no Close form there. Send `month`, `actor`, and `reason`
with every form. Use a distinct stable `operation_key` per review decision.

For an open or reopened month, copy the exception's `allowed_actions.acknowledge`
path, including its opaque `exception_token`. For a locked exception, the path
uses `exception_id` instead. Do not construct a token from the projected fields.
If the token changes before sign-off, review the evidence again. A purchase
and an offsetting adjustment can change without changing the total.

```sh
fn api POST "$acknowledge_path" --form --data - <<'JSON'
{"month":"2026-06","actor":"Generated reviewer","reason":"Awaiting confirmation","evidence_note":"Checked the generated statement row","operation_key":"example-review-01","confirm_acknowledgement":"1"}
JSON
fn api GET /api/close/2026-06
```

Verify the same exception, `is_acknowledged`, `acknowledgement_id`, actor, and
reason. The item remains unresolved. To reverse this review, copy the **new**
`allowed_actions.withdraw` path with that acknowledgement ID.

```sh
fn api POST "$withdraw_path" --form --data - <<'JSON'
{"month":"2026-06","actor":"Generated reviewer","reason":"Review again","evidence_note":"New statement evidence arrived","operation_key":"example-withdraw-01","confirm_withdrawal":"1"}
JSON
fn api GET /api/close/2026-06
```

Check that `is_acknowledged` is false and `acknowledgement_id` is null.
Withdrawal appends a reversal. Neither action changes a saved report. Closing,
reopening, and adjusting a live `locked_assertions` balance require separate
approval. An adjustment can reopen the month and change the ledger.

An older close can lock a month without a saved report. Activity still lists
the rows with `can_review=false`. The period statement and its exports return
409. Do not substitute live totals for the missing report. If you have explicit
approval to reopen, follow `allowed_actions.reopen` and verify `close_state`
is `reopened` before editing. The new report shows current records.

## Adjust a locked balance

Use `locked_assertions` for **live** discrepancies, not the frozen exceptions.
Check `locked_assertions[].blocked_by` on the live row. The exception's
`evidence.blocked_by` describes the finding at sign-off.
A zero difference cannot resolve a missing statement or an ambiguous card sign.
For an open month use [Reconcile](RECONCILIATION_API.md#review-a-balance-discrepancy).
Save the assertion’s `readback` URL and `current_snapshot_id`. Review the
statement and signed `adjustment_cents`. If `adjustment` already exists,
inspect its `href` and approve the resulting `projected_amount_cents`, not
just the difference. Zero retires the existing amount and split in place.
For a linked assertion, check `statement_evidence.href` and save the review
revision and attachment `link_id`. Stop if `actions.adjust` is absent. A stale
statement or an unproven card balance sign requires [balance review](RECONCILIATION_API.md#review-a-balance-discrepancy), not an override.

Only with explicit permission to **both reopen and book**, post the returned
`actions.adjust.fields` to `fn api POST /close/assertion/adjust --form --data -`.
Keep `month`, `account_id`, `asof_date`, `assertion_id`, and `evidence_fingerprint`
unchanged. Add `actor`, `reason`, a distinct stable `operation_key`, and
`confirm_adjustment=1`. A replacement close invalidates the review, even if
its amounts match. Never omit the review fields or switch to a forced write.

After any response or timeout, GET the saved assertion `readback` and
`/api/close/{month}`. Check the same assertion, unchanged `statement_evidence`,
`blocked_by=tie`, and the adjustment ID. At `adjustment.href`, match the account,
date, signed amount, and single split to the approved projection. Verify
`close_state=reopened` and `snapshot_reference_id` equal to the saved
`current_snapshot_id`. These checks verify the current effect, not which
request caused it. An empty `locked_assertions` list alone proves neither.

## Verify before retrying

The client does not follow the forms' 303 redirects. After a redirect, a stale
404 or 409, or an uncertain response, repeat the same GET. Compare the snapshot,
exception identity, and current acknowledgement. Stop if the evidence or state
changed. Never replay a write just because a read failed. If the CLI response
limit blocks inspection, repeat only the GET with authenticated HTTP on the
configured origin and redirects disabled.
