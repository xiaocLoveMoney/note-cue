"""看板安全：登录态与当前用户、权限依赖、CSRF token、来源地址、频控。

登录态有效 = 会话里有 ``user_id``，库里该用户 ``status == active``，会话版本号等于 ``app_user.session_version``，
会话里的账号标识等于 ``app_user.account_key``（与 id 无关，防止删号后 id 被复用）；不满足就清空会话按未登录处理。
升级前签发、只有 ``logged_in`` 标记的旧 Cookie 一律失效。
"""

import asyncio
import hmac
import logging
import secrets
import time
from collections import OrderedDict, deque
from collections.abc import AsyncIterator, Awaitable, Callable, Collection
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Annotated, Protocol
from weakref import WeakValueDictionary

from fastapi import Depends, Request

from note_cue.api.client_ip import client_ip as client_ip
from note_cue.api.client_ip import client_key as client_key
from note_cue.api.web_context import get_web_context
from note_cue.consts.auth_consts import (
    MANAGEMENT_ROLES,
    RATE_LIMIT_TRACKED_KEYS_LIMIT,
    RATE_LIMIT_WINDOW_SECONDS,
    Permission,
    Role,
    UserStatus,
    has_permission,
)
from note_cue.consts.web_consts import (
    ACCOUNT_PASSWORD_PATH,
    ACCOUNT_TOTP_PATH,
    ALLOWED_PATH_PREFIX_SEPARATOR,
    CSRF_TOKEN_BYTES,
    LOGIN_LOCK_SECONDS,
    LOGIN_MAX_FAILURES,
    LOGIN_TRACKED_CLIENTS_LIMIT,
    MUST_CHANGE_PASSWORD_ALLOWED_PATHS,
    SESSION_ACCOUNT_KEY,
    SESSION_CSRF_KEY,
    SESSION_USER_ID_KEY,
    SESSION_VERSION_KEY,
    TOTP_REQUIRED_ALLOWED_PATHS,
)
from note_cue.dao import user_dao
from note_cue.service.user_admin_service import ReauthFailedError

logger = logging.getLogger(__name__)

CURRENT_USER_STATE_KEY = "current_user"
"""``request.state`` 上缓存当前用户的属性名：每个请求只查一次库。"""
GLOBAL_COOLDOWN_KEY = ""
"""``CooldownLimiter`` 不区分来源时使用的键。"""


class LoginRequiredError(Exception):
    """未登录或会话已失效 → 303 到登录页。"""


class PermissionDeniedError(Exception):
    """已登录但没有所需权限 → 403 错误页。"""


class GateRedirectError(Exception):
    """登录后的强制步骤（改口令、开 TOTP）还没完成 → 303 到对应页面。

    Attributes:
        location: 重定向目标路径。
    """

    def __init__(self, location: str) -> None:
        super().__init__(location)
        self.location = location


class ReauthLockedError(Exception):
    """二次验证连续失败太多次，暂时锁定；没有执行动作。"""


class CsrfError(Exception):
    """CSRF token 缺失或不匹配。"""


@dataclass(frozen=True, slots=True)
class CurrentUser:
    """当前登录用户（会话 + 库里的最新状态）。模板里判断权限用 ``current_user.can('…')``。"""

    id: int
    username: str
    nickname: str
    role: Role
    is_totp_enabled: bool
    must_change_password: bool

    @property
    def display_name(self) -> str:
        """侧栏显示的名字：有昵称用昵称，否则用户名。"""
        return self.nickname or self.username

    @property
    def is_owner(self) -> bool:
        """是否 owner。"""
        return self.role == Role.OWNER

    def can(self, permission: Permission | str) -> bool:
        """是否拥有某个权限点；未知的权限点一律为假。"""
        try:
            return has_permission(self.role, Permission(permission))
        except ValueError:
            return False


