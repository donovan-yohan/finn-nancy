# Forwarded email alerts

Finn Nancy shows forwarded card-purchase authorizations under **Bank feed → Email alerts**. Confirming a mapped account or dismissing an alert records a review reason. Neither action books, matches, or clears a transaction, or satisfies a statement requirement. Keep importing and reconciling statements.

## Review retained alerts by API

Start with `GET /api/help` and follow `bank_feed` with a household bearer.
`GET /api/bank-feed/alerts` lists retained authorizations newest first, including
those from retired intakes. Use `scope=pending` for unreviewed alerts or
`scope=reviewed` for decisions. The default is `all`. Pass `next_before_id` as
`before_id` with the same scope until it is null. These reads use local evidence
and configuration. They do not poll, connect to a bank, or return mailbox keys,
card suffixes or message bodies.

1. Follow `detail_href`. Check the alert ID, merchant, authorization date, signed
   cents and currency. `reviewed_account_id` records the last decision, while
   `suggested_account_id` comes from current mappings for that alert’s intakes.
   A missing or ambiguous mapping cannot authorize confirmation. Read-only mode
   and locked periods leave `actions` empty.
2. With authorization, send JSON to `POST /connections/data/rogers-alert/{alert_id}`.
   Copy `expected_review_id` (zero for the first review) and supply `action` and
   a nonblank `reason` of at most 500 characters. For `confirm`, send the exact
   `suggested_account_id` as `account_id`. For `dismiss`, omit `account_id`.
3. Even after a timeout, read `detail_href` with `?expected_review_id=` and the
   **original** value. Compare `review_at_revision` to the request, including the
   account (null for dismissal) and reason. That review remains visible after a
   correction. Compare its `review_id` to the latest `review_id` before relying
   on it. A null result does not prove success. On conflict or changed mapping,
   review the current evidence instead of retrying with a new revision.

## Prepare a dedicated mailbox

1. Use an alerts-only mailbox with certificate-validated implicit TLS (`IMAPS`), `IMAP4rev1` and the IMAP `LOGIN` command. Use a separate app password or read-only mailbox credential if available. Finn Nancy uses read-only commands, but the credential may grant broader rights. A folder or plus address in your personal inbox does not isolate credentials. Do not give Finn Nancy access to that inbox.
2. Enable the desired purchase alerts with your card issuer. In your mail service, forward only the confirmed issuer sender **and** the exact approved purchase-alert subject, and keep the source copy. Exclude declines, payments, fraud and account-recovery mail. Start with an empty destination folder; the first poll can scan existing mail.
3. Privately check an actual alert delivered by that rule. Record the exact `From`, original `To`, issuer-controlled DKIM signing domain (`d=`), exact purchase subject and supported body format. The issuer's signature must still verify and must cover the original `To`, not the forwarding address. A rewritten `Fwd:` message, an attached message or an unsigned message is not supported. If you cannot verify the forwarding path or message format, leave polling off and use statements.

This version supports only IMAP card-purchase alerts. It does not import general receipts or documents and does not support OAuth, STARTTLS-only or IMAP4rev2-only servers. You do not need a public HTTP endpoint or SMTP receiver for Finn Nancy.

## Write `email-alerts.json`

Create a regular file at an absolute, symlink-free path outside any Git checkout. Keep it in a private directory, owned by the service user, with file mode `0600`. For the packaged container, bind-mount the **directory** read-only and ensure the file is owned by UID `10001`. Mounting a single file can hide its replacement or removal on the host. Keep credentials in the private file, not in environment values, Git, tickets or logs.

The plain-text example uses fictional addresses, a placeholder password, and a made-up template. Replace the values privately. For HTML-only alerts, use a [configured HTML template](#configure-an-html-purchase-template) or the [Rogers Bank profile](#rogers-bank-html-purchases) instead of supplying a plain-text body pattern.

```json
{
  "consent_version": "forwarded-email-alerts-v1",
  "intakes": [
    {
      "transport": "imap",
      "kind": "card_purchase",
      "host": "imap.example.invalid",
      "port": 993,
      "username": "bank-alerts@example.invalid",
      "password": "example-password-placeholder",
      "folder": "INBOX",
      "format": {
        "sender": "cards@example.invalid",
        "recipient": "original@example.invalid",
        "signing_domain": "example.invalid",
        "subject": "Example purchase authorization",
        "body_pattern": "Approved on (?P<authorized_on>[0-9]{4}-[0-9]{2}-[0-9]{2})\\nCard ending (?P<card_last4>[0-9]{4})\\nAmount: (?P<currency>[A-Z]{3}) (?P<amount>[0-9]+\\.[0-9]{2})\\nMerchant: (?P<merchant>[^\\n]+)"
      },
      "card_accounts": {"0123": 1}
    }
  ]
}
```

- **Mailbox:** Each of the 1–4 intakes has its own connection settings and alert format. `port` defaults to `993`; the ASCII `folder` defaults to `INBOX`. `username` is the login for the destination mailbox, while `format.recipient` is the original signed recipient before forwarding.
- **Plain-text format:** Use the exact positive-purchase subject and a pattern that matches the entire normalized plain-text body. It must capture exactly `authorized_on` (`YYYY-MM-DD`), `card_last4` (four digits), `currency` (explicit uppercase three-letter code), `amount` (positive with two decimal digits) and `merchant`. Use non-capturing groups for any other grouping. The app stores the authorization amount as negative integer cents. A signed `multipart/alternative` with one plain-text part and one HTML part is supported; the HTML sibling is ignored. Attachments are not supported. Do not guess an ambiguous date, currency or card identifier.
- **Account mapping:** In each intake, map known card suffixes (strings, including leading zeroes) to existing Finn Nancy credit account IDs (integers). Supplementary cards can map to the same account. Do not map a suffix that could refer to two accounts within an intake. Missing or inactive mappings stay unresolved; inspect the alert before confirming an account.
- **Multiple sources:** You can use different issuer senders or original recipients in one mailbox, or use separate mailboxes. Each distinct source has its own saved IMAP progress and retry queue. The intake scope is the mailbox host, port, username and folder plus the issuer sender, original recipient, DKIM signing domain and parser profile. Configure only one intake per scope, even if the subjects or templates differ.

## Configure an HTML purchase template

Use this format if your issuer sends one signed HTML purchase notice whose text follows a consistent layout. Replace only the intake's `format` object. This fictional example does not qualify a real issuer. Keep the actual issuer addresses, qualification sample and template private.

```json
{
  "profile": "html_purchase_template_v1",
  "template_revision": 1,
  "sender": "alerts@example.invalid",
  "recipient": "original@example.invalid",
  "signing_domain": "example.invalid",
  "subject": "Example purchase authorization",
  "body_template": "Purchased {authorized_on}\nCard suffix {card_last4}\nCurrency {currency}\nCharged {amount}\nMerchant {merchant}"
}
```

- The app matches the complete text, in order, after normalizing spaces and dropping blank lines. Elements such as paragraphs, table cells and line breaks separate lines. Make fixed headings and footers literal; there is no wildcard footer. Use all five placeholders exactly once and at most one per line. Matches are case-sensitive. The alert itself must state the purchase date in `YYYY-MM-DD`, the currency in uppercase letters, the positive amount with two decimals, the four-digit suffix and the merchant. A merchant field containing an amount-like decimal is refused rather than absorbing an extra amount on the same line.
- The app never renders the HTML or fetches embedded resources. Only a single HTML body with a full issuer signature over the body and consumed headers is supported. If reading it depends on CSS, has multiple competing summaries, or leaves any field ambiguous, use statement imports instead. General merchant receipts, attached messages and inline forwards are not supported.
- Changing the subject or template starts new polling progress; increment `template_revision` to intentionally rescan unchanged rules. Retained mail may be scanned again. Identical authenticated alerts under the same profile and signing domain remain one alert, regardless of revision or unsigned `Message-ID`. Existing reviews are kept. A prior delivery cannot suggest an account through the new source until that source also accepts it. For each sender, original recipient and subject, configure only one HTML profile and signing domain, even across mailboxes. If the issuer changes signing domains, qualify the replacement privately and use an empty destination folder; deduplication across a profile or signing-domain change is not guaranteed.
- Qualify an intact forwarded sample privately before enabling polling, and confirm the currency and purchase date against its signed content, not the account currency or email timestamp. If it does not match, leave the intake off. Keep reconciling statements; not every purchase generates an alert.

## Rogers Bank HTML purchases

In the generic `email-alerts.json` file, replace the intake's `format` object with these fields. Replace the `sender`, `recipient`, and `subject` placeholders privately with the exact values from a qualified forwarded alert. Do not add a `body_pattern`.

```json
{
  "profile": "rogers_html_purchase_v1",
  "sender": "replace-with-the-exact-issuer-address",
  "recipient": "original@example.invalid",
  "signing_domain": "rogersbank.com",
  "subject": "Example purchase authorization"
}
```

- The profile accepts the supported English HTML purchase layout. It verifies one Rogers Bank signature over the full body, `From`, original `To`, `Subject`, `Date`, and the MIME headers it consumes. It extracts from the signed HTML as text without rendering it, executing scripts, or loading links or other resources. The purchase date comes from the message body, not the email timestamp. [Rogers Bank documents](https://www.rogersbank.com/en/help_centre_answers/managing_your_account/) that transaction activity alerts display Canadian dollars, including converted foreign purchases. The statement can differ and remains authoritative.
- An unsigned `Message-ID` is not used. The replay key binds the signed sender, original recipient, subject, email timestamp and canonical body. An identical signed notification forwarded twice stays one alert; two separately sent notices with distinct signed timestamps or bodies remain distinct. Notifications with identical signed evidence cannot be distinguished. This is not an issuer transaction identifier.
- For two cardholders forwarding to one mailbox, use one intake per **original signed recipient** and map that recipient's card suffix to the intended existing credit account. If both cards share the original recipient, use two suffix mappings in one intake. A suffix is not an account ID. Missing or conflicting mappings stay unresolved.
- Registering or naming cards in [Manage](MANAGE_API.md) does not change these routing rules. An alert mapping does not identify a cardholder.
- This is a separate parser profile, so a previously polled plaintext source does not inherit the HTML cursor. Expect it to scan retained mail on first activation. Review evidence stays outside the ledger.

## Enable and verify polling

By setting `consent_version` and enabling the integration, you authorize Finn Nancy to log in to all configured mailboxes, search by sender, retrieve bounded matching messages and use DNS to verify signatures. There is one consent version for the file, not a separate consent for each intake. The app does not send, mark read, move or delete messages, or submit them to a model. It retains extracted authorization evidence and review history; the original stays in your mailbox.

After accepting that disclosure, set these runtime settings and restart the service through your normal deployment path:

```sh
EMAIL_ALERTS_ENABLED=true
EMAIL_ALERTS_CONFIG_FILE=/private/mounted/email-alerts.json
STRICT_LOCAL_MODE=false
```

This is the only supported activation. Strict-local mode defaults to on and blocks polling; read-only mode also blocks polling. Turning strict-local mode off lifts the global block for other integrations too, so explicitly keep unused integrations disabled and leave their credentials unset. On a self-hosted instance not accessed directly on loopback, configure `PLAID_ORIGIN` with the exact private UI origin for browser review actions. This does not enable Plaid.

Wait for a poll, then check **Bank feed → Email alerts**. For each intake, verify that a privately qualified purchase appears once with the expected date, currency, amount, merchant and masked card suffix. Review it, refresh and confirm that it is still **Not booked**. Check the first statement for omitted purchases or amounts that differ from the authorization.

Polling scans bounded IMAP UID windows. A UIDVALIDITY change resets progress for that source and rechecks retained mail. Temporary DNS failures can leave a durable retry pointer without retaining the message body. Unsupported or unverified messages do not create review rows. The rejection count is per intake: a message can fail one intake and pass another. Keep originals until processed. If a format correction is needed, a previously rejected message can be retried by delivering the intact signed original as a new mailbox occurrence, not by forwarding it inline.

## Migrate an existing Rogers setup

The old settings and flat file no longer activate polling. If you used them, follow the [offline upgrade note](ROGERS_ALERTS.md#convert-the-private-file-offline) to keep the same plaintext source, cursor, retries, and review history. If you already use the versioned intake list, no file change is needed; remove any leftover retired settings before restarting.

## Withdraw consent or stop polling

Remove the private file seen by the service, or replace it atomically without the current `consent_version`. In-flight polls recheck the file before new network operations and before staging evidence. To keep polling off after restart, unset `EMAIL_ALERTS_ENABLED`, set it to `false`, or restore `STRICT_LOCAL_MODE=true`. If retiring the integration, remove the forwarding rule and revoke the mailbox credential. Existing alerts and reviews remain; changing a review in a closed month still requires reopening it.
