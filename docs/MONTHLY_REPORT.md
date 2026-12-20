# Monthly report

On Home, choose a month and open **View monthly report** under Spending.
The report answers two questions for that calendar month: what did the
household earn and spend, and why did cash change by a different amount?
Select an amount to see the rows that contributed to it. Expand a row for
its signed components, account, splits and evidence. The report does not
require an agent, a monthly sign-off or a decision on every merchant.

## Which rows count

[Validated intake](VALIDATED_INTAKE.md) establishes posting facts. Use the
posting date, not a receipt date, authorization date or import time. Multiple
sources for the same event count once. Separate purchases of the same amount
still count separately. Activity and Home can show provisional items. This
live report neither rewrites nor stands in for a frozen period statement.

Check **Accounts and coverage** for the currency, included accounts, missing
statements, changed evidence and last successful reads. A partial month shows
the accepted rows that are available. A disputed replacement does not add
another transaction. A retry can bring in missing evidence later. Do not add
coverage subtotals to spending. Unknown and zero are different. Account
ownership and card use are separate. A shared household view, a bank link
or a card label does not establish joint ownership.

- Income includes external earnings and earned interest. Borrowing, withdrawals
  and transfers are not earnings.
- Net spending is purchases plus fees and charged interest, less linked
  refunds, reimbursements and reversals. Splits contribute their own amounts.
  A card purchase counts when posted, not again at repayment. A debt payment
  contributes only its evidenced interest. A movement without a supported
  breakdown can appear in cash without a guessed spending allocation.
- One-off and recurring purchases stay in the total. An explicit frequency
  note or a confirmed subscription can establish frequency. Equal amounts
  alone cannot. Conflicting evidence leaves frequency unknown.

## Cash accounts and balances

Cash starts with eligible chequing and savings accounts in the home currency.
Changing the selection changes the cash comparison, not household spending.
Check exclusions before comparing totals. No currency conversion is implied.
A verified debit can still appear in cash if the account becomes inactive,
the feed loses access or the month closes. Check **Accounts and coverage**
for the current problem. A changed bank row needs its own evidence.

Account activity shows both sides of an internal transfer. Consolidated in
and out remove matching legs inside the selection and month. A transfer to
an unselected account or a leg in another month changes this month's cash.
Missing counterparts stay visible. Adjustments appear separately.

For example, suppose income less spending is 1,782.00. A 420.00 payment for
last month's card purchases and 100.00 of loan principal took cash out but
were not new expenses. A 30.00 card refund reduced spending without adding
cash. Cash rose by 1,232.00. Select each explanation to see its source rows.

Computed close = evidenced opening + cash in − cash out + adjustments.
The residual is the independently evidenced close minus the computed close.
Check the dates and original statements. A missing or off-cycle boundary can
leave the comparison unknown. A zero residual alone does not establish
reconciliation. Neither the report nor the agent creates a balancing entry.

## Keyed reads and display labels

Start with `GET /api/help` and `workflows.household_month`. See the
[API guide](REMOTE_API.md) for authentication. Requests are local reads
unless a metadata write is explicitly submitted.

1. `GET /api/finance/month?month=YYYY-MM` returns `figures`, `accounts`,
   `coverage`, `cash`, the first page of posted activity and a `revision`.
   All amounts use integer cents. Check `cash.account_ids`, `cash.accounts`,
   `cash.totals`, `cash.bridge` and `cash.reconciled`. To narrow cash, pass
   `cash_account` once with comma-separated IDs from `cash.eligible_account_ids`.
2. Use any returned figure key as `metric`, for example `net_spending`,
   `difference` or `cash_change`. Sum `rows[].contribution_cents` across
   pages, not each transaction's face amount. `parts` explains the split
   or signed component. Follow `next_page` as `page` with the same scope,
   `limit` (default 25, maximum 200) and `revision`. On 409, discard old
   pages and read from page 1. Use `original_href` only on this origin.
