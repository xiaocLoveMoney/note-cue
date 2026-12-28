"""作业监督页、绑定流程与侧栏：各种账号状态、三种布局、筛选、表单、二维码，以及只看得到自己的数据。

平台是 ``FakeStudyPlatform``，不发任何请求；账号密码运行时随机生成。
"""

import asyncio
import re
import secrets
from collections.abc import AsyncIterator
from dataclasses import dataclass
from html import unescape
from typing import Any

import httpx
import pytest
from sqlalchemy import delete, select, update

from note_cue.api import study_routes
from note_cue.api.app import create_app
from note_cue.app_context import AppContext, build_context
from note_cue.clock import now_millis
from note_cue.consts.item_consts import ItemCategory, ItemOrigin, ItemStatus, Urgency
from note_cue.consts.study_consts import (
    BIND_MAX_PER_WINDOW,
    BLOCKED_ACCOUNT_STATES,
    MAX_COURSE_KEY_LENGTH,
    MAX_STUDY_ACCOUNT_LENGTH,
    MAX_STUDY_PASSWORD_LENGTH,
    PLATFORM_VIEWS,
    QrLoginState,
    StudyAccountState,
    StudyEdition,
    StudyPlatform,
    StudyTaskState,
    StudyView,
)
from note_cue.consts.study_page_consts import NO_STORE_HEADERS, StudyNotice
from note_cue.consts.time_consts import MILLIS_PER_MINUTE
from note_cue.labels import STUDY_ACCOUNT_LABELS
from note_cue.manager.study.http_session import RedirectBlockedError, ResponseTooLargeError
from note_cue.manager.study.types import (
    CaptchaRequiredError,
    CredentialRejectedError,
    PageChangedError,
    PlatformUnreachableError,
    QrPoll,
    StudyCredential,
)
from note_cue.model.orm import NoticeItem, StudyAccount, StudyTask
from note_cue.service.study_account_service import StudyBindingCancelledError
from tests.conftest import TEST_BASE_URL
from tests.fakes import ScriptedCompleter, TestUser, login_as, make_settings
from tests.study_support import (
    CHAOXING,
    FAKE_PNG,
    UNIPUS,
    WAIT_SECONDS,
    FakeStudyPlatform,
    hours_later,
    make_credential,
    make_session,
    remote_task,
    unit_task,
)
from tests.web_support import isolate_rate_limiters

HTTP_OK, HTTP_SEE_OTHER = 200, 303
HTTP_FORBIDDEN, HTTP_NOT_FOUND, HTTP_UNPROCESSABLE, HTTP_TOO_MANY = 403, 404, 422, 429
STEP_SECONDS = 0.005
CONSENT = "on"
FINGERPRINT_BYTES = 8
NO_TASK_CLAIMS = ("里现在没有作业", "没有待交的作业", "还没有已交的作业")
"""「没有作业」的几种说法：读不到数据时一句都不能出现。"""
PROBLEM_TITLES = {
    StudyAccountState.CREDENTIAL_REJECTED: "学习通说账号或密码不对",
    StudyAccountState.CAPTCHA_REQUIRED: "学习通要求人工验证",
    StudyAccountState.SESSION_EXPIRED: "学习通的登录失效了",
    StudyAccountState.UNREACHABLE: "现在连不上学习通",
    StudyAccountState.PAGE_CHANGED: "暂时读不了学习通",
}


@dataclass(slots=True)
class StudyWeb:
    """已登录的客户端与假平台。"""

    client: httpx.AsyncClient
    context: AppContext
    platform: FakeStudyPlatform
    user: TestUser
    csrf: str

    async def get(self, path: str, status_code: int = HTTP_OK) -> str:
        """取一页，核对状态码，返回 HTML。"""
        response = await self.client.get(path)
        assert response.status_code == status_code, (path, response.status_code)
        return response.text

    async def post(self, path: str, **fields: str) -> httpx.Response:
        """带 CSRF token 提交表单，不跟随跳转。"""
        return await self.client.post(path, data={"csrf_token": self.csrf, **fields})

    async def bind(self, platform: StudyPlatform = CHAOXING, *tasks: Any) -> Any:
        """用随机账号密码绑定，并等第一次同步跑完；返回所用的账号密码。"""
        self.platform.tasks = list(tasks)
        credential = make_credential()
        await self.context.study_accounts.bind_password(self.user.id, platform, credential)
        await self.settle(platform)
        return credential

    async def settle(self, platform: StudyPlatform = CHAOXING) -> None:
        """等这个平台的后台同步跑完。"""
        async with asyncio.timeout(WAIT_SECONDS):
            while self.context.study_sync.is_running(self.user.id, platform):
                await asyncio.sleep(STEP_SECONDS)

    async def set_account(self, platform: StudyPlatform = CHAOXING, **values: Any) -> None:
        """直接改库里的账号行。"""
        async with self.context.session_factory() as session:
            await session.execute(update(StudyAccount).where(StudyAccount.platform == platform).values(**values))
            await session.commit()

    async def wait_qr(self, state: QrLoginState) -> None:
        """等二维码走到某个状态。"""
        async with asyncio.timeout(WAIT_SECONDS):
            while (qr := self.context.study_accounts.get_qr(self.user.id)) is None or qr.state != state:
                await asyncio.sleep(STEP_SECONDS)


