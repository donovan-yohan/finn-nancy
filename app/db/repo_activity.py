"""Read-only Activity over existing evidence; review writes append annotations only."""
from __future__ import annotations

import calendar
import hashlib
import json
import re
import sqlite3
from collections import defaultdict
from datetime import date, timedelta

from ..reconcile.descriptor_affixes import classify as classify_descriptor
from ..reconcile.descriptor_normalization import NORMALIZATION_VERSION, DescriptorNormalizationError, normalize_descriptor_v2
from ..reconcile.merchant_resolution import _resolve_claim_kind
from . import migrate, repo_period_policy, views


_SOURCE_ORDER = {"ledger": 3, "statement": 2, "plaid": 1}
_ACTIONS = {
    "recognize": ("recognized", True), "unrecognize": ("recognized", False),
    "flag": ("flagged", True), "unflag": ("flagged", False),
    "wrong": ("wrong", True), "undo_wrong": ("wrong", False),
}
_PURCHASE = re.compile(r"^(?:POS(?: PURCHASE| DEBIT)?|POINT OF SALE(?: PURCHASE)?|(?:DEBIT CARD|CARD) PURCHASE|PURCHASE)\b[ :#*-]+", re.I)
_MOVEMENT = re.compile(r"\b(?:TRANSFER|E[ -]?TRANSFER|PAYMENT|AUTOPAY|ATM|CASH ADVANCE|WITHDRAWAL|REFUND|REVERSAL|CHARGEBACK|BALANCE FORWARD)\b", re.I)
_PLAID_PURCHASE_PRIMARY = frozenset({
    "ENTERTAINMENT", "FOOD_AND_DRINK", "GENERAL_MERCHANDISE", "HOME_IMPROVEMENT",
    "MEDICAL", "PERSONAL_CARE", "TRANSPORTATION", "TRAVEL",
})

_LEDGER = """
    SELECT t.id, t.posted_on, t.account_id, a.name account_name, a.currency,
        t.description, t.counterparty, t.amount_cents, t.flow_kind,
        fs.semantic_status, fs.semantic_reason, t.source_document_id, t.source,
        lifetime.incarnation, lifetime.revision fact_revision, t.recon_status, t.cleared_on,
        (SELECT group_concat(DISTINCT s.category_id) FROM transaction_splits s WHERE s.transaction_id=t.id) category_ids,
        (SELECT group_concat(c.name, ', ') FROM transaction_splits s JOIN categories c ON c.id=s.category_id
           WHERE s.transaction_id=t.id) categories,
        (SELECT -SUM(d.split_amount_cents) FROM v_split_detail d
         WHERE d.transaction_id=t.id AND d.category_kind='expense') report_cents,
        EXISTS(SELECT 1 FROM ingest_extractions x WHERE x.transaction_id=t.id
                  AND x.review_status='approved') receipt_approved
    FROM transactions t JOIN accounts a ON a.id=t.account_id
    JOIN v_transaction_flow_status fs ON fs.transaction_id=t.id
    JOIN activity_subject_incarnations lifetime ON lifetime.transaction_id=t.id
"""
# Extend lookup, not the public date cohort, across dates proven by real
# accepted evidence. Source aliases are signals, not independent contributors.
_LEDGER_WINDOW = """
    WHERE t.posted_on BETWEEN :start AND :end
       OR EXISTS (SELECT 1 FROM statement_lines line WHERE line.matched_transaction_id=t.id
           AND line.review_disposition='active' AND line.match_status IN ('matched','promoted')
           AND line.posted_on BETWEEN :start AND :end)
       OR EXISTS (SELECT 1 FROM v_bank_associations edge JOIN bank_observations observation
           ON observation.id=edge.observation_id WHERE edge.transaction_id=t.id
           AND observation.posted_on BETWEEN :start AND :end)
"""
_STATEMENT = """
    SELECT s.id, s.posted_on, s.account_id, a.name account_name, a.currency account_currency,
        s.currency, s.raw_description description, s.amount_cents, s.flow_kind, s.is_pending,
        lifetime.incarnation, lifetime.revision fact_revision, s.review_revision, s.review_disposition, s.match_status,
        s.matched_transaction_id, s.source_document_id, d.original_name, d.kind document_kind, d.sha256
    FROM statement_lines s LEFT JOIN accounts a ON a.id=s.account_id
    JOIN source_documents d ON d.id=s.source_document_id
    JOIN activity_subject_incarnations lifetime ON lifetime.statement_line_id=s.id
"""
_PLAID = """
    SELECT s.id, o.id observation_id, o.posted_on, b.account_id, a.name account_name,
        a.currency account_currency, a.is_active account_active, o.currency, o.amount_cents, o.merchant, o.description,
        o.kind, o.pending is_pending, o.suggestion_json, b.id binding_id, b.included, b.role,
        accepted.id association_id, accepted.observation_id accepted_observation_id,
        accepted.binding_id accepted_binding_id, accepted.transaction_id, lifetime.incarnation,
        (SELECT MAX(edge.id) FROM bank_associations edge WHERE edge.subject_id=s.id) association_epoch,
        (SELECT MAX(revoked.id) FROM bank_associations edge JOIN bank_revocations revoked ON revoked.association_id=edge.id
         WHERE edge.subject_id=s.id) revocation_epoch,
        EXISTS(SELECT 1 FROM bank_exclusions x WHERE x.subject_id=s.id AND x.observation_id=o.id) excluded
    FROM bank_subjects s JOIN bank_observations o ON o.id=s.observation_id
    JOIN activity_subject_incarnations lifetime ON lifetime.bank_subject_id=s.id
    LEFT JOIN bank_accounts ba ON ba.connection_id=s.connection_id AND ba.provider_account_id=o.provider_account_id
    LEFT JOIN v_bank_bindings b ON b.bank_account_id=ba.id
    LEFT JOIN accounts a ON a.id=b.account_id
    LEFT JOIN v_bank_associations accepted ON accepted.subject_id=s.id
"""


