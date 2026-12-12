# Review a statement line with a household key

Use the [remote client](REMOTE_API.md) and the `reconcile` and `positive_flows` workflows from `fn api GET /api/help`. The reads below return private, no-store JSON. `GET /api/reconcile` remains a coverage report, not a queue.

```sh
fn api GET '/api/reconcile/decisions?month=2026-06'
fn api GET '/api/reconcile/lines/17?month=2026-06'
```

Use the returned `readback` URL in place of the example line. Both reads require exactly one `month=YYYY-MM`. Invalid parameters return 422. A missing, excluded or out-of-month line returns 404. An active expectation sets the line month. Otherwise the declared statement period applies, not the posting date.

## Review before submitting

1. Find the line in `review_items`. This is the match queue. Compare its document, anchor, account, date, signed cents, currency and description with the evidence. A candidate score measures similarity, not approval. Use `candidate.href` to inspect its splits and source links.
2. Check `documents[].lines` for other active lines, including unmatched evidence and earlier decisions. Follow `readback` for one exact row. `in_match_review` is separate from `line.is_pending`, which describes whether the bank has posted the row. Do not book a pending row or invent a missing action.
3. Stop if `read_only`, `locked`, the relevant action is absent, or the evidence is ambiguous. A returned action does not authorize a write. Obtain approval for the specific effect.
4. Use the action's `path` on the configured origin. Send its scalar `fields` unchanged as a URL-encoded form, plus the explicit choices below. For example, after reviewing a match, send the chosen `candidate.confirm.fields` object on stdin to `fn api POST /recon/line/17/confirm --form --data -`. Do not send the surrounding action or the whole queue.

For a match, send `month`, `expected_revision`, `transaction_id` and `candidate_pin` together from the selected `candidate.confirm.fields`. The opaque pin binds this line to the reviewed transaction and its splits. Editing the merchant and changing it back, or replacing a transaction under the same ID, invalidates the old decision. Never swap a transaction ID or copy a new pin into an old form.

For a distinct event, `actions.promote` needs one `flow_kind` from `flow_kinds`. A credit starts as `unknown`, not income. Never classify from sign alone. Use `actions.ignore` only after confirming the row should not be recorded. Send `month` and `expected_revision` from the action. The line must still be in match review (`needs_review`). A pending debit can offer Ignore, but never Confirm or Promote. Booking also needs an active account and home currency on both the line and account.

A correction or a reset to `unmatched` invalidates the old line revision, even if a rerun returns the line to match review. On a conflict, reread the line and candidate and obtain a new decision.

## Explain a credit

- A row in `positive_flow_intake` may also appear in match review. Choose one path. Check `blockers` and existing transactions before `actions.recover`, which can create a transaction or reattach a preserved one.
- Inspect `positive_flow_reviews[].subject` and `proposals`. Use `accept-classification` only with evidence of the proposed income type. For `accept-pair`, inspect both endpoints, their dates and the projected effect. If `requires_allocation`, add `selected_category_id` from `allocation_options`, even for a single option.
- `reject` suppresses one interpretation. Find it again by `proposal_key` and `state=suppressed` to `restore` it. Undo only a live decision using `acceptance.actions.undo`. It carries the event ID and the current undo fingerprint, not the proposal fingerprint. A live acceptance can survive a document reset even when the line has no attached transaction.
- Add a specific `reason` to each positive-flow form. Keep that action’s `operation_key`, `evidence_fingerprint` and any `proposal_key` together. Fresh reads issue new keys. Retry only an identical authorized request with its original key. If the positive-flow review uses a review envelope, the line's `readback` month can differ. Stop if no line scope is available.

## Check whole-document scope

`documents[].counts` and `lines` cover the requested month. `whole_document.line_count`, `months`, `posting_months` and `affected_months` cover all active rows and relevant periods. Review the other months before approving **any** `whole_document.actions` form. The submitted month checks membership only.

For `assign-account`, keep the action’s `month` and `expected_revision` and add the verified `account_id` from `accounts`. This revision belongs to the statement review, not a line. Reconcile only fills a missing account on an unassigned statement with unmatched active rows. It cannot change an existing assignment. Review the statement metadata separately if the account needs correction.

