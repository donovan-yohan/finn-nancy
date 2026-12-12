"""Shared preview and confirmation forms for deterministic statement imports."""
from __future__ import annotations

import json
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.routing import APIRoute

from ...api.authority import is_api_request
from ...config import get_settings
from ...db import engine
from ...ingest.structured.service import (
    confirm_import,
    load_preview,
    preview_import,
)
from ...ingest.structured.types import (
    AdapterLimits,
    ImportMetadata,
    MappedCsvV1,
    StructuredImportError,
)
from ..forms import dollars_to_cents
from ..templating import templates


class _ImportRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def respond(request: Request):
            headers = {"Cache-Control": "no-store"}
            if request.method == "POST" and get_settings().read_only:
                raise HTTPException(403, "read_only", headers=headers)
            try:
                response = await handler(request)
            except RequestValidationError:
                if not is_api_request(request):
                    raise
                # FastAPI validation errors can echo the submitted fields.
                raise HTTPException(422, "invalid_import_fields", headers=headers) from None
            except HTTPException as exc:
                exc.headers = {**(exc.headers or {}), **headers}
                raise
            response.headers.update(headers)
            return response

        return respond


async def _check_form(request: Request) -> None:
    if request.method != "POST":
        return
    form = await request.form()
    allowed = {"expected_revision"} if "import_id" in request.path_params else {*_DEFAULT_FORM_VALUES, "file"}
    if len(form.multi_items()) != len(form) or request.query_params or set(form) - allowed:
        raise HTTPException(422, "invalid_import_fields")


router = APIRouter(route_class=_ImportRoute, dependencies=[Depends(_check_form)])

IMPORT_ADAPTER_KINDS = ("mapped_csv", "ofx")

_DEFAULT_FORM_VALUES = {
    "account_id": "",
    "adapter_kind": "mapped_csv",
    "date_column": "date",
    "description_column": "description",
    "amount_column": "amount",
    "debit_column": "",
    "credit_column": "",
    "balance_column": "",
    "currency_column": "",
    "pending_column": "",
    "fitid_column": "",
    "date_format": "%Y-%m-%d",
    "delimiter": ",",
    "default_currency": "CAD",
    "period_start_on": "",
    "period_end_on": "",
    "statement_issued_on": "",
    "opening_balance": "",
    "closing_balance": "",
}


def _redirect(import_id: int, notice: str = "") -> RedirectResponse:
    target = f"/review/import/{int(import_id)}"
    if notice:
        target += "?" + urlencode({"notice": notice})
    return RedirectResponse(target, status_code=303)


def _optional_cents(raw: str) -> int | None:
    return None if not raw.strip() else dollars_to_cents(raw)


def _accounts() -> list:
    settings = get_settings()
    with engine.read_conn(settings.db_path) as conn:
        return conn.execute(
            "SELECT id, name, institution, kind, currency FROM accounts WHERE is_active=1 ORDER BY name"
        ).fetchall()


def _import_context(import_id: int) -> dict:
    settings = get_settings()
    with engine.read_conn(settings.db_path) as conn:
        row = conn.execute(
            """SELECT document.original_name AS source_name,
                      account.name AS account_name
               FROM structured_statement_imports imported
               JOIN source_documents document
                 ON document.id=imported.source_document_id
               JOIN accounts account ON account.id=imported.account_id
               WHERE imported.id=?""",
            (int(import_id),),
        ).fetchone()
    if row is None:
        raise ValueError("structured import display context not found")
    return dict(row)


def _form_values(**values: object) -> dict[str, str]:
    result = dict(_DEFAULT_FORM_VALUES)
    for key in result:
        if key in values:
            result[key] = str(values[key] if values[key] is not None else "")
    return result


def preview_options(values: dict[str, str]) -> tuple[MappedCsvV1 | None, ImportMetadata]:
    if values.keys() != _DEFAULT_FORM_VALUES.keys() or values["adapter_kind"] not in IMPORT_ADAPTER_KINDS:
        raise ValueError("invalid structured import fields")
    mapping = None
    if values["adapter_kind"] == "mapped_csv":
        # Multipart uses the form default for a blank optional field. Only
        # amount_column distinguishes an explicit blank from an omitted field.
        values = {
            key: value if value or key == "amount_column" else _DEFAULT_FORM_VALUES[key]
            for key, value in values.items()
        }
        mapping = MappedCsvV1(
            date_column=values["date_column"],
            description_column=values["description_column"],
            amount_column=values["amount_column"],
            debit_column=values["debit_column"],
            credit_column=values["credit_column"],
            balance_column=values["balance_column"],
            currency_column=values["currency_column"],
            pending_column=values["pending_column"],
            fitid_column=values["fitid_column"],
            date_format=values["date_format"],
            delimiter="\t" if values["delimiter"] == "tab" else values["delimiter"],
            default_currency=values["default_currency"],
        )
    metadata = ImportMetadata(
        period_start_on=values["period_start_on"],
        period_end_on=values["period_end_on"],
        statement_issued_on=values["statement_issued_on"],
        opening_balance_cents=_optional_cents(values["opening_balance"]),
        closing_balance_cents=_optional_cents(values["closing_balance"]),
    )
    return mapping, metadata


