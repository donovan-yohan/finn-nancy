# Offline upgrade from retired Rogers mailbox settings

[Forwarded email alerts](EMAIL_ALERTS.md) is the only supported setup. For a new Rogers Bank intake, see the [Rogers Bank HTML profile](EMAIL_ALERTS.md#rogers-bank-html-purchases). To choose which purchase alerts to forward, see [Rogers Bank Manage Alerts](https://www.rogersbank.com/en/how_to_set_up_alerts/). Do not forward declines or assume every purchase generates an alert.

## Convert the private file offline

1. Keep the existing database and back up the old file privately. Prepare a separate versioned file offline, before restarting on the new build. Start from the [versioned file example and private file requirements](EMAIL_ALERTS.md#write-email-alertsjson); do not upload or paste private mailbox settings or signed messages into a tool or ticket.
2. Set the top-level `consent_version` to `forwarded-email-alerts-v1`. Move the old flat file's mailbox fields, plaintext `format` and `card_accounts` to the first object in `intakes`. Add `"transport": "imap"` and `"kind": "card_purchase"` to that object; do not copy the retired `rogers-forwarded-alerts-v1` consent value into it.
3. Keep the same host, effective port (`993` if omitted), username, effective folder (`INBOX` if omitted), `format.sender`, `format.recipient` and `format.signing_domain`. Leave `format` in plaintext form for the upgrade. An equivalent conversion or changed file path keeps the same saved IMAP cursor and queued retries. Switching to the HTML profile changes source identity and can scan retained mail as a new source; treat that as a separate change.
4. Remove `ROGERS_ALERTS_ENABLED` and `ROGERS_ALERTS_CONFIG_FILE` from the service environment and any application dotenv configuration. Accept the [current polling disclosure](EMAIL_ALERTS.md#enable-and-verify-polling) and set the generic settings in the same deployment update. Restart normally, then verify the existing source and review history in **Bank feed → Email alerts** before adding other sources.

The retired names alone leave polling disabled. If generic polling is enabled and either retired name is still set, even to an empty value or `false`, mailbox setup is refused before reading an intake or connecting. Remove the retired names rather than setting them to `false`. A flat file at the new config path is also refused. These refusals do not prevent the app from starting or affect unrelated routes.

Stored alert evidence, review history, database tables and disposition routes are unchanged. No database reset, schema migration or re-import is needed. To pause polling, use the [current stop controls](EMAIL_ALERTS.md#withdraw-consent-or-stop-polling); the old settings cannot be restored as an activation method on this build.
