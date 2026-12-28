"""学习通的只读客户端：扫码或账号密码登录，读作业汇总与截止时间。

读取分三步：课程接口（``result=1`` 是确实登录着的正面证据，顺带补全课程名）→ 作业汇总页 → 部分作业的详情页。
汇总页只有倒计时，截止时间以详情页为准。详情页逐条请求且有预算，读不到的放进 ``unverified_keys``。
"""

import asyncio
import base64
import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from http import HTTPStatus
from typing import Any

import httpx
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.padding import PKCS7

from note_cue.clock import now_millis
from note_cue.consts.chaoxing_consts import (
    CAPTCHA_WORDS,
    CHAOXING_COOKIE_DOMAIN,
    CHAOXING_HOSTS,
    COUNTDOWN_TOLERANCE_MILLIS,
    COURSES_URL,
    CREDENTIAL_WORDS,
    DETAIL_BUDGET_SECONDS,
    DETAIL_MAX_CONSECUTIVE_FAILURES,
    DETAIL_MAX_REQUESTS,
    DETAIL_RECHECK_HOURS,
    JPEG_MEDIA_TYPE,
    JPEG_SIGNATURE,
    LOGIN_FIXED_FORM,
    LOGIN_FORM_CIPHER_SEED,
    LOGIN_PAGE_MARKERS,
    LOGIN_PAGE_PATH_PREFIX,
    LOGIN_URL,
    PASSPORT_HOST,
    PASSPORT_ROOT,
    PNG_MEDIA_TYPE,
    PNG_SIGNATURE,
    QR_IMAGE_FID,
    QR_IMAGE_URL,
    QR_LANDING_URL,
    QR_MOBILE_TIP,
    QR_PAGE_URL,
    QR_STATUS_URL,
    QR_TYPE_CANCELLED,
    QR_TYPE_EXPIRED,
    QR_TYPE_SCANNED,
    QR_TYPE_WAITING,
    RESULT_LOGGED_IN,
    RESULT_LOGGED_OUT,
    RISK_PAGE_MARKERS,
    RISK_PATH_MARKER,
    RISK_SCAN_LENGTH,
    THROTTLE_WORDS,
    USER_ID_COOKIES,
    WORK_LIST_URL,
)
from note_cue.consts.study_consts import (
    MAX_TASKS_PER_ACCOUNT,
    OPEN_TASK_STATES,
    QR_IMAGE_MAX_BYTES,
    QrLoginState,
)
from note_cue.consts.time_consts import MILLIS_PER_HOUR, MILLIS_PER_MINUTE
from note_cue.manager.study.chaoxing_parser import (
    ChaoxingCourse,
    DetailTimes,
    WorkEntry,
    course_page_url,
    parse_courses,
    parse_detail,
    parse_qr_page,
    parse_work_list,
)
from note_cue.manager.study.http_session import (
    AJAX_HEADERS,
    HostPolicy,
    Sleep,
    StudyHttp,
    StudyResponse,
    ensure_ok,
)
from note_cue.manager.study.parsing import as_dict, clean_text, stable_id, to_int
from note_cue.manager.study.types import (
    CaptchaRequiredError,
    CredentialRejectedError,
    FetchResult,
    KnownTask,
    PageChangedError,
    PlatformUnreachableError,
    QrPoll,
    QrTicket,
    RemoteTask,
    SessionExpiredError,
    StudyCredential,
    StudyError,
    StudySession,
)

logger = logging.getLogger(__name__)

CHAOXING_POLICY = HostPolicy(CHAOXING_HOSTS, CHAOXING_COOKIE_DOMAIN)
MAX_MESSAGE_LENGTH = 200
QR_STATES = {
    QR_TYPE_WAITING: QrLoginState.WAITING,
    QR_TYPE_SCANNED: QrLoginState.SCANNED,
    QR_TYPE_EXPIRED: QrLoginState.EXPIRED,
    QR_TYPE_CANCELLED: QrLoginState.CANCELLED,
}


@dataclass(frozen=True, slots=True)
class _Times:
    """一份作业这次得到的起止时间。"""

    deadline_at: int | None
    start_at: int | None = None
    is_verified: bool = True


def encrypt_login_field(text: str) -> str:
    """按登录页前端的格式编码账号或密码（AES-128-CBC、PKCS7、Base64）。

    密钥是公开常量，这一步没有保密作用；报文的保密靠 https。
    """
    padder = PKCS7(algorithms.AES.block_size).padder()
    padded = padder.update(text.encode()) + padder.finalize()
    encryptor = Cipher(algorithms.AES(LOGIN_FORM_CIPHER_SEED), modes.CBC(LOGIN_FORM_CIPHER_SEED)).encryptor()
    return base64.b64encode(encryptor.update(padded) + encryptor.finalize()).decode()


