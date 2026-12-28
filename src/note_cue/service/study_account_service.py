"""学习平台账号：账号密码绑定、学习通扫码绑定、解绑，以及监督页要的账号状态。

二维码只放在内存里，每个用户至多一张；取码、轮询、保存在同一个后台任务里，任务结束时关闭它的 HTTP 客户端。
账号、密码、会话加密后入库，不进日志。
"""

import asyncio
import logging
from dataclasses import dataclass, field, replace
from typing import cast

from note_cue.clock import now_millis
from note_cue.consts.study_consts import (
    PARTIAL_NOTICE_HOURS,
    QR_POLL_SECONDS,
    QR_TICKET_TTL_SECONDS,
    QrLoginState,
    StudyAccountState,
    StudyPlatform,
)
from note_cue.consts.time_consts import MILLIS_PER_HOUR, MILLIS_PER_SECOND
from note_cue.dao import study_dao
from note_cue.dao.database import SessionFactory, write_session
from note_cue.manager.study.types import (
    PageChangedError,
    PlatformUnreachableError,
    QrLoginClient,
    QrTicket,
    StudyCredential,
    StudyError,
    StudySession,
)
from note_cue.model.orm import StudyAccount
from note_cue.service.errors import ServiceError
from note_cue.service.study_gateway import StudyGateway
from note_cue.service.study_sync_service import StudySyncService, set_account_state
from note_cue.service.study_views import StudyAccountView

logger = logging.getLogger(__name__)

QR_START_TIMEOUT_SECONDS = 30
"""取一张二维码的总时限。"""
QR_RESULT_KEEP_SECONDS = 60
"""扫码有了结果（成功、过期、取消）后还保留这么久，等页面查到；之后从内存里清掉。"""
MASK = "****"
MASK_VISIBLE_HEAD = 3
MASK_VISIBLE_TAIL = 4
MIN_PARTLY_MASKED_LENGTH = 9
"""账号至少这么长才露出首尾；再短就只露第一个字符，免得猜出来。"""


class StudyAccountMismatchError(ServiceError):
    """重新登录的不是同一个账号，要先解绑。"""


class StudyBindingCancelledError(ServiceError):
    """登录还在进行时账号被解绑了，这次绑定作废。"""


@dataclass(frozen=True, slots=True)
class StudyQr:
    """一张学习通登录二维码与扫码进展，只在内存里。"""

    image: bytes = field(repr=False)
    media_type: str
    state: QrLoginState
    """``CONFIRMED`` 表示已经绑定好；登录成功但没能绑定的是 ``CANCELLED``。"""
    expires_at: int
    """毫秒时间戳。"""
    is_account_mismatch: bool = False
    """扫码的不是原来绑定的账号，没有绑定（``StudyAccountMismatchError``）；此时 ``state`` 是 ``CANCELLED``。"""


@dataclass(slots=True, eq=False)
class _QrLogin:
    """一次扫码登录的进程内状态。"""

    ready: asyncio.Event = field(default_factory=asyncio.Event)
    """取到二维码，或任务已经结束。"""
    qr: StudyQr | None = None
    error: StudyError | None = None
    """没取到二维码的原因。"""
    task: asyncio.Task[None] | None = None

    def update(self, state: QrLoginState, *, is_account_mismatch: bool = False) -> None:
        """改扫码进展；还没取到二维码时什么也不做。"""
        if self.qr is not None:
            self.qr = replace(self.qr, state=state, is_account_mismatch=is_account_mismatch)


def mask_account(account: str) -> str:
    """登录账号脱敏：手机号为 ``158****9119``，短的只露第一个字符。"""
    if len(account) < MIN_PARTLY_MASKED_LENGTH:
        return f"{account[:1]}{MASK}"
    return f"{account[:MASK_VISIBLE_HEAD]}{MASK}{account[-MASK_VISIBLE_TAIL:]}"


def _is_partial(account: StudyAccount) -> bool:
    """状态正常，但从绑定或上次读全算起，已经超过 ``PARTIAL_NOTICE_HOURS`` 没有读全。"""
    if account.state != StudyAccountState.OK or account.last_success_at is None:
        return False
    whole_at = max(account.bound_at, account.last_complete_at or 0)
    return account.last_success_at - whole_at >= PARTIAL_NOTICE_HOURS * MILLIS_PER_HOUR


