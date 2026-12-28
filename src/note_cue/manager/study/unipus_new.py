"""U校园新版（``uai.unipus.cn``）：一个单元算一条任务，进度按老师勾选的必修小任务统计。

截止时间在另一个站点 ``ucontent.unipus.cn``，它可能还要一个平台前端签发的请求头。这里不伪造那个请求头：
拿不到时单元与进度照常返回，并放进 ``unverified_keys``。
"""

import logging
import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

from note_cue.consts.study_consts import (
    MAX_COURSE_NAME_LENGTH,
    MAX_TASK_TITLE_LENGTH,
    StudyEdition,
    StudyTaskState,
)
from note_cue.consts.time_consts import MILLIS_PER_DAY
from note_cue.consts.unipus_consts import (
    ENDED_COURSE_KEEP_DAYS,
    FULL_PROGRESS,
    MAX_NODE_DEPTH,
    NEW_COURSE_PAGE_URL,
    NEW_COURSES_URL,
    NEW_SERVICE_URL,
    NEW_STRATEGY_URL,
    NEW_UNIT_TASKS_URL,
    NEW_UNIT_TIMES_URL,
    NEW_UNITS_URL,
    NEW_USER_INFO_URL,
    UNFORMATTED_PATH_CHARS,
)
from note_cue.manager.study.http_session import StudyHttp
from note_cue.manager.study.parsing import as_dict, clean_text, first_id, parse_moment, stable_id, to_int
from note_cue.manager.study.types import (
    KnownTask,
    PageChangedError,
    RemoteTask,
    SessionExpiredError,
    StudyError,
)
from note_cue.manager.study.unipus_common import EditionResult, enter_service, read_api, read_each

logger = logging.getLogger(__name__)

NEW_KEY_PREFIX = "new"
NO_STRATEGY = 0
"""老师没有设置必修。"""
MAX_CONTENT_FAILURES = 2
"""截止时间接口连续失败这么多次，本次同步就不再请求它。"""


@dataclass(frozen=True, slots=True)
class _User:
    app_user_id: str
    sso_id: str
    open_id: str


@dataclass(frozen=True, slots=True)
class _Resource:
    """一门课里的一本教程；单元、进度、必修设置都挂在教程上。"""

    resource_id: str
    instance_id: str
    strategy_id: int | str
    """必修设置的 id；0 表示老师没有设置必修。"""
    course_name: str


@dataclass(frozen=True, slots=True)
class _Node:
    """单元里的一个节点。"""

    progress: float
    leaf_ids: tuple[str, ...]
    """自己与全部下级的 id：截止时间挂在最底层的节点上。"""


@dataclass(frozen=True, slots=True)
class _Window:
    start_at: int | None
    end_at: int | None


def _progress(value: object) -> float:
    try:
        progress = float(value) if isinstance(value, str | int | float) else 0.0
    except ValueError:
        return 0.0
    # NaN 与任何数比较都不成立，放过去会被当成已完成
    return progress if math.isfinite(progress) else 0.0


def _value_of(payload: dict[str, Any]) -> dict[str, Any]:
    """取接口的 ``value``。

    Raises:
        PageChangedError: 接口说失败，或没有 ``value``。
    """
    value = payload.get("value")
    if payload.get("success") is False or not isinstance(value, dict):
        raise PageChangedError("U校园新版接口的结构变了")
    return value


def _list_of(value: dict[str, Any], name: str) -> list[Any]:
    rows = value.get(name)
    if not isinstance(rows, list):
        raise PageChangedError("U校园新版接口的结构变了")
    return rows


def _index_nodes(rows: object, found: dict[str, _Node], depth: int = 0) -> tuple[str, ...]:
    """把节点树摊平成 id → 节点，返回这一层及以下的全部 id。"""
    ids: list[str] = []
    if depth > MAX_NODE_DEPTH or not isinstance(rows, list):
        return ()
    for row in rows:
        node = as_dict(row)
        below = _index_nodes(node.get("children"), found, depth + 1)
        node_id = stable_id(node.get("nodeId"))
        own = (node_id, *below) if node_id else below
        if node_id:
            found[node_id] = _Node(_progress(node.get("finishProgress")), own)
        ids.extend(own)
    return tuple(ids)


