# Preview and stage a statement without reading HTML

Use `fn api GET /api/help` and follow `workflows.import_statement`. Use the
configured origin and bearer key for every request. Send both writes directly
over HTTP with redirects disabled. `fn api` does not upload multipart files or
return the `Location` header. The JSON reads use `Cache-Control: no-store`.
Keep the statement and returned financial details out of logs.

## Choose Preview or Import

Omit `action` or send `action=preview` to save the original and inspect it
without staging. With permission to import, send `action=import` on the same
multipart request. The browser offers both choices on a trusted origin.

Import can confirm only the clean, nonempty first preview created by that
request. Pending rows stay in Preview. An earlier preview, even with identical
bytes, is not permission to confirm it. The normal currency, account, period
and overlap checks still apply. Preview and confirmation commit separately:
a lost response can leave just a preview. Check the result before doing more.
The writer checks the active account and the latest preview under the same
lock as staging. A new mapping can invalidate an older confirmation. Use the
latest attempt. Only explicit recovery of identical parsed effects can use an
older mapping.

## Create a preview

Use only the `adapter_kinds` returned by discovery: `mapped_csv` for CSV and
`ofx` for OFX/QFX. For PDF statements, use **Upload** instead. The preview
form rejects `adapter_kind=pdf`, `.pdf` filenames, `application/pdf` file parts
and detected PDF content, including PDFs with leading bytes. A keyed request
returns `400 invalid_import_preview` before capture, so **Upload** can still
queue the original for processing. For a mislabeled export, correct the file
name or content type before retrying.

1. Read `GET /api/structured-imports`. Choose an active account by `id`, name,
   institution and currency. Check `home_currency`, `max_bytes` and `max_rows`.
   If `read_only` is true, you can still inspect existing attempts and their
   rows. `can_confirm` is false, the browser omits both forms and both writes
   return `403`. The recovery query below remains available.
2. Send `POST /review/import/preview` as `multipart/form-data` with `file`,
   `account_id` and `adapter_kind`. For `mapped_csv`,
   check `defaults` against the file. Match `date_column`, `description_column`
   and `amount_column` to exact header names. For separate withdrawals and
   deposits, send an **empty** `amount_column` and supply both `debit_column`
   and `credit_column`. Omitting `amount_column` selects the signed default.
3. For CSV, set `date_format` from `date_formats` and `delimiter` to the
   separator (`tab` for a tab). Map `balance_column`, `currency_column`,
   `pending_column` and `fitid_column` when present. Check `default_currency`
   before using it for a file without currencies. Do not infer the currency.
   Except for `amount_column`, blank optional CSV fields use the advertised
   defaults in both preview and recovery. A blank `default_currency` means `CAD`.
4. Include optional statement evidence in that same request. Dates use
   `YYYY-MM-DD` for `period_start_on`, `period_end_on` and `statement_issued_on`.
   Send `opening_balance` and `closing_balance` in decimal units, not cents.
5. Save the original bytes and complete form choices privately before sending.
   Start with that build’s `defaults`, overlay the actual fields as strings,
   including `account_id`, `adapter_kind` and explicit blanks, and keep the
   file separate. On `303`, retain the same-origin `Location` matching
   `/review/import/{import_id}`. Extract the ID without following the redirect.
   Never follow an unexpected location or pick the latest import for a document.

Send fields once, in the body only. A `400` or `422` means the form failed.
Check the account, mapping, dates, balances and file limits. A file with row
errors can still produce a `303` and a stored preview.

## Recover a lost preview Location

If the response or header was lost, do not send another upload. With the exact
original bytes and choices, send `POST /api/structured-imports/recover` as JSON
or pipe the JSON into `fn api POST /api/structured-imports/recover --data -`.
Use only these two body fields. Never put a digest or statement details in a URL.

- `sha256`: lowercase hexadecimal SHA-256 computed locally over the original
  file bytes, without decoding or changing line endings.
- `fields`: the complete saved string map described above, **without** `file` or `action`.
  Include every key from the original `defaults`, even unused CSV defaults for
  OFX. Do not reconstruct missing choices from current defaults or try variants.

This POST is a read-only query. It verifies the retained original and rebuilds
its preview configuration, including the mapping, resolved metadata, account,
provider evidence and review reasons. It neither captures nor confirms anything.
A `200` with `match: "equivalent_preview"` identifies a unique equivalent
configuration, **not proof that a particular request arrived**. An earlier
submission could have produced it. OFX does not use CSV mapping fields.
Read `detail_href` with the key and compare `import_id` and `source_document_id`
with the match before reviewing the rows. A match is not consent to confirm.

Stop if the inputs are uncertain, the query is invalid (`422`), nothing matches
(`404`), or evidence is unavailable, ambiguous or changed (`409`). A failed
parse can discard metadata, and conflicting OFX values are not retained. These
cases cannot be recovered this way. No match does not prove an upload failed.

## Review and confirm the exact attempt

Read `GET /api/structured-imports/{import_id}`. Verify the account, source
document ID, adapter, period, balances, currency, `row_count` and every row.
Rows include `source_row_number`, `posted_on`, `description`, signed
`amount_cents`, optional `balance_cents`, `currency` and `is_pending`. The
response omits filenames, storage paths, original bytes and provider identifiers.
If a response exceeds the CLI limit, repeat only the GET over direct keyed HTTP.

Check `diagnostics` for error codes, fields and source row numbers. A malformed
file can have no parsed rows. `can_confirm` means the form is available, not
that staging will succeed. With `review_reasons`, confirmation can record a
review decision without staging. Do not confirm an unresolved interpretation
as if the statement were clean.

After authorization, send `POST /review/import/{import_id}/confirm` as
`application/x-www-form-urlencoded` with `expected_revision` copied from that
exact detail. The writer verifies the original and checks overlap again.
Check that the `303 Location` path still names this import. Ignore the notice.

## Verify the result

Reread the same JSON detail, including after a lost response. Compare the ID,
source document, `revision` and `evaluated_at` with the preview.

- `confirmed` has a `statement_review_id`, `staged_count` equal to `row_count`
  and a `statement_line_id` for each row. These are original import links, not
  later statement corrections. Review and reconciliation are separate from
  staging. [Automatic reconciliation](VALIDATED_INTAKE.md) can already have
  matched or recorded supported postings. For CSV, map `pending_column` to a
  nonblank status to establish posting. Check `GET /api/finance/coverage` for
  the month, then verify the accepted sources on transaction detail.
- `duplicate` has no new staged rows. Check `overlap_kind` and `duplicate_count`.
  Repeated amounts alone do not establish identity. A complete corrected CSV
  with explicit posted statuses can replace an otherwise identical, untouched
  export whose rows all lacked status. Both originals are retained. Conflicting
  IDs, mixed statuses or prior decisions cannot use this correction path. Row
  order can change, but each ID must still identify the same transaction.
- `needs_review` has no staged rows. Inspect `review_reasons` and `diagnostics`.
  A populated `evaluated_at` means the writer already evaluated this attempt.
  For OFX/QFX, check the statement's source account, not a transfer destination.
  `ofx_correction` holds the whole file for inspection. Replacing or deleting a
  previous posting is not an ordinary import.

A repeated confirmation can return `303` for an already evaluated attempt.
On `409`, check the current revision, period and evidence before deciding what
to do. Do not automatically resubmit with a newer revision. If the detail
returns `404` or `409`, stop until the ID and original can be verified.