@pytest.fixture
async def study(tmp_path, database_url, session_factory, make_user, monkeypatch) -> AsyncIterator[StudyWeb]:
    """普通用户已登录；二维码轮询不等待。"""
    isolate_rate_limiters(monkeypatch)
    monkeypatch.setattr("note_cue.service.study_account_service.QR_POLL_SECONDS", STEP_SECONDS)
    user = await make_user()
    platform = FakeStudyPlatform()
    context = build_context(
        make_settings(tmp_path, database_url=database_url),
        completer=ScriptedCompleter(["{}"]),
        notifiers=[],
        operator_id=user.id,
        study_client_factory=platform,
    )
    transport = httpx.ASGITransport(app=create_app(context))
    try:
        async with httpx.AsyncClient(transport=transport, base_url=TEST_BASE_URL) as client:
            yield StudyWeb(client, context, platform, user, await login_as(client, user))
    finally:
        await context.close()


def _bind_fields(credential: StudyCredential) -> dict[str, str]:
    """填好的绑定表单。"""
    return {"account": credential.account, "password": credential.password, "consent": CONSENT}


def _main(html: str) -> str:
    """正文部分的可见文字，空白合并。"""
    body = re.search(r"<main.*?</main>", html, re.S).group()
    return " ".join(unescape(re.sub(r"<[^>]+>", " ", body)).split())


def _titles(html: str) -> list[str]:
    """时间列表里的作业标题，按页面上的先后。"""
    cells = re.findall(r'<span class="study-row-title">(.*?)</span>\s*<span class="study-row-deadline', html, re.S)
    return [unescape(re.sub(r"<[^>]+>", "", cell)).split()[0] for cell in cells]


def _notice(response: httpx.Response) -> str:
    """跳转地址里带的提示。"""
    assert response.status_code == HTTP_SEE_OTHER, response.status_code
    return httpx.URL(response.headers["location"]).params.get("notice", "")


# ---------------------------------------------------------------- 入口与访问控制


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/study/chaoxing"),
        ("GET", "/study/unipus/account"),
        ("GET", "/study/chaoxing/status"),
        ("GET", "/study/chaoxing/qr/image"),
        ("GET", "/study/chaoxing/qr/status"),
        ("POST", "/study/chaoxing/bind"),
        ("POST", "/study/chaoxing/qr"),
    ],
)
async def test_login_is_required(study: StudyWeb, method: str, path: str) -> None:
    study.client.cookies.clear()
    response = await study.client.request(method, path)
    assert response.status_code == HTTP_SEE_OTHER and response.headers["location"].startswith("/login")


@pytest.mark.parametrize("action", ["view", "sync", "bind", "unbind", "qr"])
async def test_every_write_checks_csrf(study: StudyWeb, action: str) -> None:
    await study.bind(CHAOXING, remote_task())
    logins = len(study.platform.logins)
    fields = {"csrf_token": secrets.token_urlsafe(), "view": StudyView.COURSES.value}
    response = await study.client.post(f"/study/chaoxing/{action}", data=fields)
    assert response.status_code == HTTP_FORBIDDEN
    assert (len(study.platform.logins), study.platform.qr_starts) == (logins, 0)
    assert (await study.context.study_accounts.get_account_view(study.user.id, CHAOXING)).is_bound


