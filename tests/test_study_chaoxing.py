"""学习通客户端：登录、扫码、作业列表、截止时间与失效识别。全部对着假平台，不连真实网站。"""

import asyncio
import base64
import logging
import secrets
from datetime import datetime
from urllib.parse import parse_qs

import httpx
import pytest
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from note_cue.consts.chaoxing_consts import DETAIL_MAX_REQUESTS, LOGIN_FORM_CIPHER_SEED
from note_cue.consts.study_consts import QrLoginState, StudyTaskState
from note_cue.consts.time_consts import MILLIS_PER_DAY, MILLIS_PER_HOUR, MILLIS_PER_MINUTE
from note_cue.manager.study.chaoxing_client import ChaoxingClient
from note_cue.manager.study.chaoxing_parser import (
    parse_countdown,
    parse_courses,
    parse_detail,
    parse_work_list,
)
from note_cue.manager.study.parsing import PLATFORM_TZ
from note_cue.manager.study.types import (
    CaptchaRequiredError,
    CredentialRejectedError,
    FetchResult,
    KnownTask,
    PageChangedError,
    PlatformUnreachableError,
    SessionExpiredError,
    StudyCookie,
    StudyCredential,
    StudySession,
)
from tests.fixtures.study.chaoxing_pages import (
    EMPTY_WORK_PAGE,
    LOGIN_PAGE,
    PNG,
    courses,
    detail_page,
    detail_url,
    qr_page,
    work_item,
    work_page,
)
from tests.fixtures.study.fake_platform import FakePlatform, html, no_sleep, redirect, with_cookies

LOGIN = "passport2.chaoxing.com/fanyalogin"
LOGIN_HTML = "passport2.chaoxing.com/login"
QR_PAGE = "passport2.chaoxing.com/cloudscanlogin"
QR_IMAGE = "passport2.chaoxing.com/createqr"
QR_STATUS = "passport2.chaoxing.com/getauthstatus"
QR_LANDING = "v1.chaoxing.com/backSchool/toLogin"
COURSES = "mooc1-api.chaoxing.com/mycourse/backclazzdata"
WORKS = "mooc1-api.chaoxing.com/work/stu-work"
DETAIL = "mooc1-api.chaoxing.com/mooc-ans/android/mtaskmsgspecial"
MATH = courses((101, 201, "高等数学（上）"))
KEY = "cx:task:101:{}"


def millis(text: str) -> int:
    return int(datetime.fromisoformat(text).replace(tzinfo=PLATFORM_TZ).timestamp() * 1000)


NOW = millis("2026-12-28T10:00:30")


def make_client(platform: FakePlatform, **options: float) -> ChaoxingClient:
    return ChaoxingClient(platform.client(), clock=lambda: NOW, sleep=no_sleep, **options)


def make_session(user_key: str = "10001") -> StudySession:
    return StudySession((StudyCookie("_uid", user_key, "chaoxing.com"),), user_key)


def credential() -> StudyCredential:
    return StudyCredential(secrets.token_hex(6), secrets.token_hex(8))


async def fetch(
    works: str, known: dict[str, KnownTask] | None = None, detail: object = None, **options: float
) -> tuple[FetchResult, FakePlatform]:
    platform = FakePlatform({COURSES: httpx.Response(200, json=MATH), WORKS: html(works)})
    if detail is not None:
        platform.replies[DETAIL] = detail
    result = await make_client(platform, **options).fetch(make_session(), known or {})
    return result, platform


# ---- 账号密码登录 ----


