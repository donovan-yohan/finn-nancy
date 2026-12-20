# Delivery and release policy

This repository contains product code and environment-neutral examples. Keep operator-specific deployment state, hostnames, paths, identities, databases, statements, receipts, credentials, and rollback records outside Git.

## Change gates

Run the canonical checks against the exact revision being proposed:

```bash
scripts/public-release-audit
scripts/agentic-harness
scripts/lint
scripts/test
scripts/build
scripts/smoke
```

Run the reconciliation evaluation commands when their scoring, corpus, policy, or knowledge contracts change. Use generated temporary databases for tests and smokes. Never point a test or acceptance command at an operator database.

## Review evidence

A change is ready only when its focused tests and risk-appropriate acceptance evidence pass at the reviewed head. Record the revision, commands, exit status, pass/skip counts, artifacts, migration impact, rollback, and unresolved caveats. Security, persistence, protocol, and runtime changes require current-head evidence; an older green result is not sufficient.

Migration `050_activity_review.sql` follows `049_bank_observation_private_evidence.sql`. It populates a new table with stable Activity identities for existing transaction, statement, and feed rows and does not change their amounts, evidence, or dispositions. Preserve the application order: `/version` verifies the complete migration sequence in application order. Rehearse upgrades on a consistent copy, including the new derived identities. Roll back a release using its pre-migration backup, not by deleting migration ledger rows.

Migration `051_goal_revisions.sql` assigns a revision to each existing goal without changing the goal or its funding rows. Goal and funding writes replace that revision. Verify existing goals and funding on the backup copy, then reload any open goal forms and funding previews after upgrade.

Migration `052_card_roles.sql` adds an empty role table and enforces one primary card per account. Verify on the backup copy that existing household and account-specific cardholders retain their IDs and names with no inferred roles. No statement, balance or alert mapping needs a backfill.

Migration `053_bank_sync_schedules.sql` adds four empty tables for per-connection choices, retry status, initiating clients and editing grants. Verify on the backup copy that existing connections, Link sessions, consent, staged windows and card roles are unchanged. Older connections keep following the server settings until a member saves a choice. The upgrade assigns no client and does not opt anyone in. See [schedule access recovery](PLAID_SETUP.md#restore-access-to-schedule-settings) before replacing an editor.

Migration `054_validated_intake.sql` adds empty intake evidence, decision and movement tables, indexes, append-only guards and a posting-source view. Verify migration twice on the backup copy. No old rows should change or be booked on upgrade. Reconciliation uses newly admitted evidence; reads do not trigger it. Check the ordered migration digest, original balances and relationships, foreign keys and the [coverage read](VALIDATED_INTAKE.md) before release.

Migration `055_month_metadata.sql` adds an empty, append-only history of display labels for the [monthly report](MONTHLY_REPORT.md). It does not backfill labels or change transactions, splits, or source evidence. On the backup copy, verify that a second migration applies nothing and the database identity and existing rows match the backup. Check that a closed month blocks label changes on both the posting and its linked transactions. Keep the history with the ledger during recovery.

Migration `056_metadata_split_identity.sql` adds an empty identity table. Only splits that predate the upgrade have no token. New, replaced or moved splits get a fresh token so they cannot inherit an old label, even if the same ID returns. A category edit keeps the identity. On a 055 backup copy, verify the new table is empty, existing rows and label history are unchanged and a second migration applies nothing. Restore the identity table with the ledger rather than regenerating it.

## Documentation review

Every feature, fix, and maintenance PR gets a documentation review, including internal changes. The author checks the exact diff against the supported workflows; the reviewer independently checks the affected claims and records the disposition in the PR's **Documentation review** section before sign-off. Do not require a documentation edit just to tick a box.

1. Always check the [daily finance agent guide](../app/api/finance_agent_guide.md), served by `fn api GET /api/help`. Check whether the diff affects discovery, commands, route or form semantics, authorization, readback, evidence, or when the agent should stop. Update that single source, not a copy of the endpoint response.
2. Check the affected owner documents via the [context map](context-map.md): operator/user guides and walkthroughs for changed behavior; CLI/API and configuration references for interface/default changes; release or recovery docs for changed maintenance procedures. Follow links and compare affected instructions to the implementation and tests. Run changed examples against generated state when practical; never use live financial data as review evidence.
3. Record the documents checked, what changed, and the verification. If none needed edits, name the surfaces checked and why the change leaves their instructions accurate. Stale instructions block sign-off. `tests/test_agent_help.py` checks discovery, served source, the guide's route table against mounted OpenAPI, and repository-relative Markdown file targets. The smoke check exercises real CLI discovery. Neither replaces semantic review of the instructions.

## Deployment boundary

The application UI has no app-level authentication. Supported deployments bind to loopback. Remote access requires an authenticated, access-controlled private overlay that does not provide public sharing. Do not expose the app directly to a LAN, public reverse proxy, tunnel, or the Internet.

For the app-owned immutable container only, `0.0.0.0` is permitted inside an isolated private container bridge, provided host publishing explicitly binds loopback (`127.0.0.1:HOST_PORT:8080`) and remote ingress remains exclusively the authenticated, access-controlled private overlay. Host networking, unqualified/wildcard port publishing, LAN/public ingress and public sharing remain unsupported. See `docs/CONTAINER.md` for full-state custody, immutable image evidence and generated-only acceptance; this exception does not authorize deployment.

For the trusted household, direct clients use the legacy bearer `API_TOKEN` or a [named client token](API_CLIENT_ACCESS.md). Both may invoke frontend endpoints. A bearer does not inherit another client’s pending Link session or permission to edit a connection’s sync schedule. Request provenance distinguishes unkeyed `web_ui` from validated `api`; it is telemetry, not personal authentication. Invalid supplied keys fail closed. Browser Origin/CSRF/session defenses remain on unkeyed workflows, while keyed requests use bearer authority. All callers remain subject to accounting, consent, read-only and closed-period rules. See `docs/NAMAKO_FINANCE.md` for request IDs and content-free diagnostic logging. `fn serve` and the module ASGI entrypoint suppress Uvicorn’s raw access records; keep proxy access logs and debugging traces from recording request targets or bodies.

Before changing a real deployment, create and verify a WAL-safe backup manifest, prove migrations and smoke behavior on a copy, and verify `/version` against the intended revision. `scripts/release-audit` is read-only and validates listener ownership and release evidence; it does not authorize a rollout.

## Public-source release

Follow `docs/PUBLIC_RELEASE.md`. Publish only from a reviewed, history-free candidate when prior history contains private operational or financial context. Apache-2.0 licensing applies to the project; preserve third-party notices and run an independent secret/privacy scan in addition to the repository gate.