class ReviewConflict(ValueError):
    """The displayed evidence or review already changed."""


def month_bounds(month: str) -> tuple[str, str]:
    if not isinstance(month, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}", month):
        raise ValueError("Month must be YYYY-MM.")
    try:
        start = date.fromisoformat(f"{month}-01")
    except ValueError:
        raise ValueError("Month must be YYYY-MM.") from None
    return start.isoformat(), f"{month}-{calendar.monthrange(start.year, start.month)[1]:02d}"


def check_scope(mode: str, contributors: str, triage: str) -> None:
    if mode not in {"all", "confirmed"} or contributors not in {"", "1"} or triage not in {"", "flagged", "wrong"}:
        raise ValueError("Invalid Activity selection.")


def parse_cursor(cursor: str) -> tuple[str, int, int] | None:
    match = re.fullmatch(r"([0-9]{4}-[0-9]{2}-[0-9]{2}):(?:(statement|plaid):)?([1-9][0-9]{0,18})", cursor)
    if not match or int(match[3]) >= 2**63:
        return None
    return match[1], _SOURCE_ORDER[match[2] or "ledger"], int(match[3])


def _cutoff(value: str, days: int) -> str:
    if not value:
        return ""
    try:
        return (date.fromisoformat(value) + timedelta(days=days)).isoformat()
    except (ValueError, OverflowError):
        return value


def _dated(conn, sql, column, lower, upper):
    conditions = []
    params = []
    for comparator, value in ((">=", lower), ("<=", upper)):
        if value:
            conditions.append(f"{column}{comparator}?")
            params.append(value)
    suffix = " WHERE " + " AND ".join(conditions) if conditions else ""
    return conn.execute(sql + suffix, params)


def months(conn) -> list[str]:
    return [row[0] for row in conn.execute("""
        SELECT substr(posted_on,1,7) month FROM transactions
        UNION SELECT substr(posted_on,1,7) FROM statement_lines
        UNION SELECT period_month FROM account_statement_expectations WHERE lifecycle_state='reconciled'
        UNION SELECT substr(o.posted_on,1,7) FROM bank_subjects s
          JOIN bank_observations o ON o.id=s.observation_id WHERE o.kind<>'removed'
        ORDER BY month DESC
    """) if row[0]]


def _fingerprint(*parts) -> str:
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def _tokens(value: str) -> str:
    try:
        return normalize_descriptor_v2(value).value
    except DescriptorNormalizationError:
        return ""