3. Use `metric=metadata` to find purchases missing labels or `metric=purchases`
   to revisit an already labeled purchase. Follow `metadata_href`
   to `GET /api/finance/transactions/{transaction_id}/metadata`. Keep that path
   for edits and undo, even if the purchase leaves the missing-label list.
   Check the original facts, `splits`, effective labels, `history` and the
   purchase's own `revision`. Only verified single-split posted purchases qualify.

### Choose the label action

POST keyed JSON to the same metadata path. Send a unique `operation_key`, the
current `splits[0].id` as `split_id` and the metadata `revision` as `expected_revision`. Never
include an actor, override, accounting field or source edit.

- **Add or edit a label.** With `action=annotate`, send `merchant`, `category_id`
  or both. Check `annotation_blockers.merchant` and `annotation_blockers.category_id`
  separately. A `null` blocker means the field is eligible with evidence, even
  without a server suggestion, earlier purchase or approval. Select `category_id`
  only by matching an `id` and `name` in the returned `expense_categories`.
  `no_expense_categories` means the list is empty. `invalid_category` means
  the chosen ID is not eligible. Leave unsupported or disputed fields out.
  Omitted labels keep their values and evidence.
- **Accept an exact offer.** `blocked_by` applies to `action=set`, not to
  `action=annotate`. Check `examples`, `offer` and `allowed_fields`. Send only
  the exact offered `merchant`, `category_id` or both, without `provenance`.
  Omitted offer labels revert to the originals. Independent annotations on
  omitted fields remain. To retain every omitted label, use `action=annotate`.
- **Undo.** Check `can_undo` on a fresh read. If true, use `action=undo` with
  a new key and current revision and split ID. Send no labels or `provenance`.
  Undoing an annotation restores the previous valid labels and their original
  support. It cannot revive withdrawn claims or override protected fields.

For `action=annotate`, include a `provenance` object with exactly one entry
per supplied label and no others. Each needs a `kind` (`receipt`, `order` or
`rule`), a stable opaque `reference` and a `reason` connecting this purchase
to the label. Keys and references must match `[A-Za-z0-9][A-Za-z0-9:._-]{0,119}`.
Use trimmed printable text for `merchant` (1–160 characters) and `reason`
(1–320). The client attests to the evidence. The server
does not verify the source. Never invent a label, upload the source or put raw
text, links, account details or other private data in the reference or reason.

One source can support both fields with separate reasons. For example, this
is the `provenance` value alone when a single receipt supports both labels:

```json
{
  "merchant": {"kind": "receipt", "reference": "ref-7bd8d9f761a4", "reason": "The matched receipt names the bakery as the seller."},
  "category_id": {"kind": "receipt", "reference": "ref-7bd8d9f761a4", "reason": "The itemized purchase was bread for home, so it belongs in Groceries."}
}
```

### Verify the result

Keep the operation receipt. GET metadata again and match the receipt's `id`
and `operation_key` in the current posting's `history`. Check the recorded
`actor` against the named client, the time, the change and the annotation's
`history[].provenance`. The receipt proves acceptance, not what applies now.
Check the new `revision`, `display_merchant` and `splits[0].display_category_id`.
Use `label_sources` to find the operation key behind each label. The newest
event still supplying a label is `metadata_event_id`. It can predate an undo.
Refresh the month and its contributors in the same cash scope. Categories can
regroup, but the source evidence, split amounts, income, net spending, cash
movement and balances must be unchanged.

After a lost reply, read first. Only an identical retry with the same caller
and `operation_key` can recover the original receipt. On 404 or if a receipt's
event is absent, stop. Never reapply a label to a replacement posting. On 409,
recheck for a stale revision, key conflict, ineligible field or locked posting
or linked month. Do not bypass a lock. Stop on 401 (missing or invalid bearer),
403 (read-only) or 422 (invalid body).

These labels are for the live report. They do not train a rule, impersonate
household approval, rewrite an original or change the ledger. A later
confirmed decision takes precedence.
