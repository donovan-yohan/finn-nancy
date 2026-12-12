# Receipt capture over HTTP

**Saved on server** confirms storage of the original. It does not confirm parsing, categorization, booking, reconciliation, or close. **Pending** means the device still owns the original. Keep the bytes and the capture ID together until the matching POST acknowledgement arrives.

Use the existing frontend routes on the [private service](DELIVERY.md#deployment-boundary). These are not `/api` paths. Send `Authorization: Bearer <API_TOKEN>` with the configured master key on both requests. A [named client token](API_CLIENT_ACCESS.md) also works. Send `Accept: application/json`. The response header `X-FN-Caller: api` identifies a validated key. Omitting authorization uses the ordinary browser path, not keyed access. Never fall back to that path on a key error.

Keep keys out of URLs, forms, logs, and browser storage. Use only the trusted origin. Do not forward a bearer to a different host. The key does not change read-only mode, transport consent, or device trust. Capture does not grant permission to send a file elsewhere.

## POST `/captures`

Send one `multipart/form-data` request per file. Let the HTTP library set the multipart boundary. The HTML form fallback at `/upload` uses `files` and returns HTML, not a capture acknowledgement.

| Part | Value |
| --- | --- |
| `file` | Required binary part with filename and media type, for example `image/jpeg` or `application/pdf`. |
| `client_capture_id` | Required canonical UUID. Generate a lowercase, hyphenated UUID before the first send. Persist it for all retries. |
| `source` | `file` for a file selection. Also accepts `camera`, `share`, `shortcut`, or `web` (default). Trimmed and lowercased. |
| `intent` | `receipt` (default), `statement`, `expense`, `income`, or `unspecified`. Unknown values become `unspecified`. This is a hint, not a booking instruction. |
| `client_attempts` | Lifetime attempt number, integer `1` through `1000`, default `1`. Count manual retries too. |
| `accepted_at` | Optional device acceptance time with time zone, ISO 8601. Trimmed to 64 characters. Missing or unusable times use server time for telemetry. |
| `shared_title`, `shared_text`, `shared_url` | Optional share metadata, empty by default. Trimmed and capped at 200, 2,000, and 2,000 characters respectively. Omit for ordinary file uploads. |
| `proof_run_id`, `device_cohort_id` | Optional paired canonical UUIDs for a proof run. Omit both for ordinary use. |

A successful `200` JSON response contains the status fields below, plus `replayed` (boolean) and `status_url` (absolute URL). Before showing **Saved on server** or releasing the device copy, require all three fields on that POST response:

- `client_capture_id` matches the submitted UUID.
- `durable` is the JSON boolean `true`, not a string or number.
- `source_document_id` is a positive integer the client can represent exactly.

A direct client can also compare `sha256` with the submitted bytes. A missing or null document ID never confirms storage, even with `durable: true`. If removal occurs between commit and the status read, POST returns `409`. A processing failure with a valid document ID does not by itself invalidate storage.

Another tab or the service worker can send the file. After the sender commits the result to IndexedDB, it signals open tabs to reread the outbox. The signal carries no file details and is not an acknowledgement.

## GET `/captures/{client_capture_id}`

Use the exact returned ID. A `200` JSON response describes the committed submission and current processing state. It does not include the POST-only fields.

- `client_capture_id`, `source_document_id`, `sha256`, and `stored_at` identify the submission, document, byte digest, and storage time.
- `channel`, `transport_class`, and `source_metadata` describe the original submission. For `source=file`, the channel is `web` and transport is `local_only`. Metadata can include private shared text. Do not log response bodies.
- `durable: true` and `device_state: "saved"` describe the original acknowledgement. GET is not a fresh verification of the stored bytes. A removed submission can still return its historical acknowledgement with `source_document_id: null` and `server_state: "failed"`.
- `server_state` is `queued`, `processing`, `needs_review`, `logged`, or `failed`. For a receipt, `logged` requires a processed document and a linked transaction. A processing failure is not a request to submit a second copy.
- A confirmed receipt attachment can be `logged` without creating a transaction. Check `attachment.transaction_id` on the [review detail](REVIEW_API.md). The document's `transaction_ids` only lists transactions that originated from that document.

For a saved file, `/processing?file_id={source_document_id}&capture_id={client_capture_id}#returned-file` opens the matching row in the current page order. A missing or mismatched association shows a notice instead of selecting a namesake. Pending device copies and manual retry are in **Processing** on the originating browser.

## Refusals and recovery

| Outcome | Client action |
| --- | --- |
| Network error, timeout, missing or mismatched acknowledgement | Keep the original. Retry the POST with the **same ID and identical bytes**. GET alone does not establish that these bytes were accepted. |
| `401` invalid supplied key, or `503` keyed access disabled | Stop and correct access. Rejected keys return `X-FN-Caller: api_rejected`. |
| `404` on GET | No submission found for that exact ID. Check the ID and origin before retrying. |
| `409` on POST | The ID belongs to different bytes or a removed capture. Stop and resolve the conflict. Do not overwrite it or mint another ID to force a retry. |
| `422` on POST | Check required parts, UUIDs, source, attempts, and paired proof fields. Validation errors have a `detail` string or list. |
| `503` on POST | New uploads are paused in read-only mode, the original could not be verified, or the acknowledgement was unavailable. Retain the file and retry when resolved. Read-only replay succeeds only if ID, bytes, and stored original agree. |

A successful retry returns `replayed: true` with the original document and current status, without another ingest job. A different capture ID with identical bytes creates a distinct submission but shares the document. The browser retries transient failures with bounded backoff and retains unacknowledged originals for manual retry. Do not resubmit as a new upload just because processing is slow.