def _review_states(conn, start, end):
    return {(row["activity_id"], row["revision"]): dict(row) for row in _dated(conn, """
        SELECT id, activity_id, incarnation, revision, month, recognized, flagged, wrong, action, created_at
        FROM activity_review_events e
        JOIN (SELECT activity_id aid, revision rev, MAX(id) last_id FROM activity_review_events
               GROUP BY activity_id, revision) latest ON latest.last_id=e.id
    """, "e.month", start[:7], end[:7])}


def _base(row, source, revision, states):
    identity = f"{source}:{row['id']}"
    state = states.get((identity, revision), {})
    return {**row, "activity_id": identity, "source_kind": source, "revision": revision,
            "review_event_id": state.get("id", 0), "recognized": bool(state.get("recognized")),
            "flagged": bool(state.get("flagged")), "wrong": bool(state.get("wrong")),
            "confirmed": False, "source_chips": [{"ledger": "Ledger", "statement": "Statement", "plaid": "Plaid"}[source]],
            "source_refs": [], "source_incarnations": {identity: row["incarnation"]}, "overlap_aliases": [],
            "contribution_cents": None, "contribution_reason": "", "suggestions": []}


def _claims(conn):
    household = migrate.read_database_identity(conn)
    grouped = defaultdict(list)
    for source in conn.execute("""
        SELECT * FROM v_current_merchant_resolution_claims
        WHERE household_scope=? AND pattern_kind='exact_tokens' AND normalization_version=?
          AND provider_identity_hash='' AND region='' AND event_kind IN ('accepted','corrected','rejected')
    """, (household, NORMALIZATION_VERSION)):
        row = dict(source)
        grouped[(row["pattern_fingerprint"], row["claim_kind"])].append(row)
    return grouped


def _knowledge(claims, descriptor, account_id, processor):
    try:
        fingerprint = normalize_descriptor_v2(descriptor).fingerprint
    except DescriptorNormalizationError:
        return None, None

    def resolve(kind):
        applicable = [row for row in claims.get((fingerprint, kind), ())
                      if row["account_id"] in (None, account_id) and row["processor_family"] in ("", processor)]
        return _resolve_claim_kind(applicable, claim_kind=kind) if applicable else None

    return resolve("canonical_merchant"), resolve("expense_category")


def _staged_spending(row, *, home_currency, claims, movement_text, merchant_text, signal, require_confirmed=False):
    """Return a provisional indication, not an accounting flow assertion."""
    if row["is_pending"]:
        return "pending"
    if not row["account_id"] or not row.get("included", True) or not row.get("account_active", True):
        return "unmapped_account"
    if row["currency"] != home_currency or row["account_currency"] != home_currency:
        return "unsupported_currency"
    if row.get("excluded") or row.get("review_disposition", "active") != "active" or row.get("match_status") == "ignored":
        return "excluded_source"
    if row.get("role") == "secondary":
        return "secondary_source"
    if row["source_kind"] == "plaid" and row["association_id"]:
        return "changed_linked_source"
    if row["amount_cents"] >= 0 or row["flow_kind"] not in {"unknown", "purchase", "fee"}:
        return "not_spending"
    if row["source_kind"] == "statement" and row["flow_kind"] in {"purchase", "fee"}:
        return "statement_flow"
    if _MOVEMENT.search(movement_text[:512]) or not merchant_text or not _tokens(merchant_text):
        return "unresolved_flow"
    affixes = classify_descriptor(merchant_text)
    if not affixes.is_merchant:
        return "unresolved_flow"
    merchant, category = _knowledge(claims, merchant_text, row["account_id"], affixes.processor)
    if (category and category.status == "resolved" and (not merchant or merchant.status != "abstained")):
        row["suggestions"].append({"kind": "category", "category_id": category.target_id,
                                   "label": category.target_name, "claim_ids": category.claim_ids,
                                   "reason": "Confirmed household category evidence"})
    if signal == "explicit" and not require_confirmed:
        return "purchase_marker"
    if signal in {"explicit", "ordinary"} and any(item and item.status == "resolved" for item in (merchant, category)) and not any(
            item and item.status == "abstained" for item in (merchant, category)):
        return "household_purchase"
    return "unresolved_flow"


