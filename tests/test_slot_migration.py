"""槽位迁移 e7b3c9d2a615：0 号槽位绑定初始 owner，四个 LLBot 口令键搬进槽位行；可降级、再升级。

默认在临时 SQLite 上跑；设了 ``TEST_DATABASE_URL``（PostgreSQL）时在该库上跑。
"""

import secrets

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from note_cue.app_context import build_context
from note_cue.dao.migration import upgrade_to_head
from note_cue.main import bootstrap, load_slot_specs
from note_cue.model.orm import new_account_key
from tests.fakes import ScriptedCompleter, make_settings
from tests.test_multi_user_migration import _execute, _migrate, _rows, _tables, migration_db  # noqa: F401 -- 复用夹具

PREVIOUS_REVISION = "c5e8a1d4f7b2"
SINGLE_USER_REVISION = "361ed094ab61"
SLOT_REVISION = "e7b3c9d2a615"
RESUMED_REVISION = "f4d2b8a7c130"
NOW_MILLIS = 1_766_000_000_000
SECOND_USER_ID = 77
MISSING_USER_ID = 999
OTHER_KEY = "registration_open"
SLOT_TABLES = {"qq_slot", "qq_slot_request"}
MOVED_KEYS = (
    "llbot_webui_password",
    "llbot_webui_password_origin",
    "llbot_rejected_stored_fingerprint",
    "llbot_rejected_file_fingerprint",
)
SLOT_COLUMNS = (
    "webui_password_cipher",
    "webui_password_origin",
    "rejected_stored_fingerprint",
    "rejected_file_fingerprint",
)
MOVED = dict(zip(MOVED_KEYS, SLOT_COLUMNS, strict=True))
SLOT_SQL = "SELECT state, user_id, service_name, webui_url, has_egress, is_reclaimable, assigned_at FROM qq_slot"


async def _set(engine: AsyncEngine, key: str, value: str) -> None:
    await _execute(
        engine,
        "INSERT INTO app_setting (key, value, gmt_create, gmt_modified) VALUES (:key, :value, :now, :now)",
        {"key": key, "value": value, "now": NOW_MILLIS},
    )


async def _settings(engine: AsyncEngine) -> dict[str, str]:
    return dict(await _rows(engine, "SELECT key, value FROM app_setting"))


async def _owner_id(engine: AsyncEngine) -> int:
    return (await _rows(engine, "SELECT id FROM app_user WHERE role = 'owner'"))[0][0]


async def _transfer_owner(engine: AsyncEngine) -> None:
    """原 owner 降为 admin，另一个账号成为 owner。"""
    await _execute(engine, "UPDATE app_user SET role = 'admin' WHERE role = 'owner'")
    await _execute(
        engine,
        "INSERT INTO app_user (id, username, email, nickname, password_hash, role, status, is_email_verified,"
        " must_change_password, session_version, account_key, recovery_code_hashes, gmt_create, gmt_modified)"
        " VALUES (:id, 'second', 'second@example.com', '', '', 'owner', 'active', :no, :no, 1, :key, '[]', :now, :now)",
        {"id": SECOND_USER_ID, "no": False, "key": new_account_key(), "now": NOW_MILLIS},
    )


async def test_password_settings_move_and_come_back(migration_db) -> None:  # noqa: F811
    url, engine = migration_db
    await _migrate(url, PREVIOUS_REVISION)
    owner_id = await _owner_id(engine)
    values = {key: secrets.token_hex(16) for key in MOVED}
    values["llbot_webui_password_origin"] = "llbot_password_dashboard"
    for key, value in values.items():
        await _set(engine, key, value)
    await _set(engine, OTHER_KEY, "0")
    await _set(engine, "initial_owner_id", str(owner_id))

    await _migrate(url, SLOT_REVISION)
    columns = ", ".join(MOVED.values())
    assert await _rows(engine, f"SELECT {columns} FROM qq_slot WHERE id = 0") == [  # noqa: S608 -- 常量列名
        tuple(values[key] for key in MOVED)
    ]
    remaining = await _settings(engine)
    assert not remaining.keys() & MOVED.keys() and remaining[OTHER_KEY] == "0"
    ((state, user_id, service, webui_url, has_egress, is_reclaimable, assigned_at),) = await _rows(engine, SLOT_SQL)
    assert (state, user_id, service, webui_url) == ("assigned", owner_id, "llbot", "")
    assert not has_egress and not is_reclaimable and assigned_at > NOW_MILLIS

    await _migrate(url, PREVIOUS_REVISION, down=True)
    assert not await _tables(engine) & SLOT_TABLES
    restored = await _settings(engine)
    assert {key: restored[key] for key in MOVED} == values

    await _migrate(url, SLOT_REVISION)
    assert (await _rows(engine, "SELECT webui_password_cipher, user_id FROM qq_slot")) == [
        (values["llbot_webui_password"], owner_id)
    ]