async def test_login_encodes_form_and_returns_session() -> None:
    who = credential()
    platform = FakePlatform(
        {
            LOGIN: with_cookies({"status": True}, "_uid=10001; Domain=.chaoxing.com; Path=/", "route=r1"),
            COURSES: httpx.Response(200, json=MATH),
        }
    )
    session = await make_client(platform).login(who)
    request = platform.requests[0]
    form = {name: values[0] for name, values in parse_qs(request.content.decode()).items()}
    for name, expected in (("uname", who.account), ("password", who.password)):
        cipher = Cipher(algorithms.AES(LOGIN_FORM_CIPHER_SEED), modes.CBC(LOGIN_FORM_CIPHER_SEED)).decryptor()
        plain = cipher.update(base64.b64decode(form[name])) + cipher.finalize()
        assert plain[: -plain[-1]].decode() == expected
    assert (form["fid"], form["t"]) == ("-1", "true")
    assert "Mozilla/5.0" in request.headers["user-agent"]
    assert session.user_key == "10001"
    # route 只属于登录站点，不会发给作业接口
    assert platform.sent_to(COURSES)[0].headers["cookie"] == "_uid=10001"


@pytest.mark.parametrize(
    ("payload", "error"),
    [
        ({"status": False, "msg2": "用户名或密码错误"}, CredentialRejectedError),
        ({"status": False, "msg2": "密码错误次数过多，请稍后再试"}, CredentialRejectedError),
        ({"status": False, "msg2": "请输入验证码"}, CaptchaRequiredError),
        ({"status": False, "msg2": "请先完成短信验证后再使用密码登录"}, CaptchaRequiredError),
        ({"status": False, "msg2": "操作过于频繁"}, PlatformUnreachableError),
        ({"status": False, "msg2": "没见过的原因"}, PageChangedError),
        ({"status": False}, PageChangedError),
        ({"ok": 1}, PageChangedError),
        ([], PageChangedError),
    ],
)
async def test_login_refused(payload: object, error: type[Exception]) -> None:
    who = credential()
    with pytest.raises(error) as caught:
        await make_client(FakePlatform({LOGIN: httpx.Response(200, json=payload)})).login(who)
    assert type(caught.value) is error
    assert who.account not in str(caught.value)


async def test_login_html_or_server_error() -> None:
    with pytest.raises(PageChangedError):
        await make_client(FakePlatform({LOGIN: html("<html>403</html>")})).login(credential())
    with pytest.raises(PlatformUnreachableError):
        await make_client(FakePlatform({LOGIN: html("", 502)})).login(credential())
    with pytest.raises(PlatformUnreachableError):
        await make_client(FakePlatform({LOGIN: httpx.ReadTimeout("x")})).login(credential())


async def test_login_not_recognized_by_course_api() -> None:
    platform = FakePlatform({LOGIN: with_cookies({"status": True}), COURSES: html(LOGIN_PAGE)})
    with pytest.raises(PageChangedError):
        await make_client(platform).login(credential())


async def test_nothing_sensitive_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="httpx")  # 与 main.py 一致
    caplog.set_level(logging.DEBUG)  # 放在后面：前一句会连带调高 caplog 自己的级别
    who, value, signature = credential(), secrets.token_hex(8), secrets.token_hex(8)
    platform = FakePlatform(
        {
            LOGIN: with_cookies({"status": True}, f"_uid=10001{value}; Domain=.chaoxing.com"),
            COURSES: httpx.Response(200, json=MATH),
            WORKS: html(work_page(work_item(detail_url(1, enc=signature), "习题", "未提交"))),
            DETAIL: httpx.ConnectError(signature),
        }
    )
    client = make_client(platform)
    session = await client.login(who)
    result = await client.fetch(session, {})
    shown = caplog.text + repr(session) + repr(result.session) + repr(client)
    assert "chaoxing detail failed" in shown
    assert not any(part in shown for part in (who.account, who.password, value, signature))
    assert signature not in repr(result)


# ---- 扫码 ----


async def test_qr_ticket() -> None:
    uuid, enc = secrets.token_hex(16), secrets.token_hex(16)
    platform = FakePlatform(
        {
            QR_PAGE: html(qr_page(uuid, enc), **{"set-cookie": "JSESSIONID=j1; Path=/; HttpOnly"}),
            QR_IMAGE: httpx.Response(200, content=PNG, headers={"content-type": "image/jpeg"}),
        }
    )
    ticket = await make_client(platform).start_qr()
    assert (ticket.uuid, ticket.enc, ticket.image) == (uuid, enc, PNG)
    # 平台把 PNG 标成 jpeg，以文件头为准
    assert ticket.media_type == "image/png"
    assert platform.sent_to(QR_IMAGE)[0].headers["cookie"] == "JSESSIONID=j1"
    assert uuid not in repr(ticket)
    assert enc not in repr(ticket)


