"""同步服务接上两个平台的真实客户端：从绑定、登录、读页面到落库和推送，只有网络是假的。"""

import secrets
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest

from note_cue.consts.item_consts import ItemOrigin, ItemStatus
from note_cue.consts.notify_consts import NotifyChannel, NotifyKind
from note_cue.consts.study_consts import StudyAccountState, StudyPlatform, StudyTaskState
from note_cue.consts.time_consts import MILLIS_PER_SECOND
from note_cue.manager.study.chaoxing_client import ChaoxingClient
from note_cue.manager.study.parsing import PLATFORM_TZ
from note_cue.manager.study.unipus_client import UnipusClient
from tests import test_study_chaoxing as chaoxing
from tests import test_study_unipus as unipus
from tests.fixtures.study.chaoxing_pages import detail_page, detail_url, work_item, work_page
from tests.fixtures.study.fake_platform import FakePlatform, html, no_sleep, with_cookies
from tests.study_support import CHAOXING, UNIPUS, StudyEnv, kinds, make_study_env
from tests.test_notify_service import RecordingNotifier


def _build_client(platform: StudyPlatform, http: httpx.AsyncClient, _tz: ZoneInfo) -> ChaoxingClient | UnipusClient:
    """与 ``build_study_client`` 相同，只是不真的等请求间隔。"""
    client_class = ChaoxingClient if platform is CHAOXING else UnipusClient
    return client_class(http, sleep=no_sleep)


@pytest.fixture
def notifier() -> RecordingNotifier:
    return RecordingNotifier(channel=NotifyChannel.EMAIL)


@pytest.fixture
def site() -> FakePlatform:
    return FakePlatform()


@pytest.fixture
async def env(session_factory, owner_user, notifier, site):
    study = make_study_env(session_factory, owner_user.id, [notifier], _build_client, site.transport())
    yield study
    await study.close()


def _day(days: int) -> datetime:
    """若干天后的 20:00（北京时间）；页面上的时刻只到分钟。"""
    return (datetime.now(PLATFORM_TZ) + timedelta(days=days)).replace(hour=20, minute=0, second=0, microsecond=0)


def _millis(moment: datetime) -> int:
    return int(moment.timestamp()) * MILLIS_PER_SECOND


def _detail(deadlines: dict[str, datetime]) -> Callable[[httpx.Request], httpx.Response]:
    """按 ``taskrefId`` 应答详情页。"""
    return lambda request: html(detail_page(f"截止时间：{deadlines[request.url.params['taskrefId']]:%m-%d %H:%M}"))


async def test_chaoxing_from_binding_to_submission(env: StudyEnv, notifier, site: FakePlatform) -> None:
    deadlines = {"1": _day(5), "2": _day(6)}
    first, second = (work_item(detail_url(n), title, "未提交") for n, title in ((1, "习题一"), (2, "习题二")))
    site.replies = {
        chaoxing.LOGIN: with_cookies({"status": True}, "_uid=10001; Domain=.chaoxing.com; Path=/"),
        chaoxing.COURSES: httpx.Response(200, json=chaoxing.MATH),
        chaoxing.WORKS: html(work_page(first)),
        chaoxing.DETAIL: _detail(deadlines),
    }
    await env.bind(CHAOXING)
    item = await env.item()
    assert (item.origin, item.deadline_at) == (ItemOrigin.CHAOXING, _millis(deadlines["1"]))
    assert "习题一" in item.title and kinds(notifier) == [NotifyKind.STUDY_SUMMARY]

    # 会话加密存库后能原样取回接着用，不再登录；没有变化就不推送
    notifier.messages.clear()
    await env.resync(CHAOXING)
    assert len(site.sent_to(chaoxing.LOGIN)) == 1 and notifier.messages == []

    site.replies[chaoxing.WORKS] = html(work_page(first.replace("未提交", "待批阅"), second))
    await env.resync(CHAOXING)
    done, added = await env.items()
    assert done.status == ItemStatus.DONE and added.deadline_at == _millis(deadlines["2"])
    assert kinds(notifier) == [NotifyKind.IMMEDIATE]


