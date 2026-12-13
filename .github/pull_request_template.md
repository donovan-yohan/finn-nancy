## Intent

- Issue:
- User/system outcome:
- Current behavior:
- Target behavior:
- Non-goals:

## Context map

- Domain concepts:
- Primary modules:
- Persistence/migrations:
- Similar existing pattern:

## Changes

-

## Harness and acceptance

- [ ] Focused tests cover the changed contract.
- [ ] For each changed household action, `/api/help` documents the agent path and a keyed HTTP test verifies the same outcome and refusal cases. Identify any required human or device handoff.
- [ ] `scripts/agentic-harness`
- [ ] `scripts/lint`
- [ ] `scripts/test`
- [ ] `scripts/build`
- [ ] `scripts/smoke`
- [ ] Required copied-database, browser, phone, local-model, or live evidence is attached.

## Risk seams

- Persistence/migrations:
- Concurrency/jobs/idempotency:
- Privacy/auth/external transport:
- API/public contract:
- UI/accessibility/mobile:
- Deployment/rollback:

## Adversarial review

- Broad review findings and disposition:
- Batched fix commit:
- Focused re-review result:
- Remaining P0/P1 findings:

## Documentation review

- Author: Finance agent guide and affected user/operator/reference docs checked:
- Updated docs and verification, or specific reason no edits are needed:
- Reviewer: Confirm the instructions match the reviewed revision; record any findings and their disposition:

## Exact-head evidence

- Head SHA:
- Tree SHA:
- Commands, exit codes, pass/skip counts:
- Migration head:
- Artifact/device/browser:
- Deployed SHA and route evidence:
- Rollback:
- Caveats/follow-ups:
