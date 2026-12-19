# Named API client access

## Outcome

A household operator can give a bookkeeping client its own credential for the
existing Finn Nancy HTTP workflows. The client can inspect reports, transactions,
and related evidence, and can use existing writes such as bank-account binding,
reconciliation, and category decisions. The operator can remove or rotate that
credential without replacing `API_TOKEN` or disrupting other credentials.

## Requirements

- A named credential grants the same route authority as the legacy bearer. It
  does not bypass closed-period, read-only, provider consent, accounting, or
  reconciliation checks. The public API does not gain access to raw credential
  storage, arbitrary ledger writes, or any new data or mutation endpoint.
- Keep trusted private ingress and unkeyed browser behavior unchanged. Invalid,
  revoked, or duplicate Authorization never falls back to browser authority.
- Retain the existing `X-FN-Caller` contract. For a named bearer, add the
  server-configured label in `X-FN-API-Client` and the structured request log.
  This identifies a credential, not the individual or agent holding it. Never
  expose the bearer or digest in response diagnostics or request telemetry.
- A provider Link session remains bound to the initiating credential. Another
  valid key, including a replacement under the same name, cannot continue it.
  Adding named clients preserves existing legacy Link bindings.
- To edit an automatic staging schedule, use the exact client authorized for
  that connection. A label or member ID is not enough. Rotating a key does
  not move its schedule access. The member and local operator can
  [pair a replacement](PLAID_SETUP.md) without reconnecting the bank.

## Credential lifecycle

1. In the operator's secure environment, generate a distinct token with Python's
   `secrets.token_urlsafe(32)` and calculate SHA-256 of the exact ASCII token bytes
   (no newline). Do not derive tokens from names or passwords. Save the raw token
   only in the client's private secret store as `FN_API_KEY`; do not place it in
   server configuration, shell arguments, transcripts, logs, or Git.
2. In the deployment's protected runtime environment, set
   `API_CLIENT_TOKEN_DIGESTS` to one JSON object mapping client names to their
   lowercase 64-character hex digests. Add the new entry without editing
   `API_TOKEN` or other entries. Use an innocuous label, not an account number or
   other private identifier. The app accepts up to 32 labels starting with a
   lowercase ASCII letter and containing up to 31 more lowercase letters,
   digits, hyphens, or underscores. `legacy` is reserved. Duplicate names,
   malformed digests, and reused credentials are refused at startup.
3. Apply the application's normal configuration rollout to load the new
   environment. For Compose, recreate the affected container through the
   deployment workflow; restarting the same container does not update its
   environment. Separate image adoption from this operator configuration step.
4. Run `fn api GET /api/help` from the named client. Verify `status_code` 200,
   `caller` `api`, and `workflows.setup` in `data`. This check reads no ledger
   records. If you keep a legacy client, check its access separately.
   Before sending private records to an assistant, verify its primary,
   auxiliary, and fallback model routes and any external memory or delegation.
5. To revoke, remove that entry and reapply the configuration. To rotate,
   replace only its digest with one generated from a fresh token; do not reuse
   an old token. Verify the retired bearer returns 401 while a retained bearer
   still succeeds. Revocation stops new requests using that bearer after the
   new environment is active. It does not undo committed writes, cancel work
   already admitted, or revoke the holder's separate browser/tailnet access.

An unset setting or `{}` means no named clients. The legacy setting can be left
unset in deployments that use only named clients. If neither is configured,
programmatic API access remains disabled. For rollback, restore the prior
runtime configuration without reintroducing a compromised credential. No
migration is needed.

## Acceptance

- On generated storage, use the installed remote CLI and named key to bind a
  real fixture provider account, reconcile history, and approve and undo a
  category decision. Read back committed rows and preserved originals.
- Exercise simultaneous legacy and independently named keys. Remove one name
  from startup settings and verify it cannot write, while retained clients can
  still read. Confirm the digest itself does not authenticate.
- Exercise duplicate and malformed requests, secret-free telemetry, and Link
  continuation using the same, a different, and a rotated key.

## Non-goals

No key-management UI or HTTP administration endpoint, permissions matrix,
account-holder impersonation, new public ingress, storage migration, production
credential issuance, or assistant configuration is part of this change.