def _primary(raw):
    try:
        category = json.loads(raw)
    except (ValueError, TypeError):
        return ""
    value = category.get("primary") if isinstance(category, dict) else None
    return value if isinstance(value, str) else ""


def _match_names(*values) -> set[str]:
    exact = set()
    for value in values:
        if not value or _MOVEMENT.search(value[:512]):
            continue
        cleaned = _PURCHASE.sub("", value, count=1)
        affixes = classify_descriptor(cleaned)
        name = _tokens(affixes.merchant_text)
        if affixes.is_merchant and name and any(char.isalpha() for char in name):
            exact.add(name)
    return exact


def _independent_merchant(value: str | None, descriptor: str) -> str:
    merchant = " ".join((value or "").split())
    return merchant if merchant.casefold() != " ".join(descriptor.split()).casefold() else ""


def _read_sources(conn, start, end, home_currency, states):
    ledger = {}
    window = {"start": start or "0001-01-01", "end": end or "9999-12-31"}
    for row in conn.execute(_LEDGER + _LEDGER_WINDOW, window):
        record = _base(dict(row), "ledger", _fingerprint("ledger:v1", *(row[key] for key in (
            "incarnation", "fact_revision", "account_id", "currency", "posted_on", "description", "counterparty",
            "amount_cents", "flow_kind", "source_document_id",
        ))), states)
        if row["currency"] != home_currency:
            reason = "unsupported_currency"
        elif row["report_cents"] is None or row["report_cents"] == 0:
            reason = "unresolved_flow" if row["semantic_status"] != "complete" else "not_spending"
        else:
            reason = "ledger_report"
            record["contribution_cents"] = row["report_cents"]
        record["contribution_reason"] = reason
        record["confirmed"] = bool(row["receipt_approved"] or (row["recon_status"] == "cleared" and row["cleared_on"]))
        record["category_ids"] = {int(x) for x in (row["category_ids"] or "").split(",") if x}
        record["source_refs"].append({"kind": "ledger", "id": row["id"], "href": f"/txn/{row['id']}/edit"})
        record["names"] = _match_names(row["description"], row["counterparty"])
        if row["source"] == "bank_feed":
            # Booking stores the bank descriptor in the ledger. Activity links
            # to its existing private record instead of newly republishing it.
            merchant = _independent_merchant(row["counterparty"], row["description"])
            record["description"] = merchant[:160].rstrip() or "Plaid transaction"
            record["counterparty"] = ""
        ledger[row["id"]] = record

    _attach_accepted_links(conn, ledger, window)
    staged = []
    claims = _claims(conn)
    for row in _dated(conn, _STATEMENT, "s.posted_on", start, end):
        identity = row["matched_transaction_id"]
        linked = identity is not None and row["review_disposition"] == "active" and row["match_status"] in {"matched", "promoted"}
        ref = {"kind": "statement", "id": row["id"], "href": f"/review/statement/{row['source_document_id']}",
               "original_href": views.original_href(row["source_document_id"], row["sha256"])}
        record = _base(dict(row), "statement", _fingerprint("statement:v1", *(row[key] for key in (
            "incarnation", "fact_revision", "account_id", "account_currency", "currency", "posted_on", "description", "amount_cents",
            "flow_kind", "is_pending", "review_revision", "review_disposition", "match_status", "matched_transaction_id",
        ))), states)
        if linked:
            continue
        description = _PURCHASE.sub("", row["description"], count=1)
        record["names"] = _match_names(row["description"])
        reason = _staged_spending(record, home_currency=home_currency, claims=claims, movement_text=row["description"],
                                  merchant_text=description, signal="explicit" if description != row["description"] else "ordinary")
        _finish_staged(record, ref, reason)
        staged.append(record)

    for row in _dated(conn, _PLAID, "o.posted_on", start, end):
        if row["kind"] == "removed" or row["amount_cents"] is None or not row["posted_on"]:
            continue
        identity = row["transaction_id"]
        ref = {"kind": "plaid", "id": row["id"], "href": f"/bank-feed/{row['id']}"}
        if (identity is not None and row["observation_id"] == row["accepted_observation_id"]
                and row["binding_id"] == row["accepted_binding_id"]):
            continue
        raw = row["description"]
        separate_merchant = _independent_merchant(row["merchant"], raw)
        display = separate_merchant[:160].rstrip()
        record = _base({**dict(row), "description": display or "Plaid transaction", "flow_kind": "unknown"}, "plaid",
                       _fingerprint("plaid:v2", row["incarnation"], row["observation_id"], row["binding_id"],
                                    row["association_epoch"], row["revocation_epoch"], row["excluded"]), states)
        ordinary = _primary(row["suggestion_json"]) in _PLAID_PURCHASE_PRIMARY
        signal = "explicit" if _PURCHASE.match(raw) else ("ordinary" if ordinary else "")
        # A private descriptor without an independent merchant must resolve to
        # confirmed local knowledge; it is never republished in Activity.
        knowledge_text = separate_merchant or _PURCHASE.sub("", raw, count=1)
        reason = _staged_spending(record, home_currency=home_currency, claims=claims, movement_text=raw,
                                  merchant_text=knowledge_text, signal=signal, require_confirmed=not separate_merchant)
        # Reuse exactly the basis that admitted the row as spending. A private
        # unconfirmed descriptor (including migration 049 evidence) is not a key.
        record["names"] = _match_names(knowledge_text if reason == "household_purchase" else separate_merchant)
        _finish_staged(record, ref, reason)
        staged.append(record)
    return list(ledger.values()) + staged