async def test_unknown_values_are_refused(study: StudyWeb) -> None:
    await study.get("/study/moodle", HTTP_NOT_FOUND)
    await study.get("/study/moodle/status", HTTP_NOT_FOUND)
    # 扫码只有学习通有
    assert (await study.post("/study/unipus/qr")).status_code in (HTTP_NOT_FOUND, 405)
    await study.get("/study/chaoxing?status=late", HTTP_UNPROCESSABLE)
    await study.get(f"/study/chaoxing?course={'x' * (MAX_COURSE_KEY_LENGTH + 1)}", HTTP_UNPROCESSABLE)
    await study.get("/study/chaoxing?notice=hello", HTTP_UNPROCESSABLE)


async def test_sidebar_counts_unfinished_tasks(study: StudyWeb) -> None:
    def badge(html: str, platform: str) -> str:
        link = re.search(rf'<a class="nav-item" href="/study/{platform}".*?</a>', html, re.S).group()
        return "".join(re.findall(r"\d+", re.sub(r"<[^>]+>", " ", link)))

    assert (badge(await study.get("/inbox"), "chaoxing"), badge(await study.get("/inbox"), "unipus")) == ("", "")
    await study.bind(CHAOXING, remote_task("a"), remote_task("b"), remote_task("c", state=StudyTaskState.SUBMITTED))
    page = await study.get("/study/chaoxing")
    assert (badge(page, "chaoxing"), badge(page, "unipus")) == ("2", "")
    assert re.search(r'href="/study/chaoxing" aria-current="page"', page)


# ---------------------------------------------------------------- 监督页


async def test_list_groups_tasks_and_filters_by_tab_and_course(study: StudyWeb) -> None:
    await study.bind(
        CHAOXING,
        remote_task("late", title="逾期的", deadline_at=hours_later(-30)),
        remote_task("soon", title="快到的", deadline_at=hours_later(5), course_key="c2", course_name="电路分析"),
        remote_task("back", title="退回的", state=StudyTaskState.RETURNED, deadline_at=hours_later(24 * 40)),
        remote_task("done", title="交了的", state=StudyTaskState.SUBMITTED),
        remote_task("odd", title="看不懂的", state=StudyTaskState.UNKNOWN, deadline_at=None),
    )
    page = await study.get("/study/chaoxing")
    assert _titles(page) == ["逾期的", "快到的", "退回的"]
    text = _main(page)
    assert "已逾期" in text and "退回重做" in text and re.search(r"还有 [45] 小时", text)
    assert re.search(r"待交 3 24 小时内 1 已逾期 1 本周已交 0", text)

    assert _titles(await study.get("/study/chaoxing?status=submitted")) == ["交了的"]
    assert _titles(await study.get("/study/chaoxing?status=all")) == [
        "逾期的",
        "快到的",
        "退回的",
        "交了的",
        "看不懂的",
    ]
    picked = await study.get("/study/chaoxing?course=c2")
    assert _titles(picked) == ["快到的"] and re.search(r'<option value="c2" selected>电路分析', picked)
    # 换标签时保留课程
    assert 'href="/study/chaoxing?status=submitted&amp;course=c2"' in picked
    missing = _main(await study.get("/study/chaoxing?course=nope"))
    assert "没有找到这门课" in missing and "看全部课程" in missing


async def test_course_cards_and_unit_table(study: StudyWeb) -> None:
    done = {"state": StudyTaskState.SUBMITTED, "done_count": 4}
    old = {"edition": StudyEdition.UNIPUS_OLD, "course_key": "old", "course_name": "读写教程"}
    await study.bind(
        UNIPUS,
        unit_task("u1", course_name="视听说教程", **done),
        unit_task("u2", course_name="视听说教程", title="Unit 2", deadline_at=None),
        remote_task("o1", title="翻译练习", **old),
    )
    # U校园默认就是单元进度
    units = await study.get("/study/unipus?status=all")
    text = _main(units)
    assert "视听说教程 新版" in text and "必修 5/8" in text and "读写教程 旧版" in text and "作业 0/1" in text
    assert re.search(r"Unit 1 4/4 已完成", text) and re.search(r"Unit 2 1/4 .*?未设截止时间", text)
    assert units.count("<table") == 2 and '<progress class="study-progress" max="4" value="1"' in units

    response = await study.post("/study/unipus/view", view="courses", status="all")
    assert response.headers["location"] == "/study/unipus?status=all"
    cards = await study.get("/study/unipus?status=all")
    assert '<div class="study-cards">' in cards and "<table" not in cards
    # 每个平台各记各的
    assert await study.context.user_settings.get_study_view(study.user.id, CHAOXING) == StudyView.LIST