def _check_risk(response: StudyResponse) -> None:
    """风控验证页按限流处理：在本站没法替用户完成验证，只能拉长间隔再试。"""
    head = response.body[:RISK_SCAN_LENGTH].decode(errors="replace")
    if RISK_PATH_MARKER in response.path.lower() or any(marker in head for marker in RISK_PAGE_MARKERS):
        raise PlatformUnreachableError("平台要求安全验证，暂时读不了")


def _is_login_page(response: StudyResponse) -> bool:
    if response.host == PASSPORT_HOST and response.path.startswith(LOGIN_PAGE_PATH_PREFIX):
        return True
    text = response.text()
    return any(marker in text for marker in LOGIN_PAGE_MARKERS)


def _ensure_logged_in(response: StudyResponse) -> None:
    """检查业务页面的响应。

    Raises:
        SessionExpiredError: 是登录页（平台常用 200 返回它）。
        PlatformUnreachableError: 5xx、限流或风控。
        PageChangedError: 其余非 200。
    """
    _check_risk(response)
    if response.status == HTTPStatus.UNAUTHORIZED or _is_login_page(response):
        raise SessionExpiredError("学习通登录已失效")
    ensure_ok(response)


def _raise_login_refused(message: str) -> None:
    """按平台给的原因分类；原文不进异常文本。"""
    if any(word in message for word in CAPTCHA_WORDS):
        raise CaptchaRequiredError("学习通要求安全验证")
    if any(word in message for word in CREDENTIAL_WORDS):
        raise CredentialRejectedError("学习通账号或密码错误")
    if any(word in message for word in THROTTLE_WORDS):
        raise PlatformUnreachableError("学习通登录过于频繁")
    raise PageChangedError("学习通拒绝了登录，原因不认识")


def _sniff_image(body: bytes) -> str:
    """平台把 PNG 标成 ``image/jpeg``，所以看文件头。"""
    if body.startswith(PNG_SIGNATURE):
        return PNG_MEDIA_TYPE
    if body.startswith(JPEG_SIGNATURE):
        return JPEG_MEDIA_TYPE
    raise PageChangedError("二维码不是认识的图片格式")


