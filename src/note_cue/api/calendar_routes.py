"""ICS 日历订阅：凭 token 访问，token 不对一律 404。"""

from typing import Annotated

from fastapi import APIRouter, HTTPException, Path, Request, Response

from note_cue.api.deps import get_context
from note_cue.api.security import secret_equals
from note_cue.consts.calendar_consts import ICS_MEDIA_TYPE

router = APIRouter()

MAX_TOKEN_LENGTH = 256
HTTP_NOT_FOUND = 404


@router.get("/calendar/{token}.ics")
async def calendar_feed(request: Request, token: Annotated[str, Path(max_length=MAX_TOKEN_LENGTH)]) -> Response:
    """返回 ICS 文件。"""
    context = get_context(request)
    if not secret_equals(token, context.settings.calendar_token.get_secret_value()):
        raise HTTPException(status_code=HTTP_NOT_FOUND)
    return Response(content=await context.calendar.build_ics(), media_type=ICS_MEDIA_TYPE)
