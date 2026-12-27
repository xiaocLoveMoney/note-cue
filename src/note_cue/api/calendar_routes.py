"""ICS 日历订阅：凭每个用户自己的 token 访问，只导出该用户的事务。

token 找不到用户一律 404；同一来源猜错过多会被暂时锁定（429）。
"""

from typing import Annotated

from fastapi import APIRouter, HTTPException, Path, Request, Response

from note_cue.api.deps import get_context
from note_cue.api.security import LoginRateLimiter, client_key
from note_cue.consts.calendar_consts import CALENDAR_FEED_PATH, ICS_MEDIA_TYPE
from note_cue.consts.web_consts import CALENDAR_MAX_FAILURES

router = APIRouter()

MAX_TOKEN_LENGTH = 256
HTTP_NOT_FOUND = 404
HTTP_TOO_MANY_REQUESTS = 429
calendar_limiter = LoginRateLimiter(max_failures=CALENDAR_MAX_FAILURES)
"""与登录频控同一套实现：按来源地址统计猜错次数。"""


@router.get(CALENDAR_FEED_PATH)
async def calendar_feed(request: Request, token: Annotated[str, Path(max_length=MAX_TOKEN_LENGTH)]) -> Response:
    """按 token 摘要找到订阅所属的用户，返回只含该用户事务的 ICS 文件。

    Raises:
        HTTPException: token 找不到用户（含已重置、账号非启用状态，均为 404）；该来源猜错过多、暂时锁定（429）。
    """
    context = get_context(request)
    client = client_key(request)
    if calendar_limiter.is_locked(client):
        raise HTTPException(status_code=HTTP_TOO_MANY_REQUESTS)
    user_id = await context.calendar.find_feed_user(token)
    if user_id is None:
        calendar_limiter.record_failure(client)
        raise HTTPException(status_code=HTTP_NOT_FOUND)
    calendar_limiter.reset(client)
    return Response(content=await context.calendar.build_ics(user_id), media_type=ICS_MEDIA_TYPE)
