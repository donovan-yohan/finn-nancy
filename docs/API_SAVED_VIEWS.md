# Search Activity privately or save a household view over JSON

Send the configured bearer key in the `Authorization` header. Start with
`GET /api/help` and read `workflows.saved_views`. Use `application/json` for
POST bodies. Never put searches, names, confirmations, or keys in URLs or logs.
Keep response bodies private, too.

A saved view shares its name and filters, **including the search term**, with
everyone in this household workspace. Anyone with write access can rename or
delete it. A view stores no transactions, page positions, or review decisions.

## Search without saving

Use `POST /api/activity/search` even when `can_manage` is false. This read
does not create a view, change an existing one, or issue a save confirmation.
Get account, category, and flow choices from `GET /api/activity/views`.
Use the [filter fields below](#choose-and-preview-filters) directly, without
calling preview. For example, send this JSON in the request body:

```json
{"filters":{"q":"Generated orchard","date_to":"2026-06-30"},"selection":"all"}
```

1. Choose `all` (default), `confirmed`, `flagged`, or `wrong` as the top-level
   `selection`. Accounting filters require `all`. Keep the JSON body within
   16,384 bytes. Do not send query parameters. With
   `fn api POST /api/activity/search --data -`, supply JSON on standard input
   and keep the output private. If the response exceeds the CLI limit, repeat
   only the search via direct keyed HTTP with redirects disabled.
2. Check the returned normalized `filters`, `selection`, and `projection`.
   For `activity`, identify each row by `activity_id`, not by `id` alone.
   Inspect `source_kind` and `source_refs` for the underlying records. Totals
   cover the whole selection. For `accounting`, `id` is the ledger transaction
   ID. Keep `accepted_category_amount_cents` separate from `amount_cents`.
   Retrieve [pinned originals](ACTIVITY_ORIGINALS_API.md) using the exact
   `original_href` from ledger `originals` or statement `source_refs`.
3. If `next_cursor` is nonempty, repeat the POST with the returned `filters`
   and `selection` and add `cursor` set to that exact string. Stop at `""`.
   Each page reads live data. A cursor belongs to one selection, projection,
   and set of filters, including the identities and names of selected records.
   It cannot resume a saved view or a browser search.
4. Retry a lost read with the same body. On HTTP 400, discard partial results,
   check the filters and current choices, and start without a cursor. A server
   restart also invalidates cursors. Never drop a filter to force a result.

## Choose and preview filters

1. Call `GET /api/activity/views`. Check `scope` (`household`) and `can_manage`.
   `views` lists each current `id`, `name`, and integer `revision`. To inspect
   an existing view, use its ID in the read below. For a new view, choose IDs
   from `accounts` and `categories` and a flow from `flow_kinds`.
2. Send the proposed filters to `POST /api/activity/views/preview`. For example:

   ```json
   {"filters":{"q":"Generated orchard","date_from":"2026-06-01","date_to":"2026-06-30"}}
   ```

   All filter values are strings. Omit unused fields. An empty `filters` object
   selects all Activity. The supported fields are:

   - `q`: 1 to 500 printable characters. The preview trims surrounding spaces.
   - `account_id` and `category_id`: decimal strings for the selected IDs.
   - `date_from` and `date_to`: fixed, inclusive `YYYY-MM-DD` dates.
   - `flow_kind`: a value from `flow_kinds`.
   - `semantic_review`: `"1"` for rows needing accounting review.
   - `report_bucket`: `"income"` or `"expense"`.
   - `category_resolution`: `"accepted"` with a `category_id` for accepted
     split contributions.

   Do not save `month`, `mode`, `selection`, `contributors`, `triage`, or `cursor`.
3. Review the returned `scope`, normalized `filters`, and `labels` for selected
   accounts and categories. The server signs the filters, labels, and identities
   of those records. To cancel, discard the preview. Nothing has been saved.

## Save and verify

After approval, send `POST /api/activity/views` with the original `confirmation`,
the returned `filters`, and a printable `name` of 1 to 80 characters. For example,
with an authenticated HTTP client and the decoded preview:

```python
response = client.post("/api/activity/views", json={
    "name": "Generated June review",
    "filters": preview["filters"],
    "confirmation": preview["confirmation"],
})
response.raise_for_status()
saved = response.json()
```

1. Check the returned `id`, `name`, and `revision` against the list. Call
   `GET /api/activity/views/{view_id}` using that exact ID. Compare `view`
   with the saved summary and `filters` with the approved definition.
2. Inspect `rows` in order. When `next_cursor` is nonempty, repeat the same GET
   with only `cursor` set to that opaque value. Stop at `""`. Each page reopens
   the saved definition and reads current data in one database snapshot. Pages
   do not freeze the ledger across requests. Cursors belong to the view and
   projection that returned them. On a 400 after a server restart, discard the
   partial results and reopen the view without a cursor.
3. Check `projection` before interpreting amounts:
   - `activity` uses the same source-aware rows as Activity, including staged
     statements and eligible feed records. `activity_id` identifies the source.
     `spending_cents`, `contributor_count`, and `currency` describe the whole
     selection, not the page. Never sum these totals across pages. A row's
     review `revision` is not the view's integer `revision`.
   - `accounting` uses the ledger rows shown for `report_bucket`,
     `category_resolution`, or `semantic_review`. `id` is the transaction ID.
     `accepted_category_amount_cents` is the accepted split contribution when
     requested, not necessarily the full signed `amount_cents`.

Use the exact `original_href` from a ledger row’s `originals` or a statement’s
`source_refs`. Keep the verification query intact. A null link means the file
is unavailable. See [Activity originals](ACTIVITY_ORIGINALS_API.md).

## Rename or delete a reviewed view

- Send `POST /api/activity/views/{view_id}/rename` with only `name` and the
  reviewed integer `revision`, for example `{"name":"June review","revision":1}`.
  Reopen the same ID. Verify the new name and revision and unchanged filters.
  To change filters, preview and save a new view instead.
- After explicit approval, send `POST /api/activity/views/{view_id}/delete`
  with only the current `revision`, for example `{"revision":2}`. Check `deleted`,
  `id`, and `revision`. Verify absence from the list and HTTP 404 on reopen.
  Removing the preset does not delete its transactions.

## Handle refusals and uncertain outcomes

- **401 or 503:** supply a valid bearer key or check whether API access is enabled.
- **403:** a read-only workspace allows search, list, and reopen, not preview or writes.
- **400, 415, or 422:** check the cursor, JSON content type, field types, and
  filter constraints. Do not send repeated keys or extra fields.
- **404 on reopen:** the view no longer exists.
- **409 on reopen:** the definition or a referenced record is unavailable.
  Do not treat this as zero rows or fall back to an unfiltered search.
- **409 on write:** check for a name collision, changed revision, missing view,
  or stale preview. A restart, changed label, or replaced reference invalidates
  a pending confirmation. Review a fresh preview before authorizing a new scope.
- **Lost response:** inspect the list and reopen the candidate ID to compare the
  name, revision, and filters. Do not blindly retry or recreate an uncertain write.
