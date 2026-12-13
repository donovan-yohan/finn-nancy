# Edit Manage settings with a household key

Use the [remote CLI](REMOTE_API.md) or send a [household bearer](API_CLIENT_ACCESS.md) on every request. Keep responses private. They include editable account references and cardholder names. Do not log them. A key does not establish household consent to a transport or authorize an institution connection. Those decisions stay separate.

## Inspect the choices

```sh
fn api GET /api/help
fn api GET /api/manage
fn api GET '/api/manage?month=2026-05'
```

Check `data.workflows.manage` in help. The Manage read returns `200` with `Cache-Control: no-store`. The CLI wraps the JSON in `data`. Stop before writing if `read_only` is true or the household has not authorized the exact change.

- `month` defaults to the current server month. Supply one `YYYY-MM` to inspect policy and requirement for another month, including a future one. Account details, opening balances, categories, and cardholders are live settings, not historical snapshots.
- `choices` lists `account_kinds`, `category_kinds`, `brand_owners`, `statement_configurations`, `statement_requirement_modes`, and `statement_cadences`.
- Match `accounts` and `categories` by `id`, never by position. Accounts include inactive rows. Names need not identify one account. A null `opening` means no entry. A zero balance is an entry.
- Match `cardholders` by `id`, `account_id` and `card_last4`. A null `account_id` means the household default. An account-specific row takes precedence for that ledger, even when unnamed. Preserve leading zeros in `card_last4`. Never invent a suffix.

## Submit one reviewed form

Use `fn api POST <path> --form --data -` with one JSON object of scalar values on stdin. Direct HTTP clients send `application/x-www-form-urlencoded` with redirects off. Submit each field once. Recheck the target immediately before saving because these forms do not detect concurrent edits.

| POST path | Fields |
| --- | --- |
| `/manage/accounts` | `name`, `kind`, `institution`, `external_ref`. Use empty strings for absent optional values. |
| `/manage/accounts/{account_id}` | Resend all four fields, plus `is_active` (`1` or `0`). Omitting the institution or reference clears it. Currency is not editable here. |
| `/manage/accounts/{account_id}/opening` | `amount` as a signed decimal string in the account currency, and `posted_on` as `YYYY-MM-DD`. This creates or replaces the ledger opening, not a monthly adjustment. |
| `/manage/categories` | `name`, `kind`, `brand_owner`, `color` (`#RRGGBB`). |
| `/manage/categories/{category_id}` | `name`, `brand_owner`, `color`. Kind stays fixed. Keep the name `Uncategorized` on that system category. |
| `/manage/cardholders/{card_last4}` | Send `cardholder_id` from the selected row’s `id`, `account_id` from the same row (`""` for the household default, not JSON null), and `display_name` (up to 120 characters, `""` clears). |
| `/manage/accounts/{account_id}/statement-policy` | Append a version with the fields below. Do not send a review month as the effective date without an explicit decision. |

Cardholder saves verify all three identifiers inside the write transaction. Missing, changed or ambiguous targets return `409` without creating a mapping. Partial or duplicate form fields return `400`. Older forms with only `display_name` work only for a household default with no other row sharing its suffix. After saving, recheck the selected row and the other rows with the same digits. Clearing a name keeps the row and its scope.

For example, after selecting the account ID from the read and confirming the date, currency, and sign, a synthetic opening form looks like this:

```sh
printf '%s\n' '{"amount":"-12.34","posted_on":"2026-05-01"}' | \
  fn api POST "/manage/accounts/${account_id:?select an account first}/opening" --form --data -
fn api GET '/api/manage?month=2026-05'
```

Check `opening.transaction_id` on that account, `posted_on` and `amount_cents: -1234`. An update keeps the transaction ID.

## Distinguish policy from the prepared requirement

Read `statement_policy` for the selected month. `latest_statement_policy` can start later. A null effective date on the generated baseline means the household has not chosen a date. `prepared: true` means `requirement` comes from the prepared month, not a fresh calculation. Reading does not prepare a month. Changing policy does not refresh a prepared requirement.

Supply `effective_from_month` (`YYYY-MM`), `reason`, and `configuration_state`. Preserve any inclusive `active_from` and `active_to` dates (`YYYY-MM-DD`) or send blanks for unbounded dates. One active day counts for the month.

- For `unconfigured`, omit `requirement_mode`, `cadence`, and `anchor_month`.
- For `configured`, send `requirement_mode=no_statement` with `cadence=none`, or `requirement_mode=required` with `cadence=monthly`, `quarterly`, or `annual`. Only quarterly and annual schedules require `anchor_month` (`1` through `12`).

## Verify before retrying

Expect `303` and `X-FN-Caller: api`. Do not follow the redirect to HTML. Repeat `GET /api/manage`, match the same row ID, and compare the returned fields with the normalized values you submitted. For creates, compare IDs before and after and require exactly one new matching row. For a policy, read `?month=<effective_from_month>` and verify the new `statement_policy.id`, effective month, and configuration. The audit reason is not returned.

A missing or invalid key on the read returns `401`, or `503` if API access is disabled. Invalid query fields return `400`. Forms can refuse invalid values (`400` or `422`), read-only writes (`403`), and changes across a closed period (`409`). Do not work around a refusal.

After an uncertain response or a stale selection, read again before deciding. Replaying a create or policy form can add another row. If the result matches, stop. If identity or intent is unclear, ask the household. If a response exceeds the CLI limit, repeat only the GET with direct keyed HTTP on the configured origin.