def _attach_accepted_links(conn, ledger, window):
    if not ledger:
        return
    statements = conn.execute("""
        SELECT t.id transaction_id, s.id, s.source_document_id, lifetime.incarnation,
               s.posted_on, s.account_id, s.amount_cents, s.currency, s.raw_description, s.is_pending
        FROM transactions t JOIN statement_lines s ON s.matched_transaction_id=t.id
          AND s.review_disposition='active' AND s.match_status IN ('matched','promoted')
        JOIN activity_subject_incarnations lifetime ON lifetime.statement_line_id=s.id
    """ + _LEDGER_WINDOW, window)
    for link in statements:
        row = ledger[link["transaction_id"]]
        row["source_chips"].append("Statement")
        row["source_refs"].append({"kind": "statement", "id": link["id"],
            "href": f"/review/statement/{link['source_document_id']}"})
        row["source_incarnations"][f"statement:{link['id']}"] = link["incarnation"]
        row["confirmed"] = True
        if not link["is_pending"]:
            _add_overlap_alias(row, link, "statement", link["raw_description"])
    plaid = conn.execute("""
        SELECT t.id transaction_id, s.id, lifetime.incarnation, (s.observation_id<>edge.observation_id
               OR current_binding.id IS NOT edge.binding_id) changed,
               observation.posted_on, observation.currency, observation.amount_cents,
               accepted_binding.account_id, observation.merchant, observation.description
        FROM transactions t JOIN v_bank_associations edge ON edge.transaction_id=t.id
        JOIN bank_subjects s ON s.id=edge.subject_id
        JOIN activity_subject_incarnations lifetime ON lifetime.bank_subject_id=s.id
        JOIN bank_bindings accepted_binding ON accepted_binding.id=edge.binding_id
        JOIN bank_observations observation ON observation.id=edge.observation_id
        LEFT JOIN v_bank_bindings current_binding ON current_binding.bank_account_id=accepted_binding.bank_account_id
    """ + _LEDGER_WINDOW, window)
    for link in plaid:
        row = ledger[link["transaction_id"]]
        if "Plaid" not in row["source_chips"]:
            row["source_chips"].append("Plaid")
        row["source_refs"].append({"kind": "plaid", "id": link["id"], "href": f"/bank-feed/{link['id']}",
                                  "changed": bool(link["changed"])})
        row["source_incarnations"][f"plaid:{link['id']}"] = link["incarnation"]
        row["confirmed"] = True
        _add_overlap_alias(row, link, "plaid", link["merchant"] or link["description"])


def _add_overlap_alias(row, link, source, name):
    if all(row[key] == link[key] for key in ("account_id", "amount_cents", "currency")):
        names = _match_names(name)
        if names:
            row["overlap_aliases"].append((source, link["posted_on"], names))

