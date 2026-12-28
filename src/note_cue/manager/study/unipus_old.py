"""U校园旧版（``u.unipus.cn``）：一份作业算一条任务；测试不读。"""

import logging
import math
import re
from collections.abc import Callable
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit

import httpx

from note_cue.consts.study_consts import (
    MAX_COURSE_NAME_LENGTH,
    MAX_TASK_TITLE_LENGTH,
    MAX_TASK_URL_LENGTH,
    StudyEdition,
    StudyTaskState,
)
from note_cue.consts.unipus_consts import (
    EMPTY_COURSES_MARKER,
    FLAG_ON,
    LOGIN_FORM_PATTERN,
    OLD_ACTIVE_COURSE_CLASS,
    OLD_CATALOG_PATH,
    OLD_COURSE_CONTAINER_CLASSES,
    OLD_COURSE_ITEM_CLASS,
    OLD_COURSE_LINK_CLASS,
    OLD_COURSE_NAME_CLASS,
    OLD_COURSES_URL,
    OLD_FIRST_PAGE,
    OLD_HOMEWORK_LINK_PATTERN,
    OLD_HOMEWORK_LIST_URL,
    OLD_HOMEWORK_PATH,
    OLD_HOMEWORK_TYPE,
    OLD_LIST_LINK_PATTERN,
    OLD_LOGIN_SCRIPT_PATTERN,
    OLD_MAX_PAGES,
    OLD_PAGE_SIZE,
    OLD_ROOT_URL,
    OLD_SERVICE_URL,
    OLD_STABLE_PARAMS,
    OLD_STATES,
    OLD_TEST_TYPE,
    SSO_INTERSTITIAL_PATH,
)
from note_cue.manager.study.http_session import AJAX_HEADERS, StudyHttp, StudyResponse, ensure_ok
from note_cue.manager.study.parsing import (
    TextExtractor,
    as_dict,
    clean_text,
    first_id,
    parse_moment,
    resolve_link,
    stable_id,
    to_int,
)
from note_cue.manager.study.types import PageChangedError, RemoteTask, SessionExpiredError
from note_cue.manager.study.unipus_common import (
    SESSION_EXPIRED_MESSAGE,
    EditionResult,
    enter_service,
    is_sso_page,
    read_api,
    read_each,
)

logger = logging.getLogger(__name__)

OLD_KEY_PREFIX = "old"
VOID_TAGS = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
)


@dataclass(frozen=True, slots=True)
class OldCourse:
    """课程列表里的一门课。"""

    course_id: str
    name: str
    catalog_url: str


@dataclass(slots=True)
class _CourseItem:
    is_active: bool
    name: str = ""
    link: str = ""


