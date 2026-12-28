"""从单用户版（main）升级：看板口令哈希与日历 token 转给 owner，升级后能直接登录、旧订阅地址继续可用；降级再升级也不丢。

迁移测试默认在临时 SQLite 上跑；设了 ``TEST_DATABASE_URL``（PostgreSQL）时在该库上跑。口令与 token 全部运行时生成。
"""

import base64
import hashlib
import secrets
from pathlib import Path

import httpx
import pytest
from alembic.script import ScriptDirectory
from sqlalchemy.ext.asyncio import AsyncEngine

from note_cue.api.app import create_app
from note_cue.app_context import build_context
from note_cue.consts.setting_consts import SystemSettingKey
from note_cue.dao import app_setting_dao, user_dao
from note_cue.dao.database import SessionFactory
from note_cue.main import bootstrap
from note_cue.manager.password_hasher import PasswordHasher, token_digest
from note_cue.manager.secret_box import SecretBox
from tests.fakes import TEST_SECRET_BYTES, ScriptedCompleter, make_settings
from tests.test_auth_flow import post_login
from tests.test_multi_user_migration import (
    MULTI_USER_REVISION,
    NOW_MILLIS,
    PREVIOUS_REVISION,
    _execute,
    _migrate,
    _rows,
    _seed_single_user,
    migration_db,  # noqa: F401 - 夹具
)
from tests.test_notification_index_migration import _config
from tests.web_support import isolate_rate_limiters

HEAD_REVISION = "head"
SLOT_REVISION = "e7b3c9d2a615"
RESUMED_REVISION = "f4d2b8a7c130"
MULTI_QQ_REVISION = "a3c7e5d91b48"
OWNERSHIP_REVISION = "b8d2f4a6c917"
ITEM_SOURCE_INDEX_REVISION = "c1f6a9e3d724"
LATEST_REVISION = "a5c8d2e7f914"
ITEM_STATE_REVISION = "d7b4e8f1c203"
HASH_ROW_KEY = "dashboard_password_hash"
CALENDAR_ROW_KEY = "calendar_token"
ARGON2_PREFIX = "$argon2id$"
SCRYPT_COST = 2**15
SCRYPT_BLOCK_SIZE = 8
SCRYPT_PARALLELISM = 1
SCRYPT_MAX_MEMORY = 128 * 1024 * 1024
SCRYPT_SALT_BYTES = 16
OWNER_USERNAME = "owner"
HTTP_OK = 200
HTTP_SEE_OTHER = 303
HTTP_UNAUTHORIZED = 401
HTTP_NOT_FOUND = 404


@pytest.fixture(autouse=True)
def fresh_limiters(monkeypatch: pytest.MonkeyPatch) -> None:
    isolate_rate_limiters(monkeypatch)


def _secret() -> str:
    return secrets.token_urlsafe(TEST_SECRET_BYTES)


def _encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def legacy_hash(plain: str) -> str:
    """按单用户版 ``hash_password`` 的格式与参数生成哈希（那份代码已随合并删除）。"""
    salt = secrets.token_bytes(SCRYPT_SALT_BYTES)
    key = hashlib.scrypt(
        plain.encode(),
        salt=salt,
        n=SCRYPT_COST,
        r=SCRYPT_BLOCK_SIZE,
        p=SCRYPT_PARALLELISM,
        maxmem=SCRYPT_MAX_MEMORY,
        dklen=32,
    )
    return f"scrypt${SCRYPT_COST}${SCRYPT_BLOCK_SIZE}${SCRYPT_PARALLELISM}${_encode(salt)}${_encode(key)}"


async def _put_setting(engine: AsyncEngine, key: str, value: str) -> None:
    await _execute(
        engine,
        "INSERT INTO app_setting (key, value, gmt_create, gmt_modified) VALUES (:key, :value, :now, :now)",
        {"key": key, "value": value, "now": NOW_MILLIS},
    )


async def _owner(engine: AsyncEngine) -> tuple:
    rows = await _rows(
        engine, "SELECT password_hash, must_change_password, calendar_token_hash FROM app_user WHERE role = 'owner'"
    )
    assert len(rows) == 1
    return rows[0]


