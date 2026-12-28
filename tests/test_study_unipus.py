"""U校园客户端：统一登录、新版单元进度、旧版作业列表与两版合并。全部对着假平台，不连真实网站。"""

import asyncio
import json
import logging
import secrets
import time
from datetime import datetime
from typing import Any

import httpx
import pytest

from note_cue.consts.study_consts import StudyEdition, StudyTaskState
from note_cue.consts.time_consts import MILLIS_PER_DAY
from note_cue.manager.study.parsing import PLATFORM_TZ
from note_cue.manager.study.types import (
    CaptchaRequiredError,
    CredentialRejectedError,
    FetchResult,
    KnownTask,
    PageChangedError,
    PlatformUnreachableError,
    RemoteTask,
    SessionExpiredError,
    StudyCookie,
    StudyCredential,
    StudySession,
)
from note_cue.manager.study.unipus_client import UnipusClient
from note_cue.manager.study.unipus_common import EditionResult, read_each
from note_cue.manager.study.unipus_old import (
    find_homework_page,
    find_list_params,
    parse_old_courses,
    read_deadline,
    stable_homework_url,
)
from tests.fixtures.study.fake_platform import FakePlatform, html, no_sleep, redirect, with_cookies

LOGIN = "sso.unipus.cn/sso/0.1/sso/login"
CAS = "sso.unipus.cn/sso/login"
USER = "uai.unipus.cn/api/account/user/info"
COURSES = "uai.unipus.cn/api/cmgt/course/getCourseListByStudent"
STRATEGY = "uai.unipus.cn/api/tla/courseStudyStrategy/detail"
UNITS = "uai.unipus.cn/api/tla/learningDetail/studyRecord/totalAndUnitSituation"
UNIT_TASKS = "uai.unipus.cn/api/tla/learningDetail/studyRecord/unitTaskSituation"
TIMES = "ucontent.unipus.cn/course/api/v2/course_progress/course-v2:x+y/{}/open-1/default"
OLD_COURSES = "u.unipus.cn/user/student/index"
OLD_CATALOG = "u.unipus.cn/user/student/mycourse/courseCatalog"
OLD_HOMEWORK = "u.unipus.cn/user/student/homework/index"
OLD_LIST = "u.unipus.cn/user/student/homework/list"

NO_OLD_COURSES = '<div class="my_course_box"><p>暂无课程</p></div>'
OLD_COURSE_PAGE = (
    '<div class="my_course_box"><div class="my_course_list"><div class="my_course_item ite">'
    '<img src="a.png"><p class="my_course_name" title="大学英语（二）">大学英...</p>'
    '<span class="hideurl" style="display:none">'
    "/user/student/mycourse/courseCatalog?courseId=301&amp;school_id=9&amp;eccId=5&amp;classId=7&amp;coursetype=1"
    "</span></div></div></div>"
)
OLD_CATALOG_PAGE = (
    '<a href="/user/student/homework/index?courseId=301&amp;school_id=9&amp;type=2">测试</a>'
    '<a href="/user/student/homework/index?courseId=301&amp;school_id=9&amp;classId=7&amp;sign=abc">作业</a>'
)
OLD_HOMEWORK_PAGE = (
    '<script>$.getJSON("/user/student/homework/list?length=10&school_id=10086&courseId=301&type=1&newState="'
    "+state,function(d){})</script>"
)


def millis(text: str) -> int:
    return int(datetime.fromisoformat(text).replace(tzinfo=PLATFORM_TZ).timestamp() * 1000)


def seconds(text: str) -> int:
    return millis(text) // 1000


NOW = millis("2026-12-28T10:00")


def ok(value: Any) -> httpx.Response:
    return httpx.Response(200, json={"code": 1, "success": True, "value": value})


def node(node_id: str, progress: float, *children: dict[str, Any]) -> dict[str, Any]:
    return {"nodeId": node_id, "finishProgress": progress, "children": list(children)}


def times(**leafs: Any) -> httpx.Response:
    return httpx.Response(200, json={"code": 0, "rt": {"leafs": leafs}})


def window(end: str, start: str = "2026-12-01T00:00") -> dict[str, Any]:
    return {"strategies": {"start_time": seconds(start), "end_time": seconds(end)}}


def course(**changes: Any) -> dict[str, Any]:
    book = {"id": 55, "instanceId": "course-v2:x+y", "strategyId": 8, "name": "综合教程1"}
    return {
        "id": 1,
        "name": "大学英语（一）",
        "endTime": millis("2027-02-01T00:00"),
        "courseResourceList": [book],
    } | changes


