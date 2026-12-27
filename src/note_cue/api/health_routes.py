"""健康检查（无需登录，不返回敏感信息）。"""

from fastapi import APIRouter, Request

from note_cue.api.deps import get_context

router = APIRouter()


@router.get("/healthz")
async def healthz(request: Request) -> dict[str, object]:
    """进程存活与初始 owner 的 OneBot 连接状态；不输出其他用户的任何信息。"""
    context = get_context(request)
    is_connected = context.operator_id is not None and context.tenants.is_online(context.operator_id)
    return {"status": "ok", "onebot_connected": is_connected}