class StudyAccountService:
    """平台账号服务（单例）。"""

    def __init__(self, session_factory: SessionFactory, gateway: StudyGateway, sync: StudySyncService) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
            gateway: 平台客户端的入口。
            sync: 同步服务，绑定成功后触发一次。
        """
        self._session_factory = session_factory
        self._gateway = gateway
        self._sync = sync
        self._qr_logins: dict[int, _QrLogin] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self._unbind_counts: dict[tuple[int, StudyPlatform], int] = {}
        """解绑过几次；登录前后对不上，说明途中解绑过。"""
        self._is_closed = False

    async def get_account_view(self, user_id: int, platform: StudyPlatform) -> StudyAccountView:
        """监督页要的账号状态，账号已脱敏；没有绑定时状态为 ``UNBOUND``。

        Raises:
            DAOError: 读库失败。
        """
        async with self._session_factory() as session:
            account = await study_dao.get_account(session, user_id, platform)
        if account is None:
            return StudyAccountView(StudyAccountState.UNBOUND)
        masked = mask_account(self._gateway.read_account_name(account) or "") if account.account_cipher else ""
        return StudyAccountView(
            state=StudyAccountState(account.state),
            masked_account=masked,
            has_password=bool(account.password_cipher),
            last_success_at=account.last_success_at,
            next_sync_at=account.next_sync_at,
            is_partial=_is_partial(account),
            is_running=self._sync.is_running(user_id, platform),
        )

    async def bind_password(self, user_id: int, platform: StudyPlatform, credential: StudyCredential) -> None:
        """用账号密码绑定或重新登录：当场登录，成功才保存，并在后台同步一次。失败时已有的绑定不动。

        Args:
            credential: 账号密码，长度已由 Web 层校验；账号两端的空白会去掉。

        Raises:
            StudyAccountMismatchError: 与已绑定的不是同一个账号。
            StudyBindingCancelledError: 登录途中解绑了，什么都不保存。
            StudyError: 登录失败。
            DAOError: 读写库失败。
        """
        unbind_count = self._unbind_count(user_id, platform)
        credential = StudyCredential(credential.account.strip(), credential.password)
        async with self._session_factory() as session:
            account = await study_dao.get_account(session, user_id, platform)
        # 账号对不上就不必去登录
        self._check_same_account(account, credential, None)
        async with self._gateway.connect(user_id, platform) as client:
            study_session = await client.login(credential)
        if platform == StudyPlatform.CHAOXING:
            # 扫码晚到的结果不能再把刚绑定的密码清掉
            await self._stop_qr(user_id)
        await self._save_binding(user_id, platform, study_session, credential, unbind_count)

    async def start_qr(self, user_id: int) -> None:
        """取一张新的学习通登录二维码，作废旧的，并在后台轮询扫码进展；之后用 ``get_qr`` 查。

        Raises:
            StudyError: 没取到二维码（包括等待期间又被更新的一次取代）。
        """
        await self._stop_qr(user_id)
        if self._is_closed:
            raise PlatformUnreachableError("application is shutting down")
        # 等旧任务退出期间可能又有一次取码抢先登记了，后来的为准
        self._cancel_qr(user_id)
        login = _QrLogin()
        self._qr_logins[user_id] = login
        task = asyncio.create_task(self._run_qr(user_id, login), name=f"study-qr-{user_id}")
        login.task = task
        self._tasks.add(task)

        def on_done(done: asyncio.Task[None]) -> None:
            self._tasks.discard(done)
            login.ready.set()

        task.add_done_callback(on_done)
        try:
            await login.ready.wait()
        except asyncio.CancelledError:
            task.cancel()
            raise
        finally:
            if login.qr is None:
                self._forget_qr(user_id, login)
        if login.qr is None:
            raise login.error or PlatformUnreachableError("qr login was superseded")

    def get_qr(self, user_id: int) -> StudyQr | None:
        """该用户当前的二维码与扫码进展；没有时为 None。"""
        login = self._qr_logins.get(user_id)
        return login.qr if login is not None else None

    async def unbind(self, user_id: int, platform: StudyPlatform) -> bool:
        """解绑：删掉账号与作业，停掉二维码；还活跃的关联事务改为已忽略，其余事务保留。

        正在进行的同步与登录写库前会发现已经解绑，丢弃结果。

        Returns:
            是否解绑了；False 表示本来就没有绑定。

        Raises:
            DAOError: 写库失败。
        """
        # 要在第一个 await 之前：此刻正在进行的登录都作废
        self._unbind_counts[user_id, platform] = self._unbind_count(user_id, platform) + 1
        if platform == StudyPlatform.CHAOXING:
            await self._stop_qr(user_id)
        now = now_millis()
        async with write_session(self._session_factory) as session:
            if await study_dao.lock_account(session, user_id, platform) is None:
                return False
            tasks = await study_dao.list_tasks(session, user_id, platform)
            item_ids = [task.item_id for task in tasks if task.item_id is not None]
            dismissed = await study_dao.dismiss_active_items(session, user_id, item_ids, now)
            await study_dao.delete_account(session, user_id, platform)
        logger.info(
            "study account unbound, user_id=%d, platform=%s, tasks=%d, dismissed=%d",
            user_id,
            platform,
            len(tasks),
            dismissed,
        )
        return True

    async def release_user(self, user_id: int) -> None:
        """丢掉该用户在内存里的二维码、扫码轮询与同步，并等它们退出。用户即将被删除或已被禁用时调用；不动库里的数据。"""
        await self._stop_qr(user_id)
        await self._sync.cancel_user(user_id)

    async def aclose(self) -> None:
        """取消全部扫码轮询并等它们退出。应用退出时在同步服务、HTTP 客户端与数据库之前调用。"""
        self._is_closed = True
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._qr_logins.clear()

    # ---------------------------------------------------------------- 保存绑定

    def _unbind_count(self, user_id: int, platform: StudyPlatform) -> int:
        return self._unbind_counts.get((user_id, platform), 0)

    def _check_same_account(
        self, account: StudyAccount | None, credential: StudyCredential | None, session: StudySession | None
    ) -> None:
        """与已绑定的账号核对；拿不到依据（扫码绑定没有账号名、平台没给用户标识、密文解不开）时放行。

        Raises:
            StudyAccountMismatchError: 能确定不是同一个账号。
        """
        if account is None:
            return
        saved_name = self._gateway.read_account_name(account)
        if credential is not None and saved_name is not None and saved_name != credential.account:
            raise StudyAccountMismatchError("account differs from the bound one")
        saved_session = self._gateway.read_session(account) if session is not None else None
        if session is None or saved_session is None or not (session.user_key and saved_session.user_key):
            return
        if session.user_key != saved_session.user_key:
            raise StudyAccountMismatchError("user key differs from the bound one")

    async def _save_binding(
        self,
        user_id: int,
        platform: StudyPlatform,
        study_session: StudySession,
        credential: StudyCredential | None,
        unbind_count: int,
    ) -> None:
        """登录成功后保存绑定，并在后台同步一次。扫码绑定时 ``credential`` 为 None，清空原来的账号与密码。

        Args:
            unbind_count: 开始登录时解绑过几次。

        Raises:
            StudyAccountMismatchError: 与已绑定的不是同一个账号，什么都不改。
            StudyBindingCancelledError: 登录途中解绑了，什么都不改。
            DAOError: 写库失败。
        """
        async with write_session(self._session_factory) as session:
            account = await study_dao.lock_account(session, user_id, platform)
            if self._unbind_count(user_id, platform) != unbind_count:
                raise StudyBindingCancelledError("unbound while logging in")
            self._check_same_account(account, credential, study_session)
            now = now_millis()
            if account is None:
                account = StudyAccount(
                    user_id=user_id,
                    platform=platform,
                    state=StudyAccountState.SYNCING,
                    state_changed_at=now,
                    bound_at=now,
                    gmt_create=now,
                )
                session.add(account)
            else:
                # 同步靠它认出「中途重新绑定过」，同一毫秒内也要不同
                account.bound_at = max(now, account.bound_at + 1)
                is_synced = account.first_synced_at is not None
                set_account_state(account, StudyAccountState.OK if is_synced else StudyAccountState.SYNCING, now)
            account.account_cipher = self._gateway.seal(user_id, credential.account if credential else "")
            account.password_cipher = self._gateway.seal(user_id, credential.password if credential else "")
            account.session_cipher = self._gateway.seal_session(user_id, study_session)
            account.failure_count = 0
            # 后台同步没能开始（旧的还没退出、进程重启）时，由定时任务接上
            account.next_sync_at = now
            account.gmt_modified = now
        logger.info(
            "study account bound, user_id=%d, platform=%s, has_password=%s", user_id, platform, credential is not None
        )
        self._sync.request_sync(user_id, platform)

    # ---------------------------------------------------------------- 扫码

    async def _run_qr(self, user_id: int, login: _QrLogin) -> None:
        """取码、轮询、保存绑定；异常只记日志。有了结果后再保留一会儿，等页面查到。"""
        unbind_count = self._unbind_count(user_id, StudyPlatform.CHAOXING)
        try:
            study_session = await self._scan(user_id, login)
            if study_session is not None:
                await self._save_binding(user_id, StudyPlatform.CHAOXING, study_session, None, unbind_count)
                login.update(QrLoginState.CONFIRMED)
        except StudyAccountMismatchError:
            logger.info("study qr login is another account, user_id=%d", user_id)
            login.update(QrLoginState.CANCELLED, is_account_mismatch=True)
        except StudyBindingCancelledError:
            login.update(QrLoginState.CANCELLED)
        except StudyError as e:
            logger.warning("study qr login failed, user_id=%d, error=%s", user_id, type(e).__name__)
            login.error = e
            login.update(QrLoginState.EXPIRED)
        except Exception as e:
            logger.error("study qr login crashed, user_id=%d, error=%s", user_id, type(e).__name__)
            login.update(QrLoginState.CANCELLED)
        if login.qr is None:
            return
        await asyncio.sleep(QR_RESULT_KEEP_SECONDS)
        self._forget_qr(user_id, login)

    async def _scan(self, user_id: int, login: _QrLogin) -> StudySession | None:
        """取码并轮询到有结果为止；确认了返回登录会话，过期或取消返回 None。

        Raises:
            StudyError: 取码失败，或轮询时响应认不出来。
        """
        async with self._gateway.connect(user_id, StudyPlatform.CHAOXING, timeout_seconds=None) as client:
            qr_client = cast(QrLoginClient, client)
            async with asyncio.timeout(QR_START_TIMEOUT_SECONDS):
                ticket = await qr_client.start_qr()
            expires_at = now_millis() + QR_TICKET_TTL_SECONDS * MILLIS_PER_SECOND
            login.qr = StudyQr(ticket.image, ticket.media_type, QrLoginState.WAITING, expires_at)
            login.ready.set()
            try:
                async with asyncio.timeout(QR_TICKET_TTL_SECONDS):
                    return await self._poll(user_id, qr_client, ticket, login)
            except TimeoutError:
                login.update(QrLoginState.EXPIRED)
                return None

    @staticmethod
    async def _poll(user_id: int, client: QrLoginClient, ticket: QrTicket, login: _QrLogin) -> StudySession | None:
        while True:
            await asyncio.sleep(QR_POLL_SECONDS)
            try:
                poll = await client.poll_qr(ticket)
            except PlatformUnreachableError:
                # 偶尔一次连不上不作废二维码，到期前接着查
                logger.warning("study qr poll failed, user_id=%d", user_id)
                continue
            if poll.state == QrLoginState.CONFIRMED:
                if poll.session is None:
                    raise PageChangedError("confirmed qr login has no session")
                # 保存成功才改成「已确认」，页面跳转过去时绑定一定已经在库里
                return poll.session
            login.update(poll.state)
            if poll.state in (QrLoginState.EXPIRED, QrLoginState.CANCELLED):
                return None

    def _forget_qr(self, user_id: int, login: _QrLogin) -> None:
        if self._qr_logins.get(user_id) is login:
            del self._qr_logins[user_id]

    def _cancel_qr(self, user_id: int) -> asyncio.Task[None] | None:
        login = self._qr_logins.pop(user_id, None)
        if login is None or login.task is None:
            return None
        login.task.cancel()
        return login.task

    async def _stop_qr(self, user_id: int) -> None:
        """作废该用户的二维码，并等它的后台任务退出：返回后不会再有扫码结果写进库。"""
        task = self._cancel_qr(user_id)
        if task is not None:
            await asyncio.wait([task])