def new_site(**changes: Any) -> dict[str, Any]:
    """新版一门课、一个单元：t1 完成、t2 没完成。"""
    replies: dict[str, Any] = {
        USER: ok({"userInfo": {"appUserId": "app-1", "ssoId": "sso-1", "name": "某同学"}}),
        COURSES: ok({"courseList": [course()]}),
        STRATEGY: ok({"courseUnitStrategyList": [{"unitId": "u1", "requiredTask": ["t1", "t2"]}]}),
        UNITS: ok({"unitList": [{"nodeId": "u1", "caption": "Unit 1", "name": "新的开始", "finishProgress": 50}]}),
        UNIT_TASKS: ok({"list": [node("u1", 50, node("", 0, node("t1", 100), node("t2", 0)))]}),
        TIMES.format("u1"): times(t1=window("2027-01-03T23:59"), t2=window("2027-01-05T23:59")),
    }
    return replies | changes


def old_list(*rows: dict[str, Any], total: int | None = None, page: int = 1, pages: int = 1) -> httpx.Response:
    result = {"totalRow": len(rows) if total is None else total, "totalPage": pages, "pageNumber": page, "pageSize": 10}
    return httpx.Response(200, json={"code": 0, "rs": {**result, "list": list(rows)}})


def row(homework_id: int, **changes: Any) -> dict[str, Any]:
    base = {
        "homework_id": homework_id,
        "class_id": 7,
        "title": f"作业 {homework_id}",
        "type": 1,
        "state": 0,
        "newState": 3,
        "start_time": "2026-12-01 08:00",
        "end_time": "2027-01-05 23:59:59",
        "peer_evaluation_enable": 0,
    }
    return base | changes


def old_site(*rows: dict[str, Any], **changes: Any) -> dict[str, Any]:
    replies: dict[str, Any] = {
        OLD_COURSES: html(OLD_COURSE_PAGE),
        OLD_CATALOG: html(OLD_CATALOG_PAGE),
        OLD_HOMEWORK: html(OLD_HOMEWORK_PAGE),
        OLD_LIST: old_list(*rows),
    }
    return replies | changes


LOGIN_SCRIPT = html("<script>location='login'</script>")
"""旧版没登录时的响应。"""
EMPTY_NEW = {USER: new_site()[USER], COURSES: ok({"courseList": []})}
EMPTY_OLD = {OLD_COURSES: html(NO_OLD_COURSES)}
CAS_ACCEPTS = {
    CAS: lambda request: redirect(request.url.params["service"]),
    "u.unipus.cn/user/student": html("ok"),
    "uai.unipus.cn/home": html("ok"),
}
"""统一登录还有效：总能换到站点登录。"""


def make_session() -> StudySession:
    return StudySession((StudyCookie("TGC", "t", "sso.unipus.cn", is_host_only=True),), "open-1")


def make_client(platform: FakePlatform, **options: float) -> UnipusClient:
    return UnipusClient(platform.client(), clock=lambda: NOW, sleep=no_sleep, **options)


async def fetch(
    replies: dict[str, Any], known: dict[str, KnownTask] | None = None, **options: float
) -> tuple[FetchResult, FakePlatform]:
    platform = FakePlatform(dict(replies))
    return await make_client(platform, **options).fetch(make_session(), known or {}), platform


async def fetch_unit(known: dict[str, KnownTask] | None = None, **changes: Any) -> tuple[RemoteTask, FetchResult]:
    result, _ = await fetch(EMPTY_OLD | new_site(**changes), known)
    assert len(result.tasks) == 1
    return result.tasks[0], result


# ---- 登录 ----


async def test_login() -> None:
    who = StudyCredential(secrets.token_hex(6), secrets.token_hex(8))
    reply = with_cookies({"code": "0", "rs": {"openid": "open-1", "jwt": "x"}}, "TGC=t1; Path=/; Secure; HttpOnly")
    platform = FakePlatform({LOGIN: reply})
    session = await make_client(platform).login(who)
    body = json.loads(platform.requests[0].content)
    assert (body["username"], body["password"], body["remember"]) == (who.account, who.password, True)
    assert body["service"] == "https://uai.unipus.cn/home"
    assert session.user_key == "open-1"
    assert [(cookie.name, cookie.is_host_only) for cookie in session.cookies] == [("TGC", True)]


