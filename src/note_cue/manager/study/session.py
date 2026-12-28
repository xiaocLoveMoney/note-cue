"""登录会话的序列化。结果含 Cookie，上层必须加密后再入库。"""

import json
from typing import Any

from note_cue.manager.study.types import StudyCookie, StudySession

SESSION_FORMAT_VERSION = 1
VERSION_FIELD = "v"
USER_FIELD = "u"
COOKIES_FIELD = "c"
COOKIE_FIELD_COUNT = 7
INVALID_SESSION_MESSAGE = "登录会话的格式不认识"


def dump_session(session: StudySession) -> str:
    """把会话转成紧凑的 JSON 文本，带版本号。"""
    cookies = [
        [c.name, c.value, c.domain, c.path, c.expires_at, int(c.is_host_only), int(c.is_secure)]
        for c in session.cookies
    ]
    payload = {VERSION_FIELD: SESSION_FORMAT_VERSION, USER_FIELD: session.user_key, COOKIES_FIELD: cookies}
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def load_session(text: str) -> StudySession:
    """还原 ``dump_session`` 的结果。

    Raises:
        ValueError: 不是认识的格式；异常文本不含内容。
    """
    try:
        payload = json.loads(text)
    except (ValueError, RecursionError):
        # JSONDecodeError 带着原文，不能留在异常链里
        raise ValueError(INVALID_SESSION_MESSAGE) from None
    if not isinstance(payload, dict) or payload.get(VERSION_FIELD) != SESSION_FORMAT_VERSION:
        raise ValueError(INVALID_SESSION_MESSAGE)
    user_key, cookies = payload.get(USER_FIELD), payload.get(COOKIES_FIELD)
    if not isinstance(user_key, str) or not isinstance(cookies, list):
        raise ValueError(INVALID_SESSION_MESSAGE)
    return StudySession(cookies=tuple(_load_cookie(item) for item in cookies), user_key=user_key)


def _load_cookie(item: Any) -> StudyCookie:
    if not isinstance(item, list) or len(item) != COOKIE_FIELD_COUNT:
        raise ValueError(INVALID_SESSION_MESSAGE)
    name, value, domain, path, expires_at, host_only, secure = item
    is_text = all(isinstance(part, str) for part in (name, value, domain, path))
    is_expiry_valid = expires_at is None or type(expires_at) is int
    if not is_text or not is_expiry_valid or host_only not in (0, 1) or secure not in (0, 1):
        raise ValueError(INVALID_SESSION_MESSAGE)
    return StudyCookie(name, value, domain, path, expires_at, bool(host_only), bool(secure))
