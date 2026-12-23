"""看板按 QQ 切换与筛选：归属的边界、筛选一致、批量不误伤、地址参数校验与越权、单 QQ 时页面不变、来源标注。"""

import re
import secrets
from dataclasses import dataclass, field
from html import unescape
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from sqlalchemy import func, select

from note_cue.api.app import create_app
from note_cue.app_context import AppContext
from note_cue.clock import now_millis, to_local
from note_cue.consts.group_consts import GroupTier
from note_cue.consts.item_consts import ItemStatus, Urgency
from note_cue.consts.message_consts import PrefilterResult
from note_cue.consts.notify_consts import NotifyChannel, NotifyKind
from note_cue.consts.qq_consts import MAX_QQ_FILTER_VALUES, MAX_QQ_SEQ
from note_cue.consts.time_consts import MILLIS_PER_DAY, MILLIS_PER_HOUR
from note_cue.consts.web_consts import HomePage, ListScope, ReadingPane
from note_cue.dao import item_dao, qq_slot_dao, qq_stats_dao
from note_cue.dao.item_dao import ALL_QQ, QqFilter
from note_cue.model.orm import (
    Feedback,
    GroupInfo,
    ItemSource,
    NoticeItem,
    QqSlot,
    RawMessage,
    RawMessageQq,
    UserQq,
    UserQqGroup,
)
from note_cue.service.bulk_service import BulkCriteria
from note_cue.service.dashboard_service import GroupFilter
from note_cue.service.notify_service import NotifyService
from note_cue.service.user_settings_service import UiPreferences
from tests.fakes import TestUser, login_as
from tests.test_notify_service import RecordingNotifier

GROUP_A, GROUP_B = 900000001, 900000002
QQ_ONE, QQ_TWO, QQ_THREE = 800000001, 800000002, 800000003
FINGERPRINT_BYTES = 8
OK, SEE_OTHER, NOT_FOUND, UNPROCESSABLE = 200, 303, 404, 422
MISSING_SEQ = 77
BOARD_PATHS = ("/today", "/inbox", "/starred", "/snoozed", "/items", "/archive", "/search?q=x", "/calendar", "/groups")
LIST_START = 'class="mail-list"'
SWITCHER = 'class="qq-switcher"'
FILTER = 'class="qq-filter"'
HREF_PATTERN = re.compile(r'href="([^"]+)"')
CSRF_PATTERN = re.compile(r'name="csrf_token" value="([^"]+)"')
SWITCH_PATTERN = re.compile(r'<a class="qq-(?:option|tab)" href="([^"]+)"( aria-current="true")?')