@pytest.mark.parametrize(
    ("reply", "error"),
    [
        (httpx.Response(200, json={"code": "1", "msg": "用户名或密码错误"}), CredentialRejectedError),
        (httpx.Response(200, json={"code": "2", "msg": "请输入验证码"}), CaptchaRequiredError),
        (httpx.Response(200, json={"code": "3", "msg": "操作频繁"}), PlatformUnreachableError),
        (httpx.Response(200, json={"code": "4", "msg": "没见过的原因"}), PageChangedError),
        (httpx.Response(200, json={"code": "0"}), PageChangedError),
        (httpx.Response(200, json={"code": "0", "rs": {"openid": "a"}}), PageChangedError),
        (html("<html></html>"), PageChangedError),
        (html("", 500), PlatformUnreachableError),
        (httpx.ConnectTimeout("x"), PlatformUnreachableError),
    ],
)
async def test_login_refused(reply: Any, error: type[Exception]) -> None:
    who = StudyCredential(secrets.token_hex(6), secrets.token_hex(8))
    with pytest.raises(error) as caught:
        await make_client(FakePlatform({LOGIN: reply})).login(who)
    assert type(caught.value) is error
    assert who.account not in str(caught.value)


# ---- 新版 ----


async def test_new_unit_progress_and_deadline() -> None:
    task, result = await fetch_unit()
    assert task == RemoteTask(
        external_key="new:55:u1",
        course_key="new:55",
        course_name="大学英语（一）",
        title="Unit 1 新的开始",
        state=StudyTaskState.TODO,
        start_at=millis("2026-12-01T00:00"),
        deadline_at=millis("2027-01-05T23:59"),
        done_count=1,
        total_count=2,
        edition=StudyEdition.UNIPUS_NEW,
        url="https://uai.unipus.cn/app/cmgt/resource-detail/55",
    )
    assert result.is_complete
    assert result.unverified_keys == frozenset()


async def test_new_request_parameters() -> None:
    _, platform = await fetch(EMPTY_OLD | new_site())
    assert json.loads(platform.sent_to(STRATEGY)[0].content) == {"id": 8, "courseResourceId": "55"}
    assert dict(platform.sent_to(UNITS)[0].url.params) == {"id": "55", "appUserId": "app-1"}
    params = {"nodeId": "u1", "id": "55", "appUserId": "app-1", "ssoId": "sso-1"}
    assert dict(platform.sent_to(UNIT_TASKS)[0].url.params) == params
    assert all("x-annotator-auth-token" not in request.headers for request in platform.requests)


async def test_new_unit_takes_earliest_pending_or_latest_done() -> None:
    ends = times(t1=window("2027-01-03T23:59"), t2=window("2027-01-05T23:59"))
    pending = ok({"list": [node("t1", 0), node("t2", 0)]})
    task, _ = await fetch_unit(**{UNIT_TASKS: pending, TIMES.format("u1"): ends})
    assert (task.deadline_at, task.done_count) == (millis("2027-01-03T23:59"), 0)
    done = ok({"list": [node("t1", 100), node("t2", "100.0")]})
    task, _ = await fetch_unit(**{UNIT_TASKS: done, TIMES.format("u1"): ends})
    assert (task.state, task.deadline_at) == (StudyTaskState.SUBMITTED, millis("2027-01-05T23:59"))
    assert (task.done_count, task.total_count) == (2, 2)


@pytest.mark.parametrize(
    ("ends", "expected"),
    [
        (("2026-12-20T23:59", "2027-01-05T23:59"), "2027-01-05T23:59"),
        (("2026-12-20T23:59", "2026-12-25T23:59"), "2026-12-25T23:59"),
    ],
    ids=["one-ahead", "all-past"],
)
async def test_new_overdue_leaf_does_not_hide_the_next_deadline(ends: tuple[str, str], expected: str) -> None:
    pending = ok({"list": [node("t1", 0), node("t2", 0)]})
    windows = times(t1=window(ends[0]), t2=window(ends[1]))
    task, _ = await fetch_unit(**{UNIT_TASKS: pending, TIMES.format("u1"): windows})
    assert (task.state, task.deadline_at) == (StudyTaskState.TODO, millis(expected))


