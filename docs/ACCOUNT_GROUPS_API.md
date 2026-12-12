# Inspect and change account groups over JSON

Use your assigned [remote client](REMOTE_API.md). Start with `fn api GET /api/help` and read `data.workflows.account_groups`. The same requests work over authenticated HTTP on the configured origin. CLI responses put the JSON result in `data`. No browser, form encoding, or server access is required.

## Choose the exact accounts

1. Call `GET /api/account-groups`. If `read_only` is true, inspect only. Get permission before changing a shared group.
2. Match `accounts` by name, institution, kind, currency, and local ledger `account_id`. If labels match, confirm the ledger ID. Copy each `key`, not its numeric ID. This key identifies one account lifetime.
3. Match an existing group by `groups[].id`. Each definition includes `name`, `revision`, and ordered `member_keys`. Read the group before replacing or removing it. The list offers only active accounts. A group can retain a retired member, but another group cannot add it.

## Check the balance evidence

Call `GET /api/account-groups/{group_id}?through=2025-02-28` with the saved ID and the intended cutoff. Omit `through` for today. Use one calendar date in `YYYY-MM-DD` format, no later than today. The date selects statements for **current membership**, not historical membership or a frozen report.

Match `group.member_keys` to `rows[].member.key` in order. Each usable row has `reason: available`, `signed_cents`, the actual `asof_date`, and the exact `source_document_id`. The optional `review_path` opens that statement for a person. For JSON, use `source_document_id` as `doc_id` in `GET /api/review/statements/{doc_id}`. Check `review.account_id` and `review.period_end_on` against the row. A date or link alone does not establish a usable amount.

- Compare `available_count` with `member_count`. `coverage` is `complete`, `partial`, or `unavailable`. Zero is a balance. `null` is not.
- Report exclusions by `reason`: `missing_account`, `inactive_account`, `no_assertion`, `untrusted_source`, `unsupported_currency`, or `unproven_credit_sign`. Do not substitute an older balance when current evidence fails.
- Read `totals` separately by currency. Check each `min_asof_date` and `max_asof_date` and disclose different dates. A bucket with no usable amounts has null totals. Only supported home-currency evidence counts.
- For `cash`, read `signed_cents`. For `credit`, report `owed_cents` and `card_credit_cents` separately. For `signed_net`, the signed balance is neither spendable cash nor total debt. See [balance rules](ACCOUNT_GROUPS.md#balance-display).

## Save one decision and verify it

Use `Content-Type: application/json` or `fn api POST PATH --data -` with one JSON object on stdin. Replace the illustrative keys and revisions with values from your reads. Do not send extra fields, repeated fields, or query parameters. A request body can be at most 16,384 bytes.

- **Create** with `POST /api/account-groups`. Send `{"name":"Shared cash","member_keys":["<first key>","<second key>"]}`. Use a unique name ignoring case, 1 to 80 printable characters, and 1 to 32 distinct keys. The household can save up to 32 groups. Expect HTTP 201 and `status: created`.
- **Replace** with `POST /api/account-groups/{group_id}`. Send `{"revision":1,"name":"Reserve","member_keys":["<second key>"]}`. Use the current integer revision and the entire ordered selection. Omitted members leave the group. Expect HTTP 200 and `status: replaced` with an advanced revision.
- **Remove** only after confirming the exact group. Send `{"revision":2}` to `POST /api/account-groups/{group_id}/remove`. Expect HTTP 200 and `status: removed` with the removed definition. This does not remove accounts, statements, or ledger entries.

Check the receipt's `group` against the intended ID, name, revision, and ordered keys. Reload the list and read the exact ID at the same cutoff. Compare the definition and evidence again. For removal, verify absence from the list and a 404 on that ID.

**If the receipt is missing, do not resend.** There is no operation key. Reload the list. For creation, look for the intended name and ordered keys, then inspect the matching ID. For replacement or removal, inspect the original ID. Current state cannot prove who changed it. If the result is uncertain, stop and ask.

On 403, stop writing. On 404 or 409, reload before deciding again. A revision conflict, duplicate name, or full group list is not permission to overwrite another change. Correct invalid dates (400), oversized bodies (413), or invalid JSON fields and unavailable selections (422) before making a new request.