@dataclass(slots=True)
class Board:
    """一个用户的看板，以及往里写数据的小工具。"""

    context: AppContext
    client: httpx.AsyncClient
    user: TestUser
    qq_ids: dict[int, int] = field(default_factory=dict)

    async def add_qq(self, self_id: int, *, slot_id: int | None, label: str | None = None) -> int:
        """建一个 QQ 档案并（可选）登录在某个槽位上，返回编号。"""
        now, seq = now_millis(), len(self.qq_ids) + 1
        async with self.context.session_factory() as session:
            account = UserQq(
                user_id=self.user.id, seq=seq, self_id=self_id, label=label, gmt_create=now, gmt_modified=now
            )
            session.add(account)
            await session.flush()
            if slot_id is not None:
                (await session.get(QqSlot, slot_id)).user_qq_id = account.id
            self.qq_ids[seq] = account.id
            await session.commit()
        return seq

    async def join(self, group_id: int, *seqs: int, name: str = "") -> None:
        """建群，并让这些 QQ 在群里。"""
        now = now_millis()
        async with self.context.session_factory() as session:
            session.add(
                GroupInfo(
                    user_id=self.user.id,
                    group_id=group_id,
                    name=name,
                    note="",
                    tier=GroupTier.FULL,
                    gmt_create=now,
                    gmt_modified=now,
                )
            )
            for seq in seqs:
                session.add(UserQqGroup(user_qq_id=self.qq_ids[seq], group_id=group_id, gmt_modified=now))
            await session.commit()

    async def add_item(self, title: str, *sources: tuple[int, tuple[int, ...]], **fields) -> int:
        """建一条事务；``sources`` 每项是 (群号, 收到这条消息的 QQ 编号)，第一项是首个来源。"""
        now = now_millis()
        async with self.context.session_factory() as session:
            values = dict(
                user_id=self.user.id,
                title=title,
                category="meeting",
                urgency=Urgency.DIGEST,
                status=ItemStatus.PENDING,
                fingerprint=secrets.token_hex(FINGERPRINT_BYTES),
                group_id=sources[0][0],
                start_at=now + 3 * MILLIS_PER_DAY,
                source_text=title,
                gmt_create=now,
                gmt_modified=now,
            )
            item = NoticeItem(**{**values, **fields})
            session.add(item)
            await session.flush()
            for offset, (group_id, seqs) in enumerate(sources):
                message = RawMessage(
                    user_id=self.user.id,
                    group_id=group_id,
                    message_id=secrets.token_hex(FINGERPRINT_BYTES),
                    message_seq=offset + 1,
                    sender_id=800000099,
                    sender_name="班长",
                    sent_at=now + offset,
                    segments=[],
                    plain_text=title,
                    prefilter_result=PrefilterResult.DIRECT,
                    is_processed=True,
                    gmt_create=now,
                    gmt_modified=now,
                )
                session.add(message)
                await session.flush()
                session.add(ItemSource(item_id=item.id, raw_message_id=message.id, gmt_create=now))
                session.add_all(RawMessageQq(raw_message_id=message.id, user_qq_id=self.qq_ids[seq]) for seq in seqs)
            await session.commit()
            return item.id

    async def titles(self, path: str) -> list[str]:
        """列表页上依次列出的事务标题。"""
        response = await self.client.get(path)
        assert response.status_code == OK, response.text
        return re.findall(r'class="mail-title"[^>]*>([^<]+)</span>', response.text)

    async def html(self, path: str) -> str:
        response = await self.client.get(path)
        assert response.status_code == OK, path
        return unescape(response.text)

    async def status(self, item_id: int) -> str:
        async with self.context.session_factory() as session:
            return await session.scalar(select(NoticeItem.status).where(NoticeItem.id == item_id))

    async def post(self, path: str, **data) -> httpx.Response:
        csrf = CSRF_PATTERN.search((await self.client.get("/today")).text).group(1)
        return await self.client.post(path, data={"csrf_token": csrf, **data})

    def filter(self, *seqs: int) -> QqFilter:
        return QqFilter(tuple(self.qq_ids[seq] for seq in seqs))


@pytest.fixture
async def open_board(slot_env, make_slot_user):
    """``board = await open_board(slot_count=2)``：同一个应用里可以开几个用户的看板，各占互不相同的槽位。"""
    context = await slot_env(5).open_context()
    app = create_app(context)
    clients: list[httpx.AsyncClient] = []
    next_slot = iter(range(1, 6))

    async def _open(slot_count: int) -> tuple[Board, list[int]]:
        slot_ids = [next(next_slot) for _ in range(slot_count)]
        user = await make_slot_user(context, slot_ids[0])
        for slot_id in slot_ids[1:]:
            await make_slot_user(context, slot_id, user=user)
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver")
        clients.append(client)
        await login_as(client, user)
        return Board(context, client, user), slot_ids

    yield _open
    for client in clients:
        await client.aclose()


@pytest.fixture
async def board(open_board) -> Board:
    """两个在用的 QQ：甲群只有 QQ 1，乙群两个都在。"""
    board, (first, second) = await open_board(2)
    await board.add_qq(QQ_ONE, slot_id=first)
    await board.add_qq(QQ_TWO, slot_id=second, label="社团号")
    await board.join(GROUP_A, 1, name="甲群")
    await board.join(GROUP_B, 1, 2, name="乙群")
    return board


def _query(response: httpx.Response) -> dict[str, list[str]]:
    assert response.status_code == SEE_OTHER, response.text
    return parse_qs(urlsplit(response.headers["location"]).query)


# ---------------------------------------------------------------- 归属的边界（契约「归属的边界」逐行）