async def test_new_finished_unit_skips_detail_requests() -> None:
    unit = ok({"unitList": [{"nodeId": "u1", "caption": "Unit 1", "name": "Unit 1", "finishProgress": 100}]})
    deadline = millis("2026-12-20T00:00")
    known = {"new:55:u1": KnownTask(StudyTaskState.SUBMITTED, deadline, NOW)}
    result, platform = await fetch(EMPTY_OLD | new_site(**{UNITS: unit}), known)
    task = result.tasks[0]
    assert (task.title, task.state, task.done_count) == ("Unit 1", StudyTaskState.SUBMITTED, 2)
    assert (task.deadline_at, result.unverified_keys) == (deadline, {"new:55:u1"})
    assert platform.sent_to(UNIT_TASKS) == platform.sent_to(TIMES.format("u1")) == []


async def test_new_deadline_may_sit_on_leaves_below_the_required_node() -> None:
    tree = ok({"list": [node("t1", 100), node("t2", 0, node("leaf", 0))]})
    leafs = times(leaf={"start_time": 0, "end_time": seconds("2027-01-09T12:00")})
    task, result = await fetch_unit(**{UNIT_TASKS: tree, TIMES.format("u1"): leafs})
    assert (task.start_at, task.deadline_at) == (None, millis("2027-01-09T12:00"))
    assert result.unverified_keys == frozenset()


async def test_new_unit_without_deadline_is_confirmed() -> None:
    leafs = times(t2={"strategies": {"start_time": 0, "end_time": 32503651200}})
    task, result = await fetch_unit(**{TIMES.format("u1"): leafs})
    assert task.deadline_at is None
    assert result.unverified_keys == frozenset()


@pytest.mark.parametrize(
    "reply",
    [
        httpx.Response(401, json={"code": 401}),
        redirect("https://sso.unipus.cn/sso/login?service=x"),
        httpx.Response(200, json={"code": 600, "msg": "token error"}),
        times(),
        html("<html></html>"),
        html("", 502),
        httpx.ReadTimeout("x"),
    ],
)
async def test_new_progress_survives_missing_deadline(reply: Any) -> None:
    deadline = millis("2027-01-02T00:00")
    known = {"new:55:u1": KnownTask(StudyTaskState.TODO, deadline, 1)}
    task, result = await fetch_unit(known, **{TIMES.format("u1"): reply, CAS: html("登录")})
    assert (task.done_count, task.deadline_at) == (1, deadline)
    assert result.unverified_keys == {"new:55:u1"}
    assert result.is_complete


async def test_new_stops_asking_deadlines_after_repeated_failures() -> None:
    units = [f"u{number}" for number in range(1, 6)]
    replies = {
        STRATEGY: ok({"courseUnitStrategyList": [{"unitId": u, "requiredTask": ["t1"]} for u in units]}),
        UNIT_TASKS: ok({"list": [node("t1", 0)]}),
        **{TIMES.format(u): html("", 401) for u in units},
    }
    result, platform = await fetch(EMPTY_OLD | new_site(**replies))
    assert len(result.tasks) == len(result.unverified_keys) == 5
    assert len([r for r in platform.requests if r.url.host == "ucontent.unipus.cn"]) == 2


async def test_new_units_without_required_tasks_are_left_out() -> None:
    rows = [{"unitId": "u1", "requiredTask": []}, {"unitId": "u2", "requiredTask": None}]
    result, _ = await fetch(EMPTY_OLD | new_site(**{STRATEGY: ok({"courseUnitStrategyList": rows})}))
    assert (result.tasks, result.is_complete) == ((), True)


async def test_new_missing_required_node_is_unknown_not_done() -> None:
    task, _ = await fetch_unit(**{UNIT_TASKS: ok({"list": [node("t1", 100)]})})
    assert (task.state, task.done_count, task.total_count) == (StudyTaskState.UNKNOWN, 1, 2)


@pytest.mark.parametrize("progress", ["nan", "未知", None, [100]])
async def test_new_unreadable_progress_is_not_done(progress: Any) -> None:
    task, _ = await fetch_unit(**{UNIT_TASKS: ok({"list": [node("t1", 100), node("t2", progress)]})})
    assert (task.state, task.done_count) == (StudyTaskState.TODO, 1)