def _render_import(
    request: Request,
    *,
    imported=None,
    parsed=None,
    diagnostics: list | None = None,
    review_reasons: list | None = None,
    notice: str = "",
    import_context: dict | None = None,
    processing_back: str | None = None,
    form_error: str = "",
    form_values: dict[str, str] | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    return templates.TemplateResponse(
        request,
        "structured_import.html",
        {
            "accounts": _accounts(),
            "imported": imported,
            "parsed": parsed,
            "diagnostics": diagnostics or [],
            "review_reasons": review_reasons or [],
            "notice": notice,
            "import_context": import_context, "processing_back": processing_back,
            "form_error": form_error,
            "form_values": form_values or dict(_DEFAULT_FORM_VALUES),
            "active": "more",
            "brand": "finn",
        },
        status_code=status_code,
    )


@router.get("/review/import", response_class=HTMLResponse)
def import_form(request: Request):
    return _render_import(request)


@router.post("/review/import/preview")
async def import_preview(
    request: Request,
    file: UploadFile = File(...),
    account_id: int = Form(...),
    adapter_kind: str = Form(...),
    date_column: str = Form(_DEFAULT_FORM_VALUES["date_column"]),
    description_column: str = Form(_DEFAULT_FORM_VALUES["description_column"]),
    amount_column: str = Form(_DEFAULT_FORM_VALUES["amount_column"]),
    debit_column: str = Form(""),
    credit_column: str = Form(""),
    balance_column: str = Form(""),
    currency_column: str = Form(""),
    pending_column: str = Form(""),
    fitid_column: str = Form(""),
    date_format: str = Form(_DEFAULT_FORM_VALUES["date_format"]),
    delimiter: str = Form(_DEFAULT_FORM_VALUES["delimiter"]),
    default_currency: str = Form(_DEFAULT_FORM_VALUES["default_currency"]),
    period_start_on: str = Form(""),
    period_end_on: str = Form(""),
    statement_issued_on: str = Form(""),
    opening_balance: str = Form(""),
    closing_balance: str = Form(""),
):
    # FastAPI treats an empty form string as omitted. Clearing signed amount
    # explicitly selects the debit/credit mapping, unlike omitting the field.
    if (await request.form()).get("amount_column") == "":
        amount_column = ""
    submitted_values = _form_values(
        account_id=account_id,
        adapter_kind=adapter_kind,
        date_column=date_column,
        description_column=description_column,
        amount_column=amount_column,
        debit_column=debit_column,
        credit_column=credit_column,
        balance_column=balance_column,
        currency_column=currency_column,
        pending_column=pending_column,
        fitid_column=fitid_column,
        date_format=date_format,
        delimiter=delimiter,
        default_currency=default_currency,
        period_start_on=period_start_on,
        period_end_on=period_end_on,
        statement_issued_on=statement_issued_on,
        opening_balance=opening_balance,
        closing_balance=closing_balance,
    )
    limits = AdapterLimits()
    try:
        mapping, metadata = preview_options(submitted_values)
        raw = await file.read(limits.max_bytes + 1)
        result = preview_import(
            raw=raw,
            original_name=file.filename or "statement-import",
            declared_mime=file.content_type,
            account_id=account_id,
            adapter_kind=adapter_kind,
            mapping=mapping,
            metadata=metadata,
            limits=limits,
        )
    except (StructuredImportError, ValueError, HTTPException):
        if is_api_request(request):
            raise HTTPException(400, "invalid_import_preview") from None
        return _render_import(
            request,
            form_error=(
                "We couldn't create a preview. Check the selected format, CSV "
                "mapping, dates, and balances. Reselect the original statement "
                "file, then try again. For PDF statements, use Upload instead."
            ),
            form_values=submitted_values,
            status_code=400,
        )
    return _redirect(int(result.imported["id"]))


@router.get("/review/import/{import_id}", response_class=HTMLResponse)
def import_detail(request: Request, import_id: int, notice: str = ""):
    try:
        return render_import_detail(request, import_id, notice=notice)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc


def render_import_detail(request, import_id, *, notice="", processing_back=None, expected_revision=None):
    result = load_preview(import_id)
    imported = result.imported
    if expected_revision is not None and imported["revision"] != expected_revision:
        raise ValueError("import preview changed")
    try:
        diagnostics = json.loads(str(imported["diagnostics_json"]))
        review_reasons = json.loads(str(imported["review_reasons_json"]))
    except (TypeError, ValueError):
        diagnostics = [
            {
                "code": "diagnostics_invalid",
                "message": "Stored import diagnostics could not be read.",
            }
        ]
        review_reasons = ["diagnostics_invalid"]
    return _render_import(
        request,
        imported=imported,
        parsed=result.parsed,
        diagnostics=diagnostics,
        review_reasons=review_reasons,
        notice=notice,
        import_context=_import_context(import_id), processing_back=processing_back,
    )


@router.post("/review/import/{import_id}/confirm")
def import_confirm(
    import_id: int,
    expected_revision: int = Form(...),
):
    try:
        imported = confirm_import(
            import_id,
            expected_revision=expected_revision,
        )
    except OSError:
        raise HTTPException(409, "Import evidence unavailable.") from None
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    notice = {
        "confirmed": "Rows staged. Continue with statement review and reconciliation.",
        "duplicate": "Exact prior rows found. The new original remains as source evidence.",
        "needs_review": "Nothing was staged. Resolve the highlighted review blockers.",
    }.get(str(imported["status"]), "Import updated.")
    return _redirect(import_id, notice)