async def test_item_seen_by_one_qq_only_shows_there(board: Board) -> None:
    await board.add_item("只在一号", (GROUP_A, (1,)))
    assert await board.titles("/items") == ["只在一号"] == await board.titles("/items?qq=1")
    assert await board.titles("/items?qq=2") == []
    html = await board.html("/items")
    assert '<span class="qq-tag" title="*0001">QQ 1</span>' in html
    assert ">社团号</span></span>" not in html.split(LIST_START)[1]


async def test_same_message_from_two_qqs_is_one_item_everywhere(board: Board) -> None:
    item_id = await board.add_item("两个都收到", (GROUP_B, (1, 2)))
    for query in ("", "?qq=1", "?qq=2", "?qq=1&qq=2"):
        assert await board.titles(f"/items{query}") == ["两个都收到"]
        assert f"/items/{item_id}?" in await board.html(f"/items{query}")
    merged = (await board.html("/items")).split(LIST_START)[1]
    assert re.search(r"QQ 1</span><span class=\"qq-tag\" title=\"\*0002\">社团号</span>", merged)
    # 多来源不重复计数：总数、导航计数、切换器都按一条算
    async with board.context.session_factory() as session:
        for qq in (ALL_QQ, board.filter(1), board.filter(2), board.filter(1, 2)):
            assert await item_dao.count_active(session, board.user.id, qq=qq) == 1
            assert await qq_stats_dao.count_messages_from(session, board.user.id, qq) == 1
    counts = await board.context.dashboard.count_items_by_qq(board.user.id)
    assert counts.pending == {1: 1, 2: 1}


async def test_items_merged_across_groups_show_the_group_each_qq_saw(board: Board) -> None:
    item_id = await board.add_item("同文通知", (GROUP_A, (1,)), (GROUP_B, (2,)))
    for path in ("/items", "/today", "/inbox"):
        one = (await board.html(f"{path}?qq=1")).split(LIST_START)[1]
        two = (await board.html(f"{path}?qq=2")).split(LIST_START)[1]
        assert ">甲群</span>" in one and "乙群" not in one
        assert ">乙群</span>" in two and "甲群" not in two
        # 单独视图不重复标自己，只说明还来自谁
        assert re.search(r"也来自 <span[^>]*>社团号</span>", one) and re.search(r"也来自 <span[^>]*>QQ 1</span>", two)
    detail = await board.html(f"/items/{item_id}?qq=2")
    assert re.search(r"<dt>来源群</dt><dd>乙群", detail)
    assert re.search(r"<dt>来源群</dt><dd>甲群", await board.html(f"/items/{item_id}"))


async def test_feedback_in_one_view_is_visible_in_the_other(board: Board) -> None:
    kept = await board.add_item("确认我", (GROUP_B, (1, 2)))
    dropped = await board.add_item("忽略我", (GROUP_B, (1, 2)))
    for item_id, verdict in ((kept, "relevant"), (dropped, "irrelevant")):
        response = await board.post(f"/items/{item_id}/feedback", verdict=verdict, return_to="inbox", return_qq="1")
        assert _query(response) == {"qq": ["1"]}
    assert await board.titles("/items?qq=2&status=confirmed") == ["确认我"]
    assert await board.titles("/archive?qq=2") == ["忽略我"]


async def test_offline_or_left_or_late_qq_keeps_its_recorded_items(board: Board) -> None:
    """掉线、退群、后来才进群都不改变已记下的来源：有来源的留着，没有的不补。"""
    await board.add_item("退群前", (GROUP_B, (1, 2)))
    await board.add_item("进群前", (GROUP_B, (1,)))
    async with board.context.session_factory() as session:
        (await session.get(UserQqGroup, (board.qq_ids[2], GROUP_B))).is_joined = False
        await session.commit()
    assert await board.titles("/items?qq=2") == ["退群前"]
    assert sorted(await board.titles("/items?qq=1")) == ["进群前", "退群前"]
    # 群分级页按现在在不在群里筛
    listing = await board.context.dashboard.list_group_page(board.user.id, GroupFilter(qq_seqs=(2,)))
    assert listing.rows == [] and len(listing.all_rows) == 2


