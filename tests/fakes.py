"""测试替身：可编排返回值的假模型客户端；多用户的测试配置、账号与登录态工具。"""

import base64
import json
import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pyotp
from argon2 import PasswordHasher as Argon2Hasher
from itsdangerous import TimestampSigner

from note_cue.clock import now_millis
from note_cue.config import Settings
from note_cue.consts.auth_consts import INITIAL_USER_SESSION_VERSION, MANAGEMENT_ROLES, Role, UserStatus
from note_cue.consts.setting_consts import SystemSettingKey
from note_cue.consts.web_consts import (
    CSRF_TOKEN_BYTES,
    SESSION_ACCOUNT_KEY,
    SESSION_COOKIE_NAME,
    SESSION_CSRF_KEY,
    SESSION_USER_ID_KEY,
    SESSION_VERSION_KEY,
)
from note_cue.dao import app_setting_dao, user_dao
from note_cue.dao.database import SessionFactory
from note_cue.manager.llm_client import LlmCompletion, LlmError
from note_cue.manager.secret_box import SecretBox
from note_cue.model.orm import AppUser

DEFAULT_JUDGEMENT: dict[str, Any] = {
    "is_relevant": True,
    "confidence": 0.9,
    "category": "meeting",
    "title": "班会",
    "summary": "开班会",
    "start_time": None,
    "deadline": None,
    "location": None,
    "action_required": None,
    "reason": "测试",
}


def completion(content: str) -> LlmCompletion:
    return LlmCompletion(
        content=content, model="fake", cache_hit_tokens=100, cache_miss_tokens=200, completion_tokens=50
    )


class ScriptedCompleter:
    """按顺序返回预设内容；元素为 Exception 时抛出，耗尽后重复最后一个。"""

    model = "fake"

    def __init__(self, script: list[str | Exception]) -> None:
        self.script = script
        self.calls: list[tuple[str, str]] = []

    async def complete_json(self, system_prompt: str, user_prompt: str) -> LlmCompletion:
        self.calls.append((system_prompt, user_prompt))
        item = self.script[min(len(self.calls) - 1, len(self.script) - 1)]
        if isinstance(item, Exception):
            raise item
        return completion(item)


class RuleCompleter:
    """根据消息内容返回判断的假模型：用于端到端测试。"""

    model = "fake"

    def __init__(self, rules: dict[str, dict[str, Any]], default: dict[str, Any] | None = None) -> None:
        self.rules = rules
        self.default = default or {**DEFAULT_JUDGEMENT, "is_relevant": False, "confidence": 0.95, "title": "闲聊"}
        self.calls = 0

    async def complete_json(self, system_prompt: str, user_prompt: str) -> LlmCompletion:
        self.calls += 1
        text = json.loads(user_prompt)["消息内容"]
        for keyword, judgement in self.rules.items():
            if keyword in text:
                return completion(json.dumps(judgement, ensure_ascii=False))
        return completion(json.dumps(self.default, ensure_ascii=False))


__all__ = ["DEFAULT_JUDGEMENT", "LlmError", "RuleCompleter", "ScriptedCompleter", "completion"]


# ---------- 多用户：配置、账号与登录态（conftest 的夹具基于这些函数） ----------

TEST_SECRET_BYTES = 24
"""测试用随机口令 / token 的字节数；运行时生成，仓库里不出现像凭据的字面量。"""
SESSION_SECRET = secrets.token_urlsafe(TEST_SECRET_BYTES)
"""测试进程共用的会话密钥：``make_settings`` 的默认值，``make_user`` 用它加密 TOTP 密钥。"""
TEST_DATABASE_URL_ENV = "TEST_DATABASE_URL"
"""设了这个环境变量时，夹具改用它指向的数据库（例如 PostgreSQL），每个测试前清空重建全部表。"""
FAST_ARGON2 = Argon2Hasher(time_cost=1, memory_cost=8, parallelism=1)
"""测试里建账号用的低代价参数；校验时 argon2 按哈希串里记录的参数走，应用用默认哈希器也能验过。"""


def test_database_url(tmp_path: Path) -> str:
    """测试数据库地址：默认临时 SQLite，设了 ``TEST_DATABASE_URL`` 时用它。"""
    return os.environ.get(TEST_DATABASE_URL_ENV) or f"sqlite+aiosqlite:///{tmp_path / 'test.db'}"


test_database_url.__test__ = False  # type: ignore[attr-defined]
"""名字以 test_ 开头，被测试模块直接导入时 pytest 会把它当成用例收集，这里关掉。"""


