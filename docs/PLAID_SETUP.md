# Optional Plaid setup

Finn Nancy works without Plaid. Use manual transactions and statement imports if you do not want to authorize an external bank-data service.

This guide covers the canonical **Production** connection in Connections, not the separate [Plaid Sandbox workspace](PLAID_SANDBOX.md). Trial uses real Production data; it is not a sandbox.

## Is Trial available to you?

[Plaid's billing documentation](https://plaid.com/docs/account/billing/#trial-plans), checked October 29, 2026, says:

- Free Trial is available to new **US/Canada teams created on or after April 15, 2026**.
- A Trial team can create **10 Production Items over its lifetime**. Removing an Item does not restore a slot; after ten creations, more require a paid plan.
- An **Item is a login at a financial institution**, not an individual account. One login can cover chequing and savings accounts. Separate household logins can consume separate Items. See [Plaid's Item explanation](https://plaid.com/docs/quickstart/#create-your-first-item).
- **Transactions**, including Transactions Refresh, is among the Trial products. Finn Nancy requests Transactions, not every available product.
- Upgrading can start subscription charges for Transactions Items already created during Trial. On upgrade, retain access only to products explicitly requested in the Production application.

This is not a promise of unrestricted free access, eligibility, approval, or coverage for your institution. Check the current [Trial limitations and billing terms](https://plaid.com/docs/account/billing/#trial-plan-limitations) before connecting, deleting, or upgrading. Preserve the private token store: losing it does not erase created Items or refund quota.

**Application coverage is narrower than Trial eligibility:** the current Finn Nancy Link request uses `country_codes: ["CA"]`, language `en`, and the fixed Production API host. There is no `PLAID_COUNTRY_CODES` or `PLAID_ENV` switch for this connection. US team eligibility does not make this build a US-bank integration.

## 1. Obtain the right provider access

In your own [Plaid Dashboard](https://dashboard.plaid.com/):

1. Create a team and verify your email if you do not already have an account. Check eligibility rather than assuming an older team qualifies.
2. Open the [Trial application](https://dashboard.plaid.com/trial-plan), describe your actual personal/household financial-management use case, and complete the requested application steps. Wait for Production access to be enabled; a Sandbox key is not Production access.
3. Confirm **Transactions** entitlement and coverage for the institutions you need. Complete any product, application-profile, or use-case requirements shown for your team. This app does not supply a configurable data-use-case identifier in its Link request; if Plaid requires one, stop and resolve compatibility rather than inventing a setting.
4. Review institution/OAuth access. [Plaid's OAuth guide](https://plaid.com/docs/link/oauth/) says Trial teams need not complete the compliance-center registration requirements until upgrading to a paid plan. That is not a guarantee of institution support. Check your team's access status and complete applicable requirements when upgrading.

You do not need to paste keys into a browser page or run generic Quickstart API requests to connect Finn Nancy.

## 2. Prepare the server

First complete [local installation](GETTING_STARTED.md). Real Hosted Link requires the application's **matching HTTPS origin and completion URL**. Put the loopback service behind an authenticated, access-controlled private overlay with HTTPS, reachable by the browser returning from Plaid. Do not expose the app publicly to obtain a callback URL.

Configure these existing settings through your private operator environment, then restart the single server:

| Setting | Required value or meaning |
| --- | --- |
| `PLAID_ENABLED` | `true` |
| `STRICT_LOCAL_MODE` | `false`, deliberately allowing bank egress |
| `READ_ONLY` | `false` for consent, connections, and account edits |
| `PLAID_PRIVATE_DIR` | Absolute path to a private token directory outside every Git checkout; owner-only permissions (0700) |
| `PLAID_CREDENTIALS_FILE` | Absolute path to a private JSON file outside every Git checkout; owner-only permissions (0600), containing `client_id` and the **Production** `secret` |
| `PLAID_ORIGIN` | Exact HTTPS browser origin: scheme and hostname, with port if needed; no path, query, fragment, or trailing slash |
| `PLAID_COMPLETION_URI` | Same scheme and host/port as the origin, with `/connections` as the return path; no query or fragment |

Use paths owned by the service user; symlinks, including symlinked ancestors, are refused. Ignoring a file in Git does not make a path inside a checkout acceptable. Supply secrets using your private custody process, not shell history, source files, chat, screenshots, or this guide. SQLite stores opaque references; back up the matching token directory separately with its permissions intact.

Turning strict-local mode off also removes that global block for other optional transports. Keep `MERCHANT_SEARCH_ENABLED=false`, leave Telegram credentials unset, and review any already-configured integrations if you intend to enable only Plaid. Strict-local mode does not govern the separate model endpoint.

## 3. Connect and map accounts

1. Open Connections through the configured HTTPS origin. Add your own household member name; add other members only as needed.
2. Select the named member, read the current disclosure, and grant that member's explicit consent. Adding a person alone neither grants consent nor opens Plaid.
3. Choose Add bank and complete the external Plaid Hosted Link authorization. No return click is needed: the server checks open link sessions with Plaid every 10 seconds, and Connections also checks when it loads or regains focus. A redirect alone never proves success; completion is read from `/link/token/get` and the public token is exchanged exactly once. If Plaid is closed without connecting, the attempt ends and a new connection can start. Each check is recorded without tokens or account details in `bank_link_checks` (outcome, Plaid session and request IDs, institution, exit and error codes) for diagnosis.
4. Map each returned account explicitly: personal or shared ownership, the owner when personal, the ledger account, and household inclusion. Who connected a bank is not automatically who owns all its accounts.
5. For the same joint account observed through two members' connections, intentionally map both to the same ledger account and select primary/secondary roles. Do not create two economic accounts for one shared account.
6. Choose Sync to stage the available Plaid observations in Bank feed. Sync requires no statement upload and does not add anything to Activity on its own.

For a new connection, Finn Nancy requests up to **730 days** of history. The institution may provide less, and older rows may arrive in later syncs. Repairing or syncing an existing connection does not extend its original history request. Import statements for missing periods rather than disconnecting a working Item just to backfill it.

If sync reports `sync_window_too_large`, the provider window did not fit the app's limit of 50 pages and 25,000 observations. The app does not save a partial window or advance its cursor. Retrying the same oversized window does not backfill it; use statement imports to cover missing periods while the sync issue is investigated.

See [bank-feed accounting](BANK_FEED_CONTRACT.md) for reviewed booking and evidence rules.

## Optional automatic staging

The default is manual sync. With the Plaid connection configured, set
`PLAID_AUTO_SYNC_ENABLED=true` in the server environment and restart the app.
`PLAID_SYNC_INTERVAL_SECONDS` defaults to `3600` and accepts `900`–`86400`.
The app checks once a minute for due connections, including on startup. It
requires a writable instance, Plaid enabled, strict-local mode off, current
member consent, an active connection and at least one included mapping to an
active ledger account. Operator opt-in starts automatic staging for existing
eligible connections under their current member grants; it does not ask members
to consent again or relink. Withdrawing consent stops both manual and automatic
requests; disabling automatic staging alone leaves manual sync available. The request is Item-wide: Plaid may return observations
for other already discovered accounts on that connection, without including or
mapping them automatically.

A due failure or an initial “Plaid isn’t ready yet” response retries no sooner
than 15 minutes later while eligible; that delay is process-local and reset by
a restart. The initial not-ready response does not save a window or advance
the cursor. A connection that needs
repair stops polling until repaired. Manual Sync remains available; if that
connection is already syncing, wait for it to finish. Connections shows the
last successfully staged window (including a ready but empty result), not when
the bank last updated. Reload Connections to check for updates. Automatic sync only fetches and stages available observations;
it does not book, match, classify, update statements, force a provider refresh
or need a webhook. Turn it off with `PLAID_AUTO_SYNC_ENABLED=false` and restart;
strict-local mode and consent withdrawal still block further dispatches.

<details>
<summary>Hosted Link, OAuth, and webhooks: what this app actually sends</summary>

Finn Nancy sends a `hosted_link` object with `completion_redirect_uri` in `/link/token/create`. It saves the Link token privately and checks `/link/token/get` on the server before exchanging a verified public token. It does not trust a public token supplied by the browser.

New connections set [`transactions.days_requested`](https://plaid.com/docs/api/link/#link-token-create-request-transactions-days-requested) to `730` when creating the Link token. Repair requests use update mode with the existing access token; they do not request a new history window.

There is **no public webhook requirement** in this implementation. Plaid recommends webhooks for Hosted Link, but also documents polling via `/link/token/get`; Finn Nancy uses that server-verification path. Do not open public ingress or add an invented webhook setting.

The Hosted Link completion URL returns to Finn Nancy; it is not an application-supplied OAuth `redirect_uri`. This implementation sends no `redirect_uri`, SMS/email delivery configuration, or configurable OAuth redirect setting. Do not copy those fields from Plaid's generic examples. Follow current [Hosted Link guidance](https://plaid.com/docs/link/hosted-link/) and resolve any institution-specific requirements with Plaid before real use.

</details>

<details>
<summary>If a connection cannot complete</summary>

- **Disabled / strict-local / read-only:** resolve the named server setting; do not retry authorization repeatedly.
- **Invalid configuration:** check absolute private paths, ownership/modes, and the matching HTTPS origin/return URL. The setup overview does not prove credentials are valid; they are checked when connecting.
- **Access or institution unavailable:** verify Production Transactions entitlement, Trial quota, and institution requirements in Plaid. Do not switch in a Sandbox secret.
- **Interrupted browser flow:** return to the same session. Browser recovery is bounded; a server restart does not make an arbitrary token acceptable.
- **Exchange or removal uncertain:** stop. Do not repeatedly reconnect, exchange, or remove to force success. Verify the remote status with Plaid/bank support; a local timeout can conceal a completed remote action.

Connection removal does not refund Trial quota. Deleting local state is not confirmed remote revocation. Keep token custody until the remote outcome is known. See the [banking lifecycle contract](BANKING.md).

</details>
