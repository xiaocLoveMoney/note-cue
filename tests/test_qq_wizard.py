"""「QQ 接入」页的步骤引导：各种状态落在哪一步、``?step=`` 白名单、严格 CSP 与无 JS 可用。全部用假 LLBot。"""

import re
import secrets
from collections.abc import Callable

import httpx
import pytest

from note_cue.consts.llbot_consts import QqLoginStage
from note_cue.consts.qq_device_consts import DeviceLoginMethod, DeviceUnavailableReason, NtqqProtocol
from note_cue.consts.qq_wizard_consts import QqStepStatus, QqWizardStep
from note_cue.service.qq_device_service import DeviceOption, QqDeviceView
from note_cue.service.qq_login_service import QqLoginView, build_wizard, current_wizard_step
from tests.test_qq_device import DeviceLlbot, device_web  # noqa: F401 -- 复用页面夹具
from tests.test_qq_login import QRCODE, UIN
from tests.test_web import INLINE_SCRIPT_PATTERN, INLINE_STYLE_PATTERN

EXPANDED_STEP_PATTERN = re.compile(r'id="qq-step-([a-z]+)" data-status="[a-z]+" data-expanded')
STEP_STATUS_PATTERN = re.compile(r'id="qq-step-([a-z]+)" data-status="([a-z]+)"')
CURRENT_STEP_PATTERN = re.compile(r'data-current-step="([a-z]+)"')
FORM_PATTERN = re.compile(r"<form\b([^>]*)>(.*?)</form>", re.S)
FORM_ACTION_PATTERN = re.compile(r'\baction="([^"]+)"')
EXTERNAL_LOAD_PATTERN = re.compile(r"""(?:\bsrc|\baction)=["']?(?:https?:)?//|<link\b[^>]*href=["']?(?:https?:)?//""")
QQ_POST_ROUTES = frozenset(
    {
        "/qq/token",
        "/qq/password",
        "/qq/password/clear",
        "/qq/qrcode/refresh",
        "/qq/quick-login",
        "/qq/logout",
        "/qq/device",
        "/qq/password-login",
        "/qq/password-login/captcha",
        "/qq/password-login/new-device",
        "/qq/password-login/cancel",
    }
)
OUT_OF_RANGE_STEP = "x" * 4096


# ---------------- 纯函数：状态 → 当前步骤 ----------------


def _device(current: NtqqProtocol | None = NtqqProtocol.LINUX, unsupported: frozenset = frozenset()) -> QqDeviceView:
    options = tuple(
        DeviceOption(
            protocol,
            protocol.value,
            protocol == current,
            DeviceLoginMethod.QR,
            protocol != current and protocol not in unsupported,
            DeviceUnavailableReason.TOKEN_UNSUPPORTED if protocol in unsupported else None,
        )
        for protocol in NtqqProtocol
    )
    return QqDeviceView(is_available=True, is_direct=True, current=current, options=options)


@pytest.mark.parametrize(
    ("stage", "expected"),
    [
        (QqLoginStage.UNREACHABLE, QqWizardStep.CONNECT),
        (QqLoginStage.WEBUI_PASSWORD_REQUIRED, QqWizardStep.CONNECT),
        (QqLoginStage.WEBUI_PASSWORD_REJECTED, QqWizardStep.CONNECT),
        (QqLoginStage.WEBUI_LOCKED, QqWizardStep.CONNECT),
        (QqLoginStage.NEED_AUTH_TOKEN, QqWizardStep.TOKEN),
        (QqLoginStage.CHECKING_AUTH_TOKEN, QqWizardStep.TOKEN),
        (QqLoginStage.NEED_SCAN, QqWizardStep.LOGIN),
        (QqLoginStage.ONLINE, QqWizardStep.DONE),
    ],
)
def test_stage_maps_to_step(stage: QqLoginStage, expected: QqWizardStep) -> None:
    device = None if expected == QqWizardStep.CONNECT else _device()
    assert current_wizard_step(QqLoginView(stage), device) == expected


def test_device_step_only_when_current_type_unusable() -> None:
    waiting = QqLoginView(QqLoginStage.NEED_SCAN)
    assert current_wizard_step(waiting, _device(None)) == QqWizardStep.DEVICE
    unsupported = _device(NtqqProtocol.WATCH, frozenset({NtqqProtocol.WATCH}))
    assert current_wizard_step(waiting, unsupported) == QqWizardStep.DEVICE
    # 读不到设置、非纯协议：没得选，直接登录
    assert current_wizard_step(waiting, QqDeviceView(is_available=False)) == QqWizardStep.LOGIN
    assert current_wizard_step(waiting, QqDeviceView(is_available=True)) == QqWizardStep.LOGIN


