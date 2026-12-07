# Account groups

## Product

Save a named group of existing ledger accounts to see what those accounts hold or owe together. A group can be three chequing accounts, a set of credit cards, or a mixed set. Accounts can appear in several groups. Group membership does not change ledger ownership, household inclusion, reconciliation, statement expectations, or archived reports.

Start in **Statements → Account groups**. Create a group by naming it and selecting accounts. Match otherwise identical labels by the local ledger number shown in **Manage → Accounts**, not by an external account identifier. Reopen a group to see balances, or edit its name and membership. Removing a group removes only the saved view. No default groups are created.

## Balance display

The default uses the latest recorded statement balances on or before today. A date can move the cutoff back. Every member keeps its own actual statement closing date and a link to the supporting review when available. A cutoff is not a bank balance date. If member balances have different dates, the subtotal gives the actual date range. If some balances are unavailable, the subtotal is labeled partial; if none are usable, it does not display a total. An evidenced zero is a valid balance.

- **Cash, chequing and savings:** Add signed balances. An overdraft lowers the displayed balance.
- **Credit cards:** Add the amounts owed on each card. Show positive card credits separately; one card's overpayment does not pay another card's debt.
- **Mixed groups:** Show the net recorded statement balance, not spendable cash or total debt.
- **Different currencies:** Never combine currencies or estimate exchange rates. Show subtotals only for currencies with usable evidence. Unsupported currency, an unvalued investment, a removed account, and missing evidence remain visible as unavailable rows rather than zeros.

For example, three same-currency chequing balances of 120,000, 80,000, and 5,000 cents total 205,000 cents. Without usable evidence for the second account, the known subtotal is 125,000 cents, partial. Two cards at −30,000 and +4,000 cents show 30,000 cents owed and 4,000 cents in card credits, not 26,000 cents owed.

## Data and authority

Group definitions and membership are household presentation data. Store no derived balance, bank credentials, statement content, or duplicate ledger rows. Membership binds the canonical account lifetime, not a reusable numeric ID or label. Account renames retain membership. Retired members cannot silently bind to replacement accounts. Group edits and deletion require the displayed revision and the existing same-origin form or verified bearer authority; read-only installations cannot save changes. No financial writer or period transition is added.

Derive balances in one read snapshot. Start from membership and choose the latest recorded assertion no later than the cutoff. Require its current reviewed source, canonical account, printed date, period, and currency to agree. Skip a superseded closing date only when the audit confirms the correction and the same document's approved replacement is active and within the cutoff. Do not silently backdate a result when its newest assertion has otherwise lost usable evidence. Current accounting admits the configured home currency only. A nonzero credit-card assertion also needs a matching signed ledger balance, excluding assertion-derived reconciliation adjustments, to establish the debt or credit sign. A disagreement stays visible and outside the subtotal. This sign check is not certification that a period is closed or reconciled.

No provider balance polling, intraday estimates, balances rolled forward from transactions, investment valuation, automatic group rules, or historical snapshots of group membership are included.

## Acceptance

- Create a cash group and a credit group from the ordinary desktop or phone entry point. Reopen, edit and remove them. Verify exact account identity (including duplicate display names), the current member list, and persisted readback.
- Verify cash overdraft, credit debt plus overpayment, mixed groups, unknown and exact zero, distinct closing dates, the selected cutoff, and incompatible currency. Follow a shown source link to the correct account's review.
- Refuse stale writes and superseded source evidence. Keep removed accounts visible without rebinding a reused ID. An edit in one group must not mutate another group or any account, transaction, statement, or close snapshot.
- Verify the additive migration on fresh, legacy and copied synthetic ledgers. An earlier application build does not support the new migration sequence; follow the normal pre-migration backup procedure for rollback.