def _parse_windows(payload: dict[str, Any]) -> dict[str, _Window]:
    """解析截止时间接口；时间优先取 ``strategies`` 里的，没有时取叶子自己的。"""
    leafs = as_dict(payload.get("rt")).get("leafs")
    if to_int(payload.get("code")) not in (None, 0) or not isinstance(leafs, dict):
        raise PageChangedError("U校园新版截止时间接口的结构变了")
    windows: dict[str, _Window] = {}
    for leaf_id, raw in leafs.items():
        leaf = as_dict(raw)
        strategies = as_dict(leaf.get("strategies"))
        start = strategies.get("start_time", leaf.get("start_time"))
        end = strategies.get("end_time", leaf.get("end_time"))
        windows[leaf_id] = _Window(parse_moment(start), parse_moment(end))
    return windows


def _strategy_id(value: object) -> int | str | None:
    """必修设置的 id：没有设置必修时为 0，认不出来时为 None（不能当成没有设置）。"""
    if value is None or value == "":
        return NO_STRATEGY
    number = to_int(value)
    # 太长的数字、带字母的 id 原样带回去
    return number if number is not None else stable_id(value) or None


class UnipusNewReader:
    """读一次新版的全部单元。"""

    def __init__(self, web: StudyHttp, open_id: str, known: Mapping[str, KnownTask], clock: Callable[[], int]) -> None:
        """
        Args:
            web: 已带登录 Cookie 的网络会话。
            open_id: 统一登录返回的用户标识，读截止时间要用；没有时为空串。
            known: 上次的结果。
            clock: 取当前毫秒时间戳。
        """
        self._web = web
        self._open_id = open_id
        self._known = known
        self._clock = clock
        self._content_failures = 0

    async def read(self, stop_at: float) -> EditionResult:
        """读全部课程；没有课时返回空的完整结果。

        Raises:
            StudyError: 登录失效、连不上或结构变了，且一门课都没读到。
        """
        user = await self._read_user()
        payload = read_api(await self._web.get(NEW_COURSES_URL))
        resources, is_whole = self._parse_courses(_list_of(_value_of(payload), "courseList"))
        result = await read_each(resources, lambda resource: self._read_resource(user, resource), stop_at)
        return EditionResult(result.tasks, result.is_complete and is_whole, result.unverified_keys)

    async def _read_user(self) -> _User:
        """读用户信息，它也是「确实登录着」的证据；站点登录失效时用统一登录换一次。"""
        try:
            payload = read_api(await self._web.get(NEW_USER_INFO_URL))
        except SessionExpiredError:
            await enter_service(self._web, NEW_SERVICE_URL)
            payload = read_api(await self._web.get(NEW_USER_INFO_URL))
        info = as_dict(_value_of(payload).get("userInfo"))
        app_user_id = first_id(info, "appUserId")
        if not app_user_id:
            raise PageChangedError("U校园新版用户接口的结构变了")
        open_id = self._open_id or first_id(info, "openId", "openid")
        return _User(app_user_id, first_id(info, "ssoId"), open_id)

    def _parse_courses(self, rows: list[Any]) -> tuple[list[_Resource], bool]:
        """返回要读的教程，以及是不是每一条都认得出来。"""
        resources: list[_Resource] = []
        unknown = 0
        ended_before = self._clock() - ENDED_COURSE_KEEP_DAYS * MILLIS_PER_DAY
        for row in rows:
            course = as_dict(row)
            end_at = parse_moment(course.get("endTime"))
            if end_at is not None and end_at < ended_before:
                continue
            books = course.get("courseResourceList")
            if not isinstance(books, list):
                unknown += 1
                continue
            course_name = clean_text(course.get("name"), MAX_COURSE_NAME_LENGTH)
            for book in map(as_dict, books):
                resource_id = first_id(book, "id")
                strategy_id = _strategy_id(book["strategyId"]) if "strategyId" in book else None
                if not resource_id or strategy_id is None:
                    unknown += 1
                    continue
                # 一门课有几本教程时单元会重名，把教程名也写上
                parts = (course_name, clean_text(book.get("name"), MAX_COURSE_NAME_LENGTH))
                name = " · ".join(part for part in parts if part) if len(books) > 1 or not course_name else course_name
                resources.append(
                    _Resource(
                        resource_id=resource_id,
                        instance_id=first_id(book, "instanceId"),
                        strategy_id=strategy_id,
                        course_name=clean_text(name, MAX_COURSE_NAME_LENGTH),
                    )
                )
        if unknown and not resources:
            raise PageChangedError("U校园新版课程接口的结构变了")
        return resources, not unknown

    async def _read_resource(self, user: _User, resource: _Resource) -> EditionResult:
        """读一本教程的全部单元；没有必修任务的单元不返回。"""
        if not resource.strategy_id:
            # 老师没有设置必修
            return EditionResult()
        required = await self._read_required(resource)
        if not required:
            return EditionResult()
        params = {"id": resource.resource_id, "appUserId": user.app_user_id}
        payload = read_api(await self._web.get(NEW_UNITS_URL, params=params))
        units = {first_id(as_dict(unit), "nodeId"): as_dict(unit) for unit in _list_of(_value_of(payload), "unitList")}
        tasks: list[RemoteTask] = []
        unverified: set[str] = set()
        errors: list[StudyError] = []
        for unit_id, task_ids in required.items():
            try:
                task, is_verified = await self._read_unit(user, resource, unit_id, units.get(unit_id, {}), task_ids)
            except SessionExpiredError:
                raise
            except StudyError as e:
                logger.info("unipus unit failed: %s", type(e).__name__)
                errors.append(e)
                continue
            tasks.append(task)
            if not is_verified:
                unverified.add(task.external_key)
        if errors and not tasks:
            raise errors[0]
        return EditionResult(tuple(tasks), not errors, frozenset(unverified))

    async def _read_required(self, resource: _Resource) -> dict[str, tuple[str, ...]]:
        """单元 id → 必修小任务的 id。"""
        body = {"id": resource.strategy_id, "courseResourceId": resource.resource_id}
        payload = read_api(await self._web.post_json(NEW_STRATEGY_URL, body))
        required: dict[str, tuple[str, ...]] = {}
        for row in map(as_dict, _list_of(_value_of(payload), "courseUnitStrategyList")):
            unit_id = first_id(row, "unitId")
            raw_tasks = row.get("requiredTask") or []
            if not unit_id or not isinstance(raw_tasks, list):
                raise PageChangedError("U校园新版必修接口的结构变了")
            task_ids = [stable_id(raw) or first_id(as_dict(raw), "nodeId", "id", "taskId") for raw in raw_tasks]
            if not all(task_ids):
                raise PageChangedError("U校园新版必修接口的结构变了")
            if task_ids:
                required[unit_id] = tuple(dict.fromkeys(task_ids))
        return required

    async def _read_unit(
        self, user: _User, resource: _Resource, unit_id: str, unit: Mapping[str, Any], required: tuple[str, ...]
    ) -> tuple[RemoteTask, bool]:
        """读一个单元，返回任务与截止时间是否确认过。"""
        key = f"{NEW_KEY_PREFIX}:{resource.resource_id}:{unit_id}"
        nodes: dict[str, _Node] = {}
        if _progress(unit.get("finishProgress")) < FULL_PROGRESS:
            nodes = await self._read_nodes(user, resource, unit_id)
            if not any(task_id in nodes for task_id in required):
                raise PageChangedError("U校园新版单元接口的结构变了")
            pending = [i for i in required if i not in nodes or nodes[i].progress < FULL_PROGRESS]
        else:
            pending = []
        state = StudyTaskState.TODO if pending else StudyTaskState.SUBMITTED
        if pending and not any(task_id in nodes for task_id in pending):
            # 剩下的必修任务在进度里都找不到：可能已下架，也可能真没做，不替用户下结论
            state = StudyTaskState.UNKNOWN
        window = await self._read_window(user, resource, unit_id, key, state, pending or list(required), nodes)
        before = self._known.get(key)
        names = [clean_text(unit.get(field), MAX_TASK_TITLE_LENGTH) for field in ("caption", "name")]
        names = [name for index, name in enumerate(names) if name and name not in names[:index]]
        task = RemoteTask(
            external_key=key,
            course_key=f"{NEW_KEY_PREFIX}:{resource.resource_id}",
            course_name=resource.course_name,
            title=clean_text(" ".join(names) or unit_id, MAX_TASK_TITLE_LENGTH),
            state=state,
            start_at=window.start_at if window else None,
            deadline_at=window.end_at if window else (before.deadline_at if before else None),
            done_count=len(required) - len(pending),
            total_count=len(required),
            edition=StudyEdition.UNIPUS_NEW,
            url=NEW_COURSE_PAGE_URL.format(resource=quote(resource.resource_id, safe="")),
        )
        return task, window is not None

    async def _read_nodes(self, user: _User, resource: _Resource, unit_id: str) -> dict[str, _Node]:
        params = {
            "nodeId": unit_id,
            "id": resource.resource_id,
            "appUserId": user.app_user_id,
            "ssoId": user.sso_id,
        }
        payload = read_api(await self._web.get(NEW_UNIT_TASKS_URL, params=params))
        nodes: dict[str, _Node] = {}
        _index_nodes(_list_of(_value_of(payload), "list"), nodes)
        return nodes

    async def _read_window(
        self,
        user: _User,
        resource: _Resource,
        unit_id: str,
        key: str,
        state: StudyTaskState,
        task_ids: list[str],
        nodes: Mapping[str, _Node],
    ) -> _Window | None:
        """读单元的起止时间；没确认到时返回 None。

        没做完的取未完成必修里接下来最早的截止时间，都已过去时取最晚的；做完的取全部必修里最晚的。
        """
        before = self._known.get(key)
        is_settled = state is StudyTaskState.SUBMITTED and before is not None and bool(before.checked_at)
        can_ask = bool(user.open_id and resource.instance_id) and self._content_failures < MAX_CONTENT_FAILURES
        if is_settled or not can_ask:
            return None
        path = {"instance": resource.instance_id, "unit": unit_id, "user": user.open_id}
        quoted = {name: quote(value, safe=UNFORMATTED_PATH_CHARS) for name, value in path.items()}
        try:
            windows = _parse_windows(read_api(await self._web.get(NEW_UNIT_TIMES_URL.format(**quoted))))
        except StudyError as e:
            logger.info("unipus deadline failed: %s", type(e).__name__)
            self._content_failures += 1
            return None
        self._content_failures = 0
        found = [[windows[i] for i in self._leaves(task_id, nodes) if i in windows] for task_id in task_ids]
        ends = [window.end_at for group in found for window in group if window.end_at is not None]
        starts = [window.start_at for group in found for window in group if window.start_at is not None]
        if not ends and not all(found):
            return None
        now = self._clock()
        # 逾期没做的任务不能挡住同单元后面的截止时间
        upcoming = [end for end in ends if end > now] if state is not StudyTaskState.SUBMITTED else []
        return _Window(min(starts, default=None), min(upcoming) if upcoming else max(ends, default=None))

    @staticmethod
    def _leaves(task_id: str, nodes: Mapping[str, _Node]) -> tuple[str, ...]:
        node = nodes.get(task_id)
        return node.leaf_ids if node else (task_id,)