@pytest.mark.parametrize(
    ("page", "image"),
    [
        ("<html></html>", PNG),
        (qr_page("a b<script>", "x" * 32), PNG),
        (qr_page("u" * 32, "e" * 32), b"<html>404</html>"),
        (qr_page("u" * 32, "e" * 32), PNG + b"\x00" * 300_000),
    ],
)
async def test_qr_page_changed(page: str, image: bytes) -> None:
    platform = FakePlatform({QR_PAGE: html(page), QR_IMAGE: httpx.Response(200, content=image)})
    with pytest.raises(PageChangedError):
        await make_client(platform).start_qr()


async def make_ticket(platform: FakePlatform):
    platform.replies[QR_PAGE] = html(qr_page("u" * 32, "e" * 32), **{"set-cookie": "JSESSIONID=j1; Path=/"})
    platform.replies[QR_IMAGE] = httpx.Response(200, content=PNG)
    return await make_client(platform).start_qr()


@pytest.mark.parametrize(
    ("kind", "state"),
    [
        ("3", QrLoginState.WAITING),
        (3, QrLoginState.WAITING),
        ("4", QrLoginState.SCANNED),
        ("2", QrLoginState.EXPIRED),
        ("6", QrLoginState.CANCELLED),
    ],
)
async def test_qr_progress(kind: object, state: QrLoginState) -> None:
    platform = FakePlatform({QR_STATUS: html(f'{{"mes":"x","type":"{kind}","status":false}}')})
    poll = await make_client(platform).poll_qr(await make_ticket(platform))
    assert (poll.state, poll.session) == (state, None)
    request = platform.sent_to(QR_STATUS)[0]
    assert request.headers["cookie"] == "JSESSIONID=j1"
    assert request.headers["x-requested-with"] == "XMLHttpRequest"


@pytest.mark.parametrize("body", ['{"type":"1","status":false}', '{"type":"9","status":false}', "{}", "<html>"])
async def test_qr_unknown_progress(body: str) -> None:
    platform = FakePlatform({QR_STATUS: html(body)})
    with pytest.raises(PageChangedError):
        await make_client(platform).poll_qr(await make_ticket(platform))


@pytest.mark.parametrize("landing", ["https://i.chaoxing.com/base", "https://portal.school.example/"])
async def test_qr_confirmed(landing: str) -> None:
    platform = FakePlatform(
        {
            QR_STATUS: with_cookies({"status": True}, "_uid=10001; Domain=.chaoxing.com; Path=/"),
            QR_LANDING: redirect(landing, "UID=10001; Domain=.chaoxing.com; Path=/"),
            "i.chaoxing.com/base": html("ok", **{"set-cookie": "late=1; Domain=.chaoxing.com; Path=/"}),
            COURSES: httpx.Response(200, json=MATH),
        }
    )
    poll = await make_client(platform).poll_qr(await make_ticket(platform))
    assert poll.state is QrLoginState.CONFIRMED
    assert poll.session.user_key == "10001"
    names = {cookie.name for cookie in poll.session.cookies}
    assert {"_uid", "UID"} <= names
    assert ("late" in names) == ("i.chaoxing.com" in landing)
    assert all(request.url.host.endswith("chaoxing.com") for request in platform.requests)


async def test_qr_confirmed_but_session_unusable() -> None:
    platform = FakePlatform(
        {
            QR_STATUS: httpx.Response(200, json={"status": True}),
            QR_LANDING: html("ok"),
            COURSES: httpx.Response(200, json={"result": 0, "msg": "请重新登录"}),
        }
    )
    with pytest.raises(PageChangedError):
        await make_client(platform).poll_qr(await make_ticket(platform))