class _CourseListParser(HTMLParser):
    """收集 ``.my_course_item`` 里的课程名与隐藏的课程地址。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.items: list[_CourseItem] = []
        self.has_container = False
        self._depth = 0
        """当前课程条目内还没闭合的标签层数；0 表示不在条目里。"""
        self._link_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        fields = dict(attrs)
        classes = frozenset((fields.get("class") or "").split())
        self.has_container = self.has_container or bool(classes & OLD_COURSE_CONTAINER_CLASSES)
        if OLD_COURSE_ITEM_CLASS in classes:
            self.items.append(_CourseItem(OLD_ACTIVE_COURSE_CLASS in classes))
            self._depth, self._link_depth = 1, 0
            return
        if not self._depth:
            return
        if tag not in VOID_TAGS:
            self._depth += 1
        if OLD_COURSE_LINK_CLASS in classes and not self.items[-1].link:
            self._link_depth = self._depth
        if OLD_COURSE_NAME_CLASS in classes:
            self.items[-1].name = self.items[-1].name or fields.get("title") or ""

    def handle_endtag(self, tag: str) -> None:
        if not self._depth or tag in VOID_TAGS:
            return
        if self._link_depth == self._depth:
            self._link_depth = 0
        self._depth -= 1

    def handle_data(self, data: str) -> None:
        if self._link_depth:
            self.items[-1].link += data


def _query(url: str) -> dict[str, str]:
    return dict(parse_qsl(urlsplit(url).query))


def parse_old_courses(html: str) -> tuple[list[OldCourse], bool]:
    """解析课程列表页。

    Returns:
        课程，以及是不是每一条都认得出来。

    Raises:
        PageChangedError: 不像课程列表页，或有课却一门也认不出来。
    """
    parser = _CourseListParser()
    parser.feed(html)
    parser.close()
    courses: dict[str, OldCourse] = {}
    unknown = 0
    for item in parser.items:
        url = resolve_link(OLD_ROOT_URL, item.link)
        course_id = stable_id(_query(url).get("courseId"))
        if urlsplit(url).path != OLD_CATALOG_PATH or not course_id:
            unknown += int(item.is_active or bool(item.link.strip()))
            continue
        name = clean_text(item.name, MAX_COURSE_NAME_LENGTH)
        courses.setdefault(course_id, OldCourse(course_id, name, url))
    is_course_page = parser.has_container or EMPTY_COURSES_MARKER in TextExtractor.extract(html)
    if not courses and (unknown or not is_course_page):
        raise PageChangedError("U校园旧版课程页的结构变了")
    return list(courses.values()), not unknown


def _find_links(pattern: re.Pattern[str], html: str) -> list[str]:
    # 只还原 &amp;：地址也会出现在脚本里，整体反转义会把 &sect 一类的参数名当成实体
    return [urljoin(OLD_ROOT_URL, link.replace("&amp;", "&")) for link in pattern.findall(html)]


def find_homework_page(html: str) -> str:
    """从课程目录页找作业页的地址；只有测试或没有时返回空串。"""
    links = _find_links(OLD_HOMEWORK_LINK_PATTERN, html)
    return next((link for link in links if _query(link).get("type") != OLD_TEST_TYPE), "")


def find_list_params(html: str) -> tuple[str, str]:
    """从作业页的脚本里取列表接口的 ``(school_id, courseId)``。

    Raises:
        PageChangedError: 找不到。
    """
    for link in _find_links(OLD_LIST_LINK_PATTERN, html):
        params = _query(link)
        school_id, course_id = stable_id(params.get("school_id")), stable_id(params.get("courseId"))
        if school_id and course_id:
            return school_id, course_id
    raise PageChangedError("U校园旧版作业页的结构变了")


def stable_homework_url(url: str) -> str:
    """只保留不会过期的参数。"""
    params = _query(url)
    kept = {name: params[name] for name in OLD_STABLE_PARAMS if params.get(name)}
    stable = f"{urljoin(OLD_ROOT_URL, OLD_HOMEWORK_PATH)}?{urlencode(kept)}"
    # 重新编码后可能变长；存不下时给平台首页
    return stable if len(stable) <= MAX_TASK_URL_LENGTH else OLD_ROOT_URL


def read_deadline(row: dict[str, Any]) -> tuple[int | None, bool]:
    """取提交截止时间，以及它是否可信。

    开了互评的作业，``end_time`` 是互评的截止时间；提交截止只有在页面显示互评时间时才知道（互评开始的时刻）。
    """
    field = "end_time"
    if to_int(row.get("peer_evaluation_enable")) == FLAG_ON:
        if to_int(row.get("show_evaluation_time")) != FLAG_ON:
            return None, True
        field = "peer_evaluation_start_time"
    raw = row.get(field)
    deadline = parse_moment(raw)
    is_blank = raw is None or not str(raw).strip()
    return deadline, deadline is not None or is_blank


class UnipusOldReader:
    """读一次旧版的全部作业。"""

    def __init__(self, web: StudyHttp, clock: Callable[[], int]) -> None:
        """
        Args:
            web: 已带登录 Cookie 的网络会话。
            clock: 取当前毫秒时间戳。
        """
        self._web = web
        self._clock = clock

    async def read(self, stop_at: float) -> EditionResult:
        """读全部课程；没有课时返回空的完整结果。

        Raises:
            StudyError: 登录失效、连不上或结构变了，且一门课都没读到。
        """
        try:
            courses, is_whole = parse_old_courses(await self._read_page(OLD_COURSES_URL))
        except (SessionExpiredError, PageChangedError):
            # 没有登录时，带着统一登录的 Cookie 会自动登进去，但停在首页而不是课程页，所以认不出来也要再读一次
            await enter_service(self._web, OLD_SERVICE_URL)
            courses, is_whole = parse_old_courses(await self._read_page(OLD_COURSES_URL))
        result = await read_each(courses, self._read_course, stop_at)
        return EditionResult(result.tasks, result.is_complete and is_whole, result.unverified_keys)

    async def _read_page(self, url: str) -> str:
        """读一张页面，确认它不是登录页。"""
        response = await self._web.get(url)
        if self._is_logged_out(response, url):
            raise SessionExpiredError(SESSION_EXPIRED_MESSAGE)
        ensure_ok(response)
        return response.text()

    @staticmethod
    def _is_logged_out(response: StudyResponse, url: str) -> bool:
        if is_sso_page(response) or response.path == SSO_INTERSTITIAL_PATH:
            return True
        text = response.text()
        if OLD_LOGIN_SCRIPT_PATTERN.search(text):
            return True
        # 页面自己也可能有修改密码的表单，所以只在被带到别处时才凭密码框判断
        return response.path != urlsplit(url).path and LOGIN_FORM_PATTERN.search(text) is not None

    async def _read_course(self, course: OldCourse) -> EditionResult:
        """课程目录 → 作业页 → 分页的作业列表。"""
        homework_url = find_homework_page(await self._read_page(course.catalog_url))
        if not homework_url:
            raise PageChangedError("U校园旧版课程目录里没有作业入口")
        school_id, course_id = find_list_params(await self._read_page(homework_url))
        rows, is_whole = await self._read_rows(school_id, course_id, homework_url)
        tasks: list[RemoteTask] = []
        unverified: set[str] = set()
        for homework_id, row in rows.items():
            if str(to_int(row.get("type"))) == OLD_TEST_TYPE:
                continue
            deadline, is_verified = read_deadline(row)
            title = clean_text(row.get("title"), MAX_TASK_TITLE_LENGTH)
            is_whole = is_whole and bool(title)
            if not title:
                continue
            key = f"{OLD_KEY_PREFIX}:{course.course_id}:{homework_id}"
            if not is_verified:
                unverified.add(key)
            tasks.append(
                RemoteTask(
                    external_key=key,
                    course_key=f"{OLD_KEY_PREFIX}:{course.course_id}",
                    course_name=course.name,
                    title=title,
                    state=OLD_STATES.get(to_int(row.get("state")), StudyTaskState.UNKNOWN),
                    start_at=parse_moment(row.get("start_time")),
                    deadline_at=deadline,
                    edition=StudyEdition.UNIPUS_OLD,
                    url=stable_homework_url(homework_url),
                )
            )
        if rows and not tasks and not is_whole:
            raise PageChangedError("U校园旧版作业接口的结构变了")
        return EditionResult(tuple(tasks), is_whole, frozenset(unverified))

    async def _read_rows(self, school_id: str, course_id: str, referer: str) -> tuple[dict[str, dict[str, Any]], bool]:
        """翻完全部页，返回作业 id → 行，以及条数是否与平台说的总数一致。"""
        rows: dict[str, dict[str, Any]] = {}
        total, last_page, page = 0, OLD_FIRST_PAGE, OLD_FIRST_PAGE
        while page <= min(last_page, OLD_MAX_PAGES):
            result = await self._read_list_page(school_id, course_id, page, referer)
            total, size = to_int(result.get("totalRow")), to_int(result.get("pageSize")) or OLD_PAGE_SIZE
            batch = result.get("list")
            if total is None or (not isinstance(batch, list) and total > 0):
                raise PageChangedError("U校园旧版作业接口的结构变了")
            last_page = to_int(result.get("totalPage")) or math.ceil(total / max(size, 1))
            for row in map(as_dict, batch or []):
                homework_id = first_id(row, "homework_id")
                if homework_id:
                    rows.setdefault(homework_id, row)
            page += 1
        if total and not rows:
            raise PageChangedError("U校园旧版作业接口的结构变了")
        return rows, len(rows) >= total

    async def _read_list_page(self, school_id: str, course_id: str, page: int, referer: str) -> dict[str, Any]:
        params = {
            "length": str(OLD_PAGE_SIZE),
            "school_id": school_id,
            "courseId": course_id,
            "type": OLD_HOMEWORK_TYPE,
            "start": str(page),
            "newState": "",
            "state": "",
            "time": str(self._clock()),
        }
        # 页面里的地址可能带没编码的中文，请求头放不下；httpx.URL 会编码，与真正打开的地址一致
        headers = {**AJAX_HEADERS, "Referer": str(httpx.URL(referer))}
        response = await self._web.get(OLD_HOMEWORK_LIST_URL, params=params, headers=headers)
        if OLD_LOGIN_SCRIPT_PATTERN.search(response.text()):
            raise SessionExpiredError(SESSION_EXPIRED_MESSAGE)
        payload = read_api(response)
        if to_int(payload.get("code")) != 0 or not isinstance(payload.get("rs"), dict):
            raise PageChangedError("U校园旧版作业接口的结构变了")
        return payload["rs"]
