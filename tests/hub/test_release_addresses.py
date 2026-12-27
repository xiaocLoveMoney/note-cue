"""发布地址设置：取值顺序、校验、保存与审计、系统设置页的表单，以及改完立即用于同步和命令。"""

import logging
import re
import secrets
from pathlib import Path

import httpx
import pyotp
import pytest
from pydantic import ValidationError
from sqlalchemy import select

from note_cue.api.security import LoginRateLimiter
from note_cue.clock import now_millis
from note_cue.consts.auth_consts import Role
from note_cue.dao import app_setting_dao
from note_cue.model.account_orm import AuditLog
from note_cue.service.user_admin_service import AdminForbiddenError, Reauth, ReauthFailedError
from note_cue_hub.api import admin_reauth
from note_cue_hub.app_context import HubContext
from note_cue_hub.config import (
    DEFAULT_NODE_IMAGE_PREFIX,
    DEFAULT_NODE_RELEASE_BASE_URL,
    DEFAULT_RELEASE_BASE_URL,
    RELEASE_URL_PATTERN,
)
from note_cue_hub.consts.auth_consts import HubAuditAction
from note_cue_hub.consts.setting_consts import HubSettingKey
from note_cue_hub.service.release_address_service import (
    ReleaseAddresses,
    ReleaseAddressInvalidError,
    ReleaseAddressService,
)
from note_cue_hub.service.release_service import ReleaseService
from note_cue_release.errors import FetchError
from note_cue_release.manifest import ReleaseManifest
from tests.fakes import TestUser
from tests.hub.conftest import HubWebEnv, MakeHubUser, hub_login, make_hub_settings

ROOT = Path(__file__).resolve().parents[2]
MEMORY_DATABASE = "sqlite+aiosqlite:///:memory:"
PATH = "/admin/system/release-address"
CARD_TITLE = "发布地址"
SOURCE, NODE_URL, PREFIX = "https://a.example.test/releases", "https://b.example.test/r", "c.example.test/team"
SAVED = ReleaseAddresses(SOURCE, NODE_URL, PREFIX)
EMPTY = ReleaseAddresses("", "", "")
CODE_DEFAULTS = ReleaseAddresses(DEFAULT_RELEASE_BASE_URL, DEFAULT_NODE_RELEASE_BASE_URL, DEFAULT_NODE_IMAGE_PREFIX)
BAD_URLS = [
    "http://a.example.test/releases",
    "a.example.test/releases",
    "https://",
    "https://user@a.example.test/releases",
    "https://a.example.test/releases?x=1",
    "https://a.example.test/releases#x",
    "https://a.example.test:port/releases",
    "https://a.example.test/a b",
    "https://a.example.test/a\nb",
    "https://a.example.test/'x'",
    'https://a.example.test/"x"',
    "https://a.example.test/$(id)",
    "https://-a.example.test/releases",
    "https://a.example.test/" + "a" * 512,
]
BAD_PREFIXES = [
    "c.example.test/team/",
    "C.example.test/team",
    "c.example.test/Team",
    "https://c.example.test/team",
    "user@c.example.test/team",
    "c.example.test/team?x=1",
    "c.example.test/te am",
    "c.example.test/'team'",
    'c.example.test/"team"',
    "--privileged",
    "a" * 256,
]