async def test_view_is_remembered_and_checked_per_platform(study: StudyWeb) -> None:
    await study.bind(CHAOXING, remote_task())
    page = await study.get("/study/chaoxing")
    assert re.findall(r'name="view" value="([a-z]+)"', page) == [view.value for view in PLATFORM_VIEWS[CHAOXING]]
    response = await study.post("/study/chaoxing/view", view="courses", status="submitted", course="a&b")
    assert response.headers["location"] == "/study/chaoxing?status=submitted&course=a%26b"
    assert 'value="courses" aria-pressed="true"' in await study.get("/study/chaoxing")
    # 学习通没有单元进度；不认识的取值一样是 422，选过的不变
    for view in ("units", "grid"):
        assert (await study.post("/study/chaoxing/view", view=view)).status_code == HTTP_UNPROCESSABLE
    assert await study.context.user_settings.get_study_view(study.user.id, CHAOXING) == StudyView.COURSES


async def test_platform_text_is_escaped_and_links_are_https_only(study: StudyWeb) -> None:
    attack = "<img src=x onerror=alert(1)>"
    await study.bind(
        CHAOXING,
        remote_task("a", title=attack, course_name=attack, url="https://example.com/a?x=1&y=2"),
        remote_task("b", url="javascript:alert(1)"),
    )
    for view in PLATFORM_VIEWS[CHAOXING]:
        await study.post("/study/chaoxing/view", view=view.value)
        page = await study.get("/study/chaoxing")
        assert "<img src=x" not in page and "&lt;img src=x" in page and "javascript:" not in page
    await study.post("/study/chaoxing/view", view="list")
    links = re.findall(r'<a class="icon-btn study-open"[^>]*>', await study.get("/study/chaoxing"))
    assert len(links) == 1 and 'href="https://example.com/a?x=1&amp;y=2"' in links[0]
    assert 'rel="noopener noreferrer"' in links[0]


async def test_empty_platform_says_there_is_nothing(study: StudyWeb) -> None:
    await study.bind()
    assert "学习通里现在没有作业" in _main(await study.get("/study/chaoxing"))
    await study.bind(UNIPUS, unit_task(state=StudyTaskState.SUBMITTED, done_count=4))
    await study.post("/study/unipus/view", view="list")
    assert "没有待交的作业" in _main(await study.get("/study/unipus"))


# ---------------------------------------------------------------- 账号状态


@pytest.mark.parametrize("state", PROBLEM_TITLES)
@pytest.mark.parametrize("is_synced", [True, False])
async def test_problems_are_never_shown_as_no_homework(
    study: StudyWeb, state: StudyAccountState, is_synced: bool
) -> None:
    """读不到数据时要说清楚出了什么事、数据到什么时候为止，不能让人以为没有作业。"""
    await study.bind()
    synced_at = now_millis() - 5 * MILLIS_PER_MINUTE if is_synced else None
    await study.set_account(state=state, last_success_at=synced_at)
    page = await study.get("/study/chaoxing")
    text = _main(page)
    assert PROBLEM_TITLES[state] in text and STUDY_ACCOUNT_LABELS[state] in text
    assert not any(claim in text for claim in NO_TASK_CLAIMS), text
    assert ("数据截至" in text, "还没有读到过作业" in text) == (is_synced, not is_synced)
    # 从没读到过时不写「待交 0」
    assert ('<dl class="study-stats">' in page) == is_synced
    is_blocked = state in BLOCKED_ACCOUNT_STATES
    assert ('href="/study/chaoxing/account">重新登录</a>' in page) == is_blocked
    assert ('action="/study/chaoxing/sync"' in page) != is_blocked


async def test_problem_keeps_the_last_known_tasks(study: StudyWeb) -> None:
    await study.bind(CHAOXING, remote_task(title="上次读到的"))
    await study.set_account(state=StudyAccountState.UNREACHABLE)
    page = await study.get("/study/chaoxing")
    assert _titles(page) == ["上次读到的"] and "之后有没有新作业还不知道" in _main(page)


