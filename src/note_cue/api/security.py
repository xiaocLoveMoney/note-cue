"""看板安全：登录态校验、CSRF token、登录失败频控。"""

import hmac
import secrets
import time
from collections import OrderedDict

from fastapi import Request

from note_cue.consts.web_consts import (
    CSRF_TOKEN_BYTES,
    LOGIN_LOCK_SECONDS,
    LOGIN_MAX_FAILURES,
    LOGIN_TRACKED_CLIENTS_LIMIT,
    SESSION_CSRF_KEY,
    SESSION_USER_KEY,
)


class LoginRequiredError(Exception):
    """未登录访问受保护页面。"""


class CsrfError(Exception):
    """CSRF token 缺失或不匹配。"""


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


def require_login(request: Request) -> None:
    """FastAPI 依赖：未登录时抛出 ``LoginRequiredError``，由异常处理器重定向到登录页。"""
    if request.session.get(SESSION_USER_KEY) is not True:
        raise LoginRequiredError()


def start_session(request: Request) -> None:
    """登录成功：清空旧会话后写入登录标记并更换 CSRF token，防止会话固定。"""
    request.session.clear()
    request.session[SESSION_USER_KEY] = True
    request.session[SESSION_CSRF_KEY] = secrets.token_urlsafe(CSRF_TOKEN_BYTES)


class LoginRateLimiter:
    """按来源地址统计登录失败；连续失败达到上限后锁定一段时间。容量有上限，超出时淘汰最早的记录。"""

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
            capacity: 最多跟踪的来源数。
        """
        self._max_failures = max_failures
        self._lock_seconds = lock_seconds
        self._capacity = capacity
        self._failures: OrderedDict[str, tuple[int, float]] = OrderedDict()

    def is_locked(self, client: str) -> bool:
        """该来源当前是否被锁定。"""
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


class CooldownLimiter:
    """全局冷却：两次操作之间至少间隔一段时间。看板只有一个用户，不需要按来源区分。"""

    def __init__(self, cooldown_seconds: int) -> None:
        """
        Args:
            cooldown_seconds: 最小间隔秒数。
        """
        self._cooldown_seconds = cooldown_seconds
        self._last_acquired: float | None = None

    def try_acquire(self) -> bool:
        """尝试占用一次；仍在冷却期内返回 False。"""
        now = time.monotonic()
        if self._last_acquired is not None and now - self._last_acquired < self._cooldown_seconds:
            return False
        self._last_acquired = now
        return True