def _finish_staged(record, ref, reason):
    record["categories"] = ""
    record["category_ids"] = set()
    record["semantic_status"] = "unknown" if reason in {"unresolved_flow", "unmapped_account"} else "complete"
    record["source_refs"].append(ref)
    record["contribution_reason"] = reason
    if reason in {"statement_flow", "purchase_marker", "household_purchase"}:
        record["contribution_cents"] = -record["amount_cents"]


# A candidate bucket represents zero, one ID, or at least two distinct IDs.
# Combining summaries is exact for uniqueness, even when the same row matches
# multiple merchant/date paths. Never enumerate a cross product of tied rows.
_MANY = object()


def _union_candidate(one, other):
    if one is None:
        return other
    if other is None or one == other:
        return one
    return _MANY


def _overlap(rows, home_currency, *, start="", end=""):
    """Conservatively hold unlinked evidence, without pretending it is merged."""
    blocks = defaultdict(list)
    days = {}
    for row in rows:
        if (row["account_id"] is not None and row["currency"] == home_currency
                and row.get("account_currency", home_currency) == home_currency
                and not row.get("is_pending") and row.get("included", True) and not row.get("excluded")
                and row.get("role") != "secondary" and row.get("account_active", True)
                and row.get("review_disposition", "active") == "active" and row.get("match_status") != "ignored"
                and row["amount_cents"] != 0):
            blocks[row["account_id"], row["amount_cents"]].append(row)

    def nearby(when):
        if when not in days:
            days[when] = tuple(_cutoff(when, shift) for shift in range(-3, 4))
        return days[when]

    for block in blocks.values():
        kinds = {row["source_kind"] for row in block}
        if len(kinds) == 1:
            continue
        subjects = {row["activity_id"]: row for row in block}
        by_date, by_name, aliases = {}, {}, {}

        def record(index, key, subject):
            index[key] = _union_candidate(index.get(key), subject)

        for subject, row in subjects.items():
            kind, when = row["source_kind"], row["posted_on"]
            record(by_date, (kind, when), subject)
            for name in row["names"]:
                record(by_name, (kind, when, name), subject)
            for alias_kind, alias_date, names in row["overlap_aliases"]:
                for name in names:
                    record(aliases, (alias_kind, alias_date, name), subject)

        def named(index, kind, when, names, current=None):
            for day in nearby(when):
                for name in names:
                    current = _union_candidate(current, index.get((kind, day, name)))
                    if current is _MANY:
                        return current
            return current

        def direct(row, kind):
            return named(by_name, kind, row["posted_on"], row["names"], by_date.get((kind, row["posted_on"])))

        def canonical_peer(row):
            candidate = direct(row, "ledger")
            for source in ("plaid", "statement"):
                if source != row["source_kind"] and candidate is not _MANY:
                    candidate = named(aliases, source, row["posted_on"], row["names"], candidate)
            return candidate

        def sole_incoming(canonical):
            # A ledger alias can be farther from the displayed month than the
            # direct duplicate window. Do not suggest an exact match unless
            # every date that could supply a competing claim was actually read.
            for when in (canonical["posted_on"], *(when for _, when, _ in canonical["overlap_aliases"])):
                extent = nearby(when)
                if (start and extent[0] < start) or (end and extent[-1] > end):
                    return None
            possible = None
            for kind in kinds - {"ledger"}:
                possible = _union_candidate(possible, direct(canonical, kind))
                for source, when, names in canonical["overlap_aliases"]:
                    if source != kind and possible is not _MANY:
                        possible = named(by_name, kind, when, names, possible)
                if possible is _MANY:
                    return None
            return possible

        # A canonical row owns its report contribution. Multiple staged rows
        # never merge, and a preference needs reciprocal uniqueness.
        incoming = {}
        for subject, row in subjects.items():
            kind = row["source_kind"]
            if kind == "ledger":
                continue
            peer_kind = "statement" if kind == "plaid" else "plaid"
            staged = direct(row, peer_kind)
            canonical = canonical_peer(row)
            if canonical is not None:
                if staged is None and canonical is not _MANY:
                    peer = subjects[canonical]
                    if (row["posted_on"] == peer["posted_on"] and not row["names"].isdisjoint(peer["names"])
                            and not peer["wrong"] and row["contribution_reason"] != "changed_linked_source"):
                        if canonical not in incoming:
                            incoming[canonical] = sole_incoming(peer)
                        if incoming[canonical] == subject:
                            row["suggestions"].append({"kind": "match", "activity_id": peer["activity_id"],
                                "href": f"/txn/{peer['id']}/edit", "reason": "Exact account, date, amount and merchant"})
                _hold(row, "possible_ledger_copy")
                continue
            if staged is None:
                continue
            if staged is not _MANY:
                peer = subjects[staged]
                if (row["posted_on"] == peer["posted_on"] and not row["names"].isdisjoint(peer["names"])
                        and direct(peer, kind) == subject and canonical_peer(peer) is None):
                    statement = row if kind == "statement" else peer
                    if statement["contribution_cents"] is not None and not statement["wrong"]:
                        if row is statement:
                            continue
                        _hold(row, "possible_statement_copy")
                        continue
            _hold(row, "ambiguous_overlap")