@pytest.mark.parametrize("has_password", [True, False])
async def test_courses_missing_for_hours_are_mentioned(study: StudyWeb, has_password: bool) -> None:
    """状态正常但一直没读全：提醒可能不全，数据照常显示；有密码的会自动重登，不叫用户去登录。"""
    await study.bind(CHAOXING, remote_task(title="读到的"))
    incomplete = {"last_complete_at": hours_later(-24 * 3), "bound_at": hours_later(-24 * 3)}
    await study.set_account(**incomplete, **({} if has_password else {"account_cipher": "", "password_cipher": ""}))
    assert (await study.context.study_accounts.get_account_view(study.user.id, CHAOXING)).is_partial
    page = await study.get("/study/chaoxing")
    text = _main(page)
    assert "这里的作业可能不全" in text and "有一部分课程一直没读到，请以学习通上的为准" in text
    assert STUDY_ACCOUNT_LABELS[StudyAccountState.OK] in text and _titles(page) == ["读到的"]
    assert 'role="alert"' not in page
    assert ("重新扫码" in text) != has_password and "重新登录" not in text
    # 一条也没读到时，也不能说成没有作业
    async with study.context.session_factory() as session:
        await session.execute(delete(StudyTask))
        await session.commit()
    empty = _main(await study.get("/study/chaoxing"))
    assert "没有读到待交的作业，但有课程一直没读到" in empty and not any(claim in empty for claim in NO_TASK_CLAIMS)


@pytest.mark.parametrize("state", [StudyAccountState.OK, StudyAccountState.SESSION_EXPIRED])
async def test_unipus_never_suggests_scanning(study: StudyWeb, state: StudyAccountState) -> None:
    """U校园没有扫码登录：密码不在了也只说重新登录。"""
    await study.bind(UNIPUS, unit_task())
    long_ago = hours_later(-24 * 3)
    await study.set_account(UNIPUS, state=state, password_cipher="", last_complete_at=long_ago, bound_at=long_ago)
    text = _main(await study.get("/study/unipus"))
    assert "重新登录" in text and "扫" not in text


async def test_complete_sync_has_no_partial_hint(study: StudyWeb) -> None:
    await study.bind(CHAOXING, remote_task())
    assert not (await study.context.study_accounts.get_account_view(study.user.id, CHAOXING)).is_partial
    assert "可能不全" not in _main(await study.get("/study/chaoxing"))


async def test_expired_qr_login_asks_to_scan_again(study: StudyWeb) -> None:
    await study.bind()
    await study.set_account(state=StudyAccountState.SESSION_EXPIRED, account_cipher="", password_cipher="")
    text = _main(await study.get("/study/chaoxing"))
    assert "重新扫码" in text and "重新登录" not in text


async def test_first_sync_waits_with_and_without_scripts(study: StudyWeb) -> None:
    study.platform.fetch_gate = asyncio.Event()
    credential = make_credential()
    response = await study.post("/study/chaoxing/bind", **_bind_fields(credential))
    assert _notice(response) == StudyNotice.BOUND
    page = await study.get(response.headers["location"])
    text = _main(page)
    assert "绑定好了" in text and "正在第一次读取作业" in text and "刷新" in text
    assert not any(claim in text for claim in NO_TASK_CLAIMS)
    assert 'data-study-watch="/study/chaoxing/status"' in page and 'data-running="true"' in page

    status = await study.client.get("/study/chaoxing/status")
    assert status.json() == {"state": "first_sync", "is_running": True, "last_success_at": None}
    assert status.headers["cache-control"] == NO_STORE_HEADERS["Cache-Control"]
    study.platform.fetch_gate.set()
    await study.settle()
    done = await study.client.get("/study/chaoxing/status")
    assert (done.json()["state"], done.json()["is_running"]) == ("ok", False) and done.json()["last_success_at"]
    # 读完之后，旧地址上的「绑定好了，正在读取」不再显示，也不再轮询
    page = await study.get(response.headers["location"])
    assert "绑定好了" not in page and "data-study-watch" not in page


# ---------------------------------------------------------------- 立即同步


async def test_sync_now_runs_once_then_cools_down(study: StudyWeb) -> None:
    await study.bind(CHAOXING, remote_task())
    fetches = len(study.platform.fetches)
    first = await study.post("/study/chaoxing/sync", status="all", course="course-1")
    assert _notice(first) == StudyNotice.SYNC_STARTED
    assert first.headers["location"].startswith("/study/chaoxing?status=all&course=course-1&")
    await study.settle()
    assert len(study.platform.fetches) == fetches + 1
    assert _notice(await study.post("/study/chaoxing/sync")) == StudyNotice.SYNC_COOLDOWN
    assert len(study.platform.fetches) == fetches + 1
    # 两个平台各自冷却
    await study.bind(UNIPUS, unit_task())
    assert _notice(await study.post("/study/unipus/sync")) == StudyNotice.SYNC_STARTED
    await study.settle(UNIPUS)


