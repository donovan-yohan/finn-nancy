# Usual monthly budget API

Use a [household bearer key](API_CLIENT_ACCESS.md) on **both** requests. These examples use synthetic data. The header placeholder is not a key.

The month selects actual spending, not the record to edit. Saving changes the category’s usual amount and owner (`budgets.period_month = ''`) and its Leisure flag. It does not change a month-specific budget override, a one-month Insights target, a goal or a ledger entry. Insights can still show a different amount for a month with an override.

## Inspect one month

```http
GET /api/budgets?month=2026-03 HTTP/1.1
Authorization: Bearer <key>
```

`200 OK`, JSON, `Cache-Control: no-store`. Example with one expense category:

```json
{
  "month": "2026-03",
  "currency": "CAD",
  "read_only": false,
  "owners": [{"id": 3, "name": "Jo"}],
  "rows": [
    {
      "category_id": 5,
      "category_name": "Restaurants",
      "usual_cents": 5000,
      "actual_cents": 6760,
      "owner_member_id": null,
      "is_leisure": false
    }
  ]
}
```

- `month` must be one calendar month in `YYYY-MM` format. No other query fields are accepted. There is no fallback to the latest month.
- `rows` includes every expense category. Match by `category_id`, not name or position. `owners` lists active household members. A null owner ID means shared.
- `currency` is the household currency. Read amounts as integer cents. `usual_cents: null` means no standing budget, distinct from a saved zero.
- `actual_cents` sums the magnitudes of expense splits, as in Budget. This is not the signed net used by overrun cards. No qualifying spending gives `0`, even in a later budget-only month. A different or mixed account currency gives `null` (**Check currency**), not a converted total.
- Insights also checks spending outside the categories in this editor. A purchase in another currency can make spending totals and the monthly summary unavailable even when every visible budget row has an amount. Merchant rankings and trends check the currencies of their own contributing splits. Do not add the budget rows to fill a missing total.
- Insights keeps the selected month, even outside the ledger range. Viewing an empty month does not create activity or a pool of unspent money. If a category has incompatible currencies, Insights keeps the budget but omits that comparison and the household spending totals. Inspect individual charges in their original currencies. Affected categories cannot start one-month targets. Monthly summary generation and goal funding from an uncertain budget pool return `409` until the currency issue is resolved.

## Save one row and verify it

Send the same form as the Budget editor, not JSON. Keep automatic redirects off. Example assigning the category to Jo and marking it as leisure:

```http
POST /categories/5/budget?month=2026-03 HTTP/1.1
Authorization: Bearer <key>
Content-Type: application/x-www-form-urlencoded

amount=85.23&owner_member_id=3&is_leisure=1
```

The path takes the positive expense `category_id`. The query takes only `month`, as above. Keyed requests must send exactly these three form fields once each:

| Field | Value |
| --- | --- |
| `amount` | Non-negative **major units**, 1–17 ASCII digits and optionally a point followed by 1–2 digits. No sign, symbol, grouping or exponent. The cent value must fit a signed 64-bit integer. |
| `owner_member_id` | `shared` for a null owner, otherwise the decimal ID of an active member from `owners`. |
| `is_leisure` | `1` for true, `0` for false. This is a category setting, not month-specific. |

For an amount-only edit, copy the current owner and Leisure flag from the read. A successful commit returns `303 See Other` with `Location: /categories?month=2026-03` and `X-FN-Caller: api`. Following that redirect returns HTML. For machine readback, repeat the keyed `GET /api/budgets?month=2026-03`. Check month and currency, then verify this row:

```json
{"category_id":5,"category_name":"Restaurants","usual_cents":8523,"actual_cents":6760,"owner_member_id":3,"is_leisure":true}
```

The [remote CLI](REMOTE_API.md) sends the same requests. Use strings for the decimal amount and the `0` or `1` flag. Inspect the first response before choosing IDs and values.

```sh
fn api GET '/api/budgets?month=2026-03'
printf '%s\n' '{"amount":"85.23","owner_member_id":"3","is_leisure":"1"}' | \
  fn api POST '/categories/5/budget?month=2026-03' --form --data -
fn api GET '/api/budgets?month=2026-03'
```

## Errors and retries

- `400`: missing, repeated, unexpected or invalid fields, invalid month, amount out of range or unavailable owner. A non-integer path ID returns `422`. An unknown or non-expense category returns `404`.
- `401`: missing bearer on the JSON read or invalid supplied key. `503`: programmatic access disabled. Do not drop the key and retry as a browser. Unkeyed form posts require a same-origin browser request.
- `403`: read-only workspace on save or refused browser origin. Inspection still works in read-only mode.

On a timeout or an uncertain response, read the month again before retrying. If the row already matches, stop. If it still has the original values and identity, repeat the identical form and verify again. If another edit is visible, stop and review it. The form replaces values, not increments. Repeating it can refresh the update timestamp but cannot create a second standing row. There is no idempotency key or stale-edit check. The last committed save wins.