async def test_retired_qq_stays_viewable_only_while_it_has_items(board: Board) -> None:
    await board.add_qq(QQ_THREE, slot_id=None, label="旧号")
    assert "旧号" not in await board.html("/items")
    await board.join(900000003, 3, name="丙群")
    await board.add_item("历史事务", (900000003, (3,)))
    html = await board.html("/items")
    assert "已停用</span>" in html and "旧号" in html
    assert await board.titles("/items?qq=3") == ["历史事务"]


# ---------------------------------------------------------------- 筛选在同一页处处一致


async def test_counts_paging_and_redirects_follow_the_selection(board: Board) -> None:
    for index in range(3):
        await board.add_item(f"一号{index}", (GROUP_A, (1,)))
    await board.add_item("二号", (GROUP_B, (2,)))
    page = await board.html("/items?qq=1&page_size=2&sort=start")
    assert "1–2 / 共 3<" in page
    pager = next(href for href in HREF_PATTERN.findall(page) if "page=2" in href)
    assert parse_qs(urlsplit(pager).query) == {"qq": ["1"], "page_size": ["2"], "sort": ["start"], "page": ["2"]}
    # 页码越界的重定向、多个取值都不丢
    response = await board.client.get("/items", params={"qq": [1, 2], "page": 9, "page_size": 2})
    assert _query(response)["qq"] == ["1", "2"] and _query(response)["page"] == ["2"]
    both = await board.html("/items?qq=1&qq=2&page_size=2")
    assert "qq=1&qq=2" in next(href for href in HREF_PATTERN.findall(both) if "page=2" in href)

    nav = await board.context.dashboard.nav_counts(board.user.id, board.filter(2))
    assert nav.inbox == 1
    inbox = await board.html("/inbox?qq=2")
    assert re.search(r'href="/inbox\?qq=2"[^>]*aria-current="page".*?nav-count numeric">1<', inbox)
    stats = await board.context.dashboard.stats(board.user.id, board.filter(2))
    assert stats.message_count == 1 and "已收消息 1 " in await board.html("/panel?qq=2")


async def test_every_board_link_keeps_the_selection(board: Board) -> None:
    item_id = await board.add_item("带日期", (GROUP_B, (1, 2)), start_at=now_millis() + MILLIS_PER_HOUR)
    for pane in ReadingPane:
        await board.context.user_settings.update_ui_preferences(
            board.user.id, UiPreferences(pane, HomePage.TODAY, False)
        )
        for path in (*BOARD_PATHS, f"/items/{item_id}?from=inbox"):
            html = await board.html(path + ("&" if "?" in path else "?") + "qq=2")
            switchers = (
                r'<details class="qq-switcher".*?</details>|<nav class="qq-tabs".*?</nav>'
                r"|<a [^>]*>(?:清除筛选|在全部 QQ 里找)"
            )
            body = re.sub(switchers, "", html, flags=re.S)
            links = [urlsplit(href) for href in HREF_PATTERN.findall(body)]
            board_links = [
                link
                for link in links
                if re.fullmatch(
                    r"/(today|inbox|starred|snoozed|items(/(\d+|new))?|archive|search|calendar|groups|panel)", link.path
                )
            ]
            assert board_links
            # 「清除筛选」「在全部 QQ 里找」之外，看板内的链接都带着当前选择
            assert [link.geturl() for link in board_links if parse_qs(link.query).get("qq") != ["2"]] == [], path