async def test_sync_now_does_not_touch_blocked_or_unbound_accounts(study: StudyWeb) -> None:
    unbound = await study.post("/study/chaoxing/sync")
    assert unbound.headers["location"] == "/study/chaoxing"
    await study.bind()
    fetches, logins = len(study.platform.fetches), len(study.platform.logins)
    for state in BLOCKED_ACCOUNT_STATES:
        await study.set_account(state=state)
        assert _notice(await study.post("/study/chaoxing/sync")) == StudyNotice.SYNC_BLOCKED
    await study.settle()
    assert (len(study.platform.fetches), len(study.platform.logins)) == (fetches, logins)


# ---------------------------------------------------------------- 绑定、重新登录与解绑


async def test_unbound_page_is_the_binding_form(study: StudyWeb) -> None:
    page = await study.get("/study/chaoxing")
    text = _main(page)
    assert "未绑定" in text and "显示二维码" in text and "部署者技术上能够解开" in text
    assert re.search(r'type="password" name="password" required maxlength="128" autocomplete="off"', page)
    # 打开页面本身不访问平台
    assert study.platform.qr_starts == 0
    unipus = await study.get("/study/unipus")
    assert 'action="/study/unipus/bind"' in unipus and "扫码绑定" not in unipus and "/qr" not in _main(unipus)


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"account": "  "}, "请填写账号"),
        ({"account": "9" * (MAX_STUDY_ACCOUNT_LENGTH + 1)}, "账号太长"),
        ({"account": "a\x00b"}, "不能识别的字符"),
        ({"password": ""}, "请填写密码"),
        ({"password": "p" * (MAX_STUDY_PASSWORD_LENGTH + 1)}, "密码太长"),
        ({"consent": ""}, "请先勾选"),
    ],
)
async def test_bad_binding_form_is_explained_without_logging_in(
    study: StudyWeb, changes: dict[str, str], message: str
) -> None:
    fields = {**_bind_fields(make_credential()), **changes}
    response = await study.post("/study/chaoxing/bind", **fields)
    assert response.status_code == HTTP_UNPROCESSABLE and message in response.text
    assert 'aria-invalid="true"' in response.text and study.platform.logins == []
    if fields["password"]:
        assert fields["password"] not in response.text


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (CredentialRejectedError(), "学习通说账号或密码不对"),
        (CaptchaRequiredError(), "学习通要求人工验证"),
        (PageChangedError(), "学习通的登录页面变了"),
        (RedirectBlockedError(), "学习通的登录页面变了"),
        (ResponseTooLargeError(), "学习通的登录页面变了"),
        (PlatformUnreachableError(), "现在连不上学习通，账号密码还没有核对"),
    ],
)
async def test_failed_login_keeps_the_account_but_not_the_password(
    study: StudyWeb, error: Exception, message: str
) -> None:
    study.platform.login_errors = [error]
    credential = make_credential()
    response = await study.post("/study/chaoxing/bind", **_bind_fields(credential))
    assert response.status_code == HTTP_UNPROCESSABLE and message in response.text
    assert f'value="{credential.account}"' in response.text and credential.password not in response.text
    assert not (await study.context.study_accounts.get_account_view(study.user.id, CHAOXING)).is_bound


async def test_unbinding_while_logging_in_wins(study: StudyWeb, monkeypatch) -> None:
    async def cancelled(*_args: object) -> None:
        raise StudyBindingCancelledError("x")

    monkeypatch.setattr(study.context.study_accounts, "bind_password", cancelled)
    response = await study.post("/study/chaoxing/bind", **_bind_fields(make_credential()))
    assert response.headers["location"] == "/study/chaoxing?notice=unbound"


