"""两个用户各占一个槽位：A 的会话逐个访问 ``/qq*`` 的全部路由，只影响 A 的 LLBot；普通用户进不了槽位管理。

用真实的槽位服务与假 LLBot，路由清单从应用里现取：新增 ``/qq`` 路由而没有登记到这里时测试失败。
"""

import secrets

import httpx
import pytest

from note_cue.api import qq_routes
from note_cue.api.app import create_app
from note_cue.api.security import CooldownLimiter
from note_cue.clock import now_millis
from note_cue.consts.auth_consts import Role
from note_cue.consts.qq_device_consts import NtqqProtocol
from note_cue.consts.slot_consts import SLOT_REQUEST_COOLDOWN_SECONDS, SlotState
from note_cue.dao import qq_slot_dao, user_qq_dao
from tests.conftest import TEST_BASE_URL
from tests.fakes import login_as
from tests.test_permission_matrix import list_route_keys

QQ_PREFIX = "/qq"
SLOT_ADMIN_PREFIX = "/admin/slots"
UINS = {1: "1000000001", 2: "2000000002"}
HTTP_OK, HTTP_SEE_OTHER, HTTP_FORBIDDEN, HTTP_NOT_FOUND, HTTP_UNPROCESSABLE = 200, 303, 403, 404, 422

QQ_FORMS: dict[tuple[str, str], dict[str, str]] = {
    ("GET", "/qq"): {},
    ("GET", "/qq/status"): {},
    ("GET", "/qq/slot/status"): {},
    ("GET", "/qq/password-login/status"): {},
    ("POST", "/qq/token"): {"auth_token": secrets.token_hex(16)},
    ("POST", "/qq/token/clear"): {},
    ("POST", "/qq/label"): {"qq": "1", "label": "x"},
    ("POST", "/qq/ownership"): {"qq": "1", "disowned": "on"},
    ("POST", "/qq/qrcode/refresh"): {},
    ("POST", "/qq/quick-login"): {"index": "0"},
    ("POST", "/qq/device"): {"protocol": NtqqProtocol.LINUX.value, "confirm": "1"},
    ("POST", "/qq/password-login"): {"uin": UINS[1], "password": secrets.token_hex(8)},
    ("POST", "/qq/password-login/captcha"): {"ticket": secrets.token_hex(8)},
    ("POST", "/qq/password-login/new-device"): {"sig": secrets.token_hex(8)},
    ("POST", "/qq/password-login/cancel"): {},
    ("POST", "/qq/password"): {"password": secrets.token_hex(8)},
    ("POST", "/qq/password/clear"): {},
    ("POST", "/qq/slot/request"): {},
    ("POST", "/qq/slot/cancel"): {},
    ("POST", "/qq/slot/resume"): {},
    ("POST", "/qq/slot/release"): {"confirm": "on"},
    ("POST", "/qq/logout"): {},
}
NOT_FOUND_PATHS = ("/qq/password", "/qq/password/clear", "/qq/label", "/qq/ownership", "/qq/slot/release")
"""A 用不了的：管理口令只有 0 号槽位有；A 还没有登录过 QQ，也没有第 2 个位置。"""
SLOT_FREE_PATHS = frozenset(
    {"/qq/token", "/qq/token/clear", "/qq/label", "/qq/ownership", "/qq/slot/request", "/qq/slot/cancel"}
)
"""账号级的路由，不看 ``slot`` 参数。"""