@pytest.mark.parametrize("scope", ["today", "inbox", "items", "archive"])
async def test_select_all_matching_never_touches_other_qqs(board: Board, scope: str) -> None:
    status = ItemStatus.IGNORED if scope == "archive" else ItemStatus.PENDING
    mine = await board.add_item("二号的", (GROUP_B, (2,)), status=status)
    shared = await board.add_item("共有的", (GROUP_B, (1, 2)), status=status)
    hidden = await board.add_item("一号的", (GROUP_A, (1,)), status=status)
    if scope in ("today", "inbox"):
        past = now_millis() - MILLIS_PER_HOUR
        hidden_overdue = await board.add_item("一号逾期", (GROUP_A, (1,)), status=ItemStatus.EXPIRED, start_at=past)
    verdict, target = ("relevant", "confirmed") if scope == "archive" else ("irrelevant", "ignored")
    response = await board.post("/items/bulk", action=verdict, scope=scope, select_all="true", return_qq="2")
    query = _query(response)
    assert query["qq"] == ["2"]
    assert [await board.status(item_id) for item_id in (mine, shared, hidden)] == [target, target, status]
    if scope in ("today", "inbox"):
        assert await board.status(hidden_overdue) == ItemStatus.EXPIRED
    summary = await board.context.bulk.batch_summary(board.user.id, int(query["bulk"][0]))
    assert (summary.changed_count, summary.remaining_count) == (2, 0)
    # 撤销后也回到同一个视图
    undone = await board.post("/items/bulk/undo", batch_id=query["bulk"][0], scope=scope, return_qq="2")
    assert _query(undone)["qq"] == ["2"]
    assert await board.status(shared) == status


async def test_bulk_total_matches_the_page_total(board: Board, monkeypatch) -> None:
    monkeypatch.setattr("note_cue.service.bulk_service.MAX_BULK_ITEMS", 1)
    for index in range(3):
        await board.add_item(f"共有{index}", (GROUP_B, (1, 2)))
    await board.add_item("一号的", (GROUP_A, (1,)))
    criteria = BulkCriteria(ListScope.INBOX, qq=board.filter(2))
    summary = await board.context.bulk.apply_to_matching(board.user.id, "irrelevant", criteria)
    assert (summary.changed_count, summary.remaining_count) == (1, 2)


async def test_forms_on_the_page_carry_the_selection(board: Board) -> None:
    item_id = await board.add_item("表单", (GROUP_B, (1, 2)))
    for path in ("/inbox", "/items", "/search?q=表单", f"/items/{item_id}", "/calendar"):
        html = await board.html(path + ("&" if "?" in path else "?") + "qq=1&qq=2")
        feedback_forms = re.findall(r'<form method="post" action="/items(?:/[^"]*)?".*?</form>', html, flags=re.S)
        assert feedback_forms, path
        for form in feedback_forms:
            assert re.findall(r'name="return_qq" value="(\d+)"', form) == ["1", "2"], path
        search = re.search(r'<form class="searchbar".*?</form>', html, flags=re.S).group()
        assert re.findall(r'name="qq" value="(\d+)"', search) == ["1", "2"]
    # 详情页提交后留在详情页，仍带着选择
    response = await board.post(f"/items/{item_id}/feedback", verdict="relevant", return_qq=["1", "2"])
    assert response.headers["location"] == f"/items/{item_id}?qq=1&qq=2"
    day = to_local(now_millis(), board.context.settings.tz).date().isoformat()
    response = await board.post(
        f"/items/{item_id}/feedback", verdict="relevant", return_to="calendar", return_date=day, return_qq="2"
    )
    assert _query(response) == {"qq": ["2"], "date": [day]}


async def test_calendar_follows_the_selection_but_feed_and_digest_do_not(board: Board) -> None:
    soon = now_millis() + MILLIS_PER_HOUR
    await board.add_item("一号日程", (GROUP_A, (1,)), start_at=soon, is_relevant=True, status=ItemStatus.CONFIRMED)
    await board.add_item("二号日程", (GROUP_B, (2,)), start_at=soon, is_relevant=True, status=ItemStatus.CONFIRMED)
    html = await board.html("/calendar?view=agenda&qq=2")
    assert "二号日程" in html and "一号日程" not in html
    feed = (await board.context.calendar.build_ics(board.user.id)).decode()
    assert "一号日程" in feed and "二号日程" in feed


