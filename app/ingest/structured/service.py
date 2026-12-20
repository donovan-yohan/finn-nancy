"""Preview and atomically confirm deterministic structured statement imports."""
from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import sqlite3
import unicodedata
from collections import Counter
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from ...accounting.contract import currency_review_reason
from ...config import get_settings
from ...db import (
    engine,
    migrate,
    repo_close,
    repo_documents,
    repo_statement_expectations,
    repo_statement_reviews,
    repo_statements,
    repo_structured_imports,
)
from ..normalize import row_hash
from ..schemas import ExtractedStatement, StatementRow
from ..storage import _sniff, blob_abspath, capture
from .csv_adapter import parse_mapped_csv
from .ofx_adapter import parse_ofx
from .types import (
    AdapterLimits,
    ImportDiagnostic,
    ImportMetadata,
    MappedCsvV1,
    ParsedStatement,
    ParsedStatementRow,
    StructuredImportError,
)


@dataclass(frozen=True)
class PreviewResult:
    imported: sqlite3.Row
    parsed: ParsedStatement | None


@dataclass(frozen=True)
class _RowIdentity:
    row: ParsedStatementRow
    occurrence_ordinal: int
    weak_key_hash: str
    coarse_key_hash: str
    legacy_row_hash: str
    fitid_hash: str
    overlap_state: str
    supersedes_import_row_id: int | None = None
    supersedes_statement_line_id: int | None = None


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"), sort_keys=True)


def _sha256(domain: str, *parts: object) -> str:
    encoded = "\0".join((domain, *(str(part) for part in parts))).encode()
    return hashlib.sha256(encoded).hexdigest()


def _normalized_identity_token(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value or "").casefold()
    return "".join(character for character in normalized if character.isalnum())


def _provider_identity_hash(
    database_identity: str | None, parsed: ParsedStatement
) -> str:
    provider_id = _normalized_identity_token(parsed.provider_id)
    account_token = _normalized_identity_token(parsed.provider_account_token)
    if not database_identity or not provider_id or not account_token:
        return ""
    return _sha256(
        "structured-provider-account-db-v1",
        database_identity,
        provider_id,
        account_token,
    )


def _adapter_identity(raw: bytes, adapter_kind: str) -> tuple[str, str]:
    if adapter_kind == "mapped_csv":
        return "mapped_csv", "mapped-csv/v1"
    if adapter_kind != "ofx":
        raise ValueError("structured adapter must be mapped_csv or ofx")
    prefix = raw[:4096].upper()
    if b"OFXHEADER:200" in prefix or raw.lstrip().startswith(b"<?xml"):
        return "ofx_xml", "ofx-xml/v1"
    return "ofx_sgml", "ofx-sgml/v1"


def _parse(
    raw: bytes,
    *,
    adapter_kind: str,
    mapping: MappedCsvV1 | None,
    home_currency: str,
    limits: AdapterLimits,
) -> ParsedStatement:
    if adapter_kind == "mapped_csv":
        if mapping is None:
            raise ValueError("mapped CSV imports require an explicit mapping")
        return parse_mapped_csv(
            raw,
            mapping,
            home_currency=home_currency,
            limits=limits,
        )
    if adapter_kind == "ofx":
        if mapping is not None:
            raise ValueError("OFX imports do not accept a CSV mapping")
        return parse_ofx(raw, home_currency=home_currency, limits=limits)
    raise ValueError("structured adapter must be mapped_csv or ofx")


def _with_metadata(
    parsed: ParsedStatement, metadata: ImportMetadata | None
) -> ParsedStatement:
    if metadata is None:
        metadata = ImportMetadata()
    values: dict[str, Any] = {}
    manual_fields: list[str] = []
    reasons = list(parsed.review_reasons)
    for field_name in (
        "period_start_on",
        "period_end_on",
        "statement_issued_on",
        "opening_balance_cents",
        "closing_balance_cents",
    ):
        adapter_value = getattr(parsed, field_name)
        manual_value = getattr(metadata, field_name)
        manual_present = manual_value not in (None, "")
        if not manual_present:
            values[field_name] = adapter_value
            continue
        if adapter_value in (None, ""):
            values[field_name] = manual_value
            manual_fields.append(field_name)
            continue
        if (
            parsed.adapter_id == "mapped_csv"
            and field_name in {"period_start_on", "period_end_on"}
        ):
            values[field_name] = manual_value
            manual_fields.append(field_name)
            continue
        values[field_name] = adapter_value
        if manual_value != adapter_value:
            reasons.append(f"metadata_{field_name}_conflict")
    resolved = replace(
        parsed,
        **values,
        manual_fields=tuple(manual_fields),
        review_reasons=tuple(dict.fromkeys(reasons)),
    )
    if resolved.period_start_on and resolved.period_end_on:
        if any(
            row.posted_on < resolved.period_start_on
            or row.posted_on > resolved.period_end_on
            for row in resolved.rows
        ):
            resolved = replace(
                resolved,
                review_reasons=tuple(
                    dict.fromkeys(
                        (*resolved.review_reasons, "transaction_outside_period")
                    )
                ),
            )
    return resolved


def _account_review_reasons(
    account: sqlite3.Row, parsed: ParsedStatement, home_currency: str
) -> tuple[str, ...]:
    reasons = list(parsed.review_reasons)
    account_currency = str(account["currency"] or "").strip().upper()
    account_reason = currency_review_reason(account_currency, home_currency)
    if account_reason is not None:
        reasons.append(f"account_{account_reason}")
    if parsed.currency and account_currency and parsed.currency != account_currency:
        reasons.append("account_currency_mismatch")
    account_ref = re.sub(r"[^A-Za-z0-9]", "", str(account["external_ref"] or ""))
    if (
        parsed.account_last4
        and len(account_ref) >= 4
        and account_ref[-4:].casefold() != parsed.account_last4.casefold()
    ):
        reasons.append("account_identity_mismatch")
    return tuple(dict.fromkeys(reasons))


