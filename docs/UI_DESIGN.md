# Application UI design contract

## Foundation and ownership

All current Jinja templates belong to one application-wide foundation, including
secondary destinations and the separate Sandbox app. This is structural adoption,
not a claim that every financial state, device or browser has been accepted.
[DESIGN.md](../DESIGN.md) describes the system and portable exports.

Runtime load order in `foundation_base.html` is local Bootstrap **5.3.8**, generated
`foundation/tokens.css`, shared `foundation/components.css`, then page composition.
The pinned base values are `app/web/static/foundation/tokens.json`, grouped into
`global`, `light` and `dark`. `SOURCE.json` pins the imported token/CSS/vendor
snapshot. The retired `app.css` must not return as a dependency. The shared
foundation loads no CDN assets, external fonts, or Bootstrap JS. The separate
Sandbox app loads Plaid Link from `https://cdn.plaid.com` only after you consent
and start adding or repairing a bank connection.
Native HTML, HTMX and existing feature scripts retain interaction ownership.

The root `tokens.json` and `tailwind.theme.json` are portable exports from DESIGN.md,
not runtime inputs or a second palette. Regeneration and the upstream runtime
adapter boundary are documented there. Do not hand-edit exporter output or invent
an in-repository runtime generator. Keep the snapshot and its provenance hashes intact without the upstream tool.
The shared `components.css` peer adapter adds derived interaction roles and
warning, with parity tests against the portable exports. See DESIGN.md.

| Composition owner | Full-page templates | Shared/returned fragments |
| --- | --- | --- |
| Shell, `components.css` | `foundation_base` | `foundation_macros`, `_tabbar` |
| Activity, `activity.css` | `dashboard`, `setup`, `activity`, `activity_view`, `txn_form`, `goal_transaction` | `transactions_partial` |
| Capture, `capture.css` | `upload`, `processing`, `structured_import`, `import_run` | `_upload_results`, `_doc_status`, `_import_run_status` |
| Evidence, `evidence.css` | `review`, `match_review`, `recon_review`, `statement_review`, `statement_source` | `_coverage_breakdown` |
| Close/report, `close-report.css` | `account_groups`, `close`, `period_statement`, `month_comparison` | None |
| Nancy, `nancy.css` | `insights`, `categories`, `category_target`, `goals`, `goals_close`, `chat` | None |
| Management, `manage.css` | `manage`, `backlog`, `approvals`, `statement_policy` | `_backlog_job`, `_statement_policy_form` |
| Banking, `banking.css` | `banking_feed`, `banking_review`, `sandbox_shell`, `connections`, `sandbox_activity`, `sandbox_accounts`, `sandbox_overview`, `sandbox_unavailable` | `_banking_category`. Sandbox children inherit `sandbox_shell` |
| Household onboarding, `household-onboarding.css` | `banking_connections` | Existing foundation macros |

Names in this table omit `.html`. `/connections` in the normal app renders
`banking_connections`; Sandbox's `/connections` renders `connections`. They share
presentation, not provider authority or data. A returned fragment belongs to its
host's composition sheet, never to an independent shell or palette.

`tests/test_design_adoption.py` enforces the exact template inventory, inheritance,
fragment hosts, route-rendered template references, shared asset order, real HTTP
route-family shells, no competing canonical variables and retirement of the legacy
asset. New templates require an explicit owner, not merely a matching accent.

## Roles, components and layout

Finn is bookkeeping, recorded facts, capture, reconciliation and close. Use blue.
Nancy is categorization, budgets, goals, analysis and interpretation. Use orange.
Neither accent identifies money direction. Amount signs, warnings and errors retain
their actual financial/interaction meaning; unknown flow never becomes income
because its amount is positive. Keep signed money neutral unless its validated
meaning supports further emphasis.

Use black/white canvases and neutral gray surfaces. No navy, gradients, glow,
glass blur or floating card shadows. Text/semantic foregrounds must reach **4.5:1**
on canvas, surface and hover fills in both themes. Control boundaries and visible
focus must reach **3:1** against adjacent surfaces. Focus is an opaque 3px
`--fn-focus-ring` outline with 3px offset (neutral ink; CanvasText in forced colors). Do not substitute separator gray for a control
boundary or remove focus to simplify a screen.