async def test_resumed_at_is_added_and_removed(migration_db) -> None:  # noqa: F811
    url, engine = migration_db
    await _migrate(url, SLOT_REVISION)
    before = await _rows(engine, SLOT_SQL)
    for _ in range(2):
        await _migrate(url, RESUMED_REVISION)
        assert await _rows(engine, "SELECT resumed_at FROM qq_slot") == [(None,)]
        assert await _rows(engine, SLOT_SQL) == before
        await _migrate(url, SLOT_REVISION, down=True)
        assert await _rows(engine, SLOT_SQL) == before


async def test_absent_password_settings_stay_absent(migration_db) -> None:  # noqa: F811
    url, engine = migration_db
    await _migrate(url, SLOT_REVISION)
    assert await _rows(engine, f"SELECT {', '.join(MOVED.values())} FROM qq_slot") == [(None, "", "", "")]  # noqa: S608
    await _migrate(url, PREVIOUS_REVISION, down=True)
    assert not (await _settings(engine)).keys() & MOVED.keys()


async def test_slot_stays_with_initial_owner_after_transfer(migration_db) -> None:  # noqa: F811
    url, engine = migration_db
    await _migrate(url, PREVIOUS_REVISION)
    initial_id = await _owner_id(engine)
    await _set(engine, "initial_owner_id", str(initial_id))
    await _transfer_owner(engine)
    await _migrate(url, SLOT_REVISION)
    assert (await _rows(engine, SLOT_SQL))[0][:2] == ("assigned", initial_id)


@pytest.mark.parametrize("recorded", [str(MISSING_USER_ID), "not-a-number"])
async def test_slot_is_disabled_when_initial_owner_is_gone(migration_db, recorded: str) -> None:  # noqa: F811
    url, engine = migration_db
    await _migrate(url, PREVIOUS_REVISION)
    await _set(engine, "initial_owner_id", recorded)
    await _migrate(url, SLOT_REVISION)
    row = (await _rows(engine, SLOT_SQL))[0]
    # 不能退而求其次给当前 owner：那是另一个人
    assert row[:2] == ("disabled", None) and row[-1] is None


async def test_upgrade_from_single_user_binds_placeholder_owner(migration_db, tmp_path) -> None:  # noqa: F811
    """直接从单用户版（或空库）一次升到最新：初始 owner 还没记下，0 号归随后会被记下的那个账号。"""
    url, engine = migration_db
    await _migrate(url, SINGLE_USER_REVISION)
    await upgrade_to_head(url)
    settings = make_settings(tmp_path, database_url=url, onebot_ws_url="ws://llbot:3001")
    operator_id = await bootstrap(settings)
    assert (await _rows(engine, SLOT_SQL))[0][:2] == ("assigned", operator_id)

    # 按 main.run 的顺序启动：清单同步刷新地址，运行时建起来
    context = build_context(settings, completer=ScriptedCompleter(["{}"]), notifiers=[], operator_id=operator_id)
    try:
        await context.slots.sync_manifest(load_slot_specs(settings))
        assert await context.tenants.start_all() == 1
        assert context.tenants.require(operator_id).slot_id == 0
        assert await _rows(engine, "SELECT webui_url, onebot_ws_url FROM qq_slot") == [
            (settings.llbot_webui_url, "ws://llbot:3001")
        ]
    finally:
        await context.close()