# ---- 会话失效与结构变化 ----


LOGGED_OUT_REPLIES = [html(LOGIN_PAGE), redirect("http://passport2.chaoxing.com/login?refer=x"), html("", 401)]


@pytest.mark.parametrize(
    ("target", "reply"),
    [
        *((COURSES, reply) for reply in LOGGED_OUT_REPLIES),
        *((WORKS, reply) for reply in LOGGED_OUT_REPLIES),
        (COURSES, httpx.Response(200, json={"result": 0, "msg": "请重新登录"})),
    ],
)
async def test_expired_session(target: str, reply: httpx.Response) -> None:
    platform = FakePlatform({COURSES: httpx.Response(200, json=MATH), WORKS: html(EMPTY_WORK_PAGE)})
    platform.replies |= {target: reply, LOGIN_HTML: html("<html>登录</html>")}
    with pytest.raises(SessionExpiredError):
        await make_client(platform).fetch(make_session(), {})


@pytest.mark.parametrize(
    ("reply", "error"),
    [
        (httpx.Response(200, json={"result": 2}), PageChangedError),
        (httpx.Response(200, json={"result": 1}), PageChangedError),
        (httpx.Response(200, json={"result": 1, "channelList": [{"x": 1}]}), PageChangedError),
        (httpx.Response(200, json={"result": 0, "msg": "访问过于频繁，请稍后"}), PlatformUnreachableError),
        (html("<html>维护中</html>"), PageChangedError),
        (html("", 403), PlatformUnreachableError),
        (redirect("https://mooc1-api.chaoxing.com/antispiderShowVerify.ac"), PlatformUnreachableError),
        (redirect("https://evil.example.org/"), PageChangedError),
    ],
)
async def test_course_api_changed(reply: httpx.Response, error: type[Exception]) -> None:
    platform = FakePlatform({COURSES: reply, WORKS: html(EMPTY_WORK_PAGE)})
    platform.replies["mooc1-api.chaoxing.com/antispiderShowVerify.ac"] = html("请输入验证码")
    with pytest.raises(error):
        await make_client(platform).fetch(make_session(), {})
    assert platform.sent_to(WORKS) == []


@pytest.mark.parametrize(
    "page",
    [
        "<html></html>",
        "<html>系统维护</html>",
        work_page('<li data="/x?taskrefId=1&courseId=101"><p>新的写法</p></li>'),
        work_page('<div aria-label="作业名称甲作业状态未提交所属课程乙"></div>'),
        work_page(f'<li data="{detail_url(1)}" aria-label="作业名称只有名字"></li>'),
        work_page('<li data="/work?enc=1" aria-label="作业名称甲作业状态未提交所属课程乙"></li>'),
    ],
)
async def test_unrecognized_work_page_is_not_empty(page: str) -> None:
    with pytest.raises(PageChangedError):
        await fetch(page)


async def test_really_empty_list() -> None:
    result, _ = await fetch(EMPTY_WORK_PAGE)
    assert (result.tasks, result.is_complete, result.unverified_keys) == ((), True, frozenset())
    # 以前有作业、突然一条都没有：不当成全被撤销，除非页面明说「暂无」
    known = {KEY.format(1): KnownTask(StudyTaskState.TODO, NOW, NOW)}
    assert not (await fetch(EMPTY_WORK_PAGE, known))[0].is_complete
    assert (await fetch(EMPTY_WORK_PAGE.replace("</ul>", "</ul><p>暂无作业</p>"), known))[0].is_complete


def test_courses_without_any_class_are_valid() -> None:
    assert parse_courses({"result": 1, "channelList": []}) == {}


# ---- 作业列表 ----