def _check_source(
    raw: bytes, original_name: str, declared_mime: str | None, limits: AdapterLimits,
) -> None:
    if len(raw) > limits.max_bytes:
        raise StructuredImportError(
            [ImportDiagnostic("file_too_large", "The import exceeds the size limit.")]
        )
    # A jobless capture would own the digest even on a later Upload.
    if (
        (declared_mime or "").partition(";")[0].strip().lower() == "application/pdf"
        or original_name.rstrip().lower().endswith(".pdf")
        or re.match(rb"(?:\xef\xbb\xbf)?[\s\x00]*%PDF-", raw)
        or _sniff(raw, original_name, declared_mime)[1] == "application/pdf"
    ):
        raise ValueError("PDF statements require Upload")


def _has_pdf_header(raw: bytes, mapping: MappedCsvV1 | None, error: StructuredImportError) -> bool:
    if b"%PDF-" not in raw:
        return False
    header = re.compile(r"%PDF-[0-9]\.[0-9][ \t\x00\f]*(?:\r\n?|\n)?\Z")
    if mapping is None or not any(item.row_number is not None for item in error.diagnostics):
        return any(header.search(line) for line in io.StringIO(raw.decode("latin1"), newline=""))

    # Numbered diagnostics come from decoded CSV rows. A reference may end
    # the last field or occupy a whole physical line inside a quoted field.
    text = raw.decode("utf-8-sig")
    stream = io.StringIO(text, newline="")
    reader = csv.reader(stream, delimiter=mapping.delimiter, strict=True)
    while True:
        start = stream.tell()
        try:
            row = next(reader)
        except StopIteration:
            return False
        except csv.Error:
            # An unfinished quote cannot hide a PDF. Only this record lost
            # its boundaries; other complete records still own their fields.
            broken = text[start:stream.tell()]
            if any(header.search(line) for line in io.StringIO(broken, newline="")):
                return True
            continue
        # Tabs can be both the delimiter and indentation before a PDF header.
        marker = header.search(text, start, stream.tell())
        if marker and (len(row) == 1 or not text[start:marker.start()].strip()):
            return True


def _prepare_preview(
    conn: sqlite3.Connection, *, raw: bytes, account: sqlite3.Row,
    database_identity: str | None, adapter_kind: str, mapping: MappedCsvV1 | None,
    metadata: ImportMetadata | None, limits: AdapterLimits,
) -> tuple[ParsedStatement | None, repo_structured_imports.PreviewFields]:
    settings = get_settings()
    account_id = int(account["id"])
    parsed: ParsedStatement | None = None
    provider_identity_hash = ""
    diagnostics: list[dict[str, Any]] = []
    reasons: tuple[str, ...] = ()
    try:
        parsed = _with_metadata(
            _parse(
                raw,
                adapter_kind=adapter_kind,
                mapping=mapping,
                home_currency=settings.home_currency,
                limits=limits,
            ),
            metadata,
        )
        adapter_id = parsed.adapter_id
        adapter_version = parsed.adapter_version
        reasons = _account_review_reasons(account, parsed, settings.home_currency)
        provider_identity_hash = _provider_identity_hash(
            database_identity, parsed
        )
        if parsed.provider_account_token and not provider_identity_hash:
            reasons = tuple(
                dict.fromkeys((*reasons, "provider_identity_unavailable"))
            )
        if provider_identity_hash:
            binding = conn.execute(
                """SELECT account_id
                   FROM structured_provider_account_bindings
                   WHERE provider_identity_hash=?""",
                (provider_identity_hash,),
            ).fetchone()
            if (
                binding is not None
                and int(binding["account_id"]) != int(account_id)
            ):
                reasons = tuple(
                    dict.fromkeys(
                        (*reasons, "provider_account_binding_conflict")
                    )
                )
    except StructuredImportError as exc:
        if _has_pdf_header(raw, mapping, exc):
            raise ValueError("PDF statements require Upload") from exc
        adapter_id, adapter_version = _adapter_identity(raw, adapter_kind)
        diagnostics = [item.as_dict() for item in exc.diagnostics]
        reasons = tuple(item.code for item in exc.diagnostics)

    return parsed, repo_structured_imports.PreviewFields(
        account_id=int(account_id),
        adapter_id=adapter_id,
        adapter_version=adapter_version,
        mapping_version=mapping.version if mapping is not None else "",
        mapping=mapping.as_dict() if mapping is not None else {},
        provider_identity_hash=provider_identity_hash,
        account_last4=parsed.account_last4 if parsed is not None else "",
        period_start_on=parsed.period_start_on if parsed is not None else "",
        period_end_on=parsed.period_end_on if parsed is not None else "",
        statement_issued_on=(
            parsed.statement_issued_on if parsed is not None else ""
        ),
        currency=parsed.currency if parsed is not None else "",
        opening_balance_cents=(
            parsed.opening_balance_cents if parsed is not None else None
        ),
        closing_balance_cents=(
            parsed.closing_balance_cents if parsed is not None else None
        ),
        manual_fields=parsed.manual_fields if parsed is not None else (),
        row_count=len(parsed.rows) if parsed is not None else 0,
        review_reasons=reasons,
        diagnostics=diagnostics,
    )