Use Bootstrap buttons, fields, native selects, checks and tables through the
shared adapter, not copied page-local primitive systems. Primary actions take the role of the action; alternatives are neutral outline,
quiet navigation a real link. Keep native disabled/required
semantics, visible labels, contextual validation and confirmations. Reuse `fn-*`
page headers, action rows, toolbars, disclosures, state messages and table wrappers.
Feature CSS owns financial composition and generated feature markup, not global
resets or alternate token definitions.

Body/metadata/section/title sizes are 15/13/18/28px equivalents in rem. Body line
height is 1.5; money uses tabular numerals. The spacing scale is 4/8/12/16/24/32/48px,
canonical corner 6px and target floor 48px. Targets and rows grow with content.
The shell is at most 1200px, with 32px desktop and 16px phone minimum gutters.
Heading spacing is 32px top/24px bottom on desktop, 24px top on phone. Navigation
stays in normal flow. Editors are at most 640px; prose at most 65ch.

Headings, filters, lists and forms share one start edge. Start-align names, labels,
prose and empty/error states; end-align exact numeric columns. Center only the
outer shell, control contents, vertically aligned row groups or an actual dialog's
outer box. Do not center ordinary headings/forms because the page is sparse.
Compactness comes from aligned rows, fewer wrappers and disclosure, not smaller
text, clipped money or concealed warnings. Long labels and actions wrap. Extreme
amounts retain every cent/currency with deliberate break opportunities.

Home has one Home title, period-linked Money in, Money out and Net totals, and a
visible warning/review link when incomplete meaning or provenance excludes rows.
Activity uses native details/summary, not a pretend ARIA grid. Filters, keyset
pagination, expanded evidence and source identities survive HTMX updates. Reports
keep row-linked totals, frozen identity, unsupported-currency and blocked states.

Evidence candidate tables scroll locally inside named keyboard-focusable regions;
the page itself must reflow. The PDF source lens preserves normalized bounding-box
coordinates, row-to-region links and source-image aspect. Keep accessible frame
names, page links, revision/fingerprint/operation fields, approvals and captured
Undo authority. A successful bank read does not prove statement completeness.

### Shared rendering and motion

Use `foundation_macros.html` for page headers, labeled fields, named table
regions, and exact money. Keep the native input or table in the caller. Use
`table_region` in stack mode only when each value cell has its column label.
Keep names, dates, and amounts as escaped text. `exact_money` inserts optional
breaks in long amounts, so use it in text, never inside an attribute.

For an editable value in a table or repeated list, make the value itself
the control. Use a native link or button with `fn-edit-value` and wrap its
visible text in `fn-edit-text`. Underline just the text. Include the row
identity in the accessible name. Leave read-only values plain. Keep links
that navigate, grouped forms and actions such as approval distinct.

Tap, click or press Enter on a cardholder name (including **Unnamed card**)
in **Manage** or a member name in **Connections**. Select the text on that
first gesture so typing replaces it. After a change, **Save** or Enter
submits the edit. **Cancel** or Escape discards it and returns focus to
the value. Moving focus away does neither. Without JavaScript, cardholder
names link to the form on the selected row. Connections requires JavaScript.

`foundation/motion.js` loads before page scripts, including on first offline
use. Native disclosures keep their keyboard and focus behavior. The shared
script measures changes to the local container and moves neighboring content
with it. Reduced motion skips movement without hiding pending or final states.

For a custom action, call `fnMotion.begin(control, scope)` and keep the returned
handle with its request. Keep the label, submitter value, and control size intact.
Use the same scope when a newer request supersedes an earlier one. Call
`handle.finish('accepted', destination)` only after the action owner verifies
the result. The destination defaults to the original control. Finish a read
with `ready`, and other outcomes with `pending`, `refused`, `uncertain`, or
`cancelled`. A redirect, a poll, and an empty queue are not write receipts.
Keep the actual result and recovery steps readable after the check disappears.

Use `fnMotion.change(region, mutate)` on a surviving local container when rows
enter or leave. `mutate` runs synchronously, including under reduced motion.
Do not tie a write, retry, focus change, or evidence release to animation end.
Run `scripts/test tests/test_design_shell.py` for the generated Chrome journey.

### Peer role selector API