class SessionSubject(Protocol):
    """``start_session`` 需要的用户字段：``AppUser`` 行满足这个协议。"""

    @property
    def id(self) -> int:
        """用户 id。"""
        ...

    @property
    def session_version(self) -> int:
        """库里当前的会话版本号。"""
        ...

    @property
    def account_key(self) -> str:
        """建号时生成的账号标识，与 id 无关。"""
        ...


def secret_equals(provided: str, expected: str) -> bool:
    """常量时间比较两个口令/token；expected 为空时一律不通过。"""
    if not expected:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


def csrf_token(request: Request) -> str:
    """取出（必要时生成）当前会话的 CSRF token。"""
    token = request.session.get(SESSION_CSRF_KEY)
    if not token:
        token = secrets.token_urlsafe(CSRF_TOKEN_BYTES)
        request.session[SESSION_CSRF_KEY] = token
    return token


def verify_csrf(request: Request, submitted: str) -> None:
    """校验表单提交的 CSRF token。

    Raises:
        CsrfError: token 缺失或不匹配。
    """
    expected = request.session.get(SESSION_CSRF_KEY, "")
    if not submitted or not secret_equals(submitted, expected):
        raise CsrfError("invalid csrf token")


async def current_user(request: Request) -> CurrentUser | None:
    """当前登录用户；未登录或会话已失效返回 None（并清空失效的会话）。每个请求只查一次库。

    Raises:
        DAOError: 读库失败。
    """
    cached = getattr(request.state, CURRENT_USER_STATE_KEY, False)
    if cached is not False:
        return cached
    user = await _load_current_user(request)
    setattr(request.state, CURRENT_USER_STATE_KEY, user)
    return user


async def _load_current_user(request: Request) -> CurrentUser | None:
    user_id = request.session.get(SESSION_USER_ID_KEY)
    if not isinstance(user_id, int) or isinstance(user_id, bool):
        # 升级前签发的 Cookie 只有 logged_in 标记：去掉旧的登录标记，保留 CSRF 等匿名状态
        request.session.pop(SESSION_VERSION_KEY, None)
        return None
    async with get_web_context(request).session_factory() as session:
        row = await user_dao.get_user(session, user_id)
    session_account_key = request.session.get(SESSION_ACCOUNT_KEY)
    is_valid = (
        row is not None
        and row.status == UserStatus.ACTIVE
        and request.session.get(SESSION_VERSION_KEY) == row.session_version
        # id 可能被删号后新建的账号复用：账号标识不同就不是同一个人
        and isinstance(session_account_key, str)
        and secret_equals(session_account_key, row.account_key)
    )
    if row is None or not is_valid:
        request.session.clear()
        return None
    is_totp_enabled = row.totp_secret is not None
    return CurrentUser(row.id, row.username, row.nickname, Role(row.role), is_totp_enabled, row.must_change_password)


def _is_path_allowed(path: str, allowed: Collection[str]) -> bool:
    return any(path == prefix or path.startswith(prefix + ALLOWED_PATH_PREFIX_SEPARATOR) for prefix in allowed)


async def require_login(request: Request) -> CurrentUser:
    """FastAPI 依赖：返回当前用户。

    两道门：``must_change_password`` 为真时只放行改口令与登出；staff 及以上没开 TOTP 时只放行
    开 TOTP、改口令与登出，其余一律 303 到对应页面。

    Raises:
        LoginRequiredError: 未登录或会话已失效。
        GateRedirectError: 需要先完成改口令或开启 TOTP。
        DAOError: 读库失败。
    """
    user = await current_user(request)
    if user is None:
        raise LoginRequiredError()
    path = request.url.path
    if user.must_change_password and not _is_path_allowed(path, MUST_CHANGE_PASSWORD_ALLOWED_PATHS):
        raise GateRedirectError(ACCOUNT_PASSWORD_PATH)
    is_totp_missing = user.role in MANAGEMENT_ROLES and not user.is_totp_enabled
    if is_totp_missing and not _is_path_allowed(path, TOTP_REQUIRED_ALLOWED_PATHS):
        raise GateRedirectError(ACCOUNT_TOTP_PATH)
    return user