def test_wizard_statuses_and_review_whitelist() -> None:
    waiting, device = QqLoginView(QqLoginStage.NEED_SCAN), _device()
    wizard = build_wizard(waiting, device)
    statuses = [item.status for item in wizard.steps]
    assert statuses == [QqStepStatus.DONE] * 3 + [QqStepStatus.CURRENT, QqStepStatus.LOCKED]
    assert [item.number for item in wizard.steps] == [1, 2, 3, 4, 5] and wizard.expanded == QqWizardStep.LOGIN
    # 回看已完成的步骤：展开它；当前或锁定的步骤：忽略
    assert build_wizard(waiting, device, QqWizardStep.DEVICE).expanded == QqWizardStep.DEVICE
    assert build_wizard(waiting, device, QqWizardStep.DONE).expanded == QqWizardStep.LOGIN
    assert build_wizard(waiting, device, QqWizardStep.LOGIN).expanded == QqWizardStep.LOGIN
    expanded = [item.step for item in build_wizard(waiting, device, QqWizardStep.TOKEN).steps if item.is_expanded]
    assert expanded == [QqWizardStep.TOKEN]


def test_online_review_opens_manage_area_for_token_and_device() -> None:
    online, device = QqLoginView(QqLoginStage.ONLINE), _device()
    for step in (QqWizardStep.TOKEN, QqWizardStep.DEVICE):
        wizard = build_wizard(online, device, step)
        assert wizard.is_manage_open and wizard.expanded == QqWizardStep.DONE
    wizard = build_wizard(online, device, QqWizardStep.CONNECT)
    assert not wizard.is_manage_open and wizard.expanded == QqWizardStep.CONNECT
    assert not build_wizard(online, device).is_manage_open


# ---------------- 页面：每种状态落在正确的步骤 ----------------


def _unreachable(fake: DeviceLlbot) -> None:
    fake.overrides["/auth-token/status"] = httpx.Response(503, json={"success": False, "message": "starting"})


def _password_required(fake: DeviceLlbot) -> None:
    fake.plain = secrets.token_hex(8)


def _locked(fake: DeviceLlbot) -> None:
    fake.plain = secrets.token_hex(8)
    fake.lock_now()


def _token_missing(fake: DeviceLlbot) -> None:
    fake.auth_token, fake.validation = "", "idle"


def _token_invalid(fake: DeviceLlbot) -> None:
    fake.validation = "invalid"


def _token_checking(fake: DeviceLlbot) -> None:
    fake.validation = "validating"


def _device_unsupported(fake: DeviceLlbot) -> None:
    fake.protocol = NtqqProtocol.WATCH.value


def _device_unknown(fake: DeviceLlbot) -> None:
    fake.protocol = "symbian"


def _qr_login(_fake: DeviceLlbot) -> None:
    return


def _account_login_phase(phase: str, **extra: object) -> Callable[[DeviceLlbot], None]:
    def setup(fake: DeviceLlbot) -> None:
        fake.protocol = NtqqProtocol.IPAD.value
        fake.login_state = {"supported": True, "phase": phase, **extra}

    return setup


def _online(fake: DeviceLlbot) -> None:
    fake.online_uin = UIN


STATE_CASES = [
    ("unreachable", _unreachable, "connect", ("还没连上 LLBot", "docker compose --profile llbot up -d llbot")),
    ("password_required", _password_required, "connect", ("需要填写 LLBot 的管理口令", 'action="/qq/password"')),
    ("locked", _locked, "connect", ("剩余约 60 分钟", "restart llbot", 'action="/qq/password"')),
    ("token_missing", _token_missing, "token", ("还没有填写", "auth.luckylillia.com", 'action="/qq/token"')),
    ("token_invalid", _token_invalid, "token", ("不能用", 'action="/qq/token"')),
    ("token_checking", _token_checking, "token", ("正在校验", "data-qq-poll")),
    ("device_unsupported", _device_unsupported, "device", ("不被你的 Auth Token 支持", 'action="/qq/device"')),
    ("device_unknown", _device_unknown, "device", ("无法识别", 'action="/qq/device"')),
    ("qr_login", _qr_login, "login", (f'src="{QRCODE}"', 'action="/qq/qrcode/refresh"', "换一种设备类型")),
    ("password_idle", _account_login_phase("idle"), "login", ('action="/qq/password-login"', "风控")),
    ("password_logging_in", _account_login_phase("logging_in"), "login", ("正在登录", 'data-phase="logging_in"')),
    (
        "password_captcha",
        _account_login_phase("captcha", captcha={"url": "https://ti.qq.com/safe/tools/captcha/x"}),
        "login",
        ("滑块验证", 'action="/qq/password-login/captcha"', 'action="/qq/password-login/cancel"'),
    ),
    (
        "password_new_device",
        _account_login_phase("new_device_qr", newDevice={"qrPng": QRCODE}),
        "login",
        ("新设备验证", 'action="/qq/password-login/new-device"'),
    ),
    ("online", _online, "done", ("已登录", 'action="/qq/logout"', 'name="confirm_replace"', 'href="/groups"')),
]


