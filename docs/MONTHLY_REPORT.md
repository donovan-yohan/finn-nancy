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
3. To improve labels, use `metric=metadata`. GET the purchase's
   `/api/finance/transactions/{transaction_id}/metadata` via `metadata_href`.
   Check `examples`, `offer`, `allowed_fields`, `blocked_by`, `splits` and
   the transaction-specific `revision`. Only eligible verified single-split
   purchases with supported evidence qualify. Leave unsupported labels broad.
4. POST JSON to that same path. Send a new `operation_key`, `expected_revision`
   from step 3, `split_id`, `action` set to `set`, and the exact offered
   `merchant`, `category_id` or both. This replaces the display labels.
   Omitted labels revert to the originals. For `can_undo`, use a new key and
   current revision with `action` set to `undo` and no labels. Never include
   an actor, override, accounting field or source edit.
5. GET metadata again. Check the effective labels, revision and `history`
   for the actor, time, change and evidence. After a lost response, check
   first. An identical retry by the same caller returns the original receipt.
   Match the receipt's `id` and `operation_key` in the current posting's
   `history`. If the posting is gone or the event is absent, the receipt
   proves only that the earlier request succeeded. Do not reapply the label
   to a replacement posting. Check `metadata_event_id` and the effective
   labels to see what applies now.
   On 409 reread current state. Stop on read-only refusal or a locked period.
   Refresh the month. Categories can regroup, but the evidence, split amounts,
   income, net spending, cash movement and balances must be unchanged.

These labels are for the live report. They do not train a rule, impersonate
household approval, rewrite an original or change the ledger. A later
confirmed decision takes precedence.