Confirm rejects older forms without a `candidate_pin` or `expected_revision`, even on revision 1. For Promote, Ignore and Assign account, omitting `expected_revision` means revision 1, never the latest revision. Always send the returned value. A 409 means stop and read again, not substitute a newer revision into the old form.

`rerun` queues work, not a completed match. `unreconcile` can reset matches, delete disposable promotions or detach audited transactions. It is not single-line undo.

## Verify the decision

A 303 is not proof. A refusal can redirect with a notice. Use direct keyed HTTP with redirects off to inspect `Location`. After a response or timeout, read the original `readback` URL. Compare `line.id`, `source_document_id`, `match_status`, `matched_transaction_id` and `transaction`. Check the signed splits at `transaction.href`. Reload the queue to verify positive-flow state, relationship and allocation, or each affected document month. A line leaving the queue alone proves nothing.

On a stale revision, changed fingerprint, missing line or closed period, stop and reassess. Do not repeat a write to repair a failed read. If a response exceeds the CLI limit, repeat only the GET via direct keyed HTTP on the same origin.

## Review a balance discrepancy

1. Read `balance_discrepancies` from `/api/reconcile/decisions?month=YYYY-MM`.
   The month selects the assertion’s `asof_date`, not its statement period.
   Save the row and its `readback` URL. Compare the account, currency, source
   document, and `asserted_cents` with the statement. `ledger_cents` sums the
   signed splits through that date. `delta_cents` is ledger minus asserted.
   A `status=tie` row in this list has unresolved evidence. Check `blocked_by`
   and the corresponding `evidence_gap` in Close. Do not post an adjustment.
   For a statement source, follow `statement_evidence.href`. Match the approved
   review ID, revision, account, closing date, and expectation. Save the whole
   `statement_evidence` object, including `link_id`. A standalone assertion has
   no source document and no `statement_evidence`.
   After a verified closing-date correction, the earlier approval remains in
   history. Its old `readback` can return `statement_evidence_changed` even
   when the current queue is clear. Check the approved statement's current
   closing date instead of adjusting the old balance.
2. Review the exact effect. `adjustment_cents` is the signed change to the
   ledger. `projected_amount_cents` is the resulting transaction amount.
   If `adjustment` already exists, inspect `adjustment.href` first. Rebooking
   changes that transaction and its single split in place. For example, a
   change of -20000 cents on an existing +10000 posts a revised -10000.
   A zero projection retires the existing amount in place. The same transaction
   and split now carry zero, and the original and revised audit entries remain.
   Close no longer counts that retired row as an active `manual_adjustment`.
   A tie without an existing adjustment never creates a zero transaction.
3. Stop if `read_only` is true, `blocked_by` is set, or `actions.adjust` is absent. For a
   locked month use [Close](CLOSE_API.md#adjust-a-locked-balance), not `override`.
   Only after explicit approval, send the returned `actions.adjust.fields`
   (`account_id`, `asof_date`, `assertion_id`, `evidence_fingerprint`) plus
   `confirm_adjustment=1` to `fn api POST /recon/assertion/adjust --form --data -`.
   Never drop the review fields to use an older form. Do not send an amount.
4. Even after a lost reply, GET the saved `readback` URL. This is
   `/api/reconcile/assertions/{account_id}/{asof_date}` with a `YYYY-MM-DD`
   date and no query. Check the same assertion, source, account, date, currency,
   asserted amount, and `statement_evidence`. Expect `blocked_by=tie`,
   `status=tie`, and `delta_cents=0`. Verify
   `adjustment.transaction_id` (unchanged for rebooking), `amount_cents`, and
   `split_cents` against the approved projection. Follow `adjustment.href` to
   verify the posting date, account, adjustment flow, and signed split.

`statement_evidence_changed` means the source no longer supports the assertion.
Detaching and reattaching a document or approving a new revision invalidates
old forms even if the cents match. `unproven_credit_sign` means the nonzero
card balance does not match signed ledger splits excluding all reconciliation
adjustments through that date. Review the source instead of forcing a tie.

Readback verifies the current effect, not which request caused it. Neither a
tie with `adjustment=null` nor leaving this list establishes the effect. A moved or
inconsistent adjustment returns `blocked_by=adjustment_conflict`. Stop on a
conflict, a missing assertion (404), or a mismatch. A 409 requires fresh
review, not a new fingerprint on the old decision.