CurrentUserDep = Annotated[CurrentUser, Depends(require_login)]
"""路由参数里用它拿当前用户：``async def page(user: CurrentUserDep)``。"""


def require_permission(permission: Permission) -> Callable[[CurrentUser], Awaitable[CurrentUser]]:
    """生成「登录且拥有某权限」的依赖。

    用法：``dependencies=[Depends(require_permission(Permission.AUDIT_VIEW))]``，或
    ``user: Annotated[CurrentUser, Depends(require_permission(...))]``。

    Raises:
        PermissionDeniedError: 由返回的依赖在没有权限时抛出。
    """

    async def dependency(user: CurrentUserDep) -> CurrentUser:
        if not user.can(permission):
            raise PermissionDeniedError(permission.value)
        return user

    return dependency


def start_session(request: Request, user: SessionSubject) -> None:
    """登录成功：清空旧会话后写入 ``user_id``、会话版本号与新的 CSRF token，防止会话固定。

    Args:
        request: 当前请求。
        user: 刚通过认证的用户行（``AppUser``），取其 ``id``、当前 ``session_version`` 与 ``account_key``。
    """
    request.session.clear()
    request.session[SESSION_USER_ID_KEY] = user.id
    request.session[SESSION_VERSION_KEY] = user.session_version
    request.session[SESSION_ACCOUNT_KEY] = user.account_key
    request.session[SESSION_CSRF_KEY] = secrets.token_urlsafe(CSRF_TOKEN_BYTES)
    if hasattr(request.state, CURRENT_USER_STATE_KEY):
        delattr(request.state, CURRENT_USER_STATE_KEY)


class LoginRateLimiter:
    """按键（来源 IP 或账号）统计登录失败；连续失败达到上限后锁定一段时间。容量有上限，超出时淘汰最早的记录。"""

    def __init__(
        self,
        max_failures: int = LOGIN_MAX_FAILURES,
        lock_seconds: int = LOGIN_LOCK_SECONDS,
        capacity: int = LOGIN_TRACKED_CLIENTS_LIMIT,
    ) -> None:
        """
        Args:
            max_failures: 锁定前允许的连续失败次数。
            lock_seconds: 锁定时长。
            capacity: 最多跟踪的键数。
        """
        self._max_failures = max_failures
        self._lock_seconds = lock_seconds
        self._capacity = capacity
        self._failures: OrderedDict[str, tuple[int, float]] = OrderedDict()
        self._locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    @asynccontextmanager
    async def exclusive(self, client: str) -> AsyncIterator[None]:
        """让同一个键的验证逐个进行。

        查锁定、验证、记失败之间要等数据库，不排队的话，同时提交很多次就能多猜几次。锁没人用时自动回收。
        """
        lock = self._locks.setdefault(client, asyncio.Lock())
        async with lock:
            yield

    def is_locked(self, client: str) -> bool:
        """该键当前是否被锁定。"""
        record = self._failures.get(client)
        if record is None:
            return False
        count, last_failure = record
        if time.monotonic() - last_failure >= self._lock_seconds:
            del self._failures[client]
            return False
        return count >= self._max_failures

    def record_failure(self, client: str) -> None:
        """记录一次失败。"""
        count, _ = self._failures.pop(client, (0, 0.0))
        self._failures[client] = (count + 1, time.monotonic())
        while len(self._failures) > self._capacity:
            self._failures.popitem(last=False)

    def reset(self, client: str) -> None:
        """登录成功后清除记录。"""
        self._failures.pop(client, None)


def _always(_result: object) -> bool:
    return True


