# Check Processing and Approvals without scraping

Use the [remote CLI](REMOTE_API.md) or send a bearer key to the configured origin. Keep redirects off. The queue reads return JSON with `Cache-Control: no-store`. The CLI puts that JSON under `data`. Keep responses private, especially the separate detail reads.

```sh
fn api GET /api/help
fn api GET /api/queues/processing
fn api GET /api/queues/approvals
fn api GET '/api/queues/approvals?scope=completed&page=1'
```

Start with the `capture` or `category_review` workflow. Both indexes return `read_only`, `page`, `next_page`, and up to 50 `rows`. Start at page 1. Send `next_page` as `page` until it is null. Keep the same scope. Unknown or repeated filters return `422`.

Pages are live. A worker or another reviewer can move a row between requests. Save its ID and `detail_href` before acting. Never treat a missing row or a redirect as proof of a decision. When `read_only` is true, inspect only. The indexes omit retry and decision forms in that mode.

## Check a server file

`GET /api/queues/processing` lists staged and review files first, then other files, newest ID first in each group. It does not include unsent device copies or replace a [capture acknowledgement](CAPTURE_API.md).

1. Read `detail_href` (`GET /api/documents/{doc_id}`). Match `doc_id` and `sha256`. `booked` is true only when a receipt is the primary source of a transaction listed in `detail.transaction_ids`. A receipt attached to an existing purchase can have `booked: false` and an empty `transaction_ids` list. Check `detail.extractions[].transaction_id` and `review_status` before considering another booking. Verify the attachment in `GET /api/finance/transactions/{transaction_id}` under `evidence.bank_receipt_evidence`. `booked` says nothing about statement reconciliation.
2. If `extraction_failed` is true, use an empty POST to `retry_href` only when present and authorized. Recheck the exact document and its job after the response or a timeout. Do not upload another copy.
3. If `review` is null, do not infer an editor from `needs_review`. Otherwise use the `review.kind` below. The opaque `review.href` opens the matching HTML selection. Stop on `404`, `409`, or a changed selection. The link checks the selection on read, not at form submission.

| Kind | Identifier for the existing workflow |
| --- | --- |
| `receipt` | Read `GET /api/review/documents/{doc_id}`. Match the file hash and `extraction.id` to the queue’s `review.extraction_id`. Send that review’s `receipt_token` once with approve, attach, or reject. Stop if the token is missing or the selection changed. See [receipt review](REVIEW_API.md). |
| `statement` | `doc_id` and `review.revision` for `correct_statement`. |
| `import` | `review.import_id` and `review.revision` for `import_statement`. |

After a decision, recheck the same document, its extraction status, and any linked transaction. A rejected extraction is not a rejected purchase.

## Check a proposal

`GET /api/queues/approvals` defaults to `scope=pending`. It includes `proposed`, `needs_evidence`, and snoozes due today or earlier. Future snoozes remain available by exact ID. `scope=completed` lists `approved`, `edited_approved`, `rejected`, and `reverted`. Both lists use creation time descending, then proposal ID descending.

1. Read `detail_href` (`GET /api/finance/proposals/{proposal_id}`) for the proposal, evidence, and audit. For a category change, inspect `GET /api/finance/transactions/{transaction_id}`. Compare the selected `split_id`, signed split and transaction amounts in cents, currency, and current and target category IDs. `category_change` describes current rows, not the historical before-image. Stop on unresolved references, changed evidence, or a `locked_month`.
2. Use only an authorized entry in `forms`. Each value is an existing POST path. Omit `override`.
   - `approve` and `revert` take an empty form. Never send an empty approval when `approve` is absent.
   - `edit-approve` uses the same approval path but requires separate authorization for a specific replacement. For `recategorization`, send `to_category_id` from `GET /api/finance/categories` (an expense for a purchase or fee). For `subscription_label`, send a `decision` key from `subscription_decisions`. If only `edit-approve` is listed for approval, the proposed value cannot be applied as-is. Check for `edited_approved` and compare `original_payload` with `payload`.
   - `reject` and `request-evidence` require nonblank `feedback`. For `snooze`, use an ISO `snoozed_until` date or omit it for the first of next month.
3. After a redirect, refusal, or timeout, read the same `detail_href` again. Check `status`, the audit transition, and `snoozed_until` for a snooze. Verify the exact split and its siblings after approval or undo. If the CLI response is too large, repeat only the GET via direct keyed HTTP.

A listed form is not permission or a guarantee of success. For example, an applied decision can have a revert record even if a later edit now prevents undo. The existing writer checks the current state. Do not replay a decision blindly.