@pytest.fixture(autouse=True)
def fresh_cooldown(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(qq_routes, "slot_request_limiter", CooldownLimiter(SLOT_REQUEST_COOLDOWN_SECONDS))


async def test_every_qq_route_only_reaches_the_users_own_slot(slot_env, make_slot_user) -> None:
    env = slot_env(2)
    context = await env.open_context()
    alice = await make_slot_user(context, 1, username="alice", role=Role.USER, start=True)
    await make_slot_user(context, 2, username="bob", role=Role.USER, start=True)
    for slot_id, uin in UINS.items():
        env.llbot[slot_id].sign_in(uin)
        env.llbot[slot_id].auth_token = secrets.token_hex(16)
    # A 离线，待登录：扫码、快速登录、设备切换都可用；B 一直在线
    env.llbot[1].online_uin = ""
    before = (env.llbot[2].auth_token, env.llbot[2].online_uin, [p.config for p in _plugins(env, 2)])

    app = create_app(context)
    routes = {key for key in list_route_keys(app) if key[1] == QQ_PREFIX or key[1].startswith(f"{QQ_PREFIX}/")}
    assert routes == set(QQ_FORMS), "/qq 路由有增减，请同步登记"
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=TEST_BASE_URL) as client:
        csrf = await login_as(client, alice)
        for (method, path), form in QQ_FORMS.items():
            if method == "GET":
                response = await client.get(path)
                assert response.status_code == HTTP_OK, path
                assert UINS[2] not in response.text, path
            else:
                query = {"slot": 2} if path == "/qq/slot/release" else None
                response = await client.post(path, params=query, data={"csrf_token": csrf, **form})
                expected = HTTP_NOT_FOUND if path in NOT_FOUND_PATHS else HTTP_SEE_OTHER
                assert response.status_code == expected, path
    await context.slots.wait_idle()

    assert env.llbot[1].requests
    assert env.llbot[2].requests == [] and env.llbot[0].requests == []
    assert (env.llbot[2].auth_token, env.llbot[2].online_uin, [p.config for p in _plugins(env, 2)]) == before
    async with context.session_factory() as session:
        states = {slot.id: slot.state for slot in await qq_slot_dao.list_slots(session)}
    assert states[1] == states[2] == SlotState.ASSIGNED


async def test_other_users_position_is_404_everywhere(
    slot_env, make_slot_user, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B 有第 1、2 个位置，A 只有第 1 个：A 带 ``slot=2`` 访问每条路由都是 404，与谁都没有的位置一样。"""
    env = slot_env(3)
    context = await env.open_context()
    alice = await make_slot_user(context, 1, username="alice", role=Role.USER, start=True)
    bob = await make_slot_user(context, 2, username="bob", role=Role.USER, start=True)
    await make_slot_user(context, 3, user=bob, start=True)
    async with context.session_factory() as session:
        account = await user_qq_dao.ensure_account(session, bob.id, int(UINS[2]), now_millis())
        await user_qq_dao.set_label(session, bob.id, account.seq, "小号", now_millis())
        await session.commit()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(context)), base_url=TEST_BASE_URL
    ) as client:
        csrf = await login_as(client, alice)
        for (method, path), form in QQ_FORMS.items():
            if path in SLOT_FREE_PATHS:
                continue
            for slot in (2, 3):
                data = {"csrf_token": csrf, **form} if method == "POST" else None
                response = await client.request(method, path, params={"slot": slot}, data=data)
                assert response.status_code == HTTP_NOT_FOUND, (path, slot)
        for seq in (1, 2):
            response = await client.post("/qq/label", data={"csrf_token": csrf, "qq": seq, "label": "改名"})
            assert response.status_code == HTTP_NOT_FOUND
            response = await client.post("/qq/ownership", data={"csrf_token": csrf, "qq": seq, "disowned": "on"})
            assert response.status_code == HTTP_NOT_FOUND
        for value in ("0", "4", "-1", "x", "99999999999"):
            assert (await client.get("/qq", params={"slot": value})).status_code == HTTP_UNPROCESSABLE, value
    assert all(fake.requests == [] for fake in env.llbot.slots.values())
    assert [account.label for account in await context.user_qqs.list_accounts(bob.id)] == ["小号"]


def _plugins(env, slot_id: int) -> list:
    return list(env.llbot[slot_id].default.plugins.values())


@pytest.mark.parametrize("role", [Role.USER, Role.STAFF])
async def test_slot_admin_is_forbidden_below_admin(slot_env, make_slot_user, role) -> None:
    env = slot_env(2)
    context = await env.open_context()
    actor = await make_slot_user(context, 1, username="alice", role=role)
    app = create_app(context)
    routes = [key for key in list_route_keys(app) if key[1].startswith(SLOT_ADMIN_PREFIX)]
    assert len(routes) > 1
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=TEST_BASE_URL) as client:
        csrf = await login_as(client, actor)
        for method, template in routes:
            # 自己占着的 1 号也不行
            for slot_id in (1, 2):
                path = template.format(slot_id=slot_id)
                response = await client.request(method, path, data={"csrf_token": csrf} if method == "POST" else None)
                assert response.status_code == HTTP_FORBIDDEN, (method, path)
    assert all(fake.requests == [] for fake in env.llbot.slots.values())
