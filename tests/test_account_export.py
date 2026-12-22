"""导出格式版本 2：QQ 档案、事务与群的来源编号；号码脱敏，不出别人的 QQ、内部 id 与 Auth Token。"""

import json
import secrets

from note_cue.clock import now_millis
from note_cue.consts.item_consts import ItemCategory, ItemStatus, Urgency
from note_cue.consts.message_consts import PrefilterResult
from note_cue.consts.setting_consts import UserSettingKey
from note_cue.dao import item_dao, raw_message_dao, user_qq_dao, user_setting_dao
from note_cue.model.orm import GroupInfo, NoticeItem, RawMessage
from note_cue.service import account_data_service

FIRST_GROUP = 900000001
SECOND_GROUP = 900000002
ALICE_QQS = (800000011, 800000022)
BOB_QQ = 800000033
MARKER_BYTES = 12
FORMAT_VERSION = 2


async def add_item(session, user_id: int, title: str, source_ids: list[int]) -> int:
    """建一条事务，来源是一条由 ``source_ids`` 这些 QQ 收到的消息；没有 QQ 时不建消息。"""
    now = now_millis()
    common = {"user_id": user_id, "group_id": FIRST_GROUP, "gmt_create": now, "gmt_modified": now}
    item = NoticeItem(
        title=title,
        category=ItemCategory.MEETING,
        urgency=Urgency.DIGEST,
        status=ItemStatus.PENDING,
        fingerprint=secrets.token_hex(MARKER_BYTES),
        **common,
    )
    session.add(item)
    await session.flush()
    if source_ids:
        raw = RawMessage(
            message_id=secrets.token_hex(MARKER_BYTES),
            sender_id=BOB_QQ,
            sent_at=now,
            segments=[],
            plain_text="",
            prefilter_result=PrefilterResult.CANDIDATE,
            **common,
        )
        session.add(raw)
        await session.flush()
        await raw_message_dao.add_sources(session, user_id, raw.id, source_ids)
        await item_dao.add_sources(session, user_id, item.id, [raw.id], now)
    return item.id


async def seed(session, user_id: int, self_ids: tuple[int, ...]) -> list[int]:
    now = now_millis()
    for group_id in (FIRST_GROUP, SECOND_GROUP):
        session.add(GroupInfo(user_id=user_id, group_id=group_id, name="群", gmt_create=now, gmt_modified=now))
    return [(await user_qq_dao.ensure_account(session, user_id, self_id, now)).id for self_id in self_ids]


async def test_export_labels_items_and_groups_with_their_qqs(web, make_user, monkeypatch) -> None:
    # 每批一条，顺带验证分批的结果会合并
    monkeypatch.setattr(account_data_service, "EXPORT_SOURCE_BATCH_SIZE", 1)
    alice, bob = await make_user(), await make_user()
    label, bob_label = secrets.token_hex(MARKER_BYTES), secrets.token_hex(MARKER_BYTES)
    auth_code = secrets.token_urlsafe(MARKER_BYTES)
    now = now_millis()
    async with web.context.session_factory() as session:
        first, second = await seed(session, alice.id, ALICE_QQS)
        (bob_account,) = await seed(session, bob.id, (BOB_QQ,))
        await user_qq_dao.set_label(session, alice.id, 2, label, now)
        await user_qq_dao.set_label(session, bob.id, 1, bob_label, now)
        await user_qq_dao.replace_joined_groups(session, first, [FIRST_GROUP], now)
        await user_qq_dao.replace_joined_groups(session, second, [FIRST_GROUP], now)
        await user_qq_dao.replace_joined_groups(session, bob_account, [SECOND_GROUP], now)
        for title, sources in (("两个", [first, second]), ("一个", [second]), ("没有", [])):
            await add_item(session, alice.id, title, sources)
        await add_item(session, bob.id, "别人的", [bob_account])
        cipher = web.context.secret_box.for_user(alice.id).encrypt(auth_code)
        await user_setting_dao.upsert_value(session, alice.id, UserSettingKey.LLBOT_AUTH_TOKEN, cipher, now)
        await session.commit()

    payload = await web.context.account_data.export(alice)
    assert payload["format_version"] == FORMAT_VERSION
    assert payload["qqs"] == [
        {"seq": 1, "label": None, "masked_id": "*0011"},
        {"seq": 2, "label": label, "masked_id": "*0022"},
    ]
    assert {item["title"]: item["qq_seqs"] for item in payload["items"]} == {"两个": [1, 2], "一个": [2], "没有": []}
    # 别人的 QQ 在同一个群里，不会算到自己名下
    assert {group["group_id"]: group["qq_seqs"] for group in payload["groups"]} == {
        FIRST_GROUP: [1, 2],
        SECOND_GROUP: [],
    }
    text = json.dumps(payload, ensure_ascii=False)
    for hidden in (*map(str, ALICE_QQS), str(BOB_QQ), bob_label, "别人的", auth_code, cipher, "user_qq_id"):
        assert hidden not in text


async def test_export_without_known_number(web, make_user) -> None:
    """升级来的档案在第一次登录之前没有号码；从没接入过 QQ 的账号是空列表。"""
    user, newcomer = await make_user(), await make_user()
    async with web.context.session_factory() as session:
        await user_qq_dao.ensure_account(session, user.id, None, now_millis())
        await session.commit()
    payload = await web.context.account_data.export(user)
    assert payload["qqs"] == [{"seq": 1, "label": None, "masked_id": None}]
    payload = await web.context.account_data.export(newcomer)
    assert payload["qqs"] == [] and payload["items"] == []