def preview_import(
    *,
    raw: bytes,
    original_name: str,
    declared_mime: str | None,
    account_id: int,
    adapter_kind: str,
    mapping: MappedCsvV1 | None = None,
    metadata: ImportMetadata | None = None,
    actor: str = "web:structured-import",
    limits: AdapterLimits | None = None,
) -> PreviewResult:
    settings = get_settings()
    limits = limits or AdapterLimits()
    _adapter_identity(raw, adapter_kind)  # Reject unsupported adapters before capture.
    _check_source(raw, original_name, declared_mime, limits)
    with engine.read_conn(settings.db_path) as conn:
        account = conn.execute(
            "SELECT * FROM accounts WHERE id=?", (int(account_id),)
        ).fetchone()
        database_identity = migrate.read_database_identity(conn)
    if account is None:
        raise ValueError("structured import account not found")

    with engine.read_conn(settings.db_path) as conn:
        parsed, configuration = _prepare_preview(
            conn, raw=raw, account=account, database_identity=database_identity,
            adapter_kind=adapter_kind, mapping=mapping, metadata=metadata, limits=limits,
        )
    captured = capture(
        raw=raw,
        original_name=original_name,
        channel="web",
        declared_mime=declared_mime,
        source_metadata={"source": "file", "intent": "statement"},
        enqueue_ingest=False,
        forced_kind="statement",
    )
    source_document_id = int(captured["source_document_id"])
    source_sha = str(captured["sha256"])
    needs_review = configuration["review_reasons"] or configuration["diagnostics"]
    with engine.write_tx(settings.db_path) as conn:
        imported = repo_structured_imports.create_preview(
            conn, source_document_id=source_document_id, source_sha256=source_sha,
            status="needs_review" if needs_review else "preview_ready",
            actor=actor, **configuration,
        )
        # create_preview also returns old attempts. Only a fresh capture needs
        # this transition; replay must not undo approval, matching or archival.
        document = repo_documents.get_document(conn, source_document_id)
        if document is not None and document["status"] == "staged":
            repo_documents.set_status(conn, source_document_id, "needs_review")
    return PreviewResult(imported=imported, parsed=parsed)


def recover_preview(
    *, sha256: str, account_id: int, adapter_kind: str, mapping: MappedCsvV1 | None,
    metadata: ImportMetadata,
) -> sqlite3.Row | None:
    """Find an equivalent preview, never a receipt for a specific upload."""
    limits = AdapterLimits()
    with engine.read_conn(get_settings().db_path) as conn:
        conn.execute("BEGIN")
        source = repo_structured_imports.preview_source(
            conn, sha256, account_id, mapping.as_dict() if mapping is not None else {},
        )
        if source is None:
            return None
        account = conn.execute("SELECT * FROM accounts WHERE id=?", (account_id,)).fetchone()
        if account is None:
            return None
        with blob_abspath(source["storage_ref"]).open("rb") as blob:
            raw = blob.read(limits.max_bytes + 1)
        if hashlib.sha256(raw).hexdigest() != sha256:
            raise ValueError("structured import original failed verification")
        _check_source(raw, source["original_name"], source["mime_type"], limits)
        parsed, configuration = _prepare_preview(
            conn, raw=raw, account=account, database_identity=migrate.read_database_identity(conn),
            adapter_kind=adapter_kind, mapping=mapping, metadata=metadata, limits=limits,
        )
        # Failed parses discard metadata. Conflicting OFX overrides retain a
        # reason but not the submitted value. Neither identifies those choices.
        if parsed is None or any(reason.startswith("metadata_") for reason in parsed.review_reasons):
            raise ValueError("unverifiable structured import metadata")
        return repo_structured_imports.equivalent_preview(conn, source["id"], sha256, configuration)


def _mapping_for_import(imported: sqlite3.Row) -> tuple[str, MappedCsvV1 | None]:
    if str(imported["adapter_id"]) == "mapped_csv":
        return "mapped_csv", MappedCsvV1.from_json(str(imported["mapping_json"]))
    return "ofx", None


def _reparse(imported: sqlite3.Row) -> ParsedStatement:
    settings = get_settings()
    with engine.read_conn(settings.db_path) as conn:
        document = repo_documents.get_document(
            conn, int(imported["source_document_id"])
        )
        account = conn.execute(
            "SELECT * FROM accounts WHERE id=?", (int(imported["account_id"]),)
        ).fetchone()
        database_identity = migrate.read_database_identity(conn)
    if document is None or account is None:
        raise ValueError("structured import evidence is missing")
    path = blob_abspath(str(document["storage_ref"]))
    raw = path.read_bytes()
    source_sha = hashlib.sha256(raw).hexdigest()
    if source_sha != str(imported["source_sha256"]):
        raise ValueError("structured import original failed SHA-256 verification")
    adapter_kind, mapping = _mapping_for_import(imported)
    parsed = _parse(
        raw,
        adapter_kind=adapter_kind,
        mapping=mapping,
        home_currency=settings.home_currency,
        limits=AdapterLimits(),
    )
    provider_hash = _provider_identity_hash(database_identity, parsed)
    if provider_hash != str(imported["provider_identity_hash"]):
        raise ValueError("structured import provider identity verification failed")
    try:
        manual_fields = tuple(
            str(value)
            for value in json.loads(str(imported["manual_fields_json"]))
            if isinstance(value, str)
        )
        preview_reasons = tuple(
            str(value)
            for value in json.loads(str(imported["review_reasons_json"]))
            if isinstance(value, str)
        )
    except (TypeError, ValueError) as exc:
        raise ValueError("structured import metadata is invalid") from exc
    parsed = replace(
        parsed,
        period_start_on=str(imported["period_start_on"] or parsed.period_start_on),
        period_end_on=str(imported["period_end_on"] or parsed.period_end_on),
        statement_issued_on=str(
            imported["statement_issued_on"] or parsed.statement_issued_on
        ),
        opening_balance_cents=(
            imported["opening_balance_cents"]
            if imported["opening_balance_cents"] is not None
            else parsed.opening_balance_cents
        ),
        closing_balance_cents=(
            imported["closing_balance_cents"]
            if imported["closing_balance_cents"] is not None
            else parsed.closing_balance_cents
        ),
        manual_fields=manual_fields,
    )
    reasons = tuple(
        dict.fromkeys(
            (
                *preview_reasons,
                *_account_review_reasons(
                    account, parsed, settings.home_currency
                ),
            )
        )
    )
    if parsed.period_start_on and parsed.period_end_on and any(
        row.posted_on < parsed.period_start_on
        or row.posted_on > parsed.period_end_on
        for row in parsed.rows
    ):
        reasons = tuple(
            dict.fromkeys((*reasons, "transaction_outside_period"))
        )
    return replace(parsed, review_reasons=reasons)