async def test_new_skips_long_ended_courses_and_names_books() -> None:
    books = [
        {"id": 55, "instanceId": "course-v2:x+y", "strategyId": 8, "name": "综合"},
        {"id": 56, "instanceId": "course-v2:x+y", "strategyId": 8, "name": "视听说"},
        {"id": 57, "instanceId": "", "strategyId": 0, "name": "没有必修"},
    ]
    ended = course(id=2, endTime=NOW - 31 * MILLIS_PER_DAY, courseResourceList=[{"id": 99, "strategyId": 1}])
    listing = ok({"courseList": [course(courseResourceList=books), ended]})
    result, _ = await fetch(EMPTY_OLD | new_site(**{COURSES: listing}))
    assert [task.course_name for task in result.tasks] == ["大学英语（一） · 综合", "大学英语（一） · 视听说"]
    assert [task.external_key for task in result.tasks] == ["new:55:u1", "new:56:u1"]


async def test_new_partial_course_failure() -> None:
    second = course(id=2, courseResourceList=[{"id": 66, "instanceId": "i", "strategyId": 9, "name": "b"}])

    def strategy(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content)["id"] == 9:
            return html("", 500)
        return new_site()[STRATEGY]

    replies = {COURSES: ok({"courseList": [course(), second]}), STRATEGY: strategy}
    result, _ = await fetch(EMPTY_OLD | new_site(**replies))
    assert [task.external_key for task in result.tasks] == ["new:55:u1"]
    assert not result.is_complete


async def test_new_session_is_renewed_through_sso() -> None:
    replies = new_site(
        **{
            USER: [html("", 401), new_site()[USER]],
            CAS: redirect("https://uai.unipus.cn/home?ticket=ST-1"),
            "uai.unipus.cn/home": html("ok", **{"set-cookie": "sid=1; Path=/"}),
        }
    )
    result, platform = await fetch(EMPTY_OLD | replies)
    assert len(result.tasks) == 1
    assert platform.sent_to(CAS)[0].headers["cookie"] == "TGC=t"
    assert platform.sent_to(COURSES)[0].headers["cookie"] == "sid=1"
    assert {cookie.name for cookie in result.session.cookies} == {"TGC", "sid"}


# ---- 旧版 ----


async def test_old_homework() -> None:
    rows = [
        row(1),
        row(2, state=2, newState=2),
        row(3, state=-1),
        row(4, state=9),
        row(5, type=3, state="0"),
        row(6, type=2, title="期中测试"),
    ]
    result, platform = await fetch(EMPTY_NEW | old_site(*rows))
    found = {task.external_key: task for task in result.tasks}
    assert {key: task.state for key, task in found.items()} == {
        "old:301:1": StudyTaskState.TODO,
        "old:301:2": StudyTaskState.SUBMITTED,
        "old:301:3": StudyTaskState.RETURNED,
        "old:301:4": StudyTaskState.UNKNOWN,
        "old:301:5": StudyTaskState.TODO,
    }
    task = found["old:301:1"]
    assert (task.course_key, task.course_name, task.title) == ("old:301", "大学英语（二）", "作业 1")
    assert (task.start_at, task.deadline_at) == (millis("2026-12-01T08:00"), millis("2027-01-05T23:59"))
    assert (task.edition, task.done_count) == (StudyEdition.UNIPUS_OLD, None)
    assert task.url == "https://u.unipus.cn/user/student/homework/index?courseId=301&school_id=9&classId=7"
    assert result.is_complete
    params = platform.sent_to(OLD_LIST)[0].url.params
    assert (params["school_id"], params["courseId"], params["type"], params["start"]) == ("10086", "301", "1", "1")


async def test_old_pagination() -> None:
    def listing(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params["start"])
        rows = [row(number) for number in range(1, 24)][(page - 1) * 10 : page * 10]
        return old_list(*rows, total=23, page=page, pages=3)

    result, platform = await fetch(EMPTY_NEW | old_site(**{OLD_LIST: listing}))
    assert len(result.tasks) == 23
    assert len(platform.sent_to(OLD_LIST)) == 3
    assert result.is_complete


async def test_old_repeated_page_is_incomplete() -> None:
    result, _ = await fetch(EMPTY_NEW | old_site(**{OLD_LIST: old_list(row(1), row(2), total=4, pages=2)}))
    assert len(result.tasks) == 2
    assert not result.is_complete


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({}, (millis("2027-01-05T23:59"), True)),
        ({"peer_evaluation_enable": 1}, (None, True)),
        (
            {
                "peer_evaluation_enable": "1",
                "show_evaluation_time": "1",
                "peer_evaluation_start_time": "2027-01-02 12:00",
            },
            (millis("2027-01-02T12:00"), True),
        ),
        ({"peer_evaluation_enable": 1, "show_evaluation_time": 1}, (None, True)),
        ({"end_time": ""}, (None, True)),
        ({"end_time": None}, (None, True)),
        ({"end_time": "下周五"}, (None, False)),
    ],
)
def test_old_deadline(changes: dict[str, Any], expected: tuple[int | None, bool]) -> None:
    assert read_deadline(row(1, **changes)) == expected