def test_single_alembic_head() -> None:
    script = ScriptDirectory.from_config(_config("sqlite+aiosqlite://"))
    assert script.get_heads() == [LATEST_REVISION]
    assert script.get_revision(LATEST_REVISION).down_revision == ITEM_STATE_REVISION
    assert script.get_revision(ITEM_STATE_REVISION).down_revision == ITEM_SOURCE_INDEX_REVISION
    assert script.get_revision(ITEM_SOURCE_INDEX_REVISION).down_revision == OWNERSHIP_REVISION
    assert script.get_revision(OWNERSHIP_REVISION).down_revision == MULTI_QQ_REVISION
    assert script.get_revision(MULTI_QQ_REVISION).down_revision == RESUMED_REVISION
    assert script.get_revision(RESUMED_REVISION).down_revision == SLOT_REVISION
    assert script.get_revision(SLOT_REVISION).down_revision == MULTI_USER_REVISION
    assert script.get_revision(MULTI_USER_REVISION).down_revision == PREVIOUS_REVISION


async def test_owner_logs_in_and_feed_works_after_upgrade(
    tmp_path: Path,
    migration_db: tuple[str, AsyncEngine],  # noqa: F811
) -> None:
    url, engine = migration_db
    plain, calendar_token = _secret(), _secret()
    settings = make_settings(tmp_path, database_url=url)
    box = SecretBox(settings.session_secret.get_secret_value())
    await _migrate(url, PREVIOUS_REVISION)
    await _seed_single_user(engine)
    encoded = legacy_hash(plain)
    await _put_setting(engine, HASH_ROW_KEY, encoded)
    await _put_setting(engine, CALENDAR_ROW_KEY, box.encrypt(calendar_token))

    await _migrate(url, HEAD_REVISION)
    assert (await _owner(engine))[0] == encoded and not (await _owner(engine))[1]
    assert await _rows(engine, "SELECT value FROM app_setting WHERE key = :key", {"key": HASH_ROW_KEY}) == []
    operator_id = await bootstrap(settings)
    # 库里已有口令与日历 token：.env 里的（另外两个随机值）都不生效；重复启动结果不变
    assert await bootstrap(settings) == operator_id
    assert (await _owner(engine))[0] == encoded
    assert (await _owner(engine))[2] == token_digest(calendar_token)

    context = build_context(settings, completer=ScriptedCompleter(["{}"]), notifiers=[], operator_id=operator_id)
    try:
        transport = httpx.ASGITransport(app=create_app(context))
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            env_plain = settings.dashboard_password.get_secret_value()
            assert (await post_login(client, OWNER_USERNAME, env_plain)).status_code == HTTP_UNAUTHORIZED
            assert (await _owner(engine))[0] == encoded
            assert (await post_login(client, OWNER_USERNAME, plain)).status_code == HTTP_SEE_OTHER
            # 登录成功后改存 argon2id，口令不变
            assert (await _owner(engine))[0].startswith(ARGON2_PREFIX)
            client.cookies.clear()
            assert (await post_login(client, OWNER_USERNAME, plain)).status_code == HTTP_SEE_OTHER
            feed = await client.get(f"/calendar/{calendar_token}.ics")
            assert feed.status_code == HTTP_OK
            env_token = settings.calendar_token.get_secret_value()
            assert (await client.get(f"/calendar/{env_token}.ics")).status_code == HTTP_NOT_FOUND
    finally:
        await context.close()

    # argon2id 旧版本不认识：不搬回去，旧版本回到用 .env 的口令引导；再升级后由 bootstrap 重新生成
    await _migrate(url, PREVIOUS_REVISION, down=True)
    stored = dict(await _rows(engine, "SELECT key, value FROM app_setting"))
    assert HASH_ROW_KEY not in stored and stored[CALENDAR_ROW_KEY] == ""
    await _migrate(url, HEAD_REVISION)
    assert await bootstrap(settings) is not None
    password_hash, must_change, calendar_hash = await _owner(engine)
    assert PasswordHasher().verify(password_hash, settings.dashboard_password.get_secret_value()) and must_change
    assert calendar_hash is None


async def test_scrypt_hash_survives_downgrade_before_first_login(
    migration_db: tuple[str, AsyncEngine],  # noqa: F811
) -> None:
    url, engine = migration_db
    encoded = legacy_hash(_secret())
    await _migrate(url, PREVIOUS_REVISION)
    await _put_setting(engine, HASH_ROW_KEY, encoded)
    await _migrate(url, HEAD_REVISION)
    await _migrate(url, PREVIOUS_REVISION, down=True)
    stored = dict(await _rows(engine, "SELECT key, value FROM app_setting"))
    assert stored[HASH_ROW_KEY] == encoded
    await _migrate(url, HEAD_REVISION)
    assert (await _owner(engine))[0] == encoded