def load_preview(import_id: int) -> PreviewResult:
    settings = get_settings()
    with engine.read_conn(settings.db_path) as conn:
        imported = repo_structured_imports.get_import(conn, int(import_id))
    if imported is None:
        raise ValueError("structured import not found")
    try:
        parsed = _reparse(imported)
    except StructuredImportError:
        parsed = None
    return PreviewResult(imported=imported, parsed=parsed)


def _create_review(
    conn: sqlite3.Connection,
    *,
    imported: sqlite3.Row,
    parsed: ParsedStatement,
    actor: str,
) -> tuple[int, list[int]]:
    existing = repo_statement_reviews.get_for_document(
        conn, int(imported["source_document_id"])
    )
    if existing is not None:
        raise ValueError(
            "structured statement source already has a confirmed review"
        )

    fingerprint = _sha256(
        "structured-account-fingerprint-v1",
        int(imported["account_id"]),
        str(imported["provider_identity_hash"]),
        str(imported["account_last4"]),
    )
    activity_kind = "transactions" if parsed.rows else "zero_activity"
    cur = conn.execute(
        """INSERT INTO statement_reviews(
             source_document_id, account_id,
             period_start_on, period_end_on, statement_issued_on, period_month,
             opening_balance_cents, closing_balance_cents, currency,
             account_fingerprint, fingerprint_version, activity_kind,
             declared_row_count, observed_page_count, extracted_page_count,
             extraction_truncated, source_kind
           )
           VALUES (?,?,?,?,?,?,?,?,?,?,?, ?,?,0,0,0,'structured_rows')""",
        (
            int(imported["source_document_id"]),
            int(imported["account_id"]),
            parsed.period_start_on or None,
            parsed.period_end_on or None,
            parsed.statement_issued_on or None,
            parsed.period_month or None,
            parsed.opening_balance_cents,
            parsed.closing_balance_cents,
            parsed.currency,
            fingerprint,
            "structured-v1",
            activity_kind,
            len(parsed.rows),
        ),
    )
    review_id = int(cur.lastrowid)
    conn.execute(
        """INSERT INTO statement_review_audit(
             operation_key, statement_review_id, event_kind, actor, reason
           )
           VALUES (?,?,?,?,?)""",
        (
            f"structured:review:{int(imported['id'])}",
            review_id,
            "review_created",
            actor,
            "deterministic structured statement evidence created",
        ),
    )
    header = conn.execute(
        """INSERT INTO structured_statement_import_headers(
             import_id, statement_review_id, locator_kind, locator_json,
             source_sha256, created_by
           )
           VALUES (?,?,'structured_header',?,?,?)""",
        (
            int(imported["id"]),
            review_id,
            _json(
                {
                    "kind": "structured_header",
                    "adapter": parsed.adapter_id,
                    "import_id": int(imported["id"]),
                }
            ),
            str(imported["source_sha256"]),
            actor,
        ),
    )
    header_id = int(header.lastrowid)
    metadata_values = {
        "period_start_on": parsed.period_start_on or None,
        "period_end_on": parsed.period_end_on or None,
        "statement_issued_on": parsed.statement_issued_on or None,
        "opening_balance_cents": parsed.opening_balance_cents,
        "closing_balance_cents": parsed.closing_balance_cents,
        "currency": parsed.currency,
        "account_fingerprint": fingerprint,
    }
    for field_name, value in metadata_values.items():
        origin = "manual" if field_name in parsed.manual_fields else "extractor"
        conn.execute(
            """INSERT INTO statement_field_evidence(
                 evidence_key, statement_review_id, field_name,
                 original_value_json, confidence, structured_header_id, origin
               )
               VALUES (?,?,?,?,1.0,?,?)""",
            (
                f"structured:{int(imported['id'])}:metadata:{field_name}",
                review_id,
                field_name,
                _json(value),
                header_id,
                origin,
            ),
        )
    row_anchors: list[int] = []
    for row in parsed.rows:
        anchor = conn.execute(
            """INSERT INTO statement_source_anchors(
                 statement_review_id, locator_kind, locator_json,
                 source_sha256, created_by
               )
               VALUES (?,'raw_row',?,?,?)""",
            (
                review_id,
                _json(row.anchor),
                str(imported["source_sha256"]),
                actor,
            ),
        )
        row_anchors.append(int(anchor.lastrowid))
    return review_id, row_anchors


def _descriptor_identity(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value or "").casefold()
    tokens: list[str] = []
    pending_space = False
    for character in normalized:
        if character.isalnum():
            if pending_space and tokens:
                tokens.append(" ")
            tokens.append(character)
            pending_space = False
        else:
            pending_space = True
    return "".join(tokens).strip()


def _fitid_hash(account_id: int, provider_hash: str, fitid: str) -> str:
    if not fitid:
        return ""
    if provider_hash:
        return _sha256("structured-fitid-v1", provider_hash, fitid)
    return _sha256("structured-csv-fitid-v1", account_id, fitid)


