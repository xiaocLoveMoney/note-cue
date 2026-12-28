"""学习通页面与接口响应的解析，都是纯函数。认不出来抛 ``PageChangedError``，不返回空结果。"""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from html.parser import HTMLParser
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

from note_cue.consts.chaoxing_consts import (
    ANSWER_RANGE_PATTERN,
    ARIA_COURSE_LABEL,
    ARIA_REMAINING_LABEL,
    ARIA_SEPARATORS,
    ARIA_STATUS_LABEL,
    ARIA_TITLE_LABEL,
    COUNTDOWN_PATTERN,
    COUNTDOWN_UNITS,
    COURSE_NAME_QUOTES,
    COURSE_PAGE_FIXED_PARAMS,
    COURSE_PAGE_URL,
    DEADLINE_PATTERN,
    EMPTY_LIST_MARKER,
    HAVE_MORE_PATTERN,
    NO_DEADLINE_PATTERN,
    NO_MORE_VALUES,
    QR_ENC_INPUT,
    QR_FIELD_PATTERN,
    QR_UUID_INPUT,
    STATUS_STATES,
    WORK_LIST_URL,
    WORK_PAGE_MARKERS,
    WORK_TYPE,
    YEARLESS_FUTURE_DAYS,
)
from note_cue.consts.study_consts import MAX_COURSE_NAME_LENGTH, MAX_TASK_TITLE_LENGTH, StudyTaskState
from note_cue.consts.time_consts import MILLIS_PER_DAY, MILLIS_PER_MINUTE, MILLIS_PER_SECOND
from note_cue.manager.study.parsing import (
    FAR_FUTURE_MILLIS,
    PLATFORM_TZ,
    TextExtractor,
    as_dict,
    clean_text,
    first_id,
    platform_millis,
    resolve_link,
    stable_id,
)
from note_cue.manager.study.types import PageChangedError

MomentParts = tuple[str | None, ...]
MOMENT_GROUPS = 5
"""一个时刻在正则里占的分组数：年、月、日、时、分。"""


@dataclass(frozen=True, slots=True)
class ChaoxingCourse:
    """课程接口里的一门课。"""

    course_id: str
    clazz_id: str
    cpi: str
    name: str