@pytest.mark.parametrize("value", ["", "plain-text", "scrypt$" + "x" * 300], ids=["empty", "unknown", "oversized"])
async def test_unusable_password_hash_falls_back_to_env(
    tmp_path: Path,
    migration_db: tuple[str, AsyncEngine],  # noqa: F811
    value: str,
) -> None:
    url, engine = migration_db
    await _migrate(url, PREVIOUS_REVISION)
    await _put_setting(engine, HASH_ROW_KEY, value)
    await _migrate(url, HEAD_REVISION)
    assert (await _owner(engine))[0] == ""
    settings = make_settings(tmp_path, database_url=url)
    await bootstrap(settings)
    password_hash, must_change, _ = await _owner(engine)
    assert PasswordHasher().verify(password_hash, settings.dashboard_password.get_secret_value()) and must_change


# ---------- 日历 token 的转移（BootstrapService） ----------


async def _set_legacy_token(factory: SessionFactory, value: str) -> None:
    async with factory() as session:
        await app_setting_dao.upsert_value(session, SystemSettingKey.LEGACY_CALENDAR_TOKEN, value, NOW_MILLIS)
        await session.commit()


async def _calendar_state(factory: SessionFactory, user_id: int) -> tuple[str | None, str | None]:
    async with factory() as session:
        user = await user_dao.get_user(session, user_id)
        assert user is not None
        stored = await app_setting_dao.get_value(session, SystemSettingKey.LEGACY_CALENDAR_TOKEN)
        return user.calendar_token_hash, stored


async def test_disabled_calendar_stays_disabled(
    tmp_path: Path, database_url: str, session_factory: SessionFactory
) -> None:
    await _set_legacy_token(session_factory, "")
    owner_id = await bootstrap(make_settings(tmp_path, database_url=database_url))
    assert owner_id is not None
    assert await _calendar_state(session_factory, owner_id) == (None, "")


async def test_env_calendar_token_used_when_never_stored(
    tmp_path: Path, database_url: str, session_factory: SessionFactory
) -> None:
    settings = make_settings(tmp_path, database_url=database_url)
    owner_id = await bootstrap(settings)
    assert owner_id is not None
    expected = token_digest(settings.calendar_token.get_secret_value())
    assert await _calendar_state(session_factory, owner_id) == (expected, None)


async def test_undecryptable_calendar_token_is_kept_for_retry(
    tmp_path: Path, database_url: str, session_factory: SessionFactory, caplog: pytest.LogCaptureFixture
) -> None:
    calendar_token, right_secret = _secret(), _secret()
    ciphertext = SecretBox(right_secret).encrypt(calendar_token)
    await _set_legacy_token(session_factory, ciphertext)
    owner_id = await bootstrap(make_settings(tmp_path, database_url=database_url))
    assert owner_id is not None
    assert await _calendar_state(session_factory, owner_id) == (None, ciphertext)
    assert "calendar token unreadable" in caplog.text and ciphertext not in caplog.text
    # SESSION_SECRET 改回来后重启即恢复
    await bootstrap(make_settings(tmp_path, database_url=database_url, session_secret=right_secret))
    assert await _calendar_state(session_factory, owner_id) == (token_digest(calendar_token), "")


# ---------- scrypt 校验 ----------


def test_legacy_hash_verifies_and_needs_rehash() -> None:
    hasher, plain = PasswordHasher(), _secret()
    encoded = legacy_hash(plain)
    assert hasher.verify(encoded, plain) and not hasher.verify(encoded, _secret())
    assert hasher.needs_rehash(encoded)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda parts: ["bcrypt", *parts[1:]],
        lambda parts: parts[:-1],
        lambda parts: [parts[0], "0", *parts[2:]],
        lambda parts: [parts[0], "3", *parts[2:]],
        lambda parts: [parts[0], str(2**40), *parts[2:]],
        lambda parts: [parts[0], "x", *parts[2:]],
        lambda parts: [*parts[:4], "!!", parts[5]],
        lambda parts: [*parts[:5], ""],
    ],
)
def test_malformed_legacy_hash_never_matches(mutate) -> None:
    plain = _secret()
    parts = legacy_hash(plain).split("$")
    assert not PasswordHasher().verify("$".join(mutate(parts)), plain)