def _status_correction(
    imported: sqlite3.Row, candidate: sqlite3.Row,
    prepared: list[_RowIdentity], rows: list[sqlite3.Row],
) -> bool:
    # Only a complete, untouched, wholly unverified CSV can be retired. In
    # particular, never detach a mixed statement or a reviewed correction.
    if imported["adapter_id"] != "mapped_csv" or not prepared:
        return False
    if any(imported[key] != candidate[key] for key in (
        "adapter_id", "mapping_json", "statement_issued_on",
        "opening_balance_cents", "closing_balance_cents",
    )):
        return False
    if candidate["review_revision"] != (2 if candidate["review_state"] == "approved" else 1):
        return False
    if not all(item.row.anchor.get("posted") is True and not item.row.is_pending for item in prepared):
        return False
    if not all(
        old["posted"] == "false" and not old["is_pending"]
        and old["line_revision"] == 1 and old["flow_kind"] == "unknown"
        and old["match_status"] in {"unmatched", "needs_review"}
        and old["matched_transaction_id"] is None
        for old in rows
    ):
        return False
    return Counter(
        (item.fitid_hash, _sha256("structured-unverified-row-v1", item.weak_key_hash),
         item.row.description, item.row.balance_cents)
        for item in prepared
    ) == Counter(
        (old["fitid_hash"], old["weak_key_hash"], old["raw_description"], old["balance_cents"])
        for old in rows
    )


def _prior_import(
    conn: sqlite3.Connection,
    *,
    imported: sqlite3.Row,
    parsed: ParsedStatement,
    prepared: list[_RowIdentity],
) -> tuple[int | None, int | None]:
    """Return an exact import or a safely replaceable source, never a subset."""
    candidates = conn.execute(
        """SELECT i.*, r.revision AS review_revision, r.review_state
           FROM structured_statement_imports i
           JOIN statement_reviews r ON r.id=i.statement_review_id
           WHERE i.id<>? AND i.status='confirmed' AND i.account_id=?
             AND i.period_start_on IS ? AND i.period_end_on IS ?
             AND i.currency=? AND i.row_count=?
           ORDER BY i.id""",
        (
            int(imported["id"]),
            int(imported["account_id"]),
            parsed.period_start_on or None,
            parsed.period_end_on or None,
            parsed.currency,
            len(prepared),
        ),
    ).fetchall()
    for candidate in candidates:
        provider = candidate["provider_identity_hash"]
        cross_format = (candidate["adapter_id"] == "mapped_csv") != (parsed.adapter_id == "mapped_csv")
        if not cross_format and provider != imported["provider_identity_hash"]:
            continue
        rows = conn.execute(
            """SELECT row.weak_key_hash, row.fitid_hash, row.is_pending,
                      json_type(a.locator_json,'$.posted') AS posted,
                      json_extract(a.locator_json,'$.code') AS code,
                      json_extract(a.locator_json,'$.memo_only') AS memo_only,
                      l.raw_description, l.posting_description, l.balance_cents, l.flow_kind,
                      l.match_status, l.matched_transaction_id, l.review_revision AS line_revision
               FROM structured_statement_import_rows row
               JOIN statement_source_anchors a ON a.id=row.source_anchor_id
               JOIN v_intake_lines l ON l.id=row.statement_line_id
               LEFT JOIN structured_statement_row_supersessions supersession
                 ON supersession.pending_import_row_id=row.id
               WHERE row.import_id=? AND supersession.id IS NULL AND l.review_disposition='active'
               ORDER BY row.source_row_number""",
            (int(candidate["id"]),),
        ).fetchall()
        if len(rows) != len(prepared):
            continue
        # CSV exports can omit IDs entirely. Across formats, compare available
        # IDs in the prior source's namespace, not two differently salted hashes.
        compare_ids = not cross_format or (
            any(item.fitid_hash for item in prepared) and any(row["fitid_hash"] for row in rows)
        )
        # A weak key folds punctuation; exact duplicates must retain posting
        # terms, including separators in REF, ORIGINAL and COUNTERPART IDs.
        expected = Counter(
            (item.weak_key_hash, _json(item.row.anchor.get("posted")),
             item.row.description[:item.row.anchor.get("name_chars") or None],
             _fitid_hash(imported["account_id"], provider, item.row.provider_fitid) if compare_ids else "",
             None if cross_format else item.row.anchor.get("code"),
             None if cross_format else item.row.anchor.get("memo_only"))
            for item in prepared
        )
        actual = Counter(
            (row["weak_key_hash"], row["posted"], row["posting_description"],
             row["fitid_hash"] if compare_ids else "",
             None if cross_format else row["code"], None if cross_format else row["memo_only"])
            for row in rows
        )
        if actual == expected:
            return int(candidate["id"]), None
        if _status_correction(imported, candidate, prepared, rows):
            return None, int(candidate["source_document_id"])
    return None, None


