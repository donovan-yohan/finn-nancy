# Screenshot catalog

The [first demo](../README.md#short-demos) starts with an empty local ledger. [Home](media/setup-home.png) offers three ways to start. The [agent instructions](media/setup-agent.png) show the request with API access off. After you add a cash account manually, [Setup status](media/setup-progress.png) shows one active account and an unsaved June plan. No agent connected and no transaction was created.

The following screens use the fictional June 2026 `household-v1` scenario with Alex and Jo, four local accounts, seventeen transactions with signed splits, nine accepted purchases, six budgets, and three validated transfer pairs. None of these examples requires a bank connection.

| Screenshot | Task and visible state |
| --- | --- |
| [Activity](media/activity-desktop.png) | [Trace a purchase](DEMO_WALKTHROUGHS.md#period-report): June 11–13 with filters collapsed and both originals on Cedar Market after matching. |
| [Phone Processing](media/processing-phone.png) | [Preserve an original](DEMO_WALKTHROUGHS.md#receipt-capture): device-owned Pending beside a server-acknowledged Saved file; extraction has not run. |
| [Reconciliation](media/reconciliation-desktop.png) | [Match existing evidence](DEMO_WALKTHROUGHS.md#statement-reconciliation): a pre-staged statement line awaits confirmation against the existing expense. |
| [Household accounts](media/household-accounts.png) | [Organize local accounts](DEMO_WALKTHROUGHS.md#household-accounts): four named accounts; Telegram blocked by strict-local mode. |
| [Period statement](media/period-statement.png) | [Explain the month](DEMO_WALKTHROUGHS.md#period-report): open report, with all four accounts excluded from verified liquid position for missing stated as-of balances. |
| [Planning](media/planning.png) | [Review category budgets](DEMO_WALKTHROUGHS.md#planning): the captured Budget screen shows Shared, Alex, and Jo targets beside June actuals. It does not show Goals or Approvals. |

## Reproduce the scenario

From the checkout with its existing locked `.venv`, start a disposable loopback server:

```sh
scripts/sandbox setup --scenario household-v1
```

Open the printed `origin` in a fresh disposable browser profile. Use the returned fixture IDs rather than assuming row numbers. The setup command remains in the foreground; Ctrl-C stops its server and removes its own workspace. See [sandbox isolation and Python consumers](SANDBOX.md) for the complete contract.

For the verified receipt-to-statement journey in a separate fresh instance:

```sh
scripts/sandbox replay --scenario household-v1 --journey match-receipt-v1
```

The Cedar Market statement line is already staged. The replay confirms its match through the HTTP action and reads back ledger counts, original hashes, and report totals. To see the same evidence in the current UI, confirm that candidate in the setup instance and expand Cedar Market in **Activity**. Matching retains seventeen transactions. The replay does not upload a statement, connect a bank, edit a plan, or close the month.

The phone image shows two additional captures, not two preloaded sandbox uploads. Its browser has background sync disabled: **Pending** is device-owned, and **Saved on server** means the server acknowledged the original. The sandbox workers are off; the staged job has made no extraction attempts. Neither status is a booking decision.

The period remains open and close is blocked. **No verified cash total** means the report lacks the stated balances it needs, not that the household has zero cash. Account names do not establish access or ownership. Budget ownership is separate. The [optional Production bank setup](PLAID_SETUP.md) and [Plaid Sandbox workspace](PLAID_SANDBOX.md) are separate from this local fixture.

## Public asset boundary

`PUBLIC_RELEASE_MANIFEST.json` records the exact SHA-256 hashes of these screenshots alongside the other approved assets. The release gate requires minimal PNG chunks, valid CRCs, no metadata, and dimensions no larger than 4096 pixels:

```sh
scripts/public-release-audit
```

The images show the browser viewport without browser chrome. No originals, private capture logs, databases, or fixture-sidecar records accompany these screenshots.