| Need | Compose | Contract |
| --- | --- | --- |
| Filled action | `.btn.btn-finn` or `.btn.btn-nancy` | Use the action's role on a native submit button, button, or destination link. Both roles share the same dimensions and states. Use `.btn-outline-secondary` for neutral actions. |
| Row action | `.btn.btn-outline-secondary` / `.btn.btn-outline-danger` / `.btn.btn-danger` | Outline task launchers and secondary operations. Use solid red for Mark wrong in expanded details, red outlines for rejection and deletion, and neutral outlines for Undo and Cancel. Keep original files and navigation links underlined. |
| Task heading / label | `.fn-role-label[data-fn-role]` | Put the role on the heading or label itself. Do not tint a container of amounts. |
| Quiet handoff | `.fn-link-finn` / `.fn-link-nancy` or `role_link(label, href, role)` from `foundation_macros.html` | Name the destination. Nancy → statement/transaction evidence is Finn; Nancy → Goals is Nancy. Inline prose links can use a plain native anchor instead. |
| Current location | `.fn-nav a[aria-current="page"]` | Server/owner declares the actual page; an underline marks it without changing its explicit role. Existing `.fn-nancy` nav links retain orange. Use `data-fn-role` on new role-specific nav anchors. |
| Persistent toggle | `button.fn-choice[data-fn-role][aria-pressed]` | Feature owns the boolean and activation, with a stable label. Do not use for navigation, or infer state from focus. Keep native radio/checkbox/select for mutually exclusive or form choices. |
| Warning / error | `.fn-status[data-kind="warning"]` or `.fn-status[data-kind="error"]` | Attach to explicit text; do not use a role color as a severity signal. Use native validation and the existing status/alert patterns when announcing updates. |

```jinja
{% from "foundation_macros.html" import role_link %}
<div class="fn-actions">
  <button class="btn btn-nancy" type="submit">Save goal</button>
  {{ role_link('Open linked transaction', '/txn/' ~ transaction_id ~ '/edit', 'finn') }}
</div>
```

On Insights, “View statement” and Statement review links lead to Finn evidence;
“Edit budget” and Budget’s “View insights” lead to Nancy planning. Marking a
suggestion as accepted changes its planning status, not the ledger or statement review.

See the real Goals/Goal close and Activity paths. Pair role-specific controls with
`.fn-actions` (8px wrapping gap), `.fn-stack` (16px composition gap) and `.fn-field`
(visible label, 8px to the control). Action insets are 12px block / 16px inline;
editable fields use 12px on both axes (selects reserve 36px at the arrow end).
Button/choice/role-link hit areas are at least 48×48px; let content grow rather
than hard-coding height. Keep enough surrounding room for the offset ring.

Filled actions keep a solid role-colored fill and border when `color-mix` is
unavailable. Supporting browsers mix the hover and pressed shades.

Pointer/touch activation leaves focus with the browser, even when reactivating
the keyboard-focused control. Only its keyboard outline clears. A thicker border
still marks selected controls. Tab/Shift-Tab restore the independent neutral outline.
Do not add a blur handler, emulate keyboard focus with selection CSS, or suppress
visible focus on editable fields. Forced colors keep the selection cue and a system
outline; exact role hues are not required in that mode. Run the executable
specimen with `scripts/test -s tests/test_ui_theme_browser.py -k peer` (isolated
Chromium, synthetic shell, desktop/phone and both themes; PNGs in pytest's temp
paths). This exercises presentation only, never financial submission.

## Navigation and capture

The primary destinations are Home, Activity, Upload, Insights and More. Chat,
Goals, Connections, Processing, Statements, Approvals, Monthly close, Reconcile,
Review inbox, Uncategorized, Budget and Manage remain reachable through More.
Sandbox has its own Home, Activity, Accounts and Connections destinations.

Processing has its own `/processing` page. Never mount the device queue over other
pages. A selected upload produces one dismissible notification linking to
Processing. Normal notifications expire after eight seconds with focus/hover
protection; storage errors remain until dismissed. The processing page remains
available offline through the existing service worker.

Presentation does not own capture durability. Device originals remain Pending
until committed server acknowledgement permits Saved. Stable capture IDs, retries,
offline reload recovery and server processing continue when Processing is not open.
A toast is not a durable queue. Suppress an acknowledged local display duplicate
only when its server record is visible; never suppress a device-owned original.
Server history is paginated with unfinished documents first. Before opening a review,
show the time the file was saved, its stable file number and any receipt merchant
in both the row and the action’s accessible name. Back to Processing locates the
original in the current list, even if it moved pages or finished processing; if the
original left the list, focus an explanation instead of a namesake. Saved does not
mean parsed, reconciled, categorized or closed.

