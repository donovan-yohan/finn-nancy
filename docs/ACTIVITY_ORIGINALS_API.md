# Read an Activity original over HTTP

Send `Authorization: Bearer <token>` on **every** GET to the same private Finn
Nancy origin, including file reads. Disable redirects. Check for `200` and
`X-FN-Caller: api` before consuming a response. Keep keys, links, responses,
and originals out of logs and external services.

## Find the row

Request `GET /api/activity?month=2026-01&mode=all&limit=50`. Follow each
nonempty `next_cursor` as `cursor` with the same filters. Select a current
`rows[]` item by its full `activity_id`. The numeric `id` is local to its
`source_kind`. Do not treat a suggestion or prior review as a link.

- **`ledger`**: Read `originals[]` from that row. Each entry has a document
  `id`, `kind`, and `original_href`. An empty array means no linked originals.
  Two files can have the same kind and filename. Choose by document ID.
- **`statement`**: Use `original_href` on the statement entry in `source_refs`
  whose `id` matches the line ID. The line ID is **not** the document ID.
  `href` opens a review page, not bytes.
- **`plaid`**: A feed source alone has no original file. Do not borrow a
  document from a possible match.

## Retrieve the bytes

If `original_href` is null, the document has no usable canonical digest.
Do not fetch it by number. Otherwise validate the complete relative URL
against `/review/doc/{document_id}/file?original={pin}`. The document ID is
positive decimal and the opaque pin is 64 lowercase hexadecimal characters.
For a ledger entry, check that the document ID matches the entry's `id`.

GET that exact URL and read the full response as bytes. The server checks
both the document identity and the SHA-256 of the bytes it sends. A missing
file, a reused ID with different content, a changed file, or a malformed or
repeated pin returns `404`. Re-read [Activity](REMOTE_API.md#activity-and-follow-up)
and inspect the current links before trying again. **Never drop the pin.**
The bare file route remains available to older callers and identifies only
the current occupant of a numeric ID. A pin is not an access key.

With the API configured, missing keys on `/api/` and invalid supplied keys
on either route return `401`. The file route also serves the unkeyed local
browser UI. Do not retry without the key.

The installed web app never substitutes a cached page for a file. If the
network fails, it shows **Original unavailable** (HTTP 503). Reconnect and
retry the exact link. A network failure does not mean the file was deleted.

## Cross-check a ledger selection

For more context, request `GET /api/finance/transactions/{id}` with the
transaction ID. Confirm the returned `id`. The linked documents come from:

- The transaction's non-null `source_document_id`.
- `evidence.statement_lines[]` where `matched_transaction_id` matches,
  `review_disposition` is `active`, and `match_status` is `matched` or `promoted`.
- `evidence.bank_receipt_evidence[]` where `transaction_id` matches. A receipt
  decision alone is not an attachment.

Deduplicate `source_document_id` values. Compare the selected IDs with the
Activity row and each file's SHA-256 with its `evidence.documents[]` entry.
Do not fetch the entire evidence list or open a storage path. Separate GETs
are not a snapshot. If the selection or digest differs, stop and inspect the
current evidence again.

Run `scripts/test tests/test_activity_sources.py -k keyed` for generated
examples of pagination, exact bytes, and refusal after document replacement.