def _identity_rows(
    conn: sqlite3.Connection,
    *,
    imported: sqlite3.Row,
    parsed: ParsedStatement,
) -> tuple[list[_RowIdentity], int | None, int | None]:
    occurrences: Counter[tuple[object, ...]] = Counter()
    account_id = int(imported["account_id"])
    provider_hash = str(imported["provider_identity_hash"])
    prepared: list[_RowIdentity] = []
    fitid_counts: Counter[str] = Counter()
    for row in parsed.rows:
        key = (
            row.posted_on,
            int(row.amount_cents),
            _descriptor_identity(row.description),
            row.currency,
            int(row.is_pending),
        )
        ordinal = occurrences[key]
        occurrences[key] += 1
        weak_hash = _sha256("structured-weak-row-v2", *key)
        if not row.is_pending and row.anchor.get("posted") is not True:
            weak_hash = _sha256("structured-unverified-row-v1", weak_hash)
        coarse_hash = _sha256(
            "structured-coarse-row-v1",
            row.posted_on,
            int(row.amount_cents),
            row.currency,
        )
        fitid_hash = _fitid_hash(account_id, provider_hash, row.provider_fitid)
        if fitid_hash:
            fitid_counts[fitid_hash] += 1
        legacy_hash = row_hash(
            account_id,
            row.posted_on,
            int(row.amount_cents),
            row.description,
            ordinal,
        )
        prepared.append(
            _RowIdentity(
                row=row,
                occurrence_ordinal=ordinal,
                weak_key_hash=weak_hash,
                coarse_key_hash=coarse_hash,
                legacy_row_hash=legacy_hash,
                fitid_hash=fitid_hash,
                overlap_state="new",
            )
        )

    if all(count == 1 for count in fitid_counts.values()):
        exact_import_id, correction_document_id = _prior_import(
            conn, imported=imported, parsed=parsed, prepared=prepared,
        )
        if exact_import_id is not None or correction_document_id is not None:
            return prepared, exact_import_id, correction_document_id

    identities: list[_RowIdentity] = []
    for item in prepared:
        row, fitid_hash = item.row, item.fitid_hash
        overlap = "new"
        supersedes_import_row_id: int | None = None
        supersedes_statement_line_id: int | None = None
        if fitid_hash and fitid_counts[fitid_hash] > 1:
            overlap = "ambiguous"
        elif fitid_hash:
            matched_fitid = conn.execute(
                """SELECT identity.*, line.review_disposition,
                          line.match_status, line.matched_transaction_id,
                          line.review_revision, review.id AS review_id,
                          review.revision AS review_revision,
                          review.period_month
                   FROM structured_statement_import_rows identity
                   JOIN statement_lines line
                     ON line.id=identity.statement_line_id
                   JOIN statement_reviews review
                     ON review.source_document_id=line.source_document_id
                   LEFT JOIN structured_statement_row_supersessions supersession
                     ON supersession.pending_import_row_id=identity.id
                   WHERE identity.account_id=? AND identity.provider_identity_hash=?
                     AND identity.fitid_hash=? AND supersession.id IS NULL
                   ORDER BY identity.is_pending, identity.id DESC
                   LIMIT 1""",
                (account_id, provider_hash, fitid_hash),
            ).fetchone()
            if matched_fitid is not None:
                can_supersede = (
                    int(matched_fitid["is_pending"]) == 1
                    and not row.is_pending
                    and row.anchor.get("posted") is True
                    and str(matched_fitid["review_disposition"]) == "active"
                    and str(matched_fitid["match_status"])
                    in {"unmatched", "needs_review"}
                    and matched_fitid["matched_transaction_id"] is None
                    and not repo_close.is_month_locked(
                        conn, str(matched_fitid["period_month"] or "")
                    )
                )
                if can_supersede:
                    overlap = "supersede_pending"
                    supersedes_import_row_id = int(matched_fitid["id"])
                    supersedes_statement_line_id = int(
                        matched_fitid["statement_line_id"]
                    )
                elif matched_fitid["weak_key_hash"] != item.weak_key_hash:
                    overlap = "changed"
                else:
                    overlap = "ambiguous"
        if overlap == "new":
            matched_weak = conn.execute(
                """SELECT 1
                   FROM structured_statement_import_rows identity
                   LEFT JOIN structured_statement_row_supersessions supersession
                     ON supersession.pending_import_row_id=identity.id
                   WHERE identity.account_id=? AND identity.weak_key_hash=?
                     AND identity.occurrence_ordinal=?
                     AND supersession.id IS NULL
                   LIMIT 1""",
                (account_id, item.weak_key_hash, item.occurrence_ordinal),
            ).fetchone()
            if matched_weak is not None:
                overlap = "ambiguous"
        if overlap == "new":
            matched_coarse = conn.execute(
                """SELECT 1
                   FROM structured_statement_import_rows identity
                   LEFT JOIN structured_statement_row_supersessions supersession
                     ON supersession.pending_import_row_id=identity.id
                   WHERE identity.account_id=? AND identity.coarse_key_hash=?
                     AND supersession.id IS NULL
                   LIMIT 1""",
                (account_id, item.coarse_key_hash),
            ).fetchone()
            if matched_coarse is not None:
                overlap = "ambiguous"
        if overlap == "new":
            legacy = conn.execute(
                """SELECT currency, is_pending, statement_period
                   FROM statement_lines
                   WHERE account_id=? AND row_hash=?
                     AND review_disposition='active'
                   LIMIT 1""",
                (account_id, item.legacy_row_hash),
            ).fetchone()
            if legacy is not None:
                overlap = "ambiguous"
        identities.append(
            replace(
                item,
                overlap_state=overlap,
                supersedes_import_row_id=supersedes_import_row_id,
                supersedes_statement_line_id=supersedes_statement_line_id,
            )
        )
    return identities, None, None


def _as_extracted(parsed: ParsedStatement) -> ExtractedStatement:
    return ExtractedStatement(
        institution=parsed.institution,
        account_last4=parsed.account_last4,
        currency=parsed.currency,
        statement_period=parsed.period_month,
        period_start_on=parsed.period_start_on,
        period_end_on=parsed.period_end_on,
        statement_issued_on=parsed.statement_issued_on,
        opening_balance_cents=parsed.opening_balance_cents,
        closing_balance_cents=parsed.closing_balance_cents,
        declared_row_count=len(parsed.rows),
        rows=[
            StatementRow(
                posted_on=row.posted_on,
                description=row.description,
                amount_cents=row.amount_cents,
                balance_cents=row.balance_cents,
                is_pending=row.is_pending,
                field_confidence={
                    "posted_on": 1.0,
                    "description": 1.0,
                    "amount_cents": 1.0,
                    "currency": 1.0,
                },
            )
            for row in parsed.rows
        ],
        confidence=1.0,
    )