@dataclass(frozen=True, slots=True)
class Countdown:
    """列表上的「剩余时间」。"""

    millis: int
    precision: int
    """显示的最小单位（毫秒）；只写到「小时」的，误差可达一小时。"""

    def deadline_from(self, now: int) -> int:
        """换算成截止时刻，进到整分钟：平台显示时舍掉了不足一分钟的部分。"""
        return -(-(now + self.millis) // MILLIS_PER_MINUTE) * MILLIS_PER_MINUTE


@dataclass(frozen=True, slots=True)
class WorkEntry:
    """作业列表里的一条。"""

    external_key: str
    course_id: str
    clazz_id: str
    course_name: str
    """列表页上的课程名，可能被截断；优先用课程接口的。"""
    title: str
    state: StudyTaskState
    countdown: Countdown | None
    detail_url: str


@dataclass(frozen=True, slots=True)
class WorkListing:
    """解析后的作业列表。"""

    entries: tuple[WorkEntry, ...]
    is_whole: bool
    """页面声明没有下一页，且每一条都认得出来。"""
    is_explicitly_empty: bool
    """页面上写着没有作业。"""


@dataclass(frozen=True, slots=True)
class DetailTimes:
    """详情页上的起止时间。"""

    start_at: int | None
    deadline_at: int | None
    """None 表示页面明确写了不限时间。"""


class _InputParser(HTMLParser):
    """收集 ``<input>`` 的 id → value；同一个 id 取第一个。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.values: dict[str, str] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "input":
            return
        fields = dict(attrs)
        self.values.setdefault(fields.get("id") or "", fields.get("value") or "")


class _WorkListParser(HTMLParser):
    """收集带 ``data`` 的 ``<li>``，以及它自己或内部第一个写着作业名称的 ``aria-label``。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: list[tuple[str, str]] = []
        self._is_open = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        fields = dict(attrs)
        if tag == "li":
            self._is_open = "data" in fields
            if self._is_open:
                self.rows.append((fields.get("data") or "", ""))
        label = fields.get("aria-label") or ""
        if self._is_open and not self.rows[-1][1] and label.strip().startswith(ARIA_TITLE_LABEL):
            self.rows[-1] = (self.rows[-1][0], label)

    def handle_endtag(self, tag: str) -> None:
        if tag == "li":
            self._is_open = False


def parse_qr_page(html: str) -> tuple[str, str]:
    """从扫码页取 ``(uuid, enc)``。

    Raises:
        PageChangedError: 找不到，或形状不对。
    """
    parser = _InputParser()
    parser.feed(html)
    parser.close()
    uuid, enc = parser.values.get(QR_UUID_INPUT, ""), parser.values.get(QR_ENC_INPUT, "")
    if not QR_FIELD_PATTERN.fullmatch(uuid) or not QR_FIELD_PATTERN.fullmatch(enc):
        raise PageChangedError("扫码页的结构变了")
    return uuid, enc


def parse_courses(payload: dict[str, Any]) -> dict[str, ChaoxingCourse]:
    """解析课程接口，返回 courseId → 课程；没有课程信息的条目（文件夹等）跳过。

    Raises:
        PageChangedError: 没有 ``channelList``，或有条目却一门课也认不出来。
    """
    channels = payload.get("channelList")
    if not isinstance(channels, list):
        raise PageChangedError("课程接口的结构变了")
    courses: dict[str, ChaoxingCourse] = {}
    for channel in channels:
        content = as_dict(as_dict(channel).get("content"))
        rows = as_dict(content.get("course")).get("data")
        for row in rows if isinstance(rows, list) else []:
            course_id = stable_id(as_dict(row).get("id"))
            if not course_id:
                continue
            name = clean_text(row.get("name"), MAX_COURSE_NAME_LENGTH)
            course = ChaoxingCourse(course_id, first_id(content, "id"), first_id(content, "cpi"), name)
            courses.setdefault(course_id, course)
    if channels and not courses:
        raise PageChangedError("课程接口的结构变了")
    return courses


def parse_countdown(text: str) -> Countdown | None:
    """解析「312小时55分钟」「2天3小时」；认不出来时返回 None。"""
    parts = [(int(number), COUNTDOWN_UNITS[unit]) for number, unit in COUNTDOWN_PATTERN.findall(text)]
    if not parts:
        return None
    return Countdown(sum(number * unit for number, unit in parts), min(unit for _, unit in parts))


def parse_work_list(html: str) -> WorkListing:
    """解析作业列表页。

    Raises:
        PageChangedError: 不像作业列表页，或有作业却一条也认不出来。
    """
    parser = _WorkListParser()
    parser.feed(html)
    parser.close()
    entries: dict[str, WorkEntry] = {}
    unknown = 0
    for data, label in parser.rows:
        if not label:
            unknown += int("taskrefId=" in data or "workId=" in data)
            continue
        url = resolve_link(WORK_LIST_URL, data)
        if not url:
            unknown += 1
            continue
        params = {name.lower(): value for name, value in parse_qsl(urlsplit(url).query)}
        if params.get("type", WORK_TYPE) != WORK_TYPE:
            continue
        entry = _parse_entry(label, url, params)
        if entry is None:
            unknown += 1
            continue
        entries.setdefault(entry.external_key, entry)
    if not entries:
        _check_empty_page(html, unknown)
    more = HAVE_MORE_PATTERN.search(html)
    has_no_more = more is not None and more.group(1).lower() in NO_MORE_VALUES
    is_explicitly_empty = not entries and EMPTY_LIST_MARKER in TextExtractor.extract(html)
    return WorkListing(tuple(entries.values()), has_no_more and not unknown, is_explicitly_empty)


def _check_empty_page(html: str, unknown: int) -> None:
    """一条也没有时，确认这真是一张空的作业列表。"""
    is_work_page = any(marker in html for marker in (*WORK_PAGE_MARKERS, EMPTY_LIST_MARKER))
    if unknown or ARIA_STATUS_LABEL in html or not is_work_page:
        raise PageChangedError("作业列表页的结构变了")


def _parse_entry(label: str, url: str, params: dict[str, str]) -> WorkEntry | None:
    """拆开 ``作业名称…作业状态…所属课程…(剩余时间…)``。

    从右往左找分隔的字样：标题是老师写的自由文本，里面可能也有「作业状态」这类字。
    """
    text = " ".join(label.split())
    course_at = text.rfind(ARIA_COURSE_LABEL)
    status_at = text.rfind(ARIA_STATUS_LABEL, 0, max(course_at, 0))
    course_id = stable_id(params.get("courseid"))
    external_key = _external_key(course_id, params)
    if status_at < 0 or not external_key:
        return None
    title = text[len(ARIA_TITLE_LABEL) : status_at].strip(ARIA_SEPARATORS)
    status = text[status_at + len(ARIA_STATUS_LABEL) : course_at].strip(ARIA_SEPARATORS)
    course, _, remaining = text[course_at + len(ARIA_COURSE_LABEL) :].partition(ARIA_REMAINING_LABEL)
    if not title or not status:
        return None
    return WorkEntry(
        external_key=external_key,
        course_id=course_id,
        clazz_id=stable_id(params.get("clazzid")) or stable_id(params.get("classid")),
        course_name=clean_text(course.strip(ARIA_SEPARATORS + COURSE_NAME_QUOTES), MAX_COURSE_NAME_LENGTH),
        title=clean_text(title, MAX_TASK_TITLE_LENGTH),
        state=STATUS_STATES.get(status, StudyTaskState.UNKNOWN),
        countdown=parse_countdown(remaining),
        detail_url=url,
    )


def _external_key(course_id: str, params: dict[str, str]) -> str:
    """两种详情地址带的 id 不是同一种，前缀分开，避免撞在一起。"""
    task_id, work_id = stable_id(params.get("taskrefid")), stable_id(params.get("workid"))
    if not course_id or not (task_id or work_id):
        return ""
    return f"cx:task:{course_id}:{task_id}" if task_id else f"cx:work:{course_id}:{work_id}"


def course_page_url(course_id: str, clazz_id: str, cpi: str) -> str:
    """课程的作业页；缺班级或 cpi 时退回作业汇总页。"""
    if not clazz_id or not cpi:
        return WORK_LIST_URL
    params = {"courseid": course_id, "clazzid": clazz_id, "cpi": cpi, **COURSE_PAGE_FIXED_PARAMS}
    return f"{COURSE_PAGE_URL}?{urlencode(params)}"


def parse_detail(html: str, *, now: int, countdown_deadline: int | None) -> DetailTimes | None:
    """从详情页读起止时间。

    Args:
        html: 详情页。
        now: 当前时间，推断年份用。
        countdown_deadline: 由列表倒计时算出的截止时间，用来定年份；没有倒计时时为 None。

    Returns:
        起止时间；页面上找不到时间的字样时为 None（不等于「没有截止时间」）。
    """
    text = TextExtractor.extract(html)
    found = ANSWER_RANGE_PATTERN.search(text)
    if found:
        groups = found.groups()
        deadline = _resolve(groups[MOMENT_GROUPS:], now, countdown_deadline)
        if deadline is not None:
            return DetailTimes(_resolve_start(groups[:MOMENT_GROUPS], deadline), _none_if_far(deadline))
    single = DEADLINE_PATTERN.search(text)
    deadline = _resolve(single.groups(), now, countdown_deadline) if single else None
    if deadline is not None:
        return DetailTimes(None, _none_if_far(deadline))
    return DetailTimes(None, None) if NO_DEADLINE_PATTERN.search(text) else None


def _none_if_far(deadline: int) -> int | None:
    return deadline if deadline < FAR_FUTURE_MILLIS else None


def _candidates(parts: MomentParts, years: Iterable[int]) -> list[int]:
    month, day, hour, minute = (int(part or 0) for part in parts[1:])
    moments = (platform_millis(year, month, day, hour, minute) for year in years)
    return [moment for moment in moments if moment is not None]


def _year_of(millis: int) -> int:
    return datetime.fromtimestamp(millis / MILLIS_PER_SECOND, PLATFORM_TZ).year


def _resolve(parts: MomentParts, now: int, anchor: int | None) -> int | None:
    """定出截止时刻；页面没写年份时，有倒计时就取离它最近的一年。"""
    if parts[0]:
        return next(iter(_candidates(parts, (int(parts[0]),))), None)
    year = _year_of(anchor if anchor is not None else now)
    moments = _candidates(parts, (year - 1, year, year + 1))
    if not moments:
        return None
    if anchor is not None:
        return min(moments, key=lambda moment: abs(moment - anchor))
    limit = now + YEARLESS_FUTURE_DAYS * MILLIS_PER_DAY
    return max((moment for moment in moments if moment <= limit), default=moments[0])


def _resolve_start(parts: MomentParts, deadline: int) -> int | None:
    """开始时间不会晚于截止时间，据此补年份。"""
    if parts[0]:
        return next(iter(_candidates(parts, (int(parts[0]),))), None)
    year = _year_of(deadline)
    return max((m for m in _candidates(parts, (year - 1, year)) if m <= deadline), default=None)