def make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    """测试配置：不读 ``.env``，口令与 token 运行时随机生成，画像与群分级文件指向不存在的路径。

    Args:
        tmp_path: pytest 的临时目录。
        overrides: 覆盖任意字段（如 ``database_url``、``mail_to``）。
    """
    values: dict[str, Any] = {
        "database_url": test_database_url(tmp_path),
        "profile_path": tmp_path / "missing-profile.yaml",
        "groups_path": tmp_path / "missing-groups.yaml",
        "dashboard_password": secrets.token_urlsafe(TEST_SECRET_BYTES),
        "session_secret": SESSION_SECRET,
        "calendar_token": secrets.token_urlsafe(TEST_SECRET_BYTES),
    }
    return Settings(_env_file=None, **{**values, **overrides})


@dataclass(frozen=True, slots=True)
class TestUser:
    """``make_user`` 建出的账号，带运行时生成的明文口令与 TOTP 密钥，供测试登录或断言。"""

    __test__ = False

    id: int
    username: str
    email: str
    role: Role
    status: UserStatus
    password: str = field(repr=False)
    totp_seed: str = field(default="", repr=False)
    """TOTP 密钥明文（base32）；没开 TOTP 时为空串。用 ``pyotp.TOTP(user.totp_seed).now()`` 取验证码。"""


async def create_user(
    session_factory: SessionFactory,
    *,
    role: Role = Role.USER,
    status: UserStatus = UserStatus.ACTIVE,
    username: str | None = None,
    email: str | None = None,
    nickname: str = "",
    totp: bool | None = None,
    must_change_password: bool = False,
    session_secret: str = SESSION_SECRET,
) -> TestUser:
    """直接往库里插一个账号。

    Args:
        role / status: 角色与状态。
        username / email: 缺省按随机后缀生成（小写、合规）。
        totp: 是否开启 TOTP；缺省时 staff 及以上开启（否则会被强制 TOTP 的门拦住）。
        must_change_password: 是否要求首次登录改口令。
        session_secret: 加密 TOTP 密钥用的主密钥，须与被测应用的 ``SESSION_SECRET`` 一致。
    """
    suffix = secrets.token_hex(4)
    name = username or f"{role.value}_{suffix}"
    is_totp = role in MANAGEMENT_ROLES if totp is None else totp
    plain = secrets.token_urlsafe(TEST_SECRET_BYTES)
    now = now_millis()
    async with session_factory() as session:
        user = AppUser(username=name, email=email or f"{name}@example.com", nickname=nickname, role=role, status=status)
        user.password_hash = FAST_ARGON2.hash(plain)
        user.must_change_password = must_change_password
        user.session_version = INITIAL_USER_SESSION_VERSION
        user.recovery_code_hashes = []
        user.gmt_create = now
        user.gmt_modified = now
        seed = pyotp.random_base32() if is_totp else ""
        session.add(user)
        await session.flush()
        if seed:
            # 按用户加密要用到 id，插入之后再写
            user.totp_secret = SecretBox(session_secret).for_user(user.id).encrypt(seed)
        if role == Role.OWNER:
            # 与 BootstrapService 一致：库里第一个 owner 记为初始 owner（部署者本人）
            await app_setting_dao.insert_if_absent(session, SystemSettingKey.INITIAL_OWNER_ID, str(user.id), now)
        await session.commit()
        return TestUser(user.id, user.username, user.email, role, status, plain, seed)


def _app_of(client: httpx.AsyncClient) -> Any:
    transport = client._transport  # noqa: SLF001 - 测试替身：从 ASGITransport 取出被测应用
    return transport.app  # type: ignore[attr-defined]


async def login_as(client: httpx.AsyncClient, user: TestUser | AppUser) -> str:
    """不经登录页，直接给客户端种一个该用户的有效会话 Cookie（与 ``start_session`` 写入的内容一致）。

    会话版本号从库里现取，所以在 ``bump_session_version`` 之后再调用也能拿到有效会话。

    Args:
        client: 以 ``httpx.ASGITransport(app=create_app(context))`` 建的客户端。
        user: 要登录的账号。

    Returns:
        会话里的 CSRF token，提交表单时用。
    """
    context = _app_of(client).state.context
    async with context.session_factory() as session:
        row = await user_dao.get_user(session, user.id)
    assert row is not None, "user not found"
    token = secrets.token_urlsafe(CSRF_TOKEN_BYTES)
    data = {
        SESSION_USER_ID_KEY: row.id,
        SESSION_VERSION_KEY: row.session_version,
        SESSION_ACCOUNT_KEY: row.account_key,
        SESSION_CSRF_KEY: token,
    }
    signer = TimestampSigner(context.settings.session_secret.get_secret_value())
    cookie = signer.sign(base64.b64encode(json.dumps(data).encode("utf-8"))).decode("utf-8")
    client.cookies.set(SESSION_COOKIE_NAME, cookie)
    return token


def logout_client(client: httpx.AsyncClient) -> None:
    """清掉客户端的会话 Cookie。"""
    client.cookies.delete(SESSION_COOKIE_NAME)