async def test_chaoxing_expired_session_logs_in_again(env: StudyEnv, site: FakePlatform) -> None:
    logged_in = httpx.Response(200, json=chaoxing.MATH)
    site.replies = {
        chaoxing.LOGIN: with_cookies({"status": True}, "_uid=10001; Domain=.chaoxing.com; Path=/"),
        chaoxing.COURSES: logged_in,
        chaoxing.WORKS: html(work_page(work_item(detail_url(1), "习题一", "未提交"))),
        chaoxing.DETAIL: _detail({"1": _day(5)}),
    }
    await env.bind(CHAOXING)
    site.replies[chaoxing.COURSES] = [httpx.Response(200, json={"result": 0, "msg": "请重新登录"}), logged_in]
    await env.resync(CHAOXING)
    assert len(site.sent_to(chaoxing.LOGIN)) == 2
    assert (await env.account(CHAOXING)).state == StudyAccountState.OK


def _unipus_site(deadline: datetime) -> dict[str, Any]:
    """两版各一份作业，都在 ``deadline`` 截止。"""
    task_window = {"strategies": {"start_time": int(_day(-5).timestamp()), "end_time": int(deadline.timestamp())}}
    old_row = unipus.row(1, start_time=f"{_day(-5):%Y-%m-%d %H:%M}", end_time=f"{deadline:%Y-%m-%d %H:%M:%S}")
    book = unipus.course(endTime=_millis(_day(60)))
    login = with_cookies({"code": "0", "rs": {"openid": "open-1"}}, "TGC=t1; Path=/; Secure; HttpOnly")
    return (
        unipus.CAS_ACCEPTS
        | unipus.old_site(old_row)
        | unipus.new_site(
            **{
                unipus.COURSES: unipus.ok({"courseList": [book]}),
                unipus.TIMES.format("u1"): unipus.times(t1=task_window, t2=task_window),
                unipus.LOGIN: login,
            }
        )
    )


async def test_unipus_reads_both_editions(env: StudyEnv, notifier, site: FakePlatform) -> None:
    deadline = _day(5)
    site.replies = _unipus_site(deadline)
    await env.bind(UNIPUS)
    tasks = await env.tasks(UNIPUS)
    assert set(tasks) == {"new:55:u1", "old:301:1"}
    assert {task.state for task in tasks.values()} == {StudyTaskState.TODO}
    assert [item.deadline_at for item in await env.items()] == [_millis(deadline)] * 2
    assert kinds(notifier) == [NotifyKind.STUDY_SUMMARY]


async def test_unipus_recovers_when_only_one_edition_expired(env: StudyEnv, site: FakePlatform) -> None:
    site.replies = _unipus_site(_day(5))
    await env.bind(UNIPUS)
    # 新版登录失效，统一登录也换不到新的，直到重新登录
    whole = dict(site.replies)

    def log_in(_: httpx.Request) -> httpx.Response:
        site.replies = whole
        return whole[unipus.LOGIN]

    site.replies = whole | {unipus.USER: html("", 401), unipus.CAS: html("登录"), unipus.LOGIN: log_in}
    before = (await env.account(UNIPUS)).last_complete_at
    await env.resync(UNIPUS)
    account = await env.account(UNIPUS)
    assert len(site.sent_to(unipus.LOGIN)) == 2
    assert account.state == StudyAccountState.OK and account.last_complete_at > before


async def test_no_secret_reaches_logs_or_items(env: StudyEnv, site: FakePlatform, caplog) -> None:
    caplog.set_level("DEBUG", logger="note_cue")
    cookie = secrets.token_hex(16)
    site.replies = {
        chaoxing.LOGIN: with_cookies({"status": True}, f"_uid={cookie}; Domain=.chaoxing.com; Path=/"),
        chaoxing.COURSES: httpx.Response(200, json=chaoxing.MATH),
        chaoxing.WORKS: html(work_page(work_item(detail_url(1), "习题一", "未提交"))),
        chaoxing.DETAIL: _detail({"1": _day(5)}),
    }
    who = await env.bind(CHAOXING)
    account, item = await env.account(CHAOXING), await env.item()
    stored = " ".join(str(value) for row in (account, item) for value in vars(row).values())
    assert not any(part in caplog.text + stored for part in (cookie, who.account, who.password))
