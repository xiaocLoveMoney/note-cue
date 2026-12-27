"""一个账号接入几个 QQ 时的「QQ 接入」页：位置列表、单个位置的向导、备注名、释放、状态轮询。

产品默认每个账号 1 个，这里按用户调高配额。越权用例在 ``test_slot_isolation.py``。
"""

import json
import re
import secrets
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from html import unescape

import httpx
import pytest

from note_cue.api import qq_routes
from note_cue.api.app import create_app
from note_cue.api.security import CooldownLimiter, WindowRateLimiter
from note_cue.app_context import AppContext
from note_cue.clock import now_millis
from note_cue.consts.auth_consts import Role
from note_cue.consts.quota_consts import QuotaKey
from note_cue.consts.setting_consts import SecretSource
from note_cue.consts.slot_consts import SLOT_REQUEST_COOLDOWN_SECONDS, SlotFault, SlotState
from note_cue.dao import qq_slot_dao, user_qq_dao, user_setting_dao
from note_cue.model.orm import QqSlot
from tests.conftest import TEST_BASE_URL, SlotEnv
from tests.fakes import TestUser, login_as

UINS = ("10000001", "10000002", "10000003")
HTTP_OK, HTTP_SEE_OTHER, HTTP_NOT_FOUND, HTTP_CONFLICT, HTTP_UNPROCESSABLE = 200, 303, 404, 409, 422
LIMIT = 3
ROW_PATTERN = re.compile(r'data-row-status="([a-z_]+)" data-ordinal="(\d)"')
SNAPSHOT_PATTERN = re.compile(r"data-slot-snapshot='([^']*)'")
ACTION_PATTERN = re.compile(r'<form[^>]*\baction="([^"]+)"')
INLINE_PATTERN = re.compile(r"<script(?![^>]*\bsrc=)[^>]*>|\sstyle=|\son[a-z]+=", re.IGNORECASE)
ACCOUNT_LEVEL_ACTIONS = frozenset({"/qq/token", "/qq/token/clear", "/qq/label", "/qq/ownership", "/logout"})


@dataclass(slots=True)
class MultiEnv:
    """alice 最多能接 3 个 QQ，占着 1、2 号槽位（第 1、2 个位置），都已启动；3 号槽位空闲。"""

    slots: SlotEnv
    context: AppContext
    alice: TestUser
    client: httpx.AsyncClient
    csrf: str

    async def rows(self) -> dict[int, str]:
        """列表页各位置的状态。"""
        page = await self.page("/qq")
        return {int(ordinal): status for status, ordinal in ROW_PATTERN.findall(page)}

    async def page(self, path: str) -> str:
        """取页面，顺便检查没有内联脚本与样式。"""
        response = await self.client.get(path)
        assert response.status_code == HTTP_OK, (path, response.status_code)
        assert INLINE_PATTERN.search(response.text) is None, path
        return response.text

    async def post(self, path: str, **data: object) -> httpx.Response:
        return await self.client.post(path, data={"csrf_token": self.csrf, **data})

    async def set_slot(self, slot_id: int, **values: object) -> None:
        async with self.context.session_factory() as session:
            slot = await session.get(QqSlot, slot_id)
            for name, value in values.items():
                setattr(slot, name, value)
            await session.commit()

    async def log_in(self, slot_id: int, uin: str, label: str | None = None) -> int:
        """让一个槽位登录 QQ 并绑好档案，返回档案编号。"""
        self.slots.llbot[slot_id].auth_token = secrets.token_hex(8)
        self.slots.llbot[slot_id].validation = "valid"
        self.slots.llbot[slot_id].sign_in(uin)
        now = now_millis()
        async with self.context.session_factory() as session:
            account = await user_qq_dao.ensure_account(session, self.alice.id, int(uin), now)
            assert await qq_slot_dao.bind_user_qq(session, slot_id, self.alice.id, account.id, now)
            if label is not None:
                await user_qq_dao.set_label(session, self.alice.id, account.seq, label, now)
            seq = account.seq
            await session.commit()
        return seq