async def test_binding_attempts_are_limited_per_user(study: StudyWeb) -> None:
    study.platform.login_errors = [CredentialRejectedError() for _ in range(BIND_MAX_PER_WINDOW + 1)]

    async def attempt(platform: str) -> int:
        credential = make_credential()
        response = await study.post(f"/study/{platform}/bind", **_bind_fields(credential))
        assert credential.password not in response.text
        return response.status_code

    # 两个平台合计；没填对格式的不计
    await study.post("/study/chaoxing/bind")
    codes = [await attempt("chaoxing" if index % 2 else "unipus") for index in range(BIND_MAX_PER_WINDOW)]
    assert set(codes) == {HTTP_UNPROCESSABLE}
    assert await attempt("chaoxing") == HTTP_TOO_MANY
    assert len(study.platform.logins) == BIND_MAX_PER_WINDOW


async def test_account_page_masks_the_account_and_refuses_another_one(study: StudyWeb) -> None:
    credential = await study.bind(CHAOXING, remote_task())
    page = await study.get("/study/chaoxing/account")
    account = credential.account
    assert f"{account[:3]}****{account[-4:]}" in page and account not in page and credential.password not in page
    assert "解绑学习通" in page and "重新登录" in page

    other = make_credential()
    response = await study.post("/study/chaoxing/bind", **_bind_fields(other))
    assert response.status_code == HTTP_UNPROCESSABLE and "这不是之前绑定的那个账号" in response.text
    assert _titles(await study.get("/study/chaoxing")) == [remote_task().title.split()[0]]


async def test_unbind_removes_everything_and_can_be_repeated(study: StudyWeb) -> None:
    await study.bind(CHAOXING, remote_task())
    assert _notice(await study.post("/study/chaoxing/unbind")) == StudyNotice.UNBOUND
    async with study.context.session_factory() as session:
        assert not list(await session.scalars(select(StudyAccount))) and not list(
            await session.scalars(select(StudyTask))
        )
    assert "未绑定" in _main(await study.get("/study/chaoxing/account"))
    again = await study.post("/study/chaoxing/unbind")
    assert again.headers["location"] == "/study/chaoxing"


async def test_pages_and_logs_never_carry_credentials(study: StudyWeb, caplog) -> None:
    caplog.set_level("DEBUG")
    credential = await study.bind(CHAOXING, remote_task())
    paths = ("/study/chaoxing", "/study/chaoxing/account", "/study/chaoxing/status", "/inbox", "/settings")
    pages = "".join([await study.get(path) for path in paths])
    async with study.context.session_factory() as session:
        saved = await session.scalar(select(StudyAccount))
    for secret in (credential.account, credential.password, saved.password_cipher, saved.session_cipher):
        assert secret and secret not in pages and secret not in caplog.text


# ---------------------------------------------------------------- 扫码


async def test_qr_shows_image_and_progress_then_binds(study: StudyWeb) -> None:
    await study.get("/study/chaoxing/qr/image", HTTP_NOT_FOUND)
    await study.get("/study/chaoxing/qr/status", HTTP_NOT_FOUND)
    response = await study.post("/study/chaoxing/qr")
    assert response.headers["location"] == "/study/chaoxing"
    page = await study.get("/study/chaoxing")
    assert 'src="/study/chaoxing/qr/image"' in page and "用学习通 App 扫码并确认" in page
    assert 'data-state="waiting"' in page and "刷新" in _main(page)
    image = await study.client.get("/study/chaoxing/qr/image")
    assert (image.content, image.headers["content-type"], image.headers["cache-control"]) == (
        FAKE_PNG,
        "image/png",
        "no-store",
    )
    status = await study.client.get("/study/chaoxing/qr/status")
    assert status.json()["state"] == "waiting" and status.headers["cache-control"] == "no-store"
    assert set(status.json()) == {"state", "expires_at"}

    study.platform.qr_polls.append(QrPoll(QrLoginState.SCANNED))
    await study.wait_qr(QrLoginState.SCANNED)
    study.platform.qr_polls.append(QrPoll(QrLoginState.CONFIRMED, make_session()))
    await study.wait_qr(QrLoginState.CONFIRMED)
    await study.settle()
    # 用完的二维码不再给图
    await study.get("/study/chaoxing/qr/image", HTTP_NOT_FOUND)
    assert "没有保存密码" in _main(await study.get("/study/chaoxing/account"))


@pytest.mark.parametrize(
    ("state", "text"), [(QrLoginState.EXPIRED, "二维码过期了"), (QrLoginState.CANCELLED, "没有登录成功")]
)
async def test_finished_qr_offers_a_new_one(study: StudyWeb, state: QrLoginState, text: str) -> None:
    study.platform.qr_polls = [QrPoll(state)]
    await study.post("/study/chaoxing/qr")
    await study.wait_qr(state)
    page = await study.get("/study/chaoxing")
    assert text in _main(page) and "换一张" in _main(page) and "/qr/image" not in page