async def test_old_unreadable_deadline_is_unverified() -> None:
    result, _ = await fetch(EMPTY_NEW | old_site(row(1, end_time="下周五"), row(2)))
    assert result.unverified_keys == {"old:301:1"}


async def test_old_login_through_sso() -> None:
    interstitial = redirect("https://u.unipus.cn/t?p=https://sso.unipus.cn/sso/login")
    replies = old_site(
        row(1),
        **{
            OLD_COURSES: [interstitial, html(OLD_COURSE_PAGE)],
            "u.unipus.cn/t": html("<html>跳转中</html>"),
            CAS: redirect("https://u.unipus.cn/user/student?ticket=ST-1"),
            "u.unipus.cn/user/student": html("ok", **{"set-cookie": "JSESSIONID=j; Path=/; HttpOnly"}),
        },
    )
    result, platform = await fetch(EMPTY_NEW | replies)
    assert len(result.tasks) == 1
    assert platform.sent_to(CAS)[0].url.params["service"] == "https://u.unipus.cn/user/student"
    assert platform.sent_to(OLD_LIST)[0].headers["cookie"] == "JSESSIONID=j"


@pytest.mark.parametrize(
    "page", ["<html></html>", '<div class="my_course_box"><div class="my_course_item ite"><b>新写法</b></div></div>']
)
def test_old_course_page_changed(page: str) -> None:
    with pytest.raises(PageChangedError):
        parse_old_courses(page)


def test_old_course_page_variants() -> None:
    assert parse_old_courses(NO_OLD_COURSES) == ([], True)
    broken = OLD_COURSE_PAGE + '<div class="my_course_item ite"></div>'
    courses, is_whole = parse_old_courses(broken)
    assert ([found.name for found in courses], is_whole) == (["大学英语（二）"], False)
    outside = OLD_COURSE_PAGE.replace("/user/student/mycourse/courseCatalog", "https://evil.example.org/steal")
    with pytest.raises(PageChangedError):
        parse_old_courses(outside)


def test_old_links() -> None:
    assert "sign=abc" in find_homework_page(OLD_CATALOG_PAGE)
    assert find_homework_page('<a href="/user/student/homework/index?type=2&courseId=1">测试</a>') == ""
    assert find_list_params(OLD_HOMEWORK_PAGE) == ("10086", "301")
    assert "sign" not in stable_homework_url(find_homework_page(OLD_CATALOG_PAGE))
    with pytest.raises(PageChangedError):
        find_list_params("<html></html>")


# ---- 两版合并、失效与结构变化 ----


async def test_both_editions_are_merged() -> None:
    result, _ = await fetch(new_site() | old_site(row(1, state=2), row(2)))
    assert [task.external_key for task in result.tasks] == ["new:55:u1", "old:301:2", "old:301:1"]
    assert result.is_complete
    assert result.session.user_key == "open-1"


async def test_no_course_on_either_side_is_normal() -> None:
    result, _ = await fetch(EMPTY_NEW | EMPTY_OLD)
    assert (result.tasks, result.is_complete) == ((), True)


OLD_FAILURES = [
    html("", 500),
    html("<html></html>"),
    httpx.ConnectError("x"),
    LOGIN_SCRIPT,
]


@pytest.mark.parametrize("reply", OLD_FAILURES)
async def test_one_side_failing_is_incomplete(reply: Any) -> None:
    result, _ = await fetch(new_site() | {OLD_COURSES: reply, CAS: html("登录")})
    assert [task.external_key for task in result.tasks] == ["new:55:u1"]
    assert not result.is_complete
    result, _ = await fetch(old_site(row(1)) | {USER: reply, CAS: html("登录")})
    assert [task.external_key for task in result.tasks] == ["old:301:1"]
    assert not result.is_complete


@pytest.mark.parametrize(
    ("replies", "is_expired"),
    [
        (old_site(row(1)) | {USER: html("", 401)}, True),
        (new_site() | {OLD_COURSES: LOGIN_SCRIPT}, True),
        (old_site(row(1)) | {USER: html("", 500)}, False),
        (new_site() | {OLD_COURSES: html("", 500)}, False),
    ],
)
async def test_one_side_expired_is_told_apart_from_other_failures(replies: dict[str, Any], is_expired: bool) -> None:
    result, _ = await fetch(replies | {CAS: html("登录")})
    assert len(result.tasks) == 1 and not result.is_complete
    assert result.has_expired_part == is_expired


