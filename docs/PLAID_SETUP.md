# Optional Plaid setup

Finn Nancy works without Plaid. Use manual transactions and statement imports if you do not want to authorize an external bank-data service.

This guide covers the canonical **Production** connection in Connections, not the separate [Plaid Sandbox workspace](PLAID_SANDBOX.md). Trial uses real Production data; it is not a sandbox.

## Is Trial available to you?

[Plaid's billing documentation](https://plaid.com/docs/account/billing/#trial-plans) says:

- Free Trial is available to new **US/Canada teams created on or after April 15, 2026**.
- A Trial team can create **10 Production Items over its lifetime**. Removing an Item does not restore a slot; after ten creations, more require a paid plan.
- An **Item is a login at a financial institution**, not an individual account. One login can cover chequing and savings accounts. Separate household logins can consume separate Items. See [Plaid's Item explanation](https://plaid.com/docs/quickstart/#create-your-first-item).
- Trial includes **Transactions** and **Transactions Refresh**. Finn Nancy requests Transactions and syncs available data. It does not call [Transactions Refresh](https://plaid.com/docs/transactions/), a separate paid per-request add-on outside Trial.
- Upgrading starts charges for existing Trial Items with Transactions. Under Plaid's [standard subscription model](https://plaid.com/docs/account/billing/#subscription-fee), you pay monthly per Item while its access token is valid, even if you stop syncing. Check your agreement for pricing. You retain Production access only to products you explicitly request in the Production application.

This is not a promise of unrestricted free access, eligibility, approval, or coverage for your institution. Check the current [Trial limitations and billing terms](https://plaid.com/docs/account/billing/#trial-plan-limitations) before connecting, deleting, or upgrading. Preserve the private token store: losing it does not erase created Items or refund quota.

**Application coverage is narrower than Trial eligibility:** the current Finn Nancy Link request uses `country_codes: ["CA"]`, language `en`, and the fixed Production API host. There is no `PLAID_COUNTRY_CODES` or `PLAID_ENV` switch for this connection. US team eligibility does not make this build a US-bank integration.

## 1. Obtain the right provider access

In your own [Plaid Dashboard](https://dashboard.plaid.com/):

1. If you need an account, create one and verify your email. Select the eligible team. Each team has its own keys and billing.
2. Open the [Trial application](https://dashboard.plaid.com/trial-plan), describe your actual personal/household financial-management use case, and complete the requested application steps. Wait for Production access to be enabled; a Sandbox key is not Production access.
3. Confirm **Transactions** access and coverage for the Canadian institutions you need. Check [Launch Center](https://dashboard.plaid.com/developers/launch-center) before creating an Item. Finn Nancy uses the default [Link customization](https://plaid.com/docs/link/customization/#data-transparency-messaging). Set it to Canada only and English.
4. Verify the Data Transparency Messaging use case for your team. Plaid's [retired checklist](https://plaid.com/docs/launch-checklist/) describes a Trial default. If the Dashboard prompts you, or if you use a paid plan, select and publish the applicable use case before starting Production Link.
5. Check institution and OAuth access. [Plaid's OAuth guide](https://plaid.com/docs/link/oauth/#complete-the-registration-requirements-in-the-compliance-center) defers compliance-center registration for Trial teams until they upgrade to a paid plan. Trial still requires Production access and does not guarantee a particular institution or OAuth flow works with this app.

Check [Dashboard permissions](https://plaid.com/docs/account/teams/). **Team Management** lets you request Production and products, but does not grant key access or permission to edit Link. The operator needs **Production Keys** for private server setup and **Link Customization Write Access** to edit Link. **Admin** includes both. Never paste keys into Finn Nancy or give them to an agent.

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

1. Open **More → Connections** through the configured HTTPS origin. Choose **Add yourself**, then **Add household member** as needed. Members are not separate logins.
2. In the member's section, open **Add bank for [name]**. Read the disclosure and choose **Give consent for [name]** only with that member's agreement. Adding a person does not grant consent or open Plaid.
3. Only the account holder may sign in and authorize access. Keep the Hosted Link URL private. Choose **Connect bank for [name]**, then **Open Plaid for [name]**. Review the accounts and data Plaid or the bank requests. Stop if the request is broader than intended. Excluding an account from household review later does not narrow provider access.

   Return to **Connections** in the same browser. The server checks open sessions. Use **Check connection** if shown. A redirect is not proof of success. If the app reports uncertainty, stop. Do not connect again. If the connection is active but accounts are missing, use **Load accounts**, not another connection.
4. Open **Set up account**. Choose the **Ledger account**, **Account owner** (personal or shared), **Household activity**, and **Bank feed source**, then **Save changes**. The member who authorized access is not automatically the account owner.
5. For two connections to one joint account, use the same ledger account. Choose **Main source · Record verified activity** for one and **Matching source · Existing transactions only** for the other.
6. Choose **Sync**, then **Review bank feed**. Check which transactions are already linked. For an exception, open **Review transaction**. Choose a match, record a new transaction when offered or exclude the observation. Give a **Reason** and choose **Save reviewed decision**.

For a new connection, Finn Nancy requests up to **730 days** of history. The institution may provide less, and older rows may arrive in later syncs. Repairing or syncing an existing connection does not extend its original history request. Import statements for missing periods rather than disconnecting a working Item just to backfill it.

If sync reports `sync_window_too_large`, the provider window did not fit the app's limit of 50 pages and 25,000 observations. The app does not save a partial window or advance its cursor. Retrying the same oversized window does not backfill it; use statement imports to cover missing periods while the sync issue is investigated.

See [bank-feed accounting](BANK_FEED_CONTRACT.md) for reviewed booking and evidence rules.

## Check consent and disconnect

`GET /connections/data/overview` reports `members[].latest_consent` and `consented`. Check the member, decision ID, version and grant after a change. `pending_links` lists unresolved checks for the initiating browser or exact bearer only. It does not recover the private Hosted Link URL. A missing session is not proof of success. Check the connection ID and state before proceeding.

Withdrawing consent blocks new Finn Nancy requests for that member, including disconnect. It does not [remove the Plaid Item](https://plaid.com/docs/api/items/#itemremove), end billing, or erase retained evidence.

If the member authorizes **both** removal and withdrawal, disconnect each approved connection while consent is current. Reload the overview and verify `state=removed` for each before withdrawing consent. Stop on `removing` or `remove_uncertain`. Never restore consent without a new explicit member decision.

## Optional automatic staging

On **Connections**, a new bank starts on manual sync. The member who authorized
that bank can turn on **Automatic sync**, choose an interval and save on the
connection card as soon as Link finishes. Use the member’s own browser profile
or their dedicated API client to start Link. One schedule covers all accounts
at that login. Saving a schedule does not contact Plaid, give consent, select
accounts, or change the household’s server settings.

The server must opt in with `PLAID_AUTO_SYNC_ENABLED=true` and restart.
`PLAID_SYNC_INTERVAL_SECONDS` defaults to `3600` and accepts `900`–`86400`.
Connections from before the schedule upgrade follow those settings until the
member saves a choice. To stay on manual, use the paired client, leave
**Automatic sync** off and choose **Save schedule**. You can do this even
without current consent. The manual choice survives restarts.
Turning the server switch off stops automatic requests, not manual **Sync**.

The server checks due connections once a minute, including at startup. The
next attempt is the earliest eligible time, not a promise of bank freshness.
The server needs write access, Plaid enabled, strict-local mode off, current
consent from a named active member, an active connection and at least one
included mapping to an active ledger account. A blocked preference stays saved.
Plaid may return observations for other accounts on that connection without
including or mapping them. Once observations are staged, [reconciliation](VALIDATED_INTAKE.md)
can record verified main-source postings or match existing transactions. It does
not replace a statement, force a provider refresh or need a webhook.

Last staged means the latest successful local window, even an empty one.
Failures and an initial “not ready” response do not advance the cursor or
success time. The running server waits at least 15 minutes before an automatic
retry, even if its clock jumps ahead. A restart keeps the saved retry time but
loses any unsaved delay. If Connections says it couldn’t save an attempt, check
server storage before retrying. Repair a connection that needs bank sign-in.
Reload Connections to see current status. Do not repeat a sync already in progress.

### Restore access to schedule settings

A new connection initially pairs its schedule with the client that started Link.
A separate HttpOnly cookie keeps that browser’s access for up to a year,
independent of the shorter Link session. A keyed start binds the exact bearer,
not its name. A shared profile or shared key cannot distinguish people. Do not
start Link from another person’s client or forward a Link to obtain control of
their schedule. Repair, consent and changing an account owner do not transfer
editing access.

For an older connection, a lost cookie or a rotated key, the household operator
can replace the editor without connecting the bank again. Verify the member
in person and compare the connection and member IDs with the intended card.
Copy the entire pairing ID and access revision shown on that member’s new
client. The ID includes a check against pasting it on the wrong connection.
Do not use a cookie or API key. On the server, with the application’s database and
write policy, run:

```sh
fn pair-sync-client --connection-id "$CONNECTION_ID" --member-id "$MEMBER_ID" \
  --pairing-id "$PAIRING_ID" --expected-access-revision "$ACCESS_REVISION" \
  --confirm-replacement
```

This command replaces the previous editor for one connection. It does not change
the schedule or consent. On the intended client, reload that connection, even
after a conflict or a lost reply. In `GET /connections/data/overview`, check that
`auto_sync.authorized` is `true` and `auto_sync.access_revision` advanced by one.
If either check fails, stop and verify with the operator before replacing access
again. Pairing does not override a sync blocker. Never share a cookie, key or
Hosted Link URL as proof.

<details>
<summary>Hosted Link, OAuth, and webhooks: what this app actually sends</summary>

Finn Nancy sends `hosted_link.completion_redirect_uri` in `/link/token/create`. It saves the Link token privately, checks `/link/token/get`, and claims a verified new-connection session before attempting exchange. It does not accept browser-supplied public tokens or repeat an uncertain exchange. An uncertain local result does not establish what happened at Plaid.

New connections set [`transactions.days_requested`](https://plaid.com/docs/api/link/#link-token-create-request-transactions-days-requested) to `730` when creating the Link token. Repair requests use update mode with the existing access token; they do not request a new history window.

There is **no public webhook requirement** in this implementation. Plaid recommends webhooks for Hosted Link, but also documents polling via `/link/token/get`; Finn Nancy uses that server-verification path. Do not open public ingress or add an invented webhook setting.

The Hosted Link completion URL returns to Finn Nancy; it is not an application-supplied OAuth `redirect_uri`. This implementation sends no `redirect_uri`, SMS/email delivery configuration, or configurable OAuth redirect setting. Do not copy those fields from Plaid's generic examples. Follow current [Hosted Link guidance](https://plaid.com/docs/link/hosted-link/) and resolve any institution-specific requirements with Plaid before real use.

</details>

<details>
<summary>If a connection cannot complete</summary>

- **Disabled / strict-local / read-only:** resolve the named server setting; do not retry authorization repeatedly.
- **Invalid configuration:** check absolute private paths, ownership/modes, and the matching HTTPS origin/return URL. The setup overview does not prove credentials are valid; they are checked when connecting.
- **Access or institution unavailable:** verify Production Transactions entitlement, Trial quota, and institution requirements in Plaid. Do not switch in a Sandbox secret.
- **Interrupted browser flow:** return to Connections in the same browser and check the current state. A closed Plaid tab alone does not prove the attempt ended. Start again only if the app confirms Plaid exited without connecting and offers **Add bank for [name]**.
- **Exchange or removal uncertain:** stop. Do not repeatedly reconnect, exchange, or remove to force success. Verify the remote status with Plaid/bank support; a local timeout can conceal a completed remote action.

Connection removal does not refund Trial quota. Deleting local state is not confirmed remote revocation. Keep token custody until the remote outcome is known. See the [banking lifecycle contract](BANKING.md).

</details>