def _hold(row, reason):
    # Preserve more specific intrinsic reasons (pending/currency/secondary/etc.)
    # for evidence that would not contribute even if it were wholly independent.
    if row["contribution_cents"] is not None or row["contribution_reason"] == "unresolved_flow":
        row["contribution_reason"] = reason
        row["contribution_cents"] = None


def _sort_key(row):
    return row["posted_on"], _SOURCE_ORDER[row["source_kind"]], row["id"]


def _cursor_for(row):
    middle = "" if row["source_kind"] == "ledger" else row["source_kind"] + ":"
    return f"{row['posted_on']}:{middle}{row['id']}"


def _public(row):
    allowed = ("activity_id", "source_kind", "revision", "review_event_id", "recognized", "flagged", "wrong",
               "confirmed", "source_chips", "source_refs", "contribution_cents", "contribution_reason", "suggestions",
               "description", "posted_on", "account_id", "account_name", "amount_cents", "currency", "flow_kind",
               "id", "counterparty", "categories", "semantic_status", "semantic_reason", "can_review")
    return {key: row[key] for key in allowed if key in row}


def query(conn, *, home_currency, month=None, mode="all", contributors="", triage="", q="", account_id="",
          category_id="", date_from="", date_to="", flow_kind="", semantic_review=False,
          cursor="", limit=views.ACTIVITY_PAGE_SIZE, include_follow_up=False, history_before=None,
          focus_activity_id=None):
    check_scope(mode, contributors, triage)
    if month is not None:
        month_from, month_to = month_bounds(month)
        date_from = max(date_from, month_from)
        date_to = min(date_to, month_to) if date_to else month_to
    # Include the neighbor of a possible duplicate; its presence can defeat uniqueness.
    lo, hi = _cutoff(date_from, -6), _cutoff(date_to, 6)
    states = _review_states(conn, lo, hi)
    rows = _read_sources(conn, lo, hi, home_currency, states)
    _overlap(rows, home_currency, start=lo, end=hi)
    current = {(row["activity_id"], row["revision"]) for row in rows} if include_follow_up else set()
    related = {}
    if include_follow_up:
        for row in rows:
            for key in row["source_incarnations"].items():
                # Prefer the exact current subject over a related ledger row.
                if key not in related or key[0] == row["activity_id"]:
                    related[key] = row
    locked = repo_period_policy.locked_months(conn)
    account, category = views._int_or_none(account_id), views._int_or_none(category_id)
    term = q.strip().casefold()
    filters = []
    for row in rows:
        when = row["posted_on"]
        if focus_activity_id is not None and row["activity_id"] != focus_activity_id:
            continue
        if date_from and when < date_from or date_to and when > date_to:
            continue
        if account is not None and account != row["account_id"]:
            continue
        if category is not None and category not in row["category_ids"]:
            continue
        if flow_kind and row["flow_kind"] != flow_kind:
            continue
        if semantic_review and row["semantic_status"] == "complete":
            continue
        if term and not any(term in value.casefold() for value in (row["description"], row.get("counterparty", ""))):
            continue
        if row["recognized"] and row["contribution_cents"] is not None:
            row["confirmed"] = True
        if row["wrong"]:
            row["contribution_cents"] = None
            row["contribution_reason"] = "marked_wrong"
        row["can_review"] = when[:7] not in locked
        filters.append(row)
    relevant = [row for row in filters if not triage or row[triage]]
    if mode == "confirmed":
        relevant = [row for row in relevant if row["confirmed"]]
    total = sum(row["contribution_cents"] for row in relevant if row["contribution_cents"] is not None)
    contributor_count = sum(row["contribution_cents"] is not None for row in relevant)
    if contributors:
        relevant = [row for row in relevant if row["contribution_cents"] is not None]
    if key := parse_cursor(cursor):
        relevant = [row for row in relevant if _sort_key(row) < key]
    relevant.sort(key=_sort_key, reverse=True)
    public = [_public(row) for row in relevant[:limit]]
    next_cursor = _cursor_for(relevant[limit - 1]) if len(relevant) > limit else ""
    follow_up = []
    if include_follow_up and triage:
        for key, state in states.items():
            if (key in current or not state[triage] or month is not None and state["month"] != month
                    or history_before and state["id"] >= history_before):
                continue
            row = related.get((state["activity_id"], state["incarnation"]))
            follow_up.append({**{k: v for k, v in state.items() if k != "incarnation"},
                              "current_activity_id": row["activity_id"] if row else None,
                              "source_refs": row["source_refs"] if row else []})
    follow_up.sort(key=lambda item: item["id"], reverse=True)
    history_next = follow_up[limit - 1]["id"] if len(follow_up) > limit else None
    return {"rows": public, "spending_cents": total, "contributor_count": contributor_count,
            "next_cursor": next_cursor, "currency": home_currency, "month": month, "mode": mode,
            "prior_revision_follow_up": follow_up[:limit], "prior_revision_next_cursor": history_next}


