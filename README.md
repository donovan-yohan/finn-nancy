# Finn Nancy

A local-first household finance workspace. **Finn** handles bookkeeping and recorded facts; **Nancy** handles categories, planning, and financial questions.

Save a receipt, bring in account statements, and reconcile the evidence without recording the same expense twice. Follow income, money out, cash movement, and balances back to their contributing rows. Close a period when the evidence is explainable—not just when the dashboard looks tidy.

![Activity shows Alex and Jo's named accounts, shared household purchases, and Cedar Market expanded with receipt and statement originals.](docs/media/activity-desktop.png)

*Fictional household, real application screens: Alex and Jo's activity stays alongside shared expenses. The Cedar Market purchase links both originals after a confirmed match, without booking another expense.*

## Start here

- **[Self-host getting started](docs/GETTING_STARTED.md)** — install from source and start an empty ledger on loopback.
- **[Set up your household](docs/GETTING_STARTED.md#choose-how-to-set-up-your-household)** with your own trusted agent or manually. Switch paths under **More → Setup** without starting over.
- **[Common-flow walkthroughs](docs/DEMO_WALKTHROUGHS.md)** — receipt capture, reconciliation, household setup, reports, and planning.
- **[Finance agent guide](app/api/finance_agent_guide.md)** covers guided setup and daily bookkeeping. Fetch the guide from your installation with `fn api GET /api/help`.
- **[Disposable local sandbox](docs/SANDBOX.md)** — try the fictional household without touching a real ledger; see the [screenshot catalog](docs/MEDIA.md).
- **[Optional Plaid setup](docs/PLAID_SETUP.md)** — Trial eligibility, Production access, and the application's actual Hosted Link configuration.
- **[Optional email alerts](docs/EMAIL_ALERTS.md)** — forward selected card-purchase alerts to dedicated mailboxes for review without booking transactions.

You can use Finn Nancy without Plaid or an assistant. Automatic document extraction needs a configured model; manual bookkeeping and structured statement import do not require a bank connection.

## Short demos

<details>
<summary>Start with an agent and finish setup yourself</summary>

On a new ledger, choose **Use my agent**. You can also go straight to manual setup or skip ahead to spending.

![Home offers Use my agent, Set up manually, and Not now above an empty June ledger.](docs/media/setup-home.png)

Here, private API access is off. **Copy instructions** copies a request for your agent. It does not grant access or send records.

![Setup explains the agent's permissions and shows a selectable request for June 2026.](docs/media/setup-agent.png)

Choose **Set up manually**, add a cash account, then choose **Return to setup**. You can record transactions now. June's statement requirements are still unsaved.

![Setup shows one active account and one unsaved plan for June.](docs/media/setup-progress.png)

[Try setup on a new local ledger](docs/GETTING_STARTED.md#choose-how-to-set-up-your-household)

</details>

<details>
<summary>Match a receipt without recording a second expense</summary>

The fictional household already has a CAD 68.42 Cedar Market expense in **Household expenses**. The statement is for that same account. Compare the date and amount with the staged line, then choose **Confirm match**.

![Reconciliation offers the existing Cedar Market purchase for the June 12 statement line.](docs/media/reconciliation-desktop.png)

In **Activity**, expand Cedar Market. The purchase links to both the receipt and the statement. The ledger still has 17 transactions.

![Cedar Market has one transaction and two linked originals.](docs/media/activity-desktop.png)

With the [locked environment installed](docs/GETTING_STARTED.md#install-and-initialize), replay the match in a disposable workspace from the repository root:

```sh
scripts/sandbox replay --scenario household-v1 --journey match-receipt-v1
```

The replay checks the original files and report totals. To try the buttons yourself, [start the interactive sandbox](docs/MEDIA.md#reproduce-the-scenario).

</details>

## Everyday work

| Task | Where it happens |
| --- | --- |
| Preserve a receipt or statement | Upload → Processing; keep the original until **Saved** |
| Inspect recorded transactions | Activity, with filters and linked evidence |
| Resolve statement rows | Review → reconciliation; match an existing expense or explicitly record a new one |
| Add household members and optional banks | Connections; ownership and household inclusion are separate choices |
| Explain income, spending and cash | Home → [View monthly report](docs/MONTHLY_REPORT.md) |
| Check a closed period | Period statements and close checks |
| Plan from recorded activity | Insights, categories and budgets, Goals |

Finn Nancy [records verified postings](docs/VALIDATED_INTAKE.md) from primary bank feeds and validated statements. A sync cannot replace a required statement. Unclear matches stay separate from verified purchases. [Open the walkthroughs](docs/DEMO_WALKTHROUGHS.md).

## Hosting and privacy

Your ledger and original documents live on the server you control. **The web UI has no app-level authentication.** Bind it to loopback; access from another device requires an authenticated, access-controlled private overlay with no public sharing. Do not expose it directly to a LAN or the Internet.

Plaid, forwarded email alerts, Telegram, merchant search, and remote model endpoints are optional external services. A configured model receives prompts and document-derived content; use a local endpoint for local inference. `STRICT_LOCAL_MODE=true` blocks Plaid, mailbox polling, merchant search, and Telegram, but does not make a remote model endpoint local. See the [configuration guide](docs/GETTING_STARTED.md#configuration) before enabling integrations.

This is an experimental application. Review imported data, accounting decisions, categories, and assistant output. It has not been independently security audited.

<details>
<summary>For contributors</summary>

Start with [AGENTS.md](AGENTS.md) and the [context map](docs/context-map.md). Use the canonical wrappers:

```sh
uv sync --frozen --group dev --group mcp
scripts/lint
scripts/test
scripts/build
scripts/smoke
```

Use generated data only. See [delivery policy](docs/DELIVERY.md), [security](SECURITY.md), and [public-source release guidance](docs/PUBLIC_RELEASE.md).

</details>

## License

Apache-2.0. See [LICENSE](LICENSE), [NOTICE](NOTICE), and [third-party notices](THIRD_PARTY_NOTICES.md).