async def test_maps_status_and_identity() -> None:
    items = [
        work_item(detail_url(1), "习题一", "未提交"),
        work_item(detail_url(2), "习题二", "未交"),
        work_item(detail_url(3), "习题三", "待批阅"),
        work_item(detail_url(4), "习题四", "已批阅"),
        work_item(detail_url(5), "习题五", "已完成"),
        work_item(detail_url(6), "习题六", "已结束"),
        work_item(detail_url(7), "习题七", "已过期"),
        work_item(detail_url(8), "习题八", "待重做"),
        work_item(detail_url(9).replace("type=work", "type=exam"), "期中考试", "未提交"),
        work_item("/mooc-ans/mooc2/work/task?courseId=102&classId=202&workId=77&enc=e", "实验", "已完成", "《物理》"),
    ]
    result, _ = await fetch(work_page(*items), detail=html(detail_page("")))
    found = {task.external_key: task for task in result.tasks}
    states = [found[KEY.format(number)].state for number in range(1, 9)]
    done, unknown = StudyTaskState.SUBMITTED, StudyTaskState.UNKNOWN
    assert states == [StudyTaskState.TODO] * 2 + [done] * 3 + [unknown] * 2 + [StudyTaskState.RETURNED]
    assert len(found) == 9
    assert result.is_complete
    task = found[KEY.format(1)]
    # 列表上的课程名会被截断，用课程接口的
    assert (task.course_key, task.course_name, task.title) == ("101", "高等数学（上）", "习题一")
    assert task.url.startswith("https://mooc1.chaoxing.com/visit/stucoursemiddle?courseid=101&clazzid=201&cpi=9001")
    other = found["cx:work:102:77"]
    assert (other.course_name, other.url) == ("物理", f"https://{WORKS}")
    assert not any("enc" in task.url for task in result.tasks)


async def test_time_left_follows_the_countdown() -> None:
    items = [
        work_item(detail_url(1), "甲", "未提交", remaining="312小时"),
        work_item(detail_url(2), "乙", "未提交"),
        work_item(detail_url(3), "丙", "未提交", remaining="0小时0分钟"),
    ]
    result, _ = await fetch(work_page(*items), detail=html("", 503))
    assert [task.has_time_left for task in result.tasks] == [True, False, False]
    assert len(result.unverified_keys) == 3


async def test_key_is_stable_when_signature_changes() -> None:
    first, _ = await fetch(work_page(work_item(detail_url(1, enc="aaa"), "甲", "已完成")))
    second, _ = await fetch(work_page(work_item(detail_url(1, enc="bbb"), "甲改名", "已完成")))
    assert first.tasks[0].external_key == second.tasks[0].external_key


def test_title_may_contain_separator_words() -> None:
    title = "第3次 作业状态说明（所属课程：线代）20260622"
    entry = parse_work_list(work_page(work_item(detail_url(1), title, "未提交", "《线性代数》", "3小时5分钟"))).entries[
        0
    ]
    assert (entry.title, entry.course_name, entry.state) == (title, "线性代数", StudyTaskState.TODO)
    assert entry.countdown.millis == 3 * MILLIS_PER_HOUR + 5 * MILLIS_PER_MINUTE


def test_label_may_sit_on_the_item_itself() -> None:
    label = "作业名称：第三次作业; 作业状态：未提交; 所属课程：《概率论》; 剩余时间：2天3小时"
    entry = parse_work_list(work_page(f'<li data="{detail_url(1)}" aria-label="{label}"></li>')).entries[0]
    assert (entry.title, entry.course_name) == ("第三次作业", "概率论")
    assert entry.countdown.precision == MILLIS_PER_HOUR


@pytest.mark.parametrize("more", ["1", "true"])
async def test_further_pages_make_result_incomplete(more: str) -> None:
    result, _ = await fetch(work_page(work_item(detail_url(1), "甲", "已完成"), more=more))
    assert len(result.tasks) == 1
    assert not result.is_complete


async def test_partly_unrecognized_list_is_incomplete() -> None:
    broken = f'<li data="{detail_url(2)}" aria-label="作业名称只有名字"></li>'
    result, _ = await fetch(work_page(work_item(detail_url(1), "甲", "已完成"), broken))
    assert [task.title for task in result.tasks] == ["甲"]
    assert not result.is_complete