class ChaoxingClient:
    """学习通客户端，同时实现 ``StudyClient`` 与 ``QrLoginClient``。"""

    def __init__(
        self,
        http: httpx.AsyncClient,
        *,
        clock: Callable[[], int] = now_millis,
        sleep: Sleep = asyncio.sleep,
        detail_budget_seconds: float = DETAIL_BUDGET_SECONDS,
    ) -> None:
        """
        Args:
            http: 按用户的出口代理建好的客户端，由上层关闭。
            clock: 取当前毫秒时间戳，测试里可替换。
            sleep: 请求间隔的等待函数，测试里可替换。
            detail_budget_seconds: 读详情页的总时限。
        """
        self._http = http
        self._clock = clock
        self._sleep = sleep
        self._detail_budget = detail_budget_seconds

    async def login(self, credential: StudyCredential) -> StudySession:
        """用账号密码登录；见 ``StudyClient.login``。"""
        web = self._open(StudySession())
        form = {
            **LOGIN_FIXED_FORM,
            "uname": encrypt_login_field(credential.account.strip()),
            "password": encrypt_login_field(credential.password),
        }
        headers = {**AJAX_HEADERS, "Referer": f"{PASSPORT_ROOT}{LOGIN_PAGE_PATH_PREFIX}"}
        response = await web.post_form(LOGIN_URL, form, headers=headers)
        _check_risk(response)
        ensure_ok(response)
        payload = as_dict(response.json())
        if "status" not in payload:
            raise PageChangedError("学习通登录接口的结构变了")
        if payload["status"] is not True:
            _raise_login_refused(clean_text(payload.get("msg2") or payload.get("mes"), MAX_MESSAGE_LENGTH))
        return await self._confirm_login(web)

    async def start_qr(self) -> QrTicket:
        """取一张登录二维码；见 ``QrLoginClient.start_qr``。"""
        web = self._open(StudySession())
        params = {"mobiletip": QR_MOBILE_TIP, "time": str(self._clock()), "pcrefer": QR_LANDING_URL}
        page = await web.get(QR_PAGE_URL, params=params)
        ensure_ok(page)
        uuid, enc = parse_qr_page(page.text())
        image = await web.get(QR_IMAGE_URL, params={"uuid": uuid, "fid": QR_IMAGE_FID}, max_bytes=QR_IMAGE_MAX_BYTES)
        ensure_ok(image)
        return QrTicket(image.body, _sniff_image(image.body), uuid, enc, StudySession(web.cookies.snapshot()))

    async def poll_qr(self, ticket: QrTicket) -> QrPoll:
        """查询扫码进展；见 ``QrLoginClient.poll_qr``。"""
        web = self._open(ticket.session)
        response = await web.post_form(QR_STATUS_URL, {"enc": ticket.enc, "uuid": ticket.uuid}, headers=AJAX_HEADERS)
        ensure_ok(response)
        payload = as_dict(response.json())
        if payload.get("status") is not True:
            state = QR_STATES.get(str(payload.get("type")))
            if state is None:
                raise PageChangedError("扫码状态不认识")
            return QrPoll(state)
        try:
            await web.get(QR_LANDING_URL)
        except StudyError as e:
            # 落地页只用来收齐 Cookie，途中可能跳到学校自己的站点；登录成没成由下一步的课程接口判断
            logger.info("chaoxing qr landing stopped early: %s", type(e).__name__)
        return QrPoll(QrLoginState.CONFIRMED, await self._confirm_login(web))

    async def fetch(self, session: StudySession, known: Mapping[str, KnownTask]) -> FetchResult:
        """读取全部作业；见 ``StudyClient.fetch``。"""
        web = self._open(session)
        courses = await self._read_courses(web)
        page = await web.get(WORK_LIST_URL)
        _ensure_logged_in(page)
        listing = parse_work_list(page.text())
        entries = sorted(listing.entries, key=lambda entry: entry.state not in OPEN_TASK_STATES)
        kept = entries[:MAX_TASKS_PER_ACCOUNT]
        # 以前有作业、现在一条都没有，页面又没写「暂无」：更像是页面变了，不能当成全被撤销
        is_suspicious = not entries and bool(known) and not listing.is_explicitly_empty
        times = await self._read_deadlines(web, kept, known)
        tasks = tuple(self._to_task(entry, courses, times[entry.external_key]) for entry in kept)
        return FetchResult(
            tasks=tasks,
            is_complete=listing.is_whole and len(kept) == len(entries) and not is_suspicious,
            session=self._session_of(web, session.user_key),
            unverified_keys=frozenset(key for key, found in times.items() if not found.is_verified),
        )

    def _open(self, session: StudySession) -> StudyHttp:
        return StudyHttp(self._http, CHAOXING_POLICY, session.cookies, sleep=self._sleep)

    @staticmethod
    def _session_of(web: StudyHttp, user_key: str = "") -> StudySession:
        found = user_key or stable_id(web.cookies.value_of(*USER_ID_COOKIES))
        return StudySession(web.cookies.snapshot(), found)

    async def _confirm_login(self, web: StudyHttp) -> StudySession:
        """登录后立刻用课程接口核实，避免存下一个用不了的会话。"""
        try:
            await self._read_courses(web)
        except SessionExpiredError:
            raise PageChangedError("学习通登录成功，但会话不被作业接口承认") from None
        return self._session_of(web)

    async def _read_courses(self, web: StudyHttp) -> dict[str, ChaoxingCourse]:
        response = await web.get(COURSES_URL)
        _ensure_logged_in(response)
        payload: dict[str, Any] = as_dict(response.json())
        result = to_int(payload.get("result"))
        if result == RESULT_LOGGED_IN:
            return parse_courses(payload)
        message = clean_text(payload.get("msg"), MAX_MESSAGE_LENGTH)
        if any(word in message for word in (*THROTTLE_WORDS, *CAPTCHA_WORDS)):
            raise PlatformUnreachableError("学习通限制了访问")
        if result == RESULT_LOGGED_OUT:
            raise SessionExpiredError("学习通登录已失效")
        raise PageChangedError("课程接口的结构变了")

    @staticmethod
    def _to_task(entry: WorkEntry, courses: Mapping[str, ChaoxingCourse], times: _Times) -> RemoteTask:
        course = courses.get(entry.course_id)
        clazz_id = entry.clazz_id or (course.clazz_id if course else "")
        name = (course.name if course else "") or entry.course_name
        return RemoteTask(
            external_key=entry.external_key,
            course_key=entry.course_id,
            course_name=name,
            title=entry.title,
            state=entry.state,
            start_at=times.start_at,
            deadline_at=times.deadline_at,
            has_time_left=entry.countdown is not None and entry.countdown.millis > 0,
            url=course_page_url(entry.course_id, clazz_id, course.cpi if course else ""),
        )

    async def _read_deadlines(
        self, web: StudyHttp, entries: list[WorkEntry], known: Mapping[str, KnownTask]
    ) -> dict[str, _Times]:
        """确认各份作业的截止时间。

        先用列表上的倒计时核对已知的截止时间。精确到分钟的对得上就算已确认；更粗的对得上时沿用原值，但不算确认，
        否则上层会一直刷新确认时间，小于倒计时精度的改期就永远发现不了。
        剩下的按「新作业 → 倒计时对不上 → 太久没确认」排队读详情页。
        """
        now = self._clock()
        times: dict[str, _Times] = {}
        queue: list[tuple[tuple[int, int], WorkEntry]] = []
        for entry in entries:
            before = known.get(entry.external_key)
            times[entry.external_key] = _Times(before.deadline_at if before else None, is_verified=False)
            if entry.state not in OPEN_TASK_STATES:
                continue
            is_matching = before is not None and self._is_countdown_matching(entry, before, now)
            if is_matching and entry.countdown.precision <= MILLIS_PER_MINUTE:
                times[entry.external_key] = _Times(before.deadline_at)
                continue
            rank = self._rank(entry, before, now, is_matching=is_matching)
            if rank is not None:
                queue.append((rank, entry))
        queue.sort(key=lambda item: item[0])
        await self._read_details(web, [entry for _, entry in queue[:DETAIL_MAX_REQUESTS]], known, times)
        return times

    @staticmethod
    def _is_countdown_matching(entry: WorkEntry, before: KnownTask, now: int) -> bool:
        if entry.countdown is None or before.deadline_at is None or not before.checked_at:
            return False
        tolerance = COUNTDOWN_TOLERANCE_MILLIS + entry.countdown.precision
        return abs(entry.countdown.deadline_from(now) - before.deadline_at) <= tolerance

    @staticmethod
    def _rank(entry: WorkEntry, before: KnownTask | None, now: int, *, is_matching: bool) -> tuple[int, int] | None:
        """读详情页的先后，越小越先；不用读时为 None。"""
        if before is None or not before.checked_at:
            # 还没截止的新作业先读，快到期的在前；没有倒计时的多半早已截止
            return (0, entry.countdown.millis) if entry.countdown else (2, 0)
        if entry.countdown is not None and not is_matching:
            return 1, before.checked_at
        is_stale = now - before.checked_at >= DETAIL_RECHECK_HOURS * MILLIS_PER_HOUR
        return (3, before.checked_at) if is_stale else None

    async def _read_details(
        self, web: StudyHttp, entries: list[WorkEntry], known: Mapping[str, KnownTask], times: dict[str, _Times]
    ) -> None:
        """逐条读详情页，把读到的写进 ``times``；单条失败不影响其他，预算用完就停。"""
        stop_at = time.monotonic() + self._detail_budget
        failures = 0
        for entry in entries:
            remaining = stop_at - time.monotonic()
            if remaining <= 0 or failures >= DETAIL_MAX_CONSECUTIVE_FAILURES:
                return
            before = known.get(entry.external_key)
            try:
                async with asyncio.timeout(remaining):
                    found = await self._read_detail(web, entry)
                failures = 0
            except (PlatformUnreachableError, SessionExpiredError, TimeoutError) as e:
                logger.info("chaoxing detail failed: %s", type(e).__name__)
                failures += 1
                continue
            except PageChangedError:
                found = None
            except Exception as e:
                # 详情页里有老师写的任意文字，一份解析出错不能让整个账号都读不了
                logger.warning("chaoxing detail crashed: %s", type(e).__name__)
                found = None
            settled = self._settle(entry, found, self._clock())
            if settled is not None:
                times[entry.external_key] = self._keep_if_same(settled, before)

    async def _read_detail(self, web: StudyHttp, entry: WorkEntry) -> DetailTimes | None:
        response = await web.get(entry.detail_url)
        _ensure_logged_in(response)
        now = self._clock()
        anchor = entry.countdown.deadline_from(now) if entry.countdown else None
        return parse_detail(response.text(), now=now, countdown_deadline=anchor)

    @staticmethod
    def _settle(entry: WorkEntry, found: DetailTimes | None, now: int) -> _Times | None:
        """用倒计时核对详情页的结果；详情页认不出来时，倒计时精确到分钟的可以直接用。"""
        countdown = entry.countdown
        if countdown is None:
            return _Times(found.deadline_at, found.start_at) if found else None
        expected = countdown.deadline_from(now)
        is_precise = countdown.precision <= MILLIS_PER_MINUTE
        if found is None:
            return _Times(expected) if is_precise else None
        tolerance = COUNTDOWN_TOLERANCE_MILLIS + countdown.precision
        is_close = found.deadline_at is not None and abs(found.deadline_at - expected) <= tolerance
        if is_close or not is_precise:
            return _Times(found.deadline_at, found.start_at)
        return _Times(expected, found.start_at)

    @staticmethod
    def _keep_if_same(times: _Times, before: KnownTask | None) -> _Times:
        """只差一分钟以内的沿用原来的值，免得取整误差被当成改期。"""
        if before is None or before.deadline_at is None or times.deadline_at is None:
            return times
        if abs(times.deadline_at - before.deadline_at) > MILLIS_PER_MINUTE:
            return times
        return _Times(before.deadline_at, times.start_at)
