"""节点模式与托管开关的地基：``NODE_MODE`` 的取值、清单个数上限、托管开关的读写、每人可占的槽位数。"""

import logging
from pathlib import Path

import pytest
from pydantic import ValidationError

from note_cue.app_context import build_context
from note_cue.clock import now_millis
from note_cue.consts import slot_consts
from note_cue.consts.quota_consts import HOSTED_DEFAULT_SLOT_LIMIT, NODE_DEFAULT_SLOT_LIMIT, QuotaKey
from note_cue.consts.slot_consts import MAX_ACCOUNT_SLOTS, NODE_SLOT_LIMIT
from note_cue.dao import app_setting_dao, user_setting_dao
from note_cue.main import load_slot_specs
from note_cue.manager.slot_manifest import ManifestError
from note_cue.service.quota_service import QuotaService, is_valid_quota
from tests.fakes import ScriptedCompleter, make_settings


@pytest.mark.parametrize(("raw", "expected"), [("", False), ("  ", False), ("false", False), ("TRUE", True)])
def test_node_mode_from_environment(monkeypatch, tmp_path, raw: str, expected: bool) -> None:
    monkeypatch.setenv("NODE_MODE", raw)
    assert make_settings(tmp_path).node_mode is expected


def test_node_mode_is_off_by_default(monkeypatch, tmp_path) -> None:
    monkeypatch.delenv("NODE_MODE", raising=False)
    assert make_settings(tmp_path).node_mode is False


@pytest.mark.parametrize("raw", ["1", "yes", "ture"])
def test_unknown_node_mode_refuses_to_start(monkeypatch, tmp_path, raw: str) -> None:
    monkeypatch.setenv("NODE_MODE", raw)
    with pytest.raises(ValidationError, match="NODE_MODE 只能是 true 或 false"):
        make_settings(tmp_path)


async def test_manifest_size_is_limited_in_node_mode_only(slot_env) -> None:
    env = slot_env(NODE_SLOT_LIMIT + 1)
    hosted = make_settings(env.tmp_path, **env.settings_overrides)
    assert len(load_slot_specs(hosted)) == NODE_SLOT_LIMIT + 2
    node = make_settings(env.tmp_path, node_mode=True, **env.settings_overrides)
    with pytest.raises(ManifestError, match=f"at most {NODE_SLOT_LIMIT} slots"):
        load_slot_specs(node)


async def test_node_may_use_every_allowed_slot(slot_env) -> None:
    env = slot_env(NODE_SLOT_LIMIT)
    node = make_settings(env.tmp_path, node_mode=True, **env.settings_overrides)
    assert [spec.id for spec in load_slot_specs(node)] == [0, 1, 2, 3]


def test_node_without_manifest_is_warned(tmp_path: Path, caplog) -> None:
    with caplog.at_level(logging.WARNING):
        load_slot_specs(make_settings(tmp_path))
        assert caplog.text == ""
        load_slot_specs(make_settings(tmp_path, node_mode=True))
    assert "SLOT_MANIFEST_PATH" in caplog.text


async def test_hosted_slots_switch(tmp_path, database_url, session_factory) -> None:
    for is_node in (False, True):
        settings = make_settings(tmp_path, database_url=database_url, node_mode=is_node)
        context = build_context(settings, completer=ScriptedCompleter(["{}"]), notifiers=[])
        system = context.system_settings
        try:
            await system.set_hosted_slots_enabled(False)
            assert not await system.is_hosted_slots_enabled()
            # 节点是用户自己的服务器，不看这个开关
            assert await system.is_slot_request_open() is is_node
            await system.set_hosted_slots_enabled(True)
            assert await system.is_hosted_slots_enabled() and await system.is_slot_request_open()
        finally:
            await context.close()


async def test_hosted_slots_are_closed_by_default(web) -> None:
    assert not await web.context.system_settings.is_slot_request_open()


def test_slot_limit_cannot_be_unlimited() -> None:
    assert not is_valid_quota(QuotaKey.SLOT_LIMIT, 0) and is_valid_quota(QuotaKey.GROUP_LIMIT, 0)
    assert is_valid_quota(QuotaKey.SLOT_LIMIT, 1) and is_valid_quota(QuotaKey.SLOT_LIMIT, MAX_ACCOUNT_SLOTS)
    assert not is_valid_quota(QuotaKey.SLOT_LIMIT, MAX_ACCOUNT_SLOTS + 1)


async def test_slot_limit_resolution(session_factory, make_user, monkeypatch) -> None:
    user, other = await make_user(), await make_user()
    hosted, node = QuotaService(session_factory), QuotaService(session_factory, is_node_mode=True)
    async with session_factory() as session:
        # 总闸没放开之前，任何部署都只有一个
        assert await node.load_slot_limit(session, user.id) == 1
        monkeypatch.setattr(slot_consts, "ACCOUNT_SLOT_LIMIT_CAP", MAX_ACCOUNT_SLOTS)
        assert await hosted.load_slot_limit(session, user.id) == HOSTED_DEFAULT_SLOT_LIMIT
        assert await node.load_slot_limit(session, user.id) == NODE_DEFAULT_SLOT_LIMIT
        await app_setting_dao.upsert_value(session, QuotaKey.SLOT_LIMIT, "2", now_millis())
        assert await hosted.load_slot_limit(session, user.id) == 2
        await user_setting_dao.upsert_value(session, user.id, QuotaKey.SLOT_LIMIT, "3", now_millis())
        assert await hosted.load_slot_limit(session, user.id) == 3
        assert await hosted.load_slot_limit(session, other.id) == 2
        # 库里不合法的值按没有保存过算
        await user_setting_dao.upsert_value(session, user.id, QuotaKey.SLOT_LIMIT, "0", now_millis())
        assert await hosted.load_slot_limit(session, user.id) == 2