async def test_groups_page_filters_but_tier_is_shared(board: Board) -> None:
    html = await board.html("/groups?qq=2")
    assert "乙群" in html and "甲群" not in html
    assert '也在 <span class="qq-tag" title="*0001">QQ 1</span>' in html
    preview = await board.post("/groups/bulk/preview", target_tier="ignore", qq="2")
    assert '全部 <span class="numeric">1</span> 个群' in preview.text and "社团号 所在的群" in preview.text
    response = await board.post("/groups/bulk/filtered", target_tier="ignore", qq="2")
    assert _query(response)["qq"] == ["2"]
    async with board.context.session_factory() as session:
        tiers = dict((await session.execute(select(GroupInfo.group_id, GroupInfo.tier))).all())
    assert tiers == {GROUP_A: GroupTier.FULL, GROUP_B: GroupTier.IGNORE}
    single = await board.post(f"/groups/{GROUP_B}/tier", tier="full", qq=["1", "2"])
    assert single.headers["location"] == "/groups?qq=1&qq=2"


# ---------------------------------------------------------------- 切换器


async def test_switcher_keeps_other_filters_and_drops_page_state(board: Board) -> None:
    await board.add_item("一条", (GROUP_B, (1, 2)))
    html = await board.html("/items?status=pending&sort=start&page=1&item=5&select=all&bulk=3&qq=2")
    options = SWITCH_PATTERN.findall(html)
    assert [(href, bool(current)) for href, current in options] == [
        ("/items?status=pending&sort=start", False),
        ("/items?status=pending&sort=start&qq=1", False),
        ("/items?status=pending&sort=start&qq=2", True),
    ]
    # 列表页用内容上方的标签切换，侧栏不再重复放切换器；只有两个 QQ 时全选就是「全部」，不给多选
    assert SWITCHER not in html and FILTER not in html
    everything = await board.html("/items")
    assert SWITCH_PATTERN.findall(everything)[0] == ("/items", ' aria-current="true"')
    await board.add_qq(QQ_THREE, slot_id=None, label="第三个号")
    await board.join(900000003, 3, name="丙群")
    await board.add_item("三号的", (900000003, (3,)))
    assert FILTER in await board.html("/items") and FILTER in await board.html("/items?qq=3")
    partial = await board.html("/items?qq=1&qq=2")
    assert (
        partial.count(" data-picked") == 2
        and '<a class="pk-btn" data-variant="ghost" data-size="sm" href="/items">清除' in partial
    )
    assert not any(current for _, current in SWITCH_PATTERN.findall(partial))
    assert len(re.findall(r'name="qq" value="\d" checked', partial)) == 2


async def test_switching_on_other_pages_goes_to_a_board_page(board: Board) -> None:
    item_id = await board.add_item("一条", (GROUP_A, (1,)))
    assert SWITCH_PATTERN.findall(await board.html("/account"))[1][0] == "/today?qq=1"
    detail = await board.html(f"/items/{item_id}?from=inbox&qq=1")
    assert [href for href, _ in SWITCH_PATTERN.findall(detail)] == ["/inbox", "/inbox?qq=1", "/inbox?qq=2"]
    assert '<a class="back-link detail-back" href="/inbox?qq=1">' in detail
    preview = await board.post("/groups/bulk/preview", target_tier="ignore")
    assert [href for href, _ in SWITCH_PATTERN.findall(preview.text)][1] == "/groups?qq=1"


async def test_numbers_are_masked_everywhere(board: Board) -> None:
    item_id = await board.add_item("一条", (GROUP_B, (1, 2)))
    for path in (*BOARD_PATHS, f"/items/{item_id}"):
        html = await board.html(path)
        assert "*0001" in html and "*0002" in html
        for number in (QQ_ONE, QQ_TWO):
            assert str(number) not in html


async def test_label_is_escaped(board: Board) -> None:
    await board.context.user_qqs.rename(board.user.id, 1, "<b>主号</b>")
    await board.add_item("一条", (GROUP_A, (1,)))
    text = (await board.client.get("/items")).text
    assert "<b>主号" not in text and "&lt;b&gt;主号" in text


async def test_sidebar_shows_how_many_are_online(board: Board, monkeypatch) -> None:
    async with board.context.session_factory() as session:
        slots = await qq_slot_dao.list_by_user(session, board.user.id)
    online = {slots[0].id}
    monkeypatch.setattr(type(board.context.tenants), "is_slot_online", lambda _self, slot_id: slot_id in online)
    html = await board.html("/today")
    assert 'data-state="partial"></span>1/2 个 QQ 在线' in html
    online.add(slots[1].id)
    assert 'data-state="on"></span>2/2 个 QQ 在线' in await board.html("/today")


