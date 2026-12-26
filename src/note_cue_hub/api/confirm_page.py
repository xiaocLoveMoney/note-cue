"""危险操作的确认页：先说明后果，再点一次才提交。

``GET …/disable`` 用 ``render_confirm_page`` 显示确认页，``POST …/disable`` 执行，两者的权限校验相同。
没有脚本时也要经过这一页。模板是 ``confirm.html``；多出来的输入框由继承它的模板写在 ``confirm_fields`` 块里。
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from fastapi import Request
from fastapi.responses import HTMLResponse

from note_cue.api.web_common import render_page
from note_cue_hub.consts.web_consts import HubNavKey

CONFIRM_TEMPLATE = "confirm.html"
HTTP_OK = 200


@dataclass(frozen=True, slots=True)
class Crumb:
    """面包屑里的一级上级页面。"""

    text: str
    href: str


@dataclass(frozen=True, slots=True)
class ConfirmFact:
    """后果里的一行，如「能否撤销：不能」。"""

    label: str
    text: str


@dataclass(frozen=True, slots=True)
class ConfirmPage:
    """一个确认页的内容。地址都由代码写定，不能取自请求参数。"""

    nav: HubNavKey
    title: str
    """写成问句并带上对象，如「删除 zhang_wei？」。"""
    crumbs: Sequence[Crumb]
    current: str
    """面包屑的最后一级，如「删除账号」。"""
    facts: Sequence[ConfirmFact]
    """依次写：会发生什么、会保留什么、能否撤销。"""
    action: str
    """确认后 POST 到哪里。"""
    submit_text: str
    """写具体动作，不写「确定」。"""
    cancel_href: str
    needs_reauth: bool = False
    """要不要重新输入当前口令与验证码；校验由 POST 的路由做。"""
    is_destructive: bool = True
    """按钮用实底红色；放行、恢复这类不破坏什么的用主色。"""
    error: str = ""
    """上一次提交没有执行的原因，如口令不正确。"""
    hidden_fields: Mapping[str, str] = field(default_factory=dict)


async def render_confirm_page(
    request: Request, page: ConfirmPage, *, status_code: int = HTTP_OK, template: str = CONFIRM_TEMPLATE
) -> HTMLResponse:
    """显示确认页。

    Args:
        request: 当前请求。
        page: 页面内容。
        status_code: 验证失败后重新显示时用 4xx。
        template: 需要更多输入框时，换成继承 ``confirm.html`` 的模板。

    Raises:
        DAOError: 读取当前用户失败。
    """
    return await render_page(request, template, {"nav": page.nav.value, "page": page}, status_code)
