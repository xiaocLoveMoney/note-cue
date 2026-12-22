"""端到端：一个账号三个 QQ 各接一个 OneBot 子进程，从开通、采集、去重、看板切换，走到配额、暂停、释放与回收、注销。

槽位由真实的分配流程准备（假 LLBot），所以 OneBot token 是分配时生成的那个；用户与管理员的操作尽量经 HTTP。
"""

import asyncio
import contextlib
import re
from dataclasses import dataclass, field

import httpx
import pytest
from sqlalchemy import func, select

from note_cue.api import qq_routes
from note_cue.api.app import create_app
from note_cue.api.security import CooldownLimiter
from note_cue.app_context import AppContext
from note_cue.consts.auth_consts import Role
from note_cue.consts.item_consts import ItemStatus
from note_cue.consts.slot_consts import MAX_ACCOUNT_SLOTS, SlotRequestOutcome, SlotState
from note_cue.dao import qq_slot_dao, raw_message_dao, user_qq_dao
from note_cue.model.orm import AppUser, NoticeItem, QqSlot, RawMessage, RawMessageQq, UserQq
from note_cue.scheduler import for_each_active_user
from tests.conftest import CLASS_GROUP, NOTICE_GROUP, TEST_BASE_URL
from tests.fakes import DEFAULT_JUDGEMENT, RuleCompleter, TestUser, login_as
from tests.onebot_process import AllowPort, MockProcess, free_loopback_port, mock_process
from tests.pipeline_support import seed_groups
from tests.test_tenant_runtime import wait_until

SELF_IDS = {1: 800000101, 2: 800000102, 3: 800000103}
GROUPS = {1: (CLASS_GROUP,), 2: (CLASS_GROUP, NOTICE_GROUP), 3: (NOTICE_GROUP,)}
"""位置 → 所在的群：班级群有 QQ 1、2，通知群有 QQ 2、3。"""
MEMBERS = {CLASS_GROUP: (1, 2), NOTICE_GROUP: (2, 3)}
CONTEST, GRADES, MEETING, EXAM = "竞赛报名", "补交成绩单", "班会", "期末考试"
RULES = {"程序设计竞赛": CONTEST, "奖学金": GRADES, "班会": MEETING, "期末考试": EXAM}
TITLES_BY_QQ = {
    1: {CONTEST, GRADES, MEETING},
    2: {CONTEST, GRADES, MEETING, EXAM},
    3: {MEETING},
}
"""单独看某个 QQ 时的事务。期末考试来自公告：QQ 2 上线时就取到了，QQ 3 那时还没接入，按「后来才进群」不补。"""
STORED_MESSAGES = 12
"""入库条数：样例 12 条，忽略群的 1 条不入库，加 1 条公告。"""
ONLINE_WAIT_SECONDS = 30
POLL_SECONDS = 0.05
OK, SEE_OTHER, NOT_FOUND = 200, 303, 404
TITLE_PATTERN = re.compile(r'class="row-title"[^>]*>([^<]+)</a>')
UNPAGED_LIST = "/items"


@dataclass(slots=True)
class Site:
    """一个站点：三个槽位、一个普通用户 alice 与一个 owner，都已登录；接入端随槽位开通逐个启动。"""

    context: AppContext
    alice: TestUser
    client: httpx.AsyncClient
    csrf: str
    owner_client: httpx.AsyncClient
    owner_csrf: str
    ports: dict[int, int]
    mocks: dict[int, MockProcess] = field(default_factory=dict)

    async def slots(self) -> dict[int, QqSlot]:
        """alice 的槽位，按位置。"""
        async with self.context.session_factory() as session:
            return {slot.ordinal: slot for slot in await qq_slot_dao.list_by_user(session, self.alice.id)}

    async def messages(self) -> list[RawMessage]:
        async with self.context.session_factory() as session:
            return list(await session.scalars(select(RawMessage).where(RawMessage.user_id == self.alice.id)))

    async def count(self, model: type) -> int:
        async with self.context.session_factory() as session:
            return await session.scalar(select(func.count()).select_from(model))

    async def post(self, path: str, **data: object) -> httpx.Response:
        response = await self.client.post(path, data={"csrf_token": self.csrf, **data})
        assert response.status_code == SEE_OTHER, (path, response.status_code)
        return response

    async def set_slot_limit(self, limit: int) -> None:
        """owner 在用户详情页改 alice 能接几个 QQ。"""
        form = {"csrf_token": self.owner_csrf, "group_limit": "", "retention_days": "", "slot_limit": str(limit)}
        response = await self.owner_client.post(f"/admin/users/{self.alice.id}/quota", data=form)
        assert response.status_code == SEE_OTHER and "invalid" not in response.headers["location"]

    async def titles(self, *seqs: int) -> set[str]:
        """看板「全部事务」里的标题；``seqs`` 是选中的 QQ，空为全部。"""
        response = await self.client.get(UNPAGED_LIST, params={"qq": list(seqs)})
        assert response.status_code == OK
        found = TITLE_PATTERN.findall(response.text)
        assert len(found) == len(set(found)), "多来源的事务不能重复出现"
        return set(found)

    async def wait_online(self, count: int) -> None:
        tenants = self.context.tenants
        async with asyncio.timeout(ONLINE_WAIT_SECONDS):
            while tenants.presence(self.alice.id).online != count:
                await asyncio.sleep(POLL_SECONDS)

    async def wait_stored(self) -> None:
        async with asyncio.timeout(ONLINE_WAIT_SECONDS):
            while len(await self.messages()) < STORED_MESSAGES:
                await asyncio.sleep(POLL_SECONDS)