@pytest.fixture(autouse=True)
def fresh_reauth_limiter(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(admin_reauth, "reauth_limiter", LoginRateLimiter())


@pytest.fixture
async def owner(hub_context: HubContext, make_hub_user: MakeHubUser) -> TestUser:
    """没开二步验证的 owner：一个测试里要连续保存几次，同一个验证码不能用两回。"""
    return await make_hub_user(role=Role.OWNER, totp=False)


async def load(context: HubContext, service: ReleaseAddressService | None = None) -> ReleaseAddresses:
    async with context.session_factory() as session:
        return await (service or context.release_addresses).load(session)


async def store(context: HubContext, values: dict[HubSettingKey, str]) -> None:
    async with context.session_factory() as session:
        for key, value in values.items():
            await app_setting_dao.upsert_value(session, key, value, now_millis())
        await session.commit()


async def change_logs(context: HubContext) -> list[AuditLog]:
    action = HubAuditAction.RELEASE_ADDRESS_CHANGE.value
    async with context.session_factory() as session:
        return list(await session.scalars(select(AuditLog).where(AuditLog.action == action)))


def service_with(context: HubContext, **settings: str) -> ReleaseAddressService:
    """用另一份 ``.env.hub`` 的服务，与 ``context`` 共用数据库。"""
    return ReleaseAddressService(
        context.session_factory,
        context.audit,
        context.password_hasher,
        context.totp,
        make_hub_settings(MEMORY_DATABASE, **settings),
    )


# ---------- 取值顺序 ----------


async def test_web_value_then_environment_then_default(hub_context: HubContext, owner: TestUser) -> None:
    assert await load(hub_context) == CODE_DEFAULTS
    from_env = ReleaseAddresses("https://e.example.test/s", "https://e.example.test/n", "e.example.test/p")
    service = service_with(
        hub_context,
        release_base_url=from_env.source_url,
        node_release_base_url=from_env.node_release_base_url,
        node_image_prefix=from_env.node_image_prefix,
    )
    assert await load(hub_context, service) == from_env
    reauth = Reauth(owner.password, "")
    await service.update(owner, SAVED, reauth)
    assert await load(hub_context, service) == SAVED
    await service.update(owner, ReleaseAddresses("", NODE_URL, ""), reauth)
    assert await load(hub_context, service) == ReleaseAddresses(
        from_env.source_url, NODE_URL, from_env.node_image_prefix
    )
    await service.update(owner, EMPTY, reauth)
    assert await load(hub_context, service) == from_env
    assert await load(hub_context) == CODE_DEFAULTS


async def test_bad_stored_value_falls_back_and_is_logged(
    hub_context: HubContext, caplog: pytest.LogCaptureFixture
) -> None:
    bad_url, bad_prefix = "http://stored.example.test/x", "Stored.example.test/"
    await store(
        hub_context,
        {HubSettingKey.RELEASE_SOURCE_URL: bad_url, HubSettingKey.NODE_IMAGE_PREFIX: bad_prefix},
    )
    with caplog.at_level(logging.WARNING):
        assert await load(hub_context) == CODE_DEFAULTS
    warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 2
    assert any("release_source_url" in line for line in warnings)
    assert any("node_image_prefix" in line for line in warnings)
    assert bad_url not in caplog.text and bad_prefix not in caplog.text


# ---------- 校验 ----------


@pytest.mark.parametrize("url", BAD_URLS)
async def test_bad_urls_are_refused(hub_context: HubContext, owner: TestUser, url: str) -> None:
    for name, key in (
        ("release_base_url", HubSettingKey.RELEASE_SOURCE_URL),
        ("node_release_base_url", HubSettingKey.NODE_RELEASE_BASE_URL),
    ):
        with pytest.raises(ValidationError):
            make_hub_settings(MEMORY_DATABASE, **{name: url})
        is_source = key == HubSettingKey.RELEASE_SOURCE_URL
        form = ReleaseAddresses(url if is_source else "", "" if is_source else url, "")
        with pytest.raises(ReleaseAddressInvalidError) as caught:
            await hub_context.release_addresses.update(owner, form, Reauth(owner.password, ""))
        assert caught.value.keys == {key}
    assert await load(hub_context) == CODE_DEFAULTS


@pytest.mark.parametrize("prefix", BAD_PREFIXES)
async def test_bad_prefixes_are_refused(hub_context: HubContext, owner: TestUser, prefix: str) -> None:
    with pytest.raises(ValidationError):
        make_hub_settings(MEMORY_DATABASE, node_image_prefix=prefix)
    with pytest.raises(ReleaseAddressInvalidError) as caught:
        await hub_context.release_addresses.update(
            owner, ReleaseAddresses(SOURCE, "", prefix), Reauth(owner.password, "")
        )
    assert caught.value.keys == {HubSettingKey.NODE_IMAGE_PREFIX}
    assert await load(hub_context) == CODE_DEFAULTS


@pytest.mark.parametrize("name", ["release_base_url", "node_release_base_url", "node_image_prefix"])
def test_empty_environment_value_is_refused(name: str) -> None:
    with pytest.raises(ValidationError):
        make_hub_settings(MEMORY_DATABASE, **{name: ""})


def test_environment_names_and_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = make_hub_settings(MEMORY_DATABASE)
    assert settings.node_release_base_url == "https://notice.xiaoclab.top/releases"
    assert settings.node_image_prefix == "notice.xiaoclab.top/xiaoclovemoney"
    monkeypatch.setenv("NODE_RELEASE_BASE_URL", f" {NODE_URL}/ ")
    monkeypatch.setenv("NODE_IMAGE_PREFIX", f" {PREFIX} ")
    settings = make_hub_settings(MEMORY_DATABASE)
    assert (settings.node_release_base_url, settings.node_image_prefix) == (NODE_URL, PREFIX)


def test_url_rule_is_the_same_as_in_the_install_script() -> None:
    """后台放行、安装脚本却不认的地址，会让用户拿到一条跑不起来的命令。"""
    script = (ROOT / "deploy/node/install.template.sh").read_text(encoding="utf-8")
    match = re.search(r"^readonly URL_PATTERN='([^']+)'$", script, re.MULTILINE)
    assert match is not None
    assert RELEASE_URL_PATTERN.pattern == match.group(1)


# ---------- 保存 ----------


async def test_update_needs_owner_and_reauth(
    hub_context: HubContext, owner: TestUser, make_hub_user: MakeHubUser
) -> None:
    service = hub_context.release_addresses
    admin = await make_hub_user(role=Role.ADMIN)
    with pytest.raises(AdminForbiddenError):
        await service.update(admin, SAVED, Reauth(admin.password, ""))
    with pytest.raises(ReauthFailedError):
        await service.update(owner, SAVED, Reauth(secrets.token_hex(4), ""))
    assert await load(hub_context) == CODE_DEFAULTS
    assert await change_logs(hub_context) == []
    assert await service.view_for(admin) is None


async def test_update_normalizes_and_is_audited(hub_context: HubContext, owner: TestUser) -> None:
    service = hub_context.release_addresses
    form = ReleaseAddresses(f" {SOURCE}/ ", "", f" {PREFIX} ")
    await service.update(owner, form, Reauth(owner.password, ""))
    expected = {"release_source_url": SOURCE, "node_release_base_url": "", "node_image_prefix": PREFIX}
    assert [(log.actor_id, log.detail) for log in await change_logs(hub_context)] == [(owner.id, expected)]
    view = await service.view_for(owner)
    assert view is not None
    assert (view.saved, view.defaults) == (ReleaseAddresses(SOURCE, "", PREFIX), CODE_DEFAULTS)


async def test_next_sync_uses_the_new_address(hub_context: HubContext, owner: TestUser) -> None:
    asked: list[str] = []

    def load_latest(base_url: str) -> ReleaseManifest:
        asked.append(base_url)
        raise FetchError("HTTP 404")

    context = hub_context
    releases = ReleaseService(
        context.session_factory,
        context.audit,
        context.password_hasher,
        context.totp,
        context.release_addresses,
        load_latest,
    )
    await releases.sync()
    await context.release_addresses.update(owner, SAVED, Reauth(owner.password, ""))
    await releases.sync()
    assert asked == [DEFAULT_RELEASE_BASE_URL, SOURCE]


# ---------- 页面 ----------


def form_fields(addresses: ReleaseAddresses) -> dict[str, str]:
    return {
        "release_source_url": addresses.source_url,
        "node_release_base_url": addresses.node_release_base_url,
        "node_image_prefix": addresses.node_image_prefix,
    }


async def submit(env: HubWebEnv, addresses: ReleaseAddresses, **fields: str) -> httpx.Response:
    return await env.client.post(PATH, data={"csrf_token": env.csrf, **form_fields(addresses), **fields})


def card(page: str) -> str:
    """「发布地址」卡片的源码。"""
    start = page.index(f">{CARD_TITLE}</h2>")
    return page[start : page.index("</section>", start)]


async def test_form_saves_and_shows_the_origin(hub_web: HubWebEnv) -> None:
    page = card((await hub_web.client.get("/admin/system")).text)
    assert page.count("默认值</span>") == 3 and "网页设置</span>" not in page
    for value in form_fields(CODE_DEFAULTS).values():
        assert f'placeholder="{value}"' in page
    assert 'name="current_password"' in page
    assert "改了只影响之后生成的命令。已经装好的服务器要重新登记才会换地址。" in page

    addresses = ReleaseAddresses("", NODE_URL, PREFIX)
    without_code = await submit(hub_web, addresses, current_password=hub_web.owner.password)
    assert without_code.status_code == 400 and await load(hub_web.context) == CODE_DEFAULTS
    code = pyotp.TOTP(hub_web.owner.totp_seed).now()
    saved = await submit(hub_web, addresses, current_password=hub_web.owner.password, totp_code=code)
    assert saved.headers["location"] == "/admin/system?notice=saved"
    page = card((await hub_web.client.get("/admin/system")).text)
    assert page.count("网页设置</span>") == 2 and page.count("默认值</span>") == 1
    assert f'value="{NODE_URL}"' in page and f'value="{PREFIX}"' in page
    assert await load(hub_web.context) == ReleaseAddresses(DEFAULT_RELEASE_BASE_URL, NODE_URL, PREFIX)
    assert "修改发布地址" in (await hub_web.client.get("/admin/audit")).text


async def test_errors_keep_what_was_typed(hub_web: HubWebEnv) -> None:
    bad = ReleaseAddresses(SOURCE, "http://b.example.test/<b>", "C.example.test/")
    password = hub_web.owner.password
    refused = await submit(hub_web, bad, current_password=password)
    page = card(refused.text)
    assert refused.status_code == 400
    assert 'id="node_release_base_url-error"' in page and 'id="node_image_prefix-error"' in page
    assert 'id="release_source_url-error"' not in page
    assert f'value="{SOURCE}"' in page and 'value="http://b.example.test/&lt;b&gt;"' in page
    assert password not in refused.text

    wrong, code = secrets.token_hex(4), secrets.token_hex(3)
    for fields in ({}, {"current_password": wrong, "totp_code": code}):
        refused = await submit(hub_web, SAVED, **fields)
        assert refused.status_code == 400 and "当前口令或验证码不正确" in card(refused.text)
        assert f'value="{SOURCE}"' in card(refused.text)
        assert wrong not in refused.text and code not in refused.text
    assert await load(hub_web.context) == CODE_DEFAULTS


async def test_too_long_input_stays_on_the_page(hub_web: HubWebEnv) -> None:
    address = f"https://a.example.test/{'a' * 512}"
    refused = await submit(hub_web, ReleaseAddresses(address, "", ""), current_password=hub_web.owner.password)
    assert refused.status_code == 400 and 'id="release_source_url-error"' in refused.text


async def test_only_owner_sees_and_submits(hub_web: HubWebEnv, make_hub_user: MakeHubUser) -> None:
    admin = await make_hub_user(role=Role.ADMIN)
    client = hub_web.open_client()
    csrf = await hub_login(client, admin)
    page = (await client.get("/admin/system")).text
    assert CARD_TITLE not in page and PATH not in page
    fields = {**form_fields(SAVED), "current_password": admin.password}
    assert (await client.post(PATH, data={"csrf_token": csrf, **fields})).status_code == 403
    assert await load(hub_web.context) == CODE_DEFAULTS


async def test_csrf_is_required(hub_web: HubWebEnv) -> None:
    fields = {**form_fields(SAVED), "current_password": hub_web.owner.password}
    assert (await hub_web.client.post(PATH, data=fields)).status_code == 422
    foreign = {"csrf_token": secrets.token_urlsafe(), **fields}
    assert (await hub_web.client.post(PATH, data=foreign)).status_code == 403
    assert await load(hub_web.context) == CODE_DEFAULTS
