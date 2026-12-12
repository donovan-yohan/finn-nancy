# Goals API

These JSON routes require `Authorization: Bearer <key>`. The master key (`API_TOKEN`) and [named client tokens](API_CLIENT_ACCESS.md) use the same authority as the rest of the household API. Missing or invalid authorization returns `401`. Disabled API access returns `503`. Never put the key in a URL.

Progress, linked transaction and funding requests name a non-future review month in `YYYY-MM` format. Goal definitions are not scoped to that month. Reads do not fund goals, change transactions, or close a period.

## Create or replace a goal

Start with `fn api GET /api/help` and the `goals` workflow. Read `GET /api/goals?month=2024-06` and keep the current IDs. Names can repeat. Follow `definition_href` for the exact goal. `GET /api/goals/options` returns `read_only`, expense `categories` and the 80 most recent `transactions`. Copy `id` and `incarnation` from the chosen transaction. If a link is unclear or its incarnation is unavailable, stop. Keep an older existing link from the definition even if it falls outside the recent list.

With explicit approval and `read_only=false`, send `POST /api/goals` with all fields as JSON (`fn api POST /api/goals --data -` reads stdin). For example:

```json
{
  "name": "Weekend trip", "kind": "sinking_fund",
  "target_cents": 50123, "monthly_contribution_cents": 1200,
  "start_month": "2024-06", "target_month": null,
  "linked_transaction_id": null, "linked_incarnation": null,
  "linked_category_id": null, "auto_fund": false, "priority": 2,
  "brand_owner": "shared", "color": "#ab4567", "notes": ""
}
```

- `kind` is `savings_target`, `payoff` or `sinking_fund`. `brand_owner` is `finn`, `nancy` or `shared`. Use a nonblank name and a `#RRGGBB` color.
- Use integer cents, a positive target, a nonnegative monthly contribution and an integer priority. A target month must be on or after the start month. Use `null` for a flexible date, both transaction fields when unlinked, or any preferred category you want to clear.
- For a new `linked_category_id`, choose an expense category from the current options. If an existing goal has a non-expense category, copy its ID unchanged until the user chooses an expense category or clears the preference with `null`. After removal, you cannot relink that non-expense category.
- `auto_fund` is a Boolean. Saving a plan does not apply funding or change a transaction. A new goal starts `active`. Edits preserve status and funding history.

`200` returns `goal_id`, `definition`, `status`, `revision` and `read_only` from the write transaction after commit. Read `GET /api/goals/{goal_id}` independently and compare every field. To edit, change only the approved fields in `definition`. Send that entire object **plus `revision` at the same level** to `POST /api/goals/{goal_id}`. Do not send `status`, `goal_id` or the enclosing response. The revision checks the current definition, linked transaction lifetime, ID and status under the write lock. Saving the goal or changing its funding invalidates earlier revisions even if the values later match again.

Use `application/json` with no query parameters and at most 16,384 bytes. Stop on `403` read-only, `404` missing goal, `409` changed revision or transaction lifetime, or `422` invalid fields or missing links. Review changes before seeking fresh approval. If a response is lost, reload the exact ID or compare the list with the pre-create IDs and read candidate definitions. **Never replay an uncertain create or guess by name or list order.** Ask the user if the result is ambiguous. If the CLI response limit is exceeded, repeat only the read via direct keyed HTTP.

The existing `POST /goals` and `POST /goals/{goal_id}` forms use `target` and `monthly_contribution` in major units. Set `auto_fund` explicitly to `1` or `0`. Unchecking the browser control means `0`. For older callers that omit the field, create defaults to on for payoff and sinking fund only. Edit defaults to off. Form saves redirect to the exact `#goal-{goal_id}` card. Prefer JSON for an ID receipt without needing redirect headers.

For a form transaction link, submit `linked_transaction_id` as the selected option value, `<id>:<incarnation>`, or an empty string for no link. A bare ID cannot identify the reviewed transaction. If the ID now belongs to another transaction, the form returns `409` without saving. Reload and review the new options. On edit, keep the hidden `revision` and the selected `linked_category_id`. An omitted category keeps the current preference. An empty value (**Any underspend**) clears it. Invalid links return `400` on forms and `422` on JSON requests.

## Change a plan or status

Read `GET /api/goals?month=YYYY-MM` and follow the chosen `definition_href`.
Stop if `read_only` is true or the action is missing from the goal's `plan_forms`.
For an authorized action, send its entire field object unchanged with
`fn api POST` and `--form --data -`. Each form includes the selected `month`
and `plan_revision`. The latter identifies this action, goal, month, plan,
and payoff. It is not the definition `revision`. Old forms without this field
no longer work. Pausing and reactivating a goal invalidates earlier plan forms
and funding previews that include it. On `409`, reload and review again.

- `POST /goals/{goal_id}/status` uses `plan_forms.status` to pause an active goal or activate a paused goal. It includes the new `status`.
- `POST /goals/{goal_id}/catch-up` uses `plan_forms["catch-up"]` only when the goal is active and `payoff.state` is `behind`. Check `payoff.required_monthly_cents` before changing the contribution. This action can set a missing target date.
- `POST /goals/{goal_id}/extend` uses `plan_forms.extend` only for an active goal that is behind and has a `payoff.projected_target_month`. It can move `target_month` later, not earlier.