async def run_with_reauth[ResultT](
    limiter: LoginRateLimiter,
    request: Request,
    user: CurrentUser,
    action: Callable[[], Awaitable[ResultT]],
    *,
    is_success: Callable[[ResultT], bool] = _always,
) -> ResultT:
    """执行要求二次验证的动作：同一个人的逐个进行，先查锁定，验证失败计一次，成功才清零。

    前台与管理后台所有要二次验证的动作都走这里；自己再写一遍、漏掉一步，就多出一个猜口令的入口。

    Args:
        limiter: 失败计数；同一个应用里的各个页面共用一份，换个页面不能多得几次机会。
        request: 当前请求，日志里记来源地址。
        user: 操作者，失败按他的 id 计。
        action: 动作本身，二次验证没通过时抛 ``ReauthFailedError``。
        is_success: 动作正常返回时，按返回值判断要不要清零；缺省都清零。没验证就返回的结果必须判为假。

    Returns:
        动作的返回值。

    Raises:
        ReauthLockedError: 正在锁定，没有执行动作。
        ReauthFailedError: 二次验证没通过，已计一次失败。
    """
    key = str(user.id)
    async with limiter.exclusive(key):
        if limiter.is_locked(key):
            raise ReauthLockedError(key)
        try:
            result = await action()
        except ReauthFailedError:
            limiter.record_failure(key)
            logger.warning("reauth failed: actor=%s ip=%s", user.id, client_ip(request))
            raise
        # 动作抛出的其他异常直接传给调用方，不清零
        if is_success(result):
            limiter.reset(key)
        return result


class WindowRateLimiter:
    """滑动窗口频控：每个键在窗口内最多成功 ``max_hits`` 次（注册、找回、重发验证、TOTP、发信测试）。

    按来源 IP 与按账号各建一个实例。容量有上限，超出时淘汰最久未用的键。
    """

    def __init__(
        self,
        max_hits: int,
        window_seconds: int = RATE_LIMIT_WINDOW_SECONDS,
        capacity: int = RATE_LIMIT_TRACKED_KEYS_LIMIT,
    ) -> None:
        """
        Args:
            max_hits: 窗口内允许的次数，常量见 ``auth_consts`` 的 ``*_MAX_PER_HOUR``。
            window_seconds: 窗口长度，默认一小时。
            capacity: 最多跟踪的键数。
        """
        self._max_hits = max_hits
        self._window_seconds = window_seconds
        self._capacity = capacity
        self._hits: OrderedDict[str, deque[float]] = OrderedDict()

    def _recent(self, key: str, now: float) -> deque[float]:
        hits = self._hits.pop(key, None) or deque(maxlen=self._max_hits)
        while hits and now - hits[0] >= self._window_seconds:
            hits.popleft()
        self._hits[key] = hits
        while len(self._hits) > self._capacity:
            self._hits.popitem(last=False)
        return hits

    def is_limited(self, key: str) -> bool:
        """该键在窗口内是否已用满（只查询，不计数）。"""
        return len(self._recent(key, time.monotonic())) >= self._max_hits

    def try_acquire(self, key: str) -> bool:
        """计一次；窗口内已用满时返回 False 且不计数。"""
        now = time.monotonic()
        hits = self._recent(key, now)
        if len(hits) >= self._max_hits:
            return False
        hits.append(now)
        return True

    def reset(self, key: str) -> None:
        """清除该键的记录。"""
        self._hits.pop(key, None)


class CooldownLimiter:
    """冷却：同一个键两次操作之间至少间隔一段时间。不传键时全局共用一个冷却。"""

    def __init__(self, cooldown_seconds: int, capacity: int = RATE_LIMIT_TRACKED_KEYS_LIMIT) -> None:
        """
        Args:
            cooldown_seconds: 最小间隔秒数。
            capacity: 最多跟踪的键数。
        """
        self._cooldown_seconds = cooldown_seconds
        self._capacity = capacity
        self._last_acquired: OrderedDict[str, float] = OrderedDict()

    def try_acquire(self, key: str = GLOBAL_COOLDOWN_KEY) -> bool:
        """尝试占用一次；仍在冷却期内返回 False。按用户冷却时传 ``str(user.id)``。"""
        now = time.monotonic()
        last = self._last_acquired.get(key)
        if last is not None and now - last < self._cooldown_seconds:
            return False
        self._last_acquired.pop(key, None)
        self._last_acquired[key] = now
        while len(self._last_acquired) > self._capacity:
            self._last_acquired.popitem(last=False)
        return True
