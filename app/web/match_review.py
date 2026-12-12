"""Offer a fresh read only after a refused match has left its write transaction."""
from fastapi import HTTPException, Request
from fastapi.exception_handlers import http_exception_handler

from ..api.authority import is_api_request
from .templating import templates


class MatchReviewRequired(HTTPException):
    def __init__(self, status: int, detail: str, *, href: str, label: str, message: str):
        super().__init__(status, detail)
        self.href = href
        self.label = label
        self.message = message


async def match_review_response(request: Request, exc: Exception):
    if not isinstance(exc, MatchReviewRequired):
        raise exc
    if is_api_request(request) or 'text/html' not in request.headers.get('accept', ''):
        return await http_exception_handler(request, exc)
    return templates.TemplateResponse(
        request, 'match_review.html', {'review': exc, 'active': 'more', 'brand': 'finn'},
        status_code=exc.status_code, headers={'Cache-Control': 'no-store'},
    )