@pytest.fixture
async def site(
    slot_env, make_user, owner_user, allow_loopback_port: AllowPort, groups_config, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(qq_routes, "slot_request_limiter", CooldownLimiter(0))
    ports = {slot_id: free_loopback_port() for slot_id in SELF_IDS}
    for port in ports.values():
        allow_loopback_port(port)
    env = slot_env(
        MAX_ACCOUNT_SLOTS,
        has_egress=False,
        onebot_ws_urls={slot_id: f"ws://127.0.0.1:{port}" for slot_id, port in ports.items()},
    )
    rules = {keyword: {**DEFAULT_JUDGEMENT, "title": title} for keyword, title in RULES.items()}
    context = await env.open_context(
        completer=RuleCompleter(rules), settings_overrides={"aggregate_window_seconds": 0}, is_hosted_open=True
    )
    alice = await make_user(username="alice", role=Role.USER)
    await seed_groups(context.session_factory, alice.id, groups_config)
    app = create_app(context)
    transport = httpx.ASGITransport(app=app)
    async with (
        httpx.AsyncClient(transport=transport, base_url=TEST_BASE_URL) as client,
        httpx.AsyncClient(transport=transport, base_url=TEST_BASE_URL) as owner_client,
    ):
        csrf, owner_csrf = await login_as(client, alice), await login_as(owner_client, owner_user)
        yield Site(context, alice, client, csrf, owner_client, owner_csrf, ports)


@contextlib.asynccontextmanager
async def _gateway(site: Site, ordinal: int, allow_port: AllowPort):
    """给一个位置启动它的接入端，用分配时生成的 OneBot token。"""
    slot = (await site.slots())[ordinal]
    token = site.context.secret_box.decrypt(slot.onebot_token_cipher)
    groups = [part for group_id in GROUPS[ordinal] for part in ("--group", str(group_id))]
    args = ("--self-id", str(SELF_IDS[ordinal]), "--mention-id", str(SELF_IDS[2]), *groups)
    async with mock_process(allow_port, *args, port=site.ports[slot.id], token=token) as mock:
        site.mocks[ordinal] = mock
        yield


async def _open_three(site: Site, stack: contextlib.AsyncExitStack, allow_port: AllowPort) -> None:
    """配额 1 → 3，逐个开通并接上接入端；每开一个就等它上线，档案编号因此与位置相同。"""
    await site.post("/qq/slot/request")
    await site.context.slots.wait_idle()
    # 托管默认每人 1 个：第二次申请不排队
    await site.post("/qq/slot/request")
    assert set(await site.slots()) == {1}
    assert (await site.context.slots.views_for_user(site.alice.id)).queue_position is None

    await site.set_slot_limit(MAX_ACCOUNT_SLOTS)
    for ordinal in SELF_IDS:
        if ordinal > 1:
            await site.post("/qq/slot/request")
            await site.context.slots.wait_idle()
        assert set(await site.slots()) == set(range(1, ordinal + 1))
        await stack.enter_async_context(_gateway(site, ordinal, allow_port))
        await site.wait_online(ordinal)
    assert await site.context.slots.request_slot(site.alice.id) == SlotRequestOutcome.ALREADY_HAS_SLOT


async def test_three_qqs_from_request_to_account_deletion(site: Site, allow_loopback_port: AllowPort) -> None:
    context, alice = site.context, site.alice
    async with contextlib.AsyncExitStack() as stack:
        await _open_three(site, stack, allow_loopback_port)

        # ---- 采集与去重：同一条只存一行，来源是在这个群里的每个 QQ
        await site.wait_stored()
        rows = await site.messages()
        assert len(rows) == STORED_MESSAGES
        async with context.session_factory() as session:
            accounts = await user_qq_dao.list_accounts(session, alice.id)
            sources = await raw_message_dao.map_sources(session, alice.id, [row.id for row in rows])
        assert {account.seq: account.self_id for account in accounts} == SELF_IDS
        # 先接上的 QQ 在别的 QQ 进群之前就收到了：补来源靠各自的回放，所以等它们都补齐
        async with asyncio.timeout(ONLINE_WAIT_SECONDS):
            while any(sources[row.id] != MEMBERS[row.group_id] for row in rows if not row.is_announcement):
                await asyncio.sleep(POLL_SECONDS)
                async with context.session_factory() as session:
                    sources = await raw_message_dao.map_sources(session, alice.id, [row.id for row in rows])
        # @ 的是 QQ 2，先收到的是 QQ 1，仍算「@我」；QQ 2 登录之前就到了的，由它的回放补记
        assert any(row.is_at_me and row.group_id == CLASS_GROUP for row in await site.messages())

        # ---- 看板切换
        await for_each_active_user(context, context.pipeline.run_once)()
        assert await site.titles() == set(RULES.values())
        for seq, expected in TITLES_BY_QQ.items():
            assert await site.titles(seq) == expected, seq
        assert await site.titles(1, 3) == TITLES_BY_QQ[1]
        assert (await site.client.get(UNPAGED_LIST, params={"qq": 4})).status_code == NOT_FOUND
        today = (await site.client.get("/today")).text
        assert "3/3 个 QQ 在线" in today and all(str(self_id) not in today for self_id in SELF_IDS.values())

        # ---- 在单独视图里全选忽略：看不见的事务不动
        await site.post("/items/bulk", verdict="irrelevant", scope="items", select_all="true", return_qq="3")
        async with context.session_factory() as session:
            ignored = await session.scalars(select(NoticeItem.title).where(NoticeItem.status == ItemStatus.IGNORED))
            assert set(ignored) == TITLES_BY_QQ[3]

        # ---- 调低配额：已有的都留着，只是不能再开
        await site.set_slot_limit(2)
        assert set(await site.slots()) == {1, 2, 3} and context.tenants.presence(alice.id).online == 3

        # ---- 暂停第 2 个：另外两个照常在线，历史照常能看；恢复后自动连回，不重复入库
        second = (await site.slots())[2]
        await context.slots.suspend(second.id)
        assert context.tenants.presence(alice.id).online == 2 and context.tenants.get(second.id) is None
        assert TITLES_BY_QQ[2] - TITLES_BY_QQ[3] <= await site.titles(2)
        await site.post("/qq/slot/resume?slot=2")
        await site.wait_online(3)
        assert len(await site.messages()) == STORED_MESSAGES

        # ---- 释放第 3 个：槽位清干净、回到空闲，历史留着并标为已停用；配额 2 时不能再开第三个
        third = (await site.slots())[3]
        await site.post("/qq/slot/release?slot=3", confirm="on")
        await context.slots.wait_idle()
        assert set(await site.slots()) == {1, 2} and context.tenants.presence(alice.id).online == 2
        async with context.session_factory() as session:
            freed = await qq_slot_dao.get_slot(session, third.id)
        assert (freed.state, freed.user_id, freed.ordinal, freed.user_qq_id) == (SlotState.FREE, None, None, None)
        assert freed.onebot_token_cipher is None
        retired = {account.seq: account.is_retired for account in await context.user_qqs.list_accounts(alice.id)}
        assert retired == {1: False, 2: False, 3: True}
        assert "已停用" in (await site.client.get(UNPAGED_LIST)).text
        assert (await site.client.get(UNPAGED_LIST, params={"qq": 3})).status_code == OK
        assert await context.slots.request_slot(alice.id) == SlotRequestOutcome.ALREADY_HAS_SLOT

        # ---- 注销：剩下的全部回收，账号的数据一条不留
        await site.post("/account/delete", current_password=alice.password)
        await context.slots.wait_idle()
        assert context.tenants.for_user(alice.id) == () and await site.slots() == {}
        async with context.session_factory() as session:
            states = {slot.id: slot.state for slot in await qq_slot_dao.list_slots(session) if slot.id in SELF_IDS}
            assert states == dict.fromkeys(SELF_IDS, SlotState.FREE)
            assert await session.get(AppUser, alice.id) is None
        for model in (RawMessage, RawMessageQq, UserQq, NoticeItem):
            assert await site.count(model) == 0, model.__name__


async def test_one_gateway_down_does_not_stop_the_others(site: Site, allow_loopback_port: AllowPort) -> None:
    """三个都在线时杀掉一个：另外两个照常；它回来后自动连上。"""
    async with contextlib.AsyncExitStack() as stack:
        await _open_three(site, stack, allow_loopback_port)
        await site.mocks[2].kill()
        await site.wait_online(2)
        slots = await site.slots()
        assert [site.context.tenants.is_slot_online(slots[ordinal].id) for ordinal in (1, 2, 3)] == [True, False, True]
        async with _gateway(site, 2, allow_loopback_port):
            await site.wait_online(3)
            await wait_until(lambda: site.context.tenants.is_slot_online(slots[2].id))