@pytest.mark.parametrize(
    ("new", "old", "error"),
    [
        (html("", 401), LOGIN_SCRIPT, SessionExpiredError),
        (
            httpx.Response(200, json={"code": 0, "msg": "未登录"}),
            LOGIN_SCRIPT,
            SessionExpiredError,
        ),
        (html("<html>拦截</html>", 403), html("", 500), PlatformUnreachableError),
        (httpx.Response(200, json={"success": True}), html("<html></html>"), PageChangedError),
        (httpx.Response(200, json={"success": False, "value": {}}), html("<html></html>"), PageChangedError),
        (ok({"userInfo": {}}), html("<html></html>"), PageChangedError),
        (redirect("https://evil.example.org/"), html("<html></html>"), PageChangedError),
    ],
)
async def test_both_sides_failing_raises(new: Any, old: Any, error: type[Exception]) -> None:
    is_expired = error is SessionExpiredError
    with pytest.raises(error):
        await fetch(CAS_ACCEPTS | {USER: new, OLD_COURSES: old} | ({CAS: html("登录")} if is_expired else {}))


@pytest.mark.parametrize(
    "changes",
    [
        {COURSES: ok({"list": []})},
        {COURSES: ok({"courseList": [{"id": 1}]})},
        {COURSES: ok({"courseList": [course(courseResourceList=[{"id": 55}])]})},
        {STRATEGY: ok({})},
        {STRATEGY: ok({"courseUnitStrategyList": [{"unit": "u1"}]})},
        {STRATEGY: ok({"courseUnitStrategyList": [{"unitId": "u1", "requiredTask": [{"x": 1}]}]})},
        {UNITS: ok({"units": []})},
        {UNIT_TASKS: ok({"list": []})},
    ],
)
async def test_new_structure_change_is_never_an_empty_result(changes: dict[str, Any]) -> None:
    with pytest.raises(PageChangedError):
        await fetch(CAS_ACCEPTS | new_site(**changes) | {OLD_COURSES: html("<html></html>")})
    result, _ = await fetch(EMPTY_OLD | new_site(**changes))
    assert not result.is_complete and not result.has_expired_part


@pytest.mark.parametrize(
    "changes",
    [
        {OLD_CATALOG: html("<html></html>")},
        {OLD_HOMEWORK: html("<html></html>")},
        {OLD_LIST: httpx.Response(200, json={"code": 0, "rs": []})},
        {OLD_LIST: httpx.Response(200, json={"code": 5, "rs": {}})},
        {OLD_LIST: httpx.Response(200, json={"code": 0, "rs": {"totalRow": 3, "list": None}})},
        {OLD_LIST: httpx.Response(200, json={"code": 0, "rs": {"totalRow": 1, "list": [{"id": 1}]}})},
        {OLD_LIST: old_list({"homework_id": 1})},
    ],
)
async def test_old_structure_change_is_never_an_empty_result(changes: dict[str, Any]) -> None:
    with pytest.raises(PageChangedError):
        await fetch(old_site(**changes) | {USER: ok({})})
    result, _ = await fetch(EMPTY_NEW | old_site(**changes))
    assert not result.is_complete


async def test_slow_edition_leaves_time_for_the_other() -> None:
    async def slow(_: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5)
        return html("")

    replies = new_site(**{UNIT_TASKS: slow}) | old_site(row(1))
    result, _ = await fetch(replies, budget_seconds=1.0, new_budget_seconds=0.05)
    assert [task.external_key for task in result.tasks] == ["old:301:1"]
    assert not result.is_complete


async def test_nothing_sensitive_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="httpx")  # 与 main.py 一致
    caplog.set_level(logging.DEBUG)  # 放在后面：前一句会连带调高 caplog 自己的级别
    marker = secrets.token_hex(8)
    session = StudySession((StudyCookie("TGC", marker, "unipus.cn"),), marker)
    platform = FakePlatform({USER: httpx.ConnectError(marker), OLD_COURSES: html(marker), CAS: html(marker)})
    with pytest.raises(PlatformUnreachableError) as caught:
        await make_client(platform).fetch(session, {})
    assert "unipus edition failed" in caplog.text
    assert marker not in caplog.text + str(caught.value) + repr(session)


