# How verified activity reaches the ledger

Finn Nancy records supported postings as the evidence arrives. A receipt can
arrive before or after the bank entry. Neither a missing category nor an offline
assistant delays a verified purchase. An unexplained credit is not income.

## Check a month

Use a keyed client on the configured private origin. These reads do not start a
sync, run a model or change the ledger.

```sh
fn api GET '/api/finance/coverage?month=2026-01'
fn api GET /api/finance/transactions/7
```

Use the actual month and returned transaction ID. Check the response caller,
currency, inclusive dates and `as_of` first. On the coverage response:

- `sources` lists configured statement requirements and eligible bank feeds.
  Check actual dates, `last_success_at`, failures and retry timing. A local sync
  time is not the bank's freshness guarantee. A full statement can cover a short
  feed. A feed cannot satisfy a missing statement requirement.
- Check `blocking` separately from source `complete`. A reconciled statement
  can cover only part of the month (`partial_period`). Without a full feed for
  that account, calendar coverage remains incomplete. Overall `complete` does
  not certify unconfigured accounts or replace Close's policy checks.
- `rows` identifies exceptions and broad purchases. A row can count and still
  need investigation: check `included` and `blocking` separately. Pending rows
  do not count. `broad_purchase` already counts. For `source_changed`, the last
  verified entry still counts, including a verified principal and interest split.
  Its unaccepted replacement does not. A bank debit with `included=false` can
  still affect cash without counting as income or spending. During a
  `posting_interrupted` retry, the report keeps a verified cash debit only
  for the same observation. A new or changed debit needs its own verification.
  If a later leg makes an automatic pairing ambiguous, `disputed_relationship`
  blocks both months. Detail shows `status=disputed` and the original
  `recorded_status`. No link is deleted or silently reassigned.
- `groups` summarizes the same rows by reason, currency, inclusion and impact.
  `amount_cents` sums known amounts only; check `known_count` against `count`.
  The [monthly report](MONTHLY_REPORT.md) includes these diagnostics.
  Do not add these subtotals to a report. `complete=false` does not mean zero.

On transaction detail, compare `posting.sources` with the expected account,
posted date, signed cents and currency. Check `is_current`, `history`, `movement`
and `relationships` (including revocations). A ledger row without a posting
source is not by itself proof the bank posted it. Activity can show provisional
items. Formal Close still has its own evidence requirements and frozen history.

## When intake records a transaction

- **Bank.** Manual and scheduled sync commit one validated window and cursor.
  After commit, reconciliation checks the current member consent and binding.
  A main source can supply one new posting. A matching source can only corroborate
  an existing entry. Use [Connections](PLAID_SETUP.md) to fix an account mapping;
  saving can immediately reconcile eligible observations already on hand.
- **Statement.** [Import](STRUCTURED_IMPORT_API.md) can stage a new, clean file
  in one submission. Reconciliation requires a current approved review, required
  statement link, current line and source anchor. An override cannot turn on
  automatic booking. Mapped CSV and extracted page rows need explicit posted
  status. OFX uses the posted list and the transaction name, not an appended
  memo. Confirming a file does not confirm every transaction.
- **Receipt.** A receipt alone does not establish the bank posting date. Match one
  supported purchase with consistent amount, account and merchant or reference
  evidence. A default account or inferred date cannot prove identity. Uncertain
  overlap retains the evidence instead of creating another expense. A receipt
  already matched to a statement can appear for comparison without accepting
  another attachment. To record a distinct purchase, use the current comparison
  and explain why it is separate. Email authorizations do not prove posting.

The rule set is in `app/reconcile/posting_rules.py`. It accepts specific source
codes (for example OFX `POS`) and narrowly defined transaction descriptions
such as `POS PURCHASE …` or `PAYROLL DEPOSIT …`. A merchant, sign, category,
free-text memo or similarity score is insufficient. A conflicting code, missing
posting status, foreign amount or unclear flow leaves the row out. The FN-149
similarity gate does not authorize these decisions and remains unchanged.

The same account, amount and date can describe several real purchases. Keep
separate source identities. Match across sources only with unique corroboration.
If two distinct main-feed purchases are identical and only one appears on the
statement, both purchases count. The overlap stays unresolved rather than
claiming which bank ID the statement cleared. A shared reference cannot override
conflicting amounts, loan allocations or original purchases. An internal transfer or
card settlement needs two supported, equal and opposite legs. An offset needs
an identified original. Refunds and reimbursements share its cap; a reversal
must be exact and exclusive. Unpaired evidence does not supply a missing leg.

## Recovery and corrections

The local reconciler rechecks evidence after staging, on restart and while the
server runs. Interrupted local work retries with delays from 30 seconds to five
minutes. It checks for existing effects inside the writer before making a new
one. It never fetches financial data. Network retries use the separate
[connection schedule](PLAID_SETUP.md#optional-automatic-staging). Read-only
mode prevents local writes. Disabling a connection or withdrawing consent does
not delete accepted transactions.

A failed bank window cannot advance its cursor. Inspect its sanitized reason
and retry deadline. After an uncertain response, read the original operation
or import, accepted sources and coverage before considering a retry. Follow
[feed decisions](BANK_FEED_CONTRACT.md) or [statement reconciliation](RECONCILIATION_API.md)
for an exception. Respect revocations and locked periods. Ask the household
only when a necessary fact or authorization cannot be obtained from evidence.
Check that the link or posting appeared exactly once and the blocker cleared.
Migration does not automatically book old unresolved observations.