async def test_scanning_with_another_account_says_so(study: StudyWeb) -> None:
    """扫的不是原来的账号：说清楚要先解绑，不能说成取消或没有登录成功。"""
    study.platform.user_key = secrets.token_hex()
    await study.bind(CHAOXING, remote_task())
    study.platform.qr_polls = [QrPoll(QrLoginState.CONFIRMED, make_session(secrets.token_hex()))]
    response = await study.post("/study/chaoxing/qr")
    assert response.headers["location"] == "/study/chaoxing/account"
    await study.wait_qr(QrLoginState.CANCELLED)
    text = _main(await study.get("/study/chaoxing/account"))
    assert "扫码的不是之前绑定的那个账号" in text and "先解绑" in text
    assert "没有登录成功" not in text and "取消" not in text


async def test_qr_failure_and_cooldown(study: StudyWeb) -> None:
    study.platform.qr_error = PlatformUnreachableError()
    failed = await study.post("/study/chaoxing/qr")
    assert _notice(failed) == StudyNotice.QR_FAILED
    assert "没有取到二维码" in _main(await study.get(failed.headers["location"]))
    study.platform.qr_error = None
    assert _notice(await study.post("/study/chaoxing/qr")) == StudyNotice.QR_COOLDOWN
    assert study.platform.qr_starts == 1


async def test_qr_of_an_unexpected_type_is_not_served(study: StudyWeb, monkeypatch) -> None:
    monkeypatch.setattr(study_routes, "QR_MEDIA_TYPES", frozenset({"image/jpeg"}))
    await study.post("/study/chaoxing/qr")
    await study.get("/study/chaoxing/qr/image", HTTP_NOT_FOUND)


# ---------------------------------------------------------------- 只看得到自己的


async def test_other_users_see_nothing(study: StudyWeb, make_user) -> None:
    credential = await study.bind(CHAOXING, remote_task(title="我的作业"))
    await study.post("/study/chaoxing/qr")
    stranger = await make_user()
    study.client.cookies.clear()
    study.csrf = await login_as(study.client, stranger)
    for path in ("/study/chaoxing", "/study/chaoxing/account", "/study/chaoxing?status=all"):
        page = await study.get(path)
        assert "未绑定" in page and "我的作业" not in page and credential.account[:3] + "****" not in page
        assert "/qr/image" not in page
    assert (await study.client.get("/study/chaoxing/status")).json()["state"] == "unbound"
    await study.get("/study/chaoxing/qr/image", HTTP_NOT_FOUND)
    await study.get("/study/chaoxing/qr/status", HTTP_NOT_FOUND)
    await study.post("/study/chaoxing/unbind")
    assert (await study.context.study_accounts.get_account_view(study.user.id, CHAOXING)).is_bound


# ---------------------------------------------------------------- 平台事务的详情与归档


async def test_study_item_detail_and_archive(study: StudyWeb) -> None:
    now = now_millis()
    async with study.context.session_factory() as session:
        items = [
            NoticeItem(
                user_id=study.user.id,
                title=title,
                summary="",
                category=ItemCategory.DEADLINE,
                urgency=Urgency.DIGEST,
                confidence=1.0,
                fingerprint=secrets.token_hex(FINGERPRINT_BYTES),
                origin=ItemOrigin.CHAOXING,
                status=status,
                deadline_at=hours_later(30),
                gmt_create=now,
                gmt_modified=now,
            )
            for title, status in (("要交的", ItemStatus.CONFIRMED), ("做完的", ItemStatus.DONE))
        ]
        session.add_all(items)
        await session.commit()
        active_id, done_id = (item.id for item in items)
    active = await study.get(f"/items/{active_id}")
    text = _main(active)
    assert 'href="/study/chaoxing"' in active and "学习通" in text
    # 不是从群消息识别来的，没有原消息与置信度可看
    assert "置信度" not in text and "来源消息" not in text
    assert "已完成" in _main(await study.get(f"/items/{done_id}"))
    archive = await study.get("/archive")
    assert "做完的" in _main(archive) and "要交的" not in _main(archive) and 'title="恢复' in archive
    assert "做完的" not in _main(await study.get("/inbox"))