After a redirect or an uncertain response, reread the exact `definition_href`.
Compare `status`, `definition.monthly_contribution_cents`, and
`definition.target_month`. An unchanged plan is possible. Do not retry blindly.

## Funding preview and readback

`GET /api/goals/funding/preview?month=2024-06` returns the same calculation as **Goals → Preview funding**.

- `pool` lists eligible category IDs, names and `remaining_cents`. `available_cents` is their total **before** existing goal allocations. It is not a bank balance or additional cash.
- `home_currency` identifies the household currency. A budget with no spending can contribute. If spending or a split still in review has a foreign or unknown currency, the whole category is excluded, without conversion. An empty `home_currency` blocks funding. `excluded_categories` gives `category_id`, `category_name` and `reason` (`non_home_currency`, `mixed_currency` or `unknown_currency`).
- `reserved_cents` counts previously applied underspend that stays in place, for example after auto-funding is turned off or the goal start moves past this month. Those cents come out of their original categories before any goal draws by priority. Manual contributions do not use this pool. `distributable_cents` is what can be allocated after reservations. For example, if 8,000 of 10,000 cents stay reserved, the other goals can draw at most 2,000 cents combined.
- `rows` lists eligible goals and existing applied history in priority order. Each row has `id`, `name`, `planned_cents`, `actual_cents` (already applied), `ledger_status`, `source`, `applied_sources`, and `changes`. A null `allocation` leaves that row untouched.
- `allocation.alloc_cents` is the proposed **replacement** for that goal and month. `allocation.sources` lists `category_id`, `category_name`, and `cents`, starting with the preferred category when available. `allocated_cents` totals the proposed allocations, not their difference from prior funding.
- `review_needed` and `statement_blockers` flag incomplete evidence. `locked`, `read_only`, `changes`, and `can_apply` describe the current action. A known empty pool can still require a decision. Apply can record zero funding or replace an earlier allocation with zero.
- If `funding_blocker` is not null, **stop**. It explains why Apply is unavailable. Missing or unbalanced applied sources, a shortfall in a reserved category, an excluded applied source, unknown household currency, or exclusions with no eligible pool pause the entire calculation. There are no proposed replacements, `distributable_cents` is zero and existing funding stays intact. Review the named categories, budget and saved sources before requesting a new preview.
- The currency check covers every category that funded a goal that month, even if its budget is now zero and it no longer appears in the budget report. A foreign, mixed, or unknown currency in that category blocks Apply even when another category could cover the full amount. A zero budget alone does not prevent reallocation for a goal that still participates in automatic funding.
- `fingerprint` identifies the reviewed calculation. It grants no authority by itself.

## Apply reviewed funding

`POST /api/goals/funding/apply` accepts `Content-Type: application/json` with exactly these fields:

```json
{"month":"2024-06","fingerprint":"<copy the 64 lowercase hex characters from the preview>"}
```

Send this request only after the user authorizes the displayed allocations. The server recalculates under the write lock and checks the period guard. It records goal amounts and updates goal completion, without moving bank money or creating transactions. Existing applied plans stay fixed. Manual applied funding is not overwritten.

`200` returns the preview shape with the saved amounts read back in the same transaction, sent after commit. A current unchanged preview has no write effect. Repeat the GET to verify `actual_cents`, `ledger_status`, and `applied_sources` after a lost response. Do not automatically apply a refreshed preview.

`409` means a stale fingerprint, a closed month or a funding blocker. Review again before any new Apply. Read-only mode returns `403`. Invalid months, malformed fingerprints, missing fields and extra body fields return `422`.

## Inspect a linked transaction

`GET /api/goals?month=2024-06` includes goals outside automatic funding. Each goal exposes `goal_id`, `definition_href`, `name`, `status`, `payoff`, `linked_transaction_id`, and `transaction_href` (null if unavailable).

`GET /api/goals/{goal_id}/transactions/{txn_id}?month=2024-06&incarnation={incarnation}` uses the returned `transaction_href` unchanged. The month is the return context, not a filter on the posting date. The server checks the current link and transaction lifetime in one snapshot. Missing, replaced, or detached targets return `404`, even if the numeric ID was reused.

The response contains `month`, `can_edit`, and `transaction` with the exact ID, goal, posting date, account, signed amount, currency, accounting flow, category splits, original documents and active bank sources. `originals` includes document IDs, kinds, names and `original_href`. Follow that exact link, including its query, on the configured origin without redirects. Stop on null or 404. Never rebuild the URL from a document ID. `bank_sources` identifies the accepted observation and flags a changed source. `can_edit` reflects read-only mode and the transaction's posting period. Inspection never opens an editor or grants an override.

For an authorized description change, use the returned `edit_href` unchanged for the form GET and POST. Stop if it is null (read-only or closed posting month). The URL keeps `goal_id`, the review `month` and `incarnation`. It also carries the same `txn_pin` as Finance for the transaction and splits you just read. Do not substitute the browser or Activity editor URL.

If the transaction or its splits change, the old URL returns `409` on GET or POST. Reload the original `transaction_href` and review the changes before seeking fresh approval. Never retry with the pin removed.

Keep the signed amount and accounting flow unchanged, even when an expense category has a positive amount and the flow is `unknown`. After saving or a lost response, GET the original `transaction_href` again. Check the goal and transaction IDs, description, signed `amount_cents`, `flow_kind` and every split ID, category and signed amount. Stop on a mismatch or `404`.
