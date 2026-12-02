"""Navigation from a saved file, never a capture acknowledgement or ledger writer."""
from __future__ import annotations

import hashlib
import json
from typing import Annotated, NamedTuple

from fastapi import Query

from ..db import repo_documents
from ..ingest.schemas import ExtractedReceipt


# Bound the SQLite offset even for a manually edited return link.
PROCESSING_PAGE_SIZE = 50
ProcessingPage = Annotated[int, Query(ge=1, le=2**63 // PROCESSING_PAGE_SIZE)]


class ReviewTarget(NamedTuple):
    kind: str
    key: str
    merchant: str = ""


def _key(*parts) -> str:
    # SQLite row ids can be reused. Do not put filenames or extracted facts in URLs.
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


def file_key(doc) -> str:
    return _key(doc["id"], doc["sha256"], doc["storage_ref"])


def review_target(doc) -> ReviewTarget | None:
    if doc["status"] != "needs_review" or repo_documents.extraction_failure(doc):
        return None
    merchant = ""
    if doc["kind"] == "receipt" and doc["doc_kind"] == "receipt":
        if doc["import_id"] or doc["review_id"]:
            return None  # Conflicting review material; do not select a different editor.
        try:
            receipt = ExtractedReceipt.model_validate_json(doc["extracted_json"])
        except ValueError:
            return None
        merchant = receipt.merchant.strip()
        kind, material, revision = "receipt", doc["extraction_id"], doc["extracted_json"]
    elif doc["kind"] == "statement" and doc["import_status"] in {"preview_ready", "needs_review"}:
        kind, material, revision = "import", doc["import_id"], doc["import_revision"]
    elif doc["kind"] == "statement" and doc["review_state"] in {"pending", "legacy_unverified"}:
        kind, material, revision = "statement", doc["review_id"], doc["review_revision"]
    else:
        return None
    return ReviewTarget(kind, _key(file_key(doc), kind, material, revision), merchant)


def file_row(doc):
    return {**dict(doc), "file_key": file_key(doc), "target": review_target(doc)}
