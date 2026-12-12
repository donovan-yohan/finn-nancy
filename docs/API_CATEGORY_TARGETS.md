# Plan one month from an Insights overrun

Use the bearer-authenticated `planning` workflow in `GET /api/help`. The following requests use JSON. Only `/save` writes. A target does not change the usual budget, override a monthly budget, fund a goal, or move money.

Spending, preview and target verification responses include every qualifying split. If any exceeds the `fn api` response limit of 4,000,000 bytes, repeat that read or preview with a direct HTTP client. Use the same origin and bearer and turn off redirects. After an uncertain save, use the exact target GET in step 6 and compare the full result before deciding what to do. Never apply this retry rule to `/save`.

1. Call `GET /api/category-targets` to find `months` and all saved `targets`. Repeat with `?month=YYYY-MM` for the requested source. A valid month without activity stays selected. Use the `category_key` of the chosen overrun, not its display name, numeric ID, or `card_key`. Inspect `currency_reviews` separately with the spending endpoint. These categories have no comparable total and cannot support a target.
2. Call `GET /api/category-targets/{category_key}/{source_month}/spending` with `selected_month` as `source_month`. Check the transaction and split IDs. Positive `net_cents` increase spending and refunds reduce it. If `source_actual_cents` is null, inspect each split in its own currency. Do not sum across currencies. Only proceed with `can_plan=true`.
3. Send `POST /api/category-targets/preview` with the chosen amount and the returned `currency` and `target_month`. The target is the server's next calendar month, not the month after historical spending. For example, a December 2026 preview could use this synthetic request:

   ```json
   {
     "category_key": "11111111111111111111111111111111",
     "source_month": "2026-06",
     "target_month": "2027-01",
     "currency": "CAD",
     "amount": "125.03"
   }
   ```

4. Compare `amount_cents` with `standing_cents`, `monthly_cents`, `existing_cents` and `existing_currency`. A null target means none. Zero is a real target. Review the source splits again. The `token` identifies the current comparison, not approval or the amount. If `can_save` is false, stop.
5. Obtain explicit approval for this category, amount, currency, month, and any replacement. Send `POST /api/category-targets/save` with the unchanged preview request plus the returned `token` and JSON `"confirm": true`. Do not send the preview response as the request. Keep the receipt's `category_key`, `target_month`, and `revision`.
6. Call `GET /api/category-targets/{category_key}/{target_month}`. Check `plan.revision`, `plan.reviewed_token`, `plan.source_month`, `plan.currency`, and `plan.amount_cents` against the approved request and receipt. `actual_cents` is current net spending. `delta_cents` is actual minus target. Both are null without qualifying activity or when `compatible=false`. Even in a closed month, these splits are live evidence, not a frozen verdict.

After an uncertain save, read back first. Only an identical authorized retry can recover the current receipt without a new revision. Never replace a newer plan automatically. A 409 means the comparison is unavailable or changed, including a locked month or currency mismatch. Refresh and seek fresh approval. Stop on 403 (read-only) or 422 (invalid input). A missing target returns 404.
