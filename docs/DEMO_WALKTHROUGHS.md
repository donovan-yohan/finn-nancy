# Common-flow walkthroughs

Choose the task you want to try. Use a separate synthetic workspace for demonstrations; keep real financial data and credentials out of recordings.

The [setup demo](../README.md#short-demos) starts with an empty ledger. The other examples use the fictional June 2026 `household-v1` sandbox. See the [media catalog](MEDIA.md) to start the sandbox or replay the receipt match. The replay does not import files, change plans, or connect a bank.

| Flow | Outcome |
| --- | --- |
| [Household setup](#household-setup) | Pick up manual work with a trusted agent or continue on your own |
| Receipt → Processing | Know which originals are still device-owned and which are Saved |
| Statement → reconciliation | Link evidence to one expense instead of booking it twice |
| Household → optional bank | Separate member identity, bank access, ownership, and inclusion |
| Activity → period statement | Trace reported money back to contributing rows |
| Categories → Budget and Goals | Review classifications before using them for planning |

For a new real workspace, follow [getting started](GETTING_STARTED.md); do not load sample data into a household ledger.

<details id="household-setup">
<summary>Start with your agent or set up manually</summary>

1. On a new **Home** screen, choose **Use my agent**. For an existing household, open **More → Setup**, then choose **Use my agent**. Check the period.
2. Review the agent’s access. Give [each trusted client its own private configuration](API_CLIENT_ACCESS.md#credential-lifecycle). Use **Copy instructions** to share the request, never the key.
3. Ask your agent to check access, then agree on what it may inspect. Ask what’s missing for that month. Approve changes one at a time.
4. To take over, choose **Set up manually**. In **Manage**, check existing accounts before adding one. You can also start here without an agent.
5. Check the saved account in **Accounts**. Choose **Return to setup** beside the month you started with. Check the active account count and any missing statement policies. If you hand back to your agent, have it check the exact saved account before continuing. Neither a bank connection nor a completed monthly close is required to record a transaction.

</details>

<details id="receipt-capture">
<summary>Save a receipt and recover a pending upload</summary>

![Phone Processing screen with one device-owned Pending receipt and another file Saved on server.](media/processing-phone.png)

*Pending remains in this browser's outbox; Saved acknowledges the server copy, not completed extraction. Background retry is unavailable in this capture browser. Workers are off: staged jobs have made no extraction attempts.*

1. On the device holding the receipt, open **Upload**, choose the file under **Receipt, invoice, or statement**, and select **Upload**.
2. Open **Processing**. Under **On this device**, **Pending** means the browser still owns the unacknowledged file. Keep the original and do not clear browser storage.
3. After reconnecting, check **Processing** in the same browser. Use **Retry** for that file if shown; do not select the file again to check its status.
4. Wait for **Saved** and check the file under **Saved on server**. That confirms storage, not extraction or booking.
5. When **Review receipt** appears, inspect the original and extracted fields before choosing **Approve receipt**. If it belongs to a recorded purchase, use **Attach receipt evidence** when available instead of approving a duplicate.

**Check:** one preserved original with a clear processing state, not a success toast standing in for storage. Automatic image/PDF extraction requires a working configured model.

</details>

<details id="statement-reconciliation">
<summary>Import a statement and match an existing receipt</summary>

![Reconciliation shows the Cedar Market statement line and its existing expense candidate with Confirm match.](media/reconciliation-desktop.png)

*The statement line is pre-staged, not newly parsed or booked. Confirm match attaches it to the existing CAD 68.42 expense; the resulting Activity view retains both originals without adding a transaction.*

In `household-v1`, go straight to **More → Reconcile** for June 2026 and review the staged Cedar Market candidate. Do not import it again.

1. For a new statement, set up the account and its policy in **Manage → Account statement policies**. Use **Upload** for a PDF, then select **Review statement** in **Processing** when available. For structured files, use **Review inbox → Import CSV or OFX/QFX**.
2. For CSV or OFX/QFX, choose the ledger account and source details and select **Create deterministic preview**. Check the mapping, dates, signed amounts, currency, and balances before **Confirm and stage all rows** or **Record evidence for review**, whichever is offered.
3. In statement review, check the original, metadata and rows before **Approve statement** where required. Continue to **Reconcile** for that month. Check which rows have already been matched or recorded.
4. Select **Confirm match** only if the statement line and existing transaction agree. Use **Create transaction** only for genuinely new activity. Leave ambiguity in review rather than inferring a purchase, transfer, refund, or income from the sign.
5. In **Activity**, expand the matched transaction and check both originals.

**Check:** the receipt and matching statement line support one expense. See [initial reconciliation](INITIAL_RECONCILIATION.md) and [statement expectations](STATEMENT_EXPECTATIONS.md).

</details>

<details id="household-accounts">
<summary>Add a household and optionally connect a bank</summary>

![Manage lists Alex chequing, Jo chequing, Household expenses, and Household savings; Telegram is blocked by strict-local mode.](media/household-accounts.png)

*The sandbox's Manage screen shows four local accounts and Telegram blocked by strict-local mode. It does not show Connections, member consent, or bank authorization.*

1. In a new workspace, open **More → Connections** and choose **Add yourself**, then **Add household member** as needed. The sandbox already has Alex and Jo. Members are not separate logins and do not grant bank access. For local-only use, maintain accounts in **Manage** and stop here.
2. Outside the sandbox, complete [optional Plaid setup](PLAID_SETUP.md). In the relevant member's section, open **Add bank for [name]**, read the disclosure, and choose **Give consent for [name]** if the member agrees. Then choose **Connect bank for [name]** and **Open Plaid for [name]**. Return to Connections after Hosted Link; confirm the result there, not from the redirect.
3. Use **Load accounts** if the connection is active but no accounts are shown. In **Set up account**, choose the **Ledger account**, **Account owner**, **Household activity**, and **Bank feed source**, then **Save changes**. Map two feeds for the same joint account to one ledger account: one **Main source**, the other **Matching source** for existing transactions only.
4. Choose **Sync**, then **Review bank feed**. Main sources can record verified activity immediately. Use **Review transaction** for an unresolved row.

**Check:** the member attached to the connection identifies whose access was authorized, not who owns each account. Sync does not establish statement coverage.

</details>

<details id="period-report">
<summary>Explain a month and close it</summary>

![Activity expands Cedar Market to show the linked receipt and statement alongside personal and shared purchases.](media/activity-desktop.png)

*Start with the purchase and its two originals, then follow the period totals back to their contributing rows.*

![Open June 2026 period statement shows income, money out, external cash movement, and four accounts excluded from liquid position.](media/period-statement.png)

*The open report shows CAD 7,900.00 income, CAD 2,441.47 net money out, and CAD 5,458.53 external cash movement. All four accounts lack stated balances for the reporting dates. Opening and closing balances both show “No verified cash total.” Close remains blocked.*

1. In **Activity**, use **Filters** and expand a transaction to inspect its evidence.
2. Open **More → Statements**, choose the **Reporting month** and **Statement scope**, and follow totals to **Exact evidence** and **Contribution rows**.
3. Select **Review close**. Check **Statements by account**, the **Checklist**, balances, reconciliation, and unresolved reviews. Use **Set statement requirements** if the month is not prepared.
4. Resolve blockers at their source. Do not waive expected evidence to get a clean close. If the app allows an exception, record the reason and check what the report will retain.
5. When eligible, use **Close cleanly** or **Close with exceptions** and verify the saved report. A locked month must be reopened before protected edits. In the sandbox, stop at the blockers; it does not demonstrate a completed close.

**Check:** a supported period statement and explainable close, with incomplete or unknown state still visible. See the [accounting contract](ACCOUNTING_CONTRACT.md).

</details>

<details id="planning">
<summary>Review categories, then plan</summary>

![Six category budgets compare June actuals with monthly targets assigned to Shared, Alex, or Jo.](media/planning.png)

*Shared groceries, home and utilities, and internet sit beside Alex's transport and Jo's books and dining budgets. Budget owners organize plans; they do not grant account access or establish transaction ownership.*

1. Open **More → Uncategorized** and check the transaction evidence and splits before classifying. A suggestion is not an approved category.
2. If **Approvals** has a pending proposal, inspect it before using **Approve as-is** or **Reject action**. Recheck the recorded result.
3. Open **More → Budget**. Under **Usual monthly budget**, review actuals, the owner, and the usual amount; **Save** only if changing the plan. Open **Insights** for spending comparisons and one-month targets when available.
4. Open **More → Goals** to review progress or **Create goal**. Creating a plan does not book a transfer. **Ask Nancy** is optional if configured; check its answer against the supporting records.

**Check:** planning uses reviewed records. Optional assistant availability depends on your configured model/chat integration; the walkthrough does not require an external assistant.

</details>
