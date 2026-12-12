"""Transport for small private JSON commands. Domain services own write policy."""
import asyncio

from fastapi import HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute

from .command_json import decode_command

COMMAND_LIMIT = 16_384
COMMAND_TIMEOUT_S = 30


async def _checked_command(request: Request) -> Request:
    if request.query_params:
        raise HTTPException(422, 'Send command fields in the body only.')
    if request.headers.get('content-type', '').partition(';')[0].strip().lower() != 'application/json':
        raise HTTPException(415, 'Send an application/json body.')
    remaining = COMMAND_LIMIT

    async def receive():
        nonlocal remaining
        message = await request.receive()
        remaining -= len(message.get('body', b''))
        if remaining < 0:
            raise HTTPException(413, 'Command too large.')
        return message

    # FastAPI reads the same bounded request's cached bytes during validation.
    checked = Request(request.scope, receive=receive)
    try:
        async with asyncio.timeout(COMMAND_TIMEOUT_S):
            raw = await checked.body()
    except TimeoutError:
        raise HTTPException(408, 'Command body not received in time.') from None
    try:
        decode_command(raw)
    except (ValueError, RecursionError):
        raise HTTPException(422, 'Use valid JSON without repeated fields.') from None
    return checked


class PrivateJSONRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def respond(request: Request):
            try:
                if request.method == 'POST':
                    request = await _checked_command(request)
                response = await handler(request)
            except RequestValidationError:
                # The default error echoes private searches, amounts and confirmations.
                raise HTTPException(422, 'Invalid request fields.', headers={'Cache-Control': 'no-store'}) from None
            except HTTPException as exc:
                exc.headers = {**(exc.headers or {}), 'Cache-Control': 'no-store'}
                raise
            response.headers['Cache-Control'] = 'no-store'
            return response

        return respond