def _check_csp_and_forms(page: str) -> None:
    """严格 CSP 下能用、没有 JS 也能用：无内联脚本 / 样式 / 事件属性、不加载外部资源；每个表单都是带 CSRF 的 POST。"""
    assert INLINE_SCRIPT_PATTERN.search(page) is None
    assert INLINE_STYLE_PATTERN.search(page) is None
    assert EXTERNAL_LOAD_PATTERN.search(page) is None
    for attributes, body in FORM_PATTERN.findall(page):
        if 'role="search"' in attributes or 'method="get"' in attributes:
            continue
        action = FORM_ACTION_PATTERN.search(attributes)
        assert 'method="post"' in attributes and action is not None, attributes
        if action.group(1).startswith("/qq"):
            assert action.group(1) in QQ_POST_ROUTES, attributes
            assert 'name="csrf_token"' in body, attributes


@pytest.mark.parametrize(("name", "setup", "step", "snippets"), STATE_CASES, ids=[case[0] for case in STATE_CASES])
async def test_each_state_lands_on_its_step(
    device_web,  # noqa: F811
    name: str,
    setup: Callable[[DeviceLlbot], None],
    step: str,
    snippets: tuple[str, ...],
) -> None:
    client, fake = device_web
    setup(fake)
    response = await client.get("/qq")
    page = response.text
    assert response.status_code == 200, name
    assert CURRENT_STEP_PATTERN.findall(page) == [step], name
    assert EXPANDED_STEP_PATTERN.findall(page) == [step], name
    for snippet in snippets:
        assert snippet in page, (name, snippet)
    statuses = dict(STEP_STATUS_PATTERN.findall(page))
    order = [item.value for item in QqWizardStep]
    index = order.index(step)
    assert all(statuses[earlier] == "done" for earlier in order[:index]), name
    assert all(statuses[later] == "locked" for later in order[index + 1 :]), name
    # 页面上不出现完整 QQ 号、不回显 Token
    assert UIN not in page and (not fake.auth_token or fake.auth_token not in page)
    _check_csp_and_forms(page)


@pytest.mark.parametrize("value", ["bogus", "<script>", OUT_OF_RANGE_STEP, "DEVICE", "done"])
async def test_step_query_outside_whitelist_or_not_reviewable_is_ignored(device_web, value: str) -> None:  # noqa: F811
    client, _ = device_web
    response = await client.get("/qq", params={"step": value})
    assert response.status_code == 200
    assert EXPANDED_STEP_PATTERN.findall(response.text) == ["login"]
    assert "&lt;script&gt;" not in response.text and OUT_OF_RANGE_STEP not in response.text


async def test_step_query_reviews_done_steps(device_web) -> None:  # noqa: F811
    client, fake = device_web
    for step in ("connect", "token", "device"):
        page = (await client.get(f"/qq?step={step}")).text
        assert EXPANDED_STEP_PATTERN.findall(page) == [step] and CURRENT_STEP_PATTERN.findall(page) == ["login"]
        assert f'id="qq-step-{step}" data-status="done" data-expanded' in page
        _check_csp_and_forms(page)
    # 已登录：Token 与设备类型在「管理」区域里；管理口令仍展开第 1 步
    fake.online_uin = UIN
    page = (await client.get("/qq?step=token")).text
    assert EXPANDED_STEP_PATTERN.findall(page) == ["done"] and 'id="qq-manage" open' in page
    assert 'id="qq-manage" open' not in (await client.get("/qq")).text
    page = (await client.get("/qq?step=connect")).text
    assert EXPANDED_STEP_PATTERN.findall(page) == ["connect"] and 'action="/qq/password"' in page


async def test_wizard_forms_work_without_js(device_web) -> None:  # noqa: F811
    """无 JS：从「填写 Auth Token」开始，只靠表单提交与跳转走到「登录」。"""
    client, fake = device_web
    fake.auth_token, fake.validation = "", "idle"
    page = (await client.get("/qq")).text
    token_form = next(body for attributes, body in FORM_PATTERN.findall(page) if 'action="/qq/token"' in attributes)
    csrf = re.search(r'name="csrf_token" value="([^"]+)"', token_form)
    assert csrf is not None and 'name="auth_token"' in token_form
    new_token = secrets.token_hex(16)
    response = await client.post("/qq/token", data={"csrf_token": csrf.group(1), "auth_token": new_token})
    assert response.status_code == 303 and response.headers["location"] == "/qq?notice=token_submitted"
    page = (await client.get(response.headers["location"])).text
    assert CURRENT_STEP_PATTERN.findall(page) == ["login"] and new_token not in page
    # 回看设备类型并切换，跳回时展开第 3 步显示结果
    form = {"csrf_token": csrf.group(1), "protocol": NtqqProtocol.MACOS.value, "confirm": "yes"}
    response = await client.post("/qq/device", data=form)
    page = (await client.get(response.headers["location"])).text
    assert "设备类型已切换" in page and EXPANDED_STEP_PATTERN.findall(page) == ["device"]