# ---------------------------------------------------------------- 只有一个 QQ


@pytest.mark.parametrize("pane", list(ReadingPane))
async def test_single_qq_page_has_nothing_new(open_board, pane: ReadingPane) -> None:
    board, (slot_id,) = await open_board(1)
    await board.context.user_settings.update_ui_preferences(board.user.id, UiPreferences(pane, HomePage.TODAY, False))
    await board.add_qq(QQ_ONE, slot_id=slot_id)
    await board.join(GROUP_A, 1, name="甲群")
    item_id = await board.add_item("唯一", (GROUP_A, (1,)))
    for path in (*BOARD_PATHS, f"/items/{item_id}", "/account"):
        html = await board.html(path)
        assert "qq-" not in re.sub(r"/static/(js|css)/qq-(device|wizard|slot)\S*", "", html), path
        assert "qq=" not in html and 'name="return_qq"' not in html and "个 QQ 在线" not in html
        assert "QQ 未连接" in html


async def test_user_without_any_qq_can_open_every_page(open_board) -> None:
    board, _ = await open_board(1)
    for path in BOARD_PATHS:
        assert SWITCHER not in await board.html(path)


# ---------------------------------------------------------------- 参数校验与越权


@pytest.mark.parametrize("path", BOARD_PATHS)
async def test_invalid_values_are_422_and_unknown_ones_404(board: Board, path: str) -> None:
    join = "&" if "?" in path else "?"
    too_many = "&".join(["qq=1"] * (MAX_QQ_FILTER_VALUES + 1))
    for query in ("qq=abc", "qq=0", "qq=-1", f"qq={MAX_QQ_SEQ + 1}", "qq=1%20or%201", "qq=", too_many):
        assert (await board.client.get(f"{path}{join}{query}")).status_code == UNPROCESSABLE, query
    # 有一个找不到就整体 404，不悄悄忽略
    for query in (f"qq={MISSING_SEQ}", f"qq=1&qq={MISSING_SEQ}"):
        response = await board.client.get(f"{path}{join}{query}")
        assert response.status_code == NOT_FOUND and "QQ 不存在" in response.text
    assert (await board.client.get(f"{path}{join}qq=1&qq=1")).status_code == OK


async def test_other_users_qq_is_404_on_every_route_and_changes_nothing(board: Board, open_board) -> None:
    """对方多出来的编号（3）在自己这里不存在：读写都得到同样的 404。"""
    other, slot_ids = await open_board(3)
    for self_id, slot_id in zip((QQ_ONE, QQ_TWO, QQ_THREE), slot_ids, strict=True):
        await other.add_qq(self_id, slot_id=slot_id)
    await other.join(GROUP_A, 3, name="对方的群")
    theirs = await other.add_item("对方的事务", (GROUP_A, (3,)))
    mine = await board.add_item("我的事务", (GROUP_A, (1,)))

    for path in (*BOARD_PATHS, f"/items/{mine}"):
        response = await board.client.get(path + ("&" if "?" in path else "?") + "qq=3")
        assert response.status_code == NOT_FOUND and "对方的" not in response.text
        missing = await board.client.get(path + ("&" if "?" in path else "?") + f"qq={MISSING_SEQ}")
        assert missing.status_code == NOT_FOUND
    # 编号相同的只会落到自己的 QQ 上
    assert await board.titles("/items?qq=1") == ["我的事务"]

    posts = {
        f"/items/{mine}/feedback": {"verdict": "irrelevant", "return_to": "items", "return_qq": "3"},
        "/items/bulk": {"action": "irrelevant", "scope": "items", "select_all": "true", "return_qq": "3"},
        "/items/bulk/undo": {"batch_id": "1", "scope": "items", "return_qq": "3"},
        f"/groups/{GROUP_A}/tier": {"tier": "ignore", "qq": "3"},
        "/groups/bulk": {"group_ids": str(GROUP_A), "target_tier": "ignore", "qq": "3"},
        "/groups/bulk/preview": {"target_tier": "ignore", "qq": "3"},
        "/groups/bulk/filtered": {"target_tier": "ignore", "qq": "3"},
    }
    for path, data in posts.items():
        assert (await board.post(path, **data)).status_code == NOT_FOUND, path
        key = "return_qq" if "return_qq" in data else "qq"
        assert (await board.post(path, **{**data, key: "x"})).status_code == UNPROCESSABLE, path
    assert [await board.status(item_id) for item_id in (mine, theirs)] == [ItemStatus.PENDING] * 2
    async with board.context.session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(Feedback)) == 0
        assert set(await session.scalars(select(GroupInfo.tier))) == {GroupTier.FULL}