@pytest.mark.parametrize(
    ("new", "old"),
    [
        (html("", 401), html("", 500)),
        (httpx.Response(403, json={"msg": "x"}), html("", 500)),
        (html("", 500), LOGIN_SCRIPT),
    ],
)
async def test_outage_of_the_only_edition_is_not_an_expired_session(new: Any, old: Any) -> None:
    """只开通一版的账号，没开通的那版每次都像登录失效；有课的那版临时故障时不能判成登录失效。"""
    with pytest.raises(PlatformUnreachableError) as caught:
        await fetch({USER: new, OLD_COURSES: old, CAS: html("登录")})
    assert caught.value.has_expired_part


@pytest.mark.parametrize("strategy_id", ["1871234567890123456", "abc-1", "8"])
async def test_unusual_strategy_id_is_still_read(strategy_id: str) -> None:
    book = course()["courseResourceList"][0] | {"strategyId": strategy_id}
    task, result = await fetch_unit(**{COURSES: ok({"courseList": [course(courseResourceList=[book])]})})
    assert task.total_count == 2 and result.is_complete


@pytest.mark.parametrize("strategy_id", [None, "", 0, "0"])
async def test_book_without_required_tasks_is_normal(strategy_id: Any) -> None:
    book = course()["courseResourceList"][0] | {"strategyId": strategy_id}
    result, _ = await fetch(EMPTY_OLD | new_site(**{COURSES: ok({"courseList": [course(courseResourceList=[book])]})}))
    assert (result.tasks, result.is_complete) == ((), True)


async def test_unreadable_strategy_id_is_not_no_homework() -> None:
    good = course()["courseResourceList"][0]
    books = [good, good | {"id": 56, "strategyId": {"id": 1}}]
    result, _ = await fetch(EMPTY_OLD | new_site(**{COURSES: ok({"courseList": [course(courseResourceList=books)]})}))
    assert len(result.tasks) == 1 and not result.is_complete


def test_overlong_homework_url_falls_back() -> None:
    url = stable_homework_url("https://u.unipus.cn/user/student/homework/index?courseId=1&eccId=" + "课" * 60)
    assert url == "https://u.unipus.cn/"


async def test_homework_url_with_raw_chinese_is_read() -> None:
    page = OLD_CATALOG_PAGE.replace("homework/index?", "homework/index?courseName=大学英语&")
    assert page != OLD_CATALOG_PAGE
    result, platform = await fetch(EMPTY_NEW | old_site(row(1), **{OLD_CATALOG: html(page)}))
    assert result.is_complete and [task.title for task in result.tasks] == ["作业 1"]
    referer = platform.sent_to(OLD_LIST)[0].headers["referer"]
    assert referer.isascii() and httpx.URL(referer).params["courseName"] == "大学英语"


def test_malformed_links_do_not_hide_the_others() -> None:
    bad_course = OLD_COURSE_PAGE.replace("/user/student/mycourse/courseCatalog", "https://[bad/courseCatalog")
    courses, is_whole = parse_old_courses(OLD_COURSE_PAGE + bad_course)
    assert len(courses) == 1 and not is_whole
    with pytest.raises(PageChangedError):
        parse_old_courses(bad_course)


async def test_crash_on_one_course_does_not_break_the_others(caplog: pytest.LogCaptureFixture) -> None:
    async def read(name: str) -> EditionResult:
        if name == "坏":
            raise RuntimeError("页面原文")
        return EditionResult()

    stop_at = time.monotonic() + 60
    assert not (await read_each(["坏", "好"], read, stop_at)).is_complete
    with pytest.raises(PageChangedError):
        await read_each(["坏"], read, stop_at)
    assert "RuntimeError" in caplog.text and "页面原文" not in caplog.text


@pytest.mark.parametrize("is_old_broken", [True, False])
async def test_crash_in_one_edition_does_not_break_the_other(
    monkeypatch: pytest.MonkeyPatch, is_old_broken: bool
) -> None:
    async def broken(*_args: object) -> None:
        raise RuntimeError("x")

    reader = "UnipusOldReader" if is_old_broken else "UnipusNewReader"
    monkeypatch.setattr(f"note_cue.manager.study.unipus_client.{reader}.read", broken)
    result, _ = await fetch(new_site() | old_site(row(1)))
    assert len(result.tasks) == 1 and not result.is_complete and not result.has_expired_part
