"""邮件模板的保存与预览都要在沙箱里渲染一遍，按账号限频：一个账号不能靠反复提交占满渲染线程。"""

from collections.abc import Callable

import httpx
import pytest

from note_cue.api import settings_routes
from note_cue.api.security import WindowRateLimiter
from note_cue.api.web_common import HTTP_SEE_OTHER, HTTP_TOO_MANY_REQUESTS
from tests.conftest import WebEnv

SAVE = "/settings/mail/template"
PREVIEW = "/settings/mail/template/preview"
RESET = "/settings/mail/template/reset"
DRAFT = "<p>{{ heading }}</p><!-- 草稿标记 -->"
LIMITED_TEXT = "操作太频繁"
HTTP_OK = 200
HTTP_FORBIDDEN = 403


async def _post(web: WebEnv, path: str, template: str = DRAFT, csrf: str = "") -> httpx.Response:
    return await web.client.post(path, data={"csrf_token": csrf or web.csrf, "template": template})


async def test_save_and_preview_share_one_budget_and_keep_draft(web: WebEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings_routes, "mail_template_limiter", WindowRateLimiter(2))
    assert (await _post(web, PREVIEW)).status_code == HTTP_OK
    assert (await _post(web, SAVE)).status_code == HTTP_SEE_OTHER

    limited_preview = await _post(web, PREVIEW)
    assert limited_preview.status_code == HTTP_TOO_MANY_REQUESTS and LIMITED_TEXT in limited_preview.text
    # 预览页被限频时不执行模板，也不带放行内联样式的预览 CSP
    assert "草稿标记" not in limited_preview.text
    assert "sandbox" not in limited_preview.headers["content-security-policy"]

    changed = DRAFT.replace("草稿标记", "第二版草稿")
    limited_save = await _post(web, SAVE, changed)
    assert limited_save.status_code == HTTP_TOO_MANY_REQUESTS and LIMITED_TEXT in limited_save.text
    assert "第二版草稿" in limited_save.text
    assert await web.context.user_settings.get_mail_template(web.owner.id) == DRAFT


async def test_limit_is_per_account_and_reset_stays_available(
    web: WebEnv, make_user: Callable, login_as: Callable, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings_routes, "mail_template_limiter", WindowRateLimiter(1))
    assert (await _post(web, SAVE)).status_code == HTTP_SEE_OTHER
    assert (await _post(web, SAVE)).status_code == HTTP_TOO_MANY_REQUESTS
    # 恢复默认不渲染用户模板，不占次数也不受限
    assert (await web.client.post(RESET, data={"csrf_token": web.csrf})).status_code == HTTP_SEE_OTHER
    assert await web.context.user_settings.get_mail_template(web.owner.id) == ""

    other = await make_user()
    csrf = await login_as(web.client, other)
    assert (await _post(web, PREVIEW, csrf=csrf)).status_code == HTTP_OK


async def test_rejected_request_does_not_use_up_budget(web: WebEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings_routes, "mail_template_limiter", WindowRateLimiter(1))
    assert (await web.client.post(SAVE, data={"csrf_token": "wrong", "template": DRAFT})).status_code == HTTP_FORBIDDEN
    assert (await _post(web, SAVE)).status_code == HTTP_SEE_OTHER