async def test_malformed_link_only_drops_its_own_row() -> None:
    result, _ = await fetch(
        work_page(work_item(detail_url(1), "甲", "已完成"), work_item("https://[bad", "乙", "已完成"))
    )
    assert [task.title for task in result.tasks] == ["甲"]
    assert not result.is_complete


def test_countdown() -> None:
    assert parse_countdown("312小时55分钟").millis == 312 * MILLIS_PER_HOUR + 55 * MILLIS_PER_MINUTE
    assert parse_countdown("2天3小时").precision == MILLIS_PER_HOUR
    assert parse_countdown("即将截止") is None
    # 显示时舍掉的不足一分钟部分要补回来
    assert parse_countdown("1小时29分钟").deadline_from(NOW) == millis("2026-12-28T11:30:00")


# ---- 截止时间 ----


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("作答时间：2026-12-20 08:00 至 2027-01-05 23:59", "2027-01-05T23:59"),
        ("作答时间: 12-20 08:00 至 01-05 23:59", "2027-01-05T23:59"),
        ("作答时间：2026年12月20日 08:00 ~ 2027年1月5日 24:00", "2027-01-06T00:00"),
        ("截止时间：01-05 22:55", "2027-01-05T22:55"),
        ('<span aria-label="截止时间01月05日22时55分18秒"></span>', "2027-01-05T22:55"),
        ("截止时间：12-01 22:55", "2026-12-01T22:55"),
        ("截止时间：06-23 23:00", "2026-06-23T23:00"),
    ],
)
def test_detail_deadline(text: str, expected: str) -> None:
    times = parse_detail(detail_page(text), now=NOW, countdown_deadline=None)
    assert times.deadline_at == millis(expected)


def test_detail_year_follows_countdown() -> None:
    anchor = millis("2027-06-23T23:00")
    times = parse_detail(detail_page("截止时间：06-23 23:00"), now=NOW, countdown_deadline=anchor)
    assert times.deadline_at == anchor


def test_detail_start_and_missing_times() -> None:
    times = parse_detail(detail_page("作答时间：12-20 08:00 至 01-05 23:59"), now=NOW, countdown_deadline=None)
    assert times.start_at == millis("2026-12-20T08:00")
    assert parse_detail(detail_page("作答时间：不限"), now=NOW, countdown_deadline=None).deadline_at is None
    assert parse_detail(detail_page("新的写法"), now=NOW, countdown_deadline=None) is None
    assert parse_detail(detail_page("截止时间：13-45 99:99"), now=NOW, countdown_deadline=None) is None
    hidden = "<script>var a='截止时间：01-05 22:55'</script>"
    assert parse_detail(detail_page(hidden), now=NOW, countdown_deadline=None) is None


async def test_new_open_task_reads_detail() -> None:
    page = work_page(
        work_item(detail_url(1), "甲", "未提交", remaining="205小时58分钟"), work_item(detail_url(2), "乙", "已完成")
    )
    target = "https://mooc1-api.chaoxing.com/mooc-ans/work/phone/task-work"
    platform_detail = redirect(target)
    platform = FakePlatform(
        {
            COURSES: httpx.Response(200, json=MATH),
            WORKS: html(page),
            DETAIL: platform_detail,
            "mooc1-api.chaoxing.com/mooc-ans/work/phone/task-work": html(detail_page("截止时间：01-05 23:59")),
        }
    )
    result = await make_client(platform).fetch(make_session(), {})
    first, second = result.tasks
    assert first.deadline_at == millis("2027-01-05T23:59")
    assert second.deadline_at is None
    # 已交的不读详情页，截止时间让上层保留原来的
    assert result.unverified_keys == {second.external_key}
    assert len(platform.sent_to(DETAIL)) == 1


async def test_matching_countdown_needs_no_request() -> None:
    deadline = millis("2027-01-05T23:59")
    page = work_page(work_item(detail_url(1), "甲", "未提交", remaining="205小时58分钟"))
    known = {KEY.format(1): KnownTask(StudyTaskState.TODO, deadline, NOW - 5 * MILLIS_PER_DAY)}
    result, platform = await fetch(page, known)
    assert result.tasks[0].deadline_at == deadline
    assert result.unverified_keys == frozenset()
    assert platform.sent_to(DETAIL) == []