def _evaluated(imported: sqlite3.Row) -> bool:
    return (
        imported["evaluated_at"] is not None
        or imported["status"] in repo_structured_imports.TERMINAL_STATUSES
    )


def _confirmation_scope(
    conn: sqlite3.Connection, imported: sqlite3.Row,
) -> tuple[sqlite3.Row, sqlite3.Row]:
    account = conn.execute(
        """SELECT a.id, a.external_ref, a.kind, a.institution, a.currency,
                  (SELECT actor FROM structured_statement_import_audit
                   WHERE import_id=? AND event_kind='preview_created') AS preview_actor
           FROM accounts a WHERE a.id=? AND a.is_active=1""",
        (imported["id"], imported["account_id"]),
    ).fetchone()
    if account is None:
        raise ValueError("structured import account is unavailable")
    latest = repo_structured_imports.get_for_document(conn, imported["source_document_id"])
    if latest is None:
        raise ValueError("structured import preview is unavailable")
    return account, latest


def confirm_import(
    import_id: int,
    *,
    expected_revision: int,
    actor: str | None = None,
) -> sqlite3.Row:
    settings = get_settings()
    with engine.read_conn(settings.db_path) as conn:
        conn.execute("BEGIN")
        imported = repo_structured_imports.get_import(conn, int(import_id))
        if imported is None:
            raise ValueError("structured import not found")
        if _evaluated(imported):
            return imported
        scope, latest = _confirmation_scope(conn, imported)
    parsed = _reparse(imported)
    # Import carries its creating request's audit actor. Only a separate,
    # explicit recovery can select an older mapping with identical effects.
    selected = latest["id"] == imported["id"] or (
        actor != scope["preview_actor"]
        and not _evaluated(latest)
        and latest["account_id"] == imported["account_id"]
        and _reparse(latest) == parsed
    )

    with engine.write_tx(settings.db_path) as conn:
        current = repo_structured_imports.get_import(conn, int(import_id))
        if current is None:
            raise ValueError("structured import not found")
        if _evaluated(current):
            return current
        if int(current["revision"]) != int(expected_revision):
            raise ValueError("structured import revision conflict")
        live = get_settings()
        if live.read_only or live.db_path != settings.db_path:
            raise ValueError("structured import write unavailable")
        account, newest = _confirmation_scope(conn, current)
        if not selected or account != scope or newest != latest:
            raise ValueError("structured import account or preview changed")
        if actor is None:
            actor = "web:structured-import"
        if parsed.period_month and repo_close.is_month_locked(
            conn, parsed.period_month
        ):
            raise repo_close.MonthLockedError(parsed.period_month)
        identities, exact_import_id, correction_document_id = _identity_rows(
            conn, imported=current, parsed=parsed
        )
        reasons = list(_account_review_reasons(account, parsed, live.home_currency))
        binding = None
        provider_hash = str(current["provider_identity_hash"])
        if provider_hash:
            binding = conn.execute(
                """SELECT * FROM structured_provider_account_bindings
                   WHERE provider_identity_hash=?""",
                (provider_hash,),
            ).fetchone()
            if (
                binding is not None
                and int(binding["account_id"]) != int(current["account_id"])
            ):
                reasons.append("provider_account_binding_conflict")
        existing_review = repo_statement_reviews.get_for_document(
            conn, int(current["source_document_id"])
        )
        if existing_review is not None and exact_import_id is None:
            reasons.append("source_already_confirmed")

        ambiguous_count = sum(
            identity.overlap_state == "ambiguous" for identity in identities
        )
        changed_count = sum(identity.overlap_state == "changed" for identity in identities)
        supersession_count = sum(
            identity.overlap_state == "supersede_pending"
            for identity in identities
        )
        if exact_import_id is not None:
            overlap_kind = "exact"
            duplicate_count = len(identities)
        elif ambiguous_count and ambiguous_count < len(identities):
            overlap_kind = "partial"
            duplicate_count = ambiguous_count
            reasons.append("partial_overlap")
        elif ambiguous_count or changed_count:
            overlap_kind = "ambiguous"
            duplicate_count = 0
            reasons.append("identity_conflict")
        elif supersession_count or correction_document_id is not None:
            overlap_kind = "supersession"
            duplicate_count = 0
        else:
            overlap_kind = "none"
            duplicate_count = 0

        reasons = list(dict.fromkeys(reasons))
        if overlap_kind == "exact" and not reasons:
            updated = repo_structured_imports.finish_import(
                conn,
                import_id=int(import_id),
                expected_revision=int(expected_revision),
                statement_review_id=None,
                status="duplicate",
                overlap_kind="exact",
                staged_count=0,
                duplicate_count=duplicate_count,
                review_reasons=(),
                actor=actor,
                reason=(
                    "one prior confirmed import has the same complete scoped "
                    "row multiset"
                ),
            )
            if existing_review is None:
                repo_documents.set_status(conn, int(current["source_document_id"]), "processed")
            return updated
        if reasons:
            updated = repo_structured_imports.finish_import(
                conn,
                import_id=int(import_id),
                expected_revision=int(expected_revision),
                statement_review_id=None,
                status="needs_review",
                overlap_kind=overlap_kind,
                staged_count=0,
                duplicate_count=duplicate_count,
                review_reasons=reasons,
                actor=actor,
                reason="structured import requires review before staging",
            )
            if existing_review is None:
                repo_documents.set_status(conn, int(current["source_document_id"]), "needs_review")
            return updated

        if correction_document_id is not None:
            repo_statement_reviews.archive_source(
                conn, correction_document_id, actor=actor,
                reason=f"structured import {import_id} supplied verified posting status",
            )
        for identity in identities:
            if identity.overlap_state != "supersede_pending":
                continue
            if identity.supersedes_statement_line_id is None:
                raise RuntimeError("pending supersession lost its prior line")
            prior_line = conn.execute(
                "SELECT * FROM statement_lines WHERE id=?",
                (identity.supersedes_statement_line_id,),
            ).fetchone()
            prior_review = repo_statement_reviews.get_for_document(
                conn, int(prior_line["source_document_id"])
            )
            repo_statement_reviews.exclude_row(
                conn,
                int(prior_line["id"]),
                expected_review_revision=int(prior_review["revision"]),
                expected_line_revision=int(prior_line["review_revision"]),
                actor=actor,
                reason=(
                    f"posted successor from structured import {int(import_id)} "
                    f"row {int(identity.row.source_row_number)} replaced pending evidence"
                ),
            )

        review_id, row_anchors = _create_review(
            conn, imported=current, parsed=parsed, actor=actor
        )
        staged = repo_statements.stage_lines(
            conn,
            source_document_id=int(current["source_document_id"]),
            account_id=int(current["account_id"]),
            parsed=_as_extracted(parsed),
            row_anchor_ids=row_anchors,
        )
        staged_count = int(staged["staged"])
        if staged_count != len(parsed.rows) or int(staged["duplicates"]):
            raise RuntimeError(
                "structured import preflight diverged from atomic staging"
            )
        line_ids_by_anchor = {
            int(row["source_anchor_id"]): int(row["id"])
            for row in conn.execute(
                """SELECT id, source_anchor_id FROM statement_lines
                   WHERE source_document_id=?""",
                (int(current["source_document_id"]),),
            )
        }
        if provider_hash and binding is None:
            conn.execute(
                """INSERT INTO structured_provider_account_bindings(
                     provider_identity_hash, account_id, first_import_id,
                     verified_by, verification_reason
                   )
                   VALUES (?,?,?,?,?)""",
                (
                    provider_hash,
                    int(current["account_id"]),
                    int(import_id),
                    actor,
                    "explicit structured statement confirmation",
                ),
            )
        expectation, _ = repo_statement_expectations.attach_exact_document(
            conn,
            int(current["source_document_id"]),
            actor=actor,
            reason=(
                "deterministic structured statement identified an exact "
                "account and closing period"
            ),
        )
        expectation_linked = (
            expectation is not None
            and repo_statement_expectations.active_link_for_document(
                conn, int(current["source_document_id"])
            )
            is not None
        )
        updated = repo_structured_imports.finish_import(
            conn,
            import_id=int(import_id),
            expected_revision=int(expected_revision),
            statement_review_id=review_id,
            status="confirmed",
            overlap_kind=overlap_kind,
            staged_count=staged_count,
            duplicate_count=0,
            review_reasons=(),
            actor=actor,
            reason=(
                f"verified posting status replaces source {correction_document_id}"
                if correction_document_id is not None else "structured rows staged atomically"
            ),
        )
        for index, identity in enumerate(identities):
            anchor_id = row_anchors[index]
            line_id = line_ids_by_anchor.get(anchor_id)
            if line_id is None:
                raise RuntimeError("staged structured row lost its statement line")
            inserted = conn.execute(
                """INSERT INTO structured_statement_import_rows(
                     import_id, source_row_number, source_anchor_id,
                     statement_line_id, account_id, provider_identity_hash,
                     fitid_hash, weak_key_hash, coarse_key_hash, occurrence_ordinal,
                     is_pending, currency, disposition, overlap_state
                   )
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'staged',?)""",
                (
                    int(import_id),
                    int(identity.row.source_row_number),
                    anchor_id,
                    line_id,
                    int(current["account_id"]),
                    str(current["provider_identity_hash"]),
                    identity.fitid_hash,
                    identity.weak_key_hash,
                    identity.coarse_key_hash,
                    identity.occurrence_ordinal,
                    int(identity.row.is_pending),
                    identity.row.currency,
                    identity.overlap_state,
                ),
            )
            if identity.overlap_state == "supersede_pending":
                if identity.supersedes_import_row_id is None:
                    raise RuntimeError("pending supersession lost its identity row")
                conn.execute(
                    """INSERT INTO structured_statement_row_supersessions(
                         pending_import_row_id, posted_import_row_id, actor, reason
                       )
                       VALUES (?,?,?,?)""",
                    (
                        identity.supersedes_import_row_id,
                        int(inserted.lastrowid),
                        actor,
                        "posted provider transaction replaced pending evidence",
                    ),
                )
            for field_name, value in (
                ("posted_on", identity.row.posted_on),
                ("description", identity.row.description),
                ("amount_cents", identity.row.amount_cents),
                ("currency", identity.row.currency),
                ("balance_cents", identity.row.balance_cents),
                ("is_pending", identity.row.is_pending),
            ):
                conn.execute(
                    """INSERT INTO statement_field_evidence(
                         evidence_key, statement_review_id, statement_line_id,
                         field_name, original_value_json, confidence,
                         source_anchor_id, origin
                       )
                       VALUES (?,?,?,?,?,1.0,?,'extractor')""",
                    (
                        f"structured:{int(import_id)}:row:"
                        f"{int(identity.row.source_row_number)}:{field_name}",
                        review_id,
                        line_id,
                        field_name,
                        _json(value),
                        anchor_id,
                    ),
                )
        completeness = repo_statement_reviews.completeness(conn, review_id)
        if (
            expectation_linked
            and not completeness["hard_blockers"]
            and not completeness["review_blockers"]
        ):
            review = repo_statement_reviews.get_review(conn, review_id)
            repo_statement_reviews.approve(
                conn,
                review_id,
                expected_revision=int(review["revision"]),
                actor=actor,
                reason=(
                    "complete deterministic structured statement "
                    "approved after explicit confirmation"
                ),
            )
        else:
            repo_documents.set_status(conn, int(current["source_document_id"]), "needs_review")
        return updated
