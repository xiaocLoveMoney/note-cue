"""健康检查（无需登录，不返回敏感信息）。"""

from fastapi import APIRouter, Request

from note_cue.api.deps import get_context

router = APIRouter()


@router.get("/healthz")
async def healthz(request: Request) -> dict[str, object]:
    """进程存活与 OneBot 连接状态。"""
    return {"status": "ok", "onebot_connected": get_context(request).sync.is_connected}