async def test_coarse_countdown_does_not_postpone_the_recheck() -> None:
    """粗倒计时对得上只沿用原值、不算确认；到期后要真的去读详情页，才能发现小于一小时的改期。"""
    first_checked = NOW
    before, after = millis("2027-01-05T23:20"), millis("2027-01-05T23:50")
    platform = FakePlatform(
        {COURSES: httpx.Response(200, json=MATH), DETAIL: html(detail_page("截止时间：01-05 23:50"))}
    )
    known = {KEY.format(1): KnownTask(StudyTaskState.TODO, before, first_checked)}
    asked = []
    for hours in (3, 6, 9, 11, 12):
        now = first_checked + hours * MILLIS_PER_HOUR
        left = (after - now) // MILLIS_PER_HOUR
        platform.replies[WORKS] = html(
            work_page(work_item(detail_url(1), "甲", "未提交", remaining=f"{left // 24}天{left % 24}小时"))
        )
        client = ChaoxingClient(platform.client(), clock=lambda now=now: now, sleep=no_sleep)
        result = await client.fetch(make_session(), known)
        asked.append(len(platform.sent_to(DETAIL)))
        # 与上层一致：没确认的不更新确认时间
        is_verified = KEY.format(1) not in result.unverified_keys
        checked_at = now if is_verified else known[KEY.format(1)].checked_at
        known = {KEY.format(1): KnownTask(StudyTaskState.TODO, result.tasks[0].deadline_at, checked_at)}
        assert result.tasks[0].deadline_at == (after if is_verified else before)
    assert asked == [0, 0, 0, 0, 1]
    assert known[KEY.format(1)] == KnownTask(StudyTaskState.TODO, after, first_checked + 12 * MILLIS_PER_HOUR)


async def test_changed_countdown_triggers_detail() -> None:
    page = work_page(work_item(detail_url(1), "甲", "未提交", remaining="205小时58分钟"))
    known = {KEY.format(1): KnownTask(StudyTaskState.TODO, millis("2027-01-02T23:59"), NOW - MILLIS_PER_MINUTE)}
    result, _ = await fetch(page, known, html(detail_page("截止时间：01-05 23:59")))
    assert result.tasks[0].deadline_at == millis("2027-01-05T23:59")
    assert result.unverified_keys == frozenset()


@pytest.mark.parametrize("detail", ["新的写法", "截止时间：03-01 10:00"])
async def test_precise_countdown_wins_over_odd_detail(detail: str) -> None:
    page = work_page(work_item(detail_url(1), "甲", "未提交", remaining="205小时58分钟"))
    result, _ = await fetch(page, detail=html(detail_page(detail)))
    assert result.tasks[0].deadline_at == millis("2027-01-05T23:59")
    assert result.unverified_keys == frozenset()


async def test_unreadable_deadline_stays_unverified() -> None:
    page = work_page(
        work_item(detail_url(1), "甲", "未提交"), work_item(detail_url(2), "乙", "未提交", remaining="2天3小时")
    )
    deadline = millis("2026-12-20T10:00")
    known = {KEY.format(1): KnownTask(StudyTaskState.TODO, deadline, 1)}
    result, _ = await fetch(page, known, html(detail_page("新的写法")))
    assert {task.title: task.deadline_at for task in result.tasks} == {"甲": deadline, "乙": None}
    assert result.unverified_keys == {KEY.format(1), KEY.format(2)}
    assert result.is_complete


async def test_minute_level_difference_is_not_a_change() -> None:
    deadline = millis("2026-12-20T10:01")
    known = {KEY.format(1): KnownTask(StudyTaskState.TODO, deadline, 1)}
    page = work_page(work_item(detail_url(1), "甲", "未提交"))
    result, _ = await fetch(page, known, html(detail_page("截止时间：12-20 10:00")))
    assert result.tasks[0].deadline_at == deadline


