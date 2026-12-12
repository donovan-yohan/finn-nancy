"""Batch receipts list submitted files. Run status lists only owned documents."""
from typing import Literal

from fastapi import APIRouter, Depends, File, HTTPException, Path, Request, Response, UploadFile
from pydantic import BaseModel

from ..config import get_settings
from ..db import engine, repo_documents, repo_import_runs
from ..web.routes.documents import upload_batch
from .auth import require_api_token


async def _check_request(request: Request, response: Response) -> None:
    response.headers['Cache-Control'] = 'no-store'
    if request.query_params:
        raise HTTPException(422, 'Unexpected import run query.')
    if request.method == 'POST':
        # Validate every part before FastAPI selects the declared files field.
        form = await request.form()
        if not form or any(name != 'files' or isinstance(value, str) or not value.filename
                           for name, value in form.multi_items()):
            raise HTTPException(422, 'Send only files with filenames.')


router = APIRouter(prefix='/api/import-runs', dependencies=[Depends(require_api_token), Depends(_check_request)])


class DocumentRef(BaseModel):
    doc_id: int
    sha256: str
    detail_href: str


class FileResult(DocumentRef):
    status: Literal['staged', 'duplicate']
    owner_run_id: int | None
    job_id: int | None


class BatchReceipt(BaseModel):
    run_id: int
    status_href: str
    results: list[FileResult]


class RunDocument(DocumentRef):
    status: str
    kind: str
    extraction_failed: bool


class RunStatus(BaseModel):
    run_id: int
    scope: Literal['owned_documents'] = 'owned_documents'
    state: Literal['working', 'needs_you', 'done']
    total: int
    working: int
    needs_you: int
    settled: int
    poll_seconds: int
    documents: list[RunDocument]


@router.post('')
async def submit_batch(files: list[UploadFile] = File(...)) -> BatchReceipt:
    run_id, results = await upload_batch(files, channel='api')
    with engine.read_conn(get_settings().db_path) as conn:
        owners = repo_import_runs.document_owners(conn, [r['source_document_id'] for r in results])
    outcomes = []
    for result in results:
        doc_id = result['source_document_id']
        digest = result['sha256']
        outcomes.append(FileResult(
            doc_id=doc_id, sha256=digest, detail_href=f'/api/documents/{doc_id}',
            status=result['status'], owner_run_id=owners.get((doc_id, digest)), job_id=result['job_id'],
        ))
    return BatchReceipt(run_id=run_id, status_href=f'/api/import-runs/{run_id}', results=outcomes)


@router.get('/{run_id}')
def run_status(run_id: int = Path(gt=0, le=2**63 - 1)) -> RunStatus:
    with engine.read_conn(get_settings().db_path) as conn:
        conn.execute('BEGIN')
        if repo_import_runs.get(conn, run_id) is None:
            raise HTTPException(404, 'Import run not found.')
        rollup = repo_import_runs.rollup(conn, run_id)
    rollup['documents'] = [RunDocument(
        doc_id=doc['id'], sha256=doc['sha256'], detail_href=f"/api/documents/{doc['id']}",
        status=doc['status'], kind=doc['kind'],
        extraction_failed=repo_documents.extraction_failure(doc) is not None,
    ) for doc in rollup['documents']]
    return RunStatus(**rollup)