In read-only mode, new web uploads and client telemetry cannot be committed.
Processing and the device outbox stay available. An identical POST may recover
its lost acknowledgement only if the committed ID, submitted bytes and stored
original agree. Other pending originals use the existing bounded retries; keep
the original and use Retry if the automatic budget runs out.

An installed share target can retain files locally **after** the service worker
commits them to the device outbox. If the OS hands a file to the online fallback
instead, there is no device outbox copy. A refusal before custody cannot preserve
that handoff or retry it later: keep the original in the source app and share
again when uploads resume.

Appearance follows the system by default with explicit Light/Dark choices. Its
non-financial cookie is independent of capture, financial and session storage.
Browser chrome follows the selected theme. Reduced motion eliminates transition
and animation duration and automatic smooth scrolling.

## Copy and state

Professional sentence case is the product voice. One heading per destination.
Buttons name an action, labels identify fields, helpers change entry decisions.
Keep labels above fields and errors/recovery beside the affected control. Remove
synonymous eyebrows, duplicate headings, routine enabled-state narration and
implementation commentary. Do not replace them with decorative badges or panels.

Put the consequence beside the next action. On Home, use “2 transactions aren’t
in these totals yet.” with “Review transactions” linking to those rows in that
month. Don’t make people decode “flow meaning or required provenance”; retain the
actual amount, known accounting flow and linked evidence on each row.

Remove a confirmation when it only repeats a read-only choice: choosing a month
opens its Home totals without a separate View click. Keep a working GET form
without JavaScript. Focus, arrow browsing and Back must not submit a new choice.
Never apply this shortcut to a booking, approval or other write. With a private
locked `.venv` and task-owned `TMPDIR`, run the generated Chromium task:
`node tests/browser/workspace_ui.cjs --home-month-only`.

| Term | Meaning |
| --- | --- |
| Activity / Transaction | Recorded canonical financial events with validated flow and splits |
| Bank feed | Imported observations, not a statement, booking decision or completeness guarantee |
| Statement / Receipt | Account-period / purchase evidence; receipt plus statement may support one expense |
| Category | Approved split classification; provider output remains a suggestion |
| Review / Approval | A needed human decision / explicit acceptance, not ingestion success |
| Connection / Account | Institution access / financial account; connected-by, ownership and inclusion differ |
| Period | Explicit reporting/close scope, not an inferred complete bank-sync window |
| Pending / Saved | Device-owned capture / committed server acknowledgement; parsing is a separate phase |
| Not booked / Uncategorized | Observation not recorded / no approved category; neither establishes flow meaning |
| Currency unknown | Currency is unestablished; never substitute household currency silently |

Distinguish empty, no results, loading, read error, uncertain write, partial success
and completed phase. A failed read is not “No activity.” An uncertain removal is
not “Disconnected” or permission for automatic replay. Counts use exact singular
or plural, not “transaction(s)”; unavailable totals are not zero. Keep exact dates,
amounts/currencies, unknowns, Sandbox/Not booked, consent, partial totals, destructive
consequences and uncertain recovery visible. Raw identifiers/provenance can use
Source details, but essential uncertainty must precede disclosure.

## Safety and verification

This system does not remove reconciliation, evidence, retry, approvals or close
checks. Reports still read approved splits. Do not change integer-cent arithmetic,
flow classification, immutable originals, consent or closed-period guards for a
visual shortcut. Suggestions stay suggestions. Never invent balances/categories,
a new dashboard, fake sorting/bulk actions or unsupported assistant capability.

Use generated fixtures and temporary databases only. Run the targeted
`test_design_*`, theme, processing, web smoke, reconciliation, statement-review and
source-lens contracts while iterating. Companion Chromium tests exercise rendered
Home/Activity, normalized source geometry, local scrolling, keyboard decisions and
focus rather than treating CSS text as pixel evidence. Real route assertions do
not certify every adverse state. Full delivery requires the canonical gates and
risk-appropriate `scripts/smoke-capture-browser`, composed browser checks and visual
review in both themes. Record which checks actually ran; inheritance is not
full-app acceptance, deployment approval or physical-device evidence.