# Request and verify category suggestions

Start with `fn api GET /api/help` and open `data.workflows.category_review`.
Check [the approvals queue](QUEUES_API.md) for existing proposals. Use the
same [keyed client](REMOTE_API.md) for all requests below.

## Inspect the backlog

Run `fn api GET /api/backlog`. The default covers open months. Only on
explicit request, add `include_closed=1` to inspect closed months. Check
`closed` on each row. Inclusion does not reopen a period or override a lock.

Pass the opaque `next_page` string unchanged as `page` until `next_page`
is null. Keep the same filter. Do not increment the displayed page number.
A category approval can remove an earlier row without shifting the next page.
The cursor checks split identities, amounts, and posting dates across all
purchases and fees in scope, including confirmed splits and unread pages.
If those positions, the last transaction’s revision, or the filter change,
the server returns 409. Discard the partial list and restart without `page`.
Pages are live. Refresh from the start to see changes in review status on
earlier pages.

`all_months_expense_splits` counts expense splits across all months, including
closed ones. `uncategorized_count` counts those labeled Uncategorized in
reports. Neither count measures how many splits still need confirmation.

Match `transaction_id` and `transaction_split_id` to the splits from
`GET /api/finance/transactions/{transaction_id}`. Check `split_amount_cents`
(signed), `currency`, and `category_id`. Even a reconciled purchase with an
assigned category can lack accepted category evidence. Follow `proposal_href`
for an active backlog proposal. Other sources can also have an active
recategorization.

## Queue one authorized batch

If `read_only` is true, stop before submitting. The worker scans the current
backlog when the job runs, not the page you inspected. It takes the largest
single-split candidates (`mutation_supported=true`) first, then skips those
with `has_active_recategorization=true`. Locked months never consume a slot.
Never use a batch for a request limited to specific transactions.

The limit counts candidates over the whole job, not proposals per attempt.
Before inference the worker saves the selection, even if empty. A retry may
repeat an interrupted inference but cannot add other purchases or replace
a proposal you rejected. A changed or newly locked purchase can be skipped.
An interrupted older job without a saved selection fails closed rather than
starting a new batch.

Save a fresh lowercase UUIDv4 as `operation_key` **before sending**. This is
a nonsecret correlation ID, not the API key. Run
`fn api POST /api/backlog/suggest --data -` with a JSON object on stdin.
For example, replace the placeholder before use:

```json
{"operation_key":"<fresh lowercase UUIDv4>","limit":25,"include_closed":false}
```

`limit` is an integer from 1 to 100000 (default 25). Use 100000 for the
browser’s **Queue all suggestions** cap. Leave `include_closed` at its default
of `false`. The receipt echoes the requested boolean for compatibility, but
the worker always excludes locked months before applying the limit.
Keep the receipt’s `job_id`, `status_href`, `limit`, and `include_closed`.

## Recover the receipt and check the outcome

If the response is lost, read `GET /api/backlog/requests/{operation_key}`.
Match the options and any known `job_id`. A repeated identical command returns
the same receipt while writable. Changed options conflict (409). If a read
fails, returns 404 or 409, or disagrees with the request, stop. Never infer
failure from absence, choose the newest job, or blindly submit another batch.

Read `status_href` (`GET /api/backlog/jobs/{job_id}`). A job of another type
returns 404. Check `attempts` and `status`. Poll `pending` (including retries)
or `running` without resubmitting. On `dead` or `error`, stop and review any
partial results. `done` means the worker finished, not that every candidate
received a suggestion. The worker does not persist per-row skip or error counts.

Follow numeric `next_page` as `page` for the same job. `proposal_ids` lists
committed proposals across its attempts. It can be empty. A null list means an older
batch label cannot reliably identify a job’s proposals. Inspect each ID via
`GET /api/finance/proposals/{proposal_id}`. Neither a job nor a proposal
approves a category. Decisions still require separate authority, current
[approval forms](QUEUES_API.md), and an unlocked period.

Before approval, match the proposal to its queue row. Inspect the transaction and
split. Compare `payload.expected_state_digest`, when present, to the current
`state_digest`. Stop on a mismatch. Use `--form` for decisions, not a JSON
body. An empty approval accepts the proposal as submitted. Use it only if
`forms.approve` is available and authorized. The browser backlog also checks
whether the proposal can be approved as submitted. A stale suggestion can
remain visible without an **Approve** button.