async def test_detail_budget_prefers_new_then_stale() -> None:
    fresh = [work_item(detail_url(n), f"新{n}", "未提交", remaining=f"{n}小时0分钟") for n in range(1, 16)]
    stale = [work_item(detail_url(n), f"旧{n}", "未提交") for n in range(101, 111)]
    recent = [work_item(detail_url(201), "刚确认过", "未提交")]
    known = {KEY.format(n): KnownTask(StudyTaskState.TODO, None, 1000 - n) for n in range(101, 111)}
    known[KEY.format(201)] = KnownTask(StudyTaskState.TODO, None, NOW - MILLIS_PER_HOUR)
    result, platform = await fetch(
        work_page(*recent, *stale, *reversed(fresh)), known, html(detail_page("作答时间：不限"))
    )
    asked = [int(request.url.params["taskrefId"]) for request in platform.sent_to(DETAIL)]
    assert len(asked) == DETAIL_MAX_REQUESTS
    assert asked == [*range(1, 16), *range(110, 105, -1)]
    assert result.unverified_keys == {KEY.format(n) for n in (*range(101, 106), 201)}


async def test_detail_failures_do_not_fail_the_sync() -> None:
    items = [work_item(detail_url(n), f"题{n}", "未提交") for n in range(1, 6)]
    result, platform = await fetch(work_page(*items), detail=httpx.ConnectTimeout("x"))
    assert len(result.tasks) == 5
    assert len(result.unverified_keys) == 5
    # 连续失败两次就不再试
    assert len(platform.sent_to(DETAIL)) == 2


async def test_detail_time_budget() -> None:
    async def slow(_: httpx.Request) -> httpx.Response:
        await asyncio.sleep(1)
        return html("")

    items = [work_item(detail_url(n), f"题{n}", "未提交") for n in range(1, 6)]
    platform = FakePlatform({COURSES: httpx.Response(200, json=MATH), WORKS: html(work_page(*items))})
    platform.replies[DETAIL] = slow
    result = await make_client(platform, detail_budget_seconds=0.05).fetch(make_session(), {})
    assert len(result.unverified_keys) == 5
    assert len(platform.sent_to(DETAIL)) == 1


async def test_detail_link_outside_platform_is_never_opened() -> None:
    evil = "https://evil.example.org/mooc-ans/android/mtaskmsgspecial?taskrefId=1&courseId=101&type=work"
    result, platform = await fetch(work_page(work_item(evil, "甲", "未提交")))
    assert all(request.url.host.endswith(".chaoxing.com") for request in platform.requests)
    assert "evil" not in result.tasks[0].url
    assert result.unverified_keys == {KEY.format(1)}


async def test_renewed_cookies_are_returned() -> None:
    platform = FakePlatform(
        {
            COURSES: with_cookies(MATH, "_d=new; Domain=.chaoxing.com; Path=/"),
            WORKS: html(EMPTY_WORK_PAGE),
        }
    )
    result = await make_client(platform).fetch(make_session(), {})
    assert result.session.user_key == "10001"
    assert {cookie.name for cookie in result.session.cookies} == {"_uid", "_d"}


@pytest.mark.parametrize("text", ["9999-12-31 24:00", "0001-01-01 00:00", "0000-01-01 00:00"])
async def test_impossible_date_does_not_break_the_account(text: str) -> None:
    items = [work_item(detail_url(n), title, "未提交") for n, title in ((1, "甲"), (2, "乙"))]
    result, _ = await fetch(work_page(*items), detail=html(detail_page(f"截止时间：{text}")))
    assert len(result.tasks) == 2 and len(result.unverified_keys) == 2


async def test_crash_on_one_detail_does_not_break_the_account(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("x")

    monkeypatch.setattr("note_cue.manager.study.chaoxing_client.parse_detail", broken)
    result, _ = await fetch(work_page(work_item(detail_url(1), "甲", "未提交")), detail=html(detail_page("")))
    assert len(result.tasks) == 1 and len(result.unverified_keys) == 1
