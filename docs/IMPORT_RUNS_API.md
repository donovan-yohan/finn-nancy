# Upload files and check one import run

Start with `fn api GET /api/help` and read `data.workflows.capture`. Check
`GET /api/queues/processing` for `read_only` before uploading. Use only files
the household authorized. For CSV, OFX, or QFX statement previews, use
[structured imports](STRUCTURED_IMPORT_API.md) instead.

## Submit a batch

Send `POST /api/import-runs` by direct HTTP to the configured origin. Use the
same bearer as `fn api`, disable redirects, and let the client set the
`multipart/form-data` boundary. Repeat the `files` part once per file with its
filename, media type, and bytes. Send no query or other parts. The API body
limit applies to the entire request. `fn api` cannot send multipart bodies.

Keep the `200` JSON response privately. Check `X-FN-Caller: api`. Save the
`run_id`, relative `status_href`, and **all** `results` in submission order.
Match each `sha256` to the submitted bytes. Follow each `detail_href` on the
same origin and verify both `doc_id` and `sha256`.

- `staged` identifies a new document and its `job_id`.
- `duplicate` points to the existing document. `job_id` is null because this
  occurrence scheduled no new job. `owner_run_id` can be an earlier run, this
  run for repeated bytes, or null if no matching run owns the document.

## Check progress

Follow `status_href` with `GET /api/import-runs/{run_id}`. Check the returned
`run_id`. The scope is `owned_documents`. The `total`, `working`, `needs_you`,
`settled`, and `documents` fields cover current documents owned by this run,
not submitted files. An all-duplicate run can be `done` with zero documents
while the originals are still processing. The GET cannot reconstruct `results`.

While `state` is `working`, wait `poll_seconds` before the next GET. Stop at
zero. For `needs_you`, check `documents` for `needs_review` and
`extraction_failed`. Use the [processing queue](QUEUES_API.md) for current
review or retry options. Neither `done` nor a file result proves booking or
acknowledges a device outbox item.

## Handle refusals and uncertainty

A read-only workspace refuses submission (`403`) but allows status reads.
An unknown run returns `404`. An oversized request returns `413`. Unexpected
parts or query fields return `422`. Stop on a missing document or mismatched
digest. Do not substitute a different run.

Each POST creates a new run. Files commit separately. After a timeout or an
incomplete response, keep the originals. Check only known IDs and compare
hashes in Processing. If you cannot identify the submission, stop for review.
Never guess the latest run or retry the batch blindly. If you need safe retries
or a device acknowledgement, use [single-file capture](CAPTURE_API.md) from
the start.