async def test_leaked_internal_ids_still_return_nothing(board: Board, open_board) -> None:
    """就算误把别人的内部 id 传进查询，也只查自己的数据。"""
    other, (slot_id,) = await open_board(1)
    await other.add_qq(QQ_ONE, slot_id=slot_id)
    await other.add_item("对方的事务", (GROUP_A, (1,)))
    async with board.context.session_factory() as session:
        assert await item_dao.count_active(session, board.user.id, qq=other.filter(1)) == 0
        assert await qq_stats_dao.count_messages_from(session, board.user.id, other.filter(1)) == 0


# ---------------------------------------------------------------- 推送标来源


async def test_push_and_digest_cover_all_qqs_and_name_the_source(board: Board) -> None:
    bark, mail = RecordingNotifier(), RecordingNotifier(channel=NotifyChannel.EMAIL)
    service = NotifyService(board.context.session_factory, [bark, mail], board.context.settings.tz)
    soon = now_millis() + MILLIS_PER_HOUR
    shared = await board.add_item("共有的", (GROUP_B, (1, 2)), start_at=soon, is_relevant=True)
    await board.add_item("一号的", (GROUP_A, (1,)))
    await board.add_item("二号的", (GROUP_B, (2,)))

    assert await service.notify_item(board.user.id, shared, NotifyKind.IMMEDIATE) == 2
    # 两个 QQ 都收到的事务只推一次
    assert await service.notify_item(board.user.id, shared, NotifyKind.IMMEDIATE) == 0
    assert bark.messages[0].body.endswith("来源 QQ：QQ 1（*0001）、社团号")
    assert "\n来源 QQ: QQ 1（*0001）、社团号\n" in mail.messages[0].mail_body
    assert "社团号" in mail.messages[0].mail_html

    assert await service.send_digest(board.user.id) == 2
    digest = bark.messages[-1].body
    assert all(title in digest for title in ("共有的", "一号的", "二号的"))
    assert digest.count("来源 QQ：") == 3
    assert mail.messages[-1].mail_body.count("来源 QQ: ") == 3
    for message in (*bark.messages, *mail.messages):
        text = f"{message.body}{message.mail_body}{message.mail_html}"
        assert str(QQ_ONE) not in text and str(QQ_TWO) not in text


async def test_reminder_names_the_source(board: Board) -> None:
    bark = RecordingNotifier()
    service = NotifyService(board.context.session_factory, [bark], board.context.settings.tz)
    await board.add_item("快开始", (GROUP_B, (2,)), start_at=now_millis() + MILLIS_PER_HOUR, is_relevant=True)
    assert await service.send_reminders(board.user.id) == 1
    assert bark.messages[0].body.endswith("来源 QQ：社团号")


async def test_push_is_unchanged_with_a_single_qq(open_board) -> None:
    board, (slot_id,) = await open_board(1)
    await board.add_qq(QQ_ONE, slot_id=slot_id)
    item_id = await board.add_item("唯一", (GROUP_A, (1,)))
    mail = RecordingNotifier(channel=NotifyChannel.EMAIL)
    service = NotifyService(board.context.session_factory, [mail], board.context.settings.tz)
    assert await service.notify_item(board.user.id, item_id, NotifyKind.IMMEDIATE) == 1
    message = mail.messages[0]
    assert "来源 QQ" not in f"{message.body}{message.mail_body}{message.mail_html}"