def _receipt(event):
    return {"activity_id": event["activity_id"], "revision": event["revision"], "month": event["month"],
            "review_event_id": event["id"], "recognized": bool(event["recognized"]),
            "flagged": bool(event["flagged"]), "wrong": bool(event["wrong"])}


def review(conn, *, activity_id, revision, month, expected_event_id, action, operation_key, actor, home_currency):
    month_bounds(month)
    if (not re.fullmatch(r"(?:ledger|statement|plaid):[1-9][0-9]{0,18}", activity_id)
            or not re.fullmatch(r"[0-9a-f]{64}", revision) or action not in _ACTIONS
            or not re.fullmatch(r"[A-Za-z0-9:_.-]{1,160}", operation_key)
            or not 0 <= expected_event_id < 2**63):
        raise ValueError("Invalid Activity review request.")
    previous = conn.execute("SELECT * FROM activity_review_events WHERE operation_key=?", (operation_key,)).fetchone()
    if previous is not None:
        if tuple(previous[k] for k in ("activity_id", "revision", "month", "expected_event_id", "action", "actor")) != (
                activity_id, revision, month, expected_event_id, action, actor):
            raise ReviewConflict("This review request was already used for a different action.")
        return _receipt(previous)
    repo_period_policy.guard_months(conn, [month])
    start, end = month_bounds(month)
    states = _review_states(conn, start, end)
    row = next((r for r in _read_sources(conn, start, end, home_currency, states) if r["activity_id"] == activity_id), None)
    if (row is None or row["posted_on"][:7] != month or row["revision"] != revision
            or row["review_event_id"] != expected_event_id):
        raise ReviewConflict("Activity changed. Reload and try again.")
    field, value = _ACTIONS[action]
    if row[field] == value:
        raise ReviewConflict("This review signal is already set. Reload Activity.")
    row[field] = value
    event = conn.execute("""
        INSERT INTO activity_review_events(activity_id,incarnation,revision,month,expected_event_id,action,
            recognized,flagged,wrong,actor,operation_key) VALUES (?,?,?,?,?,?,?,?,?,?,?)
        RETURNING *
    """, (activity_id, row["incarnation"], revision, month, expected_event_id, action, row["recognized"], row["flagged"],
          row["wrong"], actor, operation_key)).fetchone()
    return _receipt(event)