@pytest.fixture
def raise_limit() -> Callable[[AppContext, int, int], object]:
    """按用户设能占的个数。"""

    async def _raise(context: AppContext, user_id: int, limit: int) -> None:
        async with context.session_factory() as session:
            await user_setting_dao.upsert_value(session, user_id, QuotaKey.SLOT_LIMIT, str(limit), now_millis())
            await session.commit()

    return _raise


@pytest.fixture
async def multi(slot_env, make_slot_user, raise_limit, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[MultiEnv]:
    monkeypatch.setattr(qq_routes, "slot_request_limiter", CooldownLimiter(SLOT_REQUEST_COOLDOWN_SECONDS))
    # 不带边车：开通与恢复不用等边车生效
    env = slot_env(3, has_egress=False)
    context = await env.open_context()
    alice = await make_slot_user(context, 1, username="alice", role=Role.USER, start=True)
    await make_slot_user(context, 2, user=alice, start=True)
    await raise_limit(context, alice.id, LIMIT)
    transport = httpx.ASGITransport(app=create_app(context))
    async with httpx.AsyncClient(transport=transport, base_url=TEST_BASE_URL) as client:
        yield MultiEnv(env, context, alice, client, await login_as(client, alice))


# ---------- 列表 ----------


async def test_list_shows_every_position(multi: MultiEnv) -> None:
    await multi.log_in(1, UINS[0], "大号")
    page = await multi.page("/qq")
    assert await multi.rows() == {1: "logged_in", 2: "need_token", 3: "vacant"}
    assert "大号" in page and UINS[0] not in page and "接入一个 QQ" in page
    assert 'href="/qq?slot=1"' in page and 'href="/qq?slot=2"' in page and 'href="/qq?slot=3"' not in page
    # 第 1 个位置不提供「释放」
    assert 'action="/qq/slot/release?slot=2"' in page and "release?slot=1" not in page


@pytest.mark.parametrize(
    ("values", "status"),
    [
        ({"state": SlotState.PROVISIONING}, "preparing"),
        ({"state": SlotState.SUSPENDED}, "suspended"),
        ({"state": SlotState.RECLAIMING}, "reclaiming"),
        ({"fault": SlotFault.PROVISION_FAILED}, "maintenance"),
    ],
)
async def test_one_position_does_not_affect_the_others(multi: MultiEnv, values: dict[str, object], status: str) -> None:
    await multi.set_slot(2, **values)
    assert await multi.rows() == {1: "need_token", 2: status, 3: "vacant"}
    is_releasable = 'action="/qq/slot/release?slot=2"' in await multi.page("/qq")
    assert is_releasable is (status != "reclaiming")


async def test_unreachable_llbot_only_marks_its_own_position(multi: MultiEnv) -> None:
    multi.slots.llbot[2].is_down = True
    rows = await multi.rows()
    assert rows[1] == "need_token" and rows[2] == "unreachable"
    await multi.context.tenants.stop(1)
    assert (await multi.rows())[1] == "starting"


async def test_duplicate_login_names_the_other_position(multi: MultiEnv) -> None:
    await multi.log_in(1, UINS[0])
    multi.context.tenants.get(2).sync.duplicate_ordinal = 1
    assert (await multi.rows())[2] == "duplicate"
    assert "登录的 QQ 已在第 1 个位置登录" in await multi.page("/qq")
    multi.slots.llbot[2].auth_token, multi.slots.llbot[2].validation = secrets.token_hex(8), "valid"
    multi.slots.llbot[2].sign_in(UINS[0])
    page = await multi.page("/qq?slot=2")
    assert "第 1 个位置" in page and UINS[0] not in page


async def test_llbot_login_error_is_masked_in_the_list(multi: MultiEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = multi.slots.llbot[2]
    fake.auth_token = secrets.token_hex(8)
    original = fake._read

    def with_error(path: str) -> httpx.Response:
        response = original(path)
        if path != "/auth-token/status":
            return response
        body = json.loads(response.content)
        body["data"] |= {"validation": "valid", "loginError": f"{UINS[1]} <b>可用 QQ 数量已达上限</b>"}
        return httpx.Response(HTTP_OK, json=body)

    monkeypatch.setattr(fake, "_read", with_error)
    page = await multi.page("/qq")
    assert "可用 QQ 数量已达上限" in page and UINS[1] not in page and "<b>可用" not in page


async def test_limit_reached_and_lowered(multi: MultiEnv, raise_limit) -> None:
    await raise_limit(multi.context, multi.alice.id, 2)
    page = await multi.page("/qq")
    assert await multi.rows() == {1: "need_token", 2: "need_token"}
    assert "已达到上限" in page and 'action="/qq/slot/request"' not in page
    # 调低到 1：两个都还在，页面仍是列表
    await raise_limit(multi.context, multi.alice.id, 1)
    page = await multi.page("/qq")
    assert await multi.rows() == {1: "need_token", 2: "need_token"} and "已经接入的不会被收回" in page


async def test_hosted_closed_keeps_existing_positions(multi: MultiEnv) -> None:
    await multi.context.system_settings.set_hosted_slots_enabled(False)
    page = await multi.page("/qq")
    assert "这个站点暂不提供 QQ 托管" in page and 'action="/qq/slot/request"' not in page
    assert (await multi.rows())[1] == "need_token"
    response = await multi.post("/qq/slot/request")
    assert response.headers["location"] == "/qq?account_notice=hosted_closed"


async def test_first_position_of_a_new_user(multi: MultiEnv, make_user, raise_limit) -> None:
    """还没有接入过的用户：三个空位，只有第一个能申请；没有槽位时不显示 Token 表单。"""
    bob = await make_user(username="bob", role=Role.USER)
    await raise_limit(multi.context, bob.id, LIMIT)
    csrf = await login_as(multi.client, bob)
    page = await multi.page("/qq")
    assert await multi.rows() == {1: "vacant", 2: "vacant", 3: "vacant"}
    assert page.count('action="/qq/slot/request"') == 1 and 'name="auth_token"' not in page
    response = await multi.client.post("/qq/token", data={"csrf_token": csrf, "auth_token": secrets.token_hex(8)})
    assert response.status_code == HTTP_SEE_OTHER
    assert await multi.context.qq_tokens.source(bob.id) == SecretSource.UNSET


# ---------- 开通、排队、释放（真实的槽位服务） ----------


async def test_next_position_is_filled_with_the_saved_token(multi: MultiEnv) -> None:
    token = secrets.token_hex(16)
    response = await multi.post("/qq/token", auth_token=token)
    assert response.headers["location"] == "/qq?notice=token_submitted"
    assert (await multi.post("/qq/slot/request")).headers["location"].startswith("/qq?slot_notice=")
    await multi.context.slots.wait_idle()
    assert [multi.slots.llbot[slot_id].auth_token for slot_id in (1, 2, 3)] == [token] * LIMIT
    assert set(await multi.rows()) == {1, 2, 3} and "vacant" not in (await multi.rows()).values()
    assert token not in await multi.page("/qq")


async def test_queue_keeps_the_existing_positions(multi: MultiEnv, make_slot_user) -> None:
    await make_slot_user(multi.context, 3, username="bob", role=Role.USER)
    assert (await multi.post("/qq/slot/request")).headers["location"] == "/qq?slot_notice=queued"
    page = await multi.page("/qq")
    assert "排在第 1 位，共 1 人" in page and 'action="/qq/slot/cancel"' in page and "data-slot-poll-seconds" in page
    assert (await multi.rows())[1] == "need_token"
    assert (await multi.post("/qq/slot/cancel")).headers["location"] == "/qq?slot_notice=cancelled"


async def test_release_needs_confirmation_and_keeps_history(multi: MultiEnv) -> None:
    await multi.log_in(1, UINS[0])
    seq = await multi.log_in(2, UINS[1], "小号")
    response = await multi.post("/qq/slot/release?slot=2")
    assert response.headers["location"] == "/qq?account_notice=release_confirm_required"
    assert set(await multi.rows()) == {1, 2, 3} and (await multi.rows())[2] == "logged_in"
    response = await multi.post("/qq/slot/release?slot=2", confirm="on")
    assert response.headers["location"] == "/qq?account_notice=released"
    await multi.context.slots.wait_idle()
    assert await multi.rows() == {1: "logged_in", 2: "vacant", 3: "vacant"}
    accounts = {item.seq: item for item in await multi.context.user_qqs.list_accounts(multi.alice.id)}
    assert accounts[seq].is_retired and accounts[seq].label == "小号" and not accounts[1].is_retired
    assert "已停用，只保留历史" in await multi.page("/qq")
    # 地址必须指明位置，第 1 个不能释放；已经空了的是 404
    for query, status in (("", HTTP_UNPROCESSABLE), ("?slot=1", HTTP_UNPROCESSABLE), ("?slot=2", HTTP_NOT_FOUND)):
        assert (await multi.post(f"/qq/slot/release{query}", confirm="on")).status_code == status, query


async def test_release_while_reclaiming_is_refused(multi: MultiEnv) -> None:
    await multi.set_slot(2, state=SlotState.RECLAIMING)
    response = await multi.post("/qq/slot/release?slot=2", confirm="on")
    assert response.headers["location"] == "/qq?account_notice=release_refused"


# ---------- 单个位置 ----------


async def test_wizard_addresses_all_carry_the_position(multi: MultiEnv) -> None:
    """第 2 个位置的页面里，除账号级的表单外，每个 QQ 地址都带 ``slot=2``。"""
    await multi.log_in(1, UINS[0])
    fake = multi.slots.llbot[2]
    fake.auth_token, fake.validation = secrets.token_hex(8), "valid"
    fake.known_accounts = [{"uin": UINS[1], "nickName": "x"}]
    checked = 0
    for path in ("/qq?slot=2", "/qq?slot=2&step=device", "/qq?slot=2&step=token"):
        page = await multi.page(path)
        polls = re.findall(r'data-(?:[a-z-]+-)?url="(/qq[^"]*)"', page)
        for address in [*ACTION_PATTERN.findall(page), *polls]:
            if not address.startswith("/qq") or address in ACCOUNT_LEVEL_ACTIONS:
                continue
            assert "slot=2" in unescape(address), (path, address)
            checked += 1
    assert checked > 0
    fake.sign_in(UINS[1])
    assert 'action="/qq/logout?slot=2"' in await multi.page("/qq?slot=2")


async def test_actions_only_reach_the_chosen_slot(multi: MultiEnv) -> None:
    first = await multi.log_in(1, UINS[0])
    second = await multi.log_in(2, UINS[1])
    multi.slots.llbot[1].requests.clear()
    response = await multi.post("/qq/logout?slot=2")
    assert response.headers["location"] == "/qq?slot=2&notice=logged_out"
    assert multi.slots.llbot[1].requests == [] and multi.slots.llbot[1].online_uin == UINS[0]
    assert multi.slots.llbot[2].online_uin == ""
    accounts = {item.seq: item for item in await multi.context.user_qqs.list_accounts(multi.alice.id)}
    assert accounts[second].is_retired and accounts[first].ordinal == 1


@pytest.mark.parametrize("path", ["/qq/logout", "/qq/qrcode/refresh", "/qq/slot/resume"])
async def test_changes_without_a_position_are_not_executed(multi: MultiEnv, path: str) -> None:
    await multi.log_in(1, UINS[0])
    for fake in multi.slots.llbot.slots.values():
        fake.requests.clear()
    response = await multi.post(path)
    assert response.status_code == HTTP_SEE_OTHER
    assert response.headers["location"] == "/qq?account_notice=slot_required"
    assert all(fake.requests == [] for fake in multi.slots.llbot.slots.values())
    assert (await multi.client.get("/qq/status")).status_code == HTTP_CONFLICT


async def test_resume_cooldown_is_per_position(multi: MultiEnv) -> None:
    for slot_id in (1, 2):
        await multi.context.slots.suspend(slot_id)
    for ordinal in (1, 2):
        response = await multi.post(f"/qq/slot/resume?slot={ordinal}")
        assert response.headers["location"] == f"/qq?slot={ordinal}&slot_notice=resumed"
    response = await multi.post("/qq/slot/resume?slot=2")
    assert response.headers["location"] == "/qq?slot=2&slot_notice=too_frequent"


# ---------- Token 与备注名 ----------


async def test_replacing_token_needs_confirmation_when_any_qq_is_online(multi: MultiEnv) -> None:
    await multi.log_in(2, UINS[1])
    old, new = multi.slots.llbot[2].auth_token, secrets.token_hex(16)
    response = await multi.post("/qq/token", auth_token=new)
    assert response.headers["location"] == "/qq?notice=confirm_required"
    assert multi.slots.llbot[2].auth_token == old
    assert await multi.context.qq_tokens.source(multi.alice.id) == SecretSource.UNSET
    page = await multi.page("/qq")
    assert "更换会影响我的全部 QQ" in page
    await multi.post("/qq/token", auth_token=new, confirm_replace="on")
    assert [multi.slots.llbot[slot_id].auth_token for slot_id in (1, 2)] == [new, new]


async def test_failed_push_is_marked_on_its_own_row(multi: MultiEnv) -> None:
    multi.slots.llbot[2].is_down = True
    token = secrets.token_hex(16)
    response = await multi.post("/qq/token", auth_token=token)
    assert response.headers["location"] == "/qq?account_notice=token_pending"
    page = await multi.page("/qq?account_notice=token_pending")
    assert page.count('data-variant="warning">Token 待下发') == 1 and token not in page
    assert multi.slots.llbot[1].auth_token == token


async def test_labels(multi: MultiEnv) -> None:
    seq = await multi.log_in(1, UINS[0])
    response = await multi.post("/qq/label", qq=seq, label=" <i>大号</i> ")
    assert response.headers["location"] == "/qq?account_notice=label_saved"
    page = await multi.page("/qq")
    assert "&lt;i&gt;大号&lt;/i&gt;" in page and "<i>大号" not in page
    response = await multi.post("/qq/label", qq=seq, label="大\n号")
    assert response.headers["location"] == "/qq?account_notice=label_invalid"
    assert (await multi.post("/qq/label", qq=seq, label="x" * 100)).status_code == HTTP_UNPROCESSABLE
    assert (await multi.post("/qq/label", qq=seq + 1, label="x")).status_code == HTTP_NOT_FOUND
    await multi.post("/qq/label", qq=seq, label="")
    assert (await multi.context.user_qqs.list_accounts(multi.alice.id))[0].name == f"QQ {seq}"


async def test_ownership_of_a_retired_qq(multi: MultiEnv) -> None:
    seq = await multi.log_in(1, UINS[0], "大号")
    assert 'action="/qq/ownership"' not in await multi.page("/qq")
    response = await multi.post("/qq/ownership", qq=seq, disowned="on")
    assert response.headers["location"] == "/qq?account_notice=ownership_refused"
    await multi.post("/qq/logout?slot=1")
    assert 'action="/qq/ownership"' in await multi.page("/qq")
    for form, notice, is_disowned in (({"disowned": "on"}, "disowned", True), ({}, "reclaimed", False)):
        response = await multi.post("/qq/ownership", qq=seq, **form)
        assert response.headers["location"] == f"/qq?account_notice={notice}"
        assert (await multi.context.user_qqs.list_accounts(multi.alice.id))[0].is_disowned is is_disowned
        assert ("· 不再是我的号" in await multi.page(f"/qq?account_notice={notice}")) is is_disowned
    assert (await multi.post("/qq/ownership", qq=seq + 1)).status_code == HTTP_NOT_FOUND


async def test_token_submission_has_a_cooldown(multi: MultiEnv) -> None:
    """格式不对的不计；冷却期内的不保存，槽位里仍是前一个。"""
    first = secrets.token_hex(16)
    await multi.post("/qq/token", auth_token="has space")
    assert "token_submitted" in (await multi.post("/qq/token", auth_token=first)).headers["location"]
    response = await multi.post("/qq/token", auth_token=secrets.token_hex(16))
    assert response.headers["location"] == "/qq?account_notice=too_frequent"
    assert "操作太频繁" in await multi.page("/qq?account_notice=too_frequent")
    assert multi.slots.llbot[1].auth_token == multi.slots.llbot[2].auth_token == first


async def test_account_edits_share_one_limit(multi: MultiEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    """改备注名、删除 Token、标记归属、释放合计不超过上限，按用户计。"""
    seq = await multi.log_in(1, UINS[0])
    monkeypatch.setattr(qq_routes, "account_edit_limiter", WindowRateLimiter(1))
    await multi.post("/qq/label", qq=seq, label="大号")
    for path, form in (
        ("/qq/label", {"qq": seq, "label": "改名"}),
        ("/qq/token/clear", {}),
        ("/qq/ownership", {"qq": seq, "disowned": "on"}),
        ("/qq/slot/release?slot=2", {"confirm": "on"}),
    ):
        response = await multi.post(path, **form)
        assert response.headers["location"] == "/qq?account_notice=too_frequent", path
    assert (await multi.context.user_qqs.list_accounts(multi.alice.id))[0].name == "大号"
    assert len((await multi.context.slots.views_for_user(multi.alice.id)).slots) == 2


# ---------- 轮询与单个 QQ ----------


async def test_status_matches_the_page_snapshot(multi: MultiEnv) -> None:
    """页面里的快照与轮询接口一致，否则页面会不停刷新；内容里没有槽位编号以外的内部信息。"""
    await multi.set_slot(2, state=SlotState.SUSPENDED)
    for query in ("", "?slot=2"):
        page = await multi.page(f"/qq{query}")
        snapshot = json.loads(unescape(SNAPSHOT_PATTERN.search(page).group(1)))
        assert (await multi.client.get(f"/qq/slot/status{query}")).json() == snapshot
    before = (await multi.client.get("/qq/slot/status")).json()
    await multi.set_slot(2, state=SlotState.PROVISIONING)
    assert (await multi.client.get("/qq/slot/status")).json() != before


async def test_single_qq_page_has_no_positions(multi: MultiEnv, make_user, make_slot_user, raise_limit) -> None:
    """上限为 1 的用户：``/qq`` 直接是原来的页面，没有列表，也没有带 ``slot`` 的地址。"""
    carol = await make_user(username="carol", role=Role.USER)
    await raise_limit(multi.context, carol.id, 1)
    await login_as(multi.client, carol)
    page = await multi.page("/qq")
    assert ROW_PATTERN.search(page) is None and "slot=" not in page and "备注名" not in page
    await make_slot_user(multi.context, 3, user=carol, start=True)
    page = await multi.page("/qq")
    assert "data-current-step=" in page and "slot=" not in page and ROW_PATTERN.search(page) is None


async def test_node_mode_explains_the_server_limit(slot_env, make_user, raise_limit) -> None:
    """节点模式：默认就能接 3 个，不看托管开关，并写明整台服务器的上限。"""
    env = slot_env(1)
    context = await env.open_context(is_hosted_open=False, settings_overrides={"node_mode": True})
    owner = await make_user(username="node_owner", role=Role.OWNER)
    transport = httpx.ASGITransport(app=create_app(context))
    async with httpx.AsyncClient(transport=transport, base_url=TEST_BASE_URL) as client:
        await login_as(client, owner)
        page = (await client.get("/qq")).text
    assert len(ROW_PATTERN.findall(page)) == LIMIT and 'action="/qq/slot/request"' in page
    assert "暂不提供 QQ 托管" not in page
