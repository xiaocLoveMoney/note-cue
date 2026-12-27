"""看板 v2 的详情、设置、群分级页：各区块、快捷键元素、改期对比、来源脱敏与转义、设置标签、外观表单、分级按钮。"""

import re

import pytest

from note_cue.api import settings_routes
from note_cue.api.security import CooldownLimiter
from note_cue.clock import now_millis
from note_cue.consts.group_consts import GroupTier
from note_cue.consts.item_consts import Urgency
from note_cue.consts.notify_consts import NotifyChannel, NotifyKind, NotifyResult
from note_cue.consts.time_consts import MILLIS_PER_DAY, MILLIS_PER_HOUR
from note_cue.consts.web_consts import HomePage, ReadingPane, SettingsTab
from note_cue.model.orm import GroupInfo, ItemSource, NoticeItem, NotificationLog, RawMessage

GROUP_ID = 900000041
QUIET_GROUP_ID = 900000042
SENDER_ID = 800000051
UNNAMED_SENDER_ID = 800000052
XSS_MESSAGE = "<img src=x> 周三下午两点班会"
FAILED_ERROR = "SMTPAuthenticationError"
HOTKEY_PATTERN = re.compile(r'data-hotkey="([^"]+)"')
RETURN_TO_PATTERN = re.compile(r'name="return_to" value="([^"]+)"')
READING_PANE_FORM_PATTERN = re.compile(r'<form method="post" action="/settings/reading-pane">.*?</form>', re.DOTALL)
TAB_FORM_ACTIONS = {
    SettingsTab.APPEARANCE: ("/settings/appearance",),
    SettingsTab.LLM: ("/settings/llm", "/settings/llm/test"),
    SettingsTab.MAIL: ("/settings/mail", "/settings/smtp", "/settings/mail/test", "/settings/mail/template"),
    SettingsTab.BARK: ("/settings/bark", "/settings/bark/test"),
    SettingsTab.PROFILE: ("/settings/profile",),
    SettingsTab.CALENDAR: ("/settings/calendar/reset",),
    SettingsTab.NETWORK: ("/settings/proxy", "/settings/proxy/test"),
}
COOLDOWN_SECONDS = 60
HTTP_SEE_OTHER = 303


def _tier_count_pattern(tier: GroupTier, count: int) -> re.Pattern[str]:
    return re.compile(
        rf'data-tier="{tier.value}"><i class="tier-dot"></i><span>[^<]+</span><strong class="numeric">{count}<'
    )


class Titles:
    """夹具事务标题。"""

    MOVED = "改过期的班会"
    MOVED_LEGACY = "旧数据改期"
    PLAIN = "普通通知"


@pytest.fixture
async def pages(web, monkeypatch: pytest.MonkeyPatch):
    """owner 已登录，库里有 owner 的两个群、两条消息、三条事务与两条推送记录。"""
    for name in ("test_mail_limiter", "test_bark_limiter", "test_llm_limiter", "test_proxy_limiter"):
        monkeypatch.setattr(settings_routes, name, CooldownLimiter(COOLDOWN_SECONDS))
    context = web.context
    owner_id = web.owner.id
    now = now_millis()
    start_at = now + 3 * MILLIS_PER_HOUR
    async with context.session_factory() as session:
        session.add_all(
            [
                GroupInfo(
                    user_id=owner_id,
                    group_id=GROUP_ID,
                    name="虚构班级群",
                    note="班级通知",
                    tier=GroupTier.FULL,
                    gmt_create=now,
                    gmt_modified=now,
                ),
                GroupInfo(
                    user_id=owner_id,
                    group_id=QUIET_GROUP_ID,
                    name="虚构闲聊群",
                    note="",
                    tier=GroupTier.IGNORE,
                    gmt_create=now,
                    gmt_modified=now,
                ),
            ]
        )
        senders = [(SENDER_ID, "班长", XSS_MESSAGE, True), (UNNAMED_SENDER_ID, "", "改到周五", False)]
        messages = [
            RawMessage(
                user_id=owner_id,
                group_id=GROUP_ID,
                message_id=str(index),
                sender_id=sender_id,
                sender_name=sender_name,
                sent_at=now - index * MILLIS_PER_HOUR,
                segments=[],
                plain_text=text,
                is_announcement=is_announcement,
                prefilter_result="candidate",
                gmt_create=now,
                gmt_modified=now,
            )
            for index, (sender_id, sender_name, text, is_announcement) in enumerate(senders, start=1)
        ]
        extras = {
            Titles.MOVED: {
                "previous_start_at": start_at - 2 * MILLIS_PER_DAY,
                "reschedule_count": 1,
                "location": "A301",
            },
            Titles.MOVED_LEGACY: {"reschedule_count": 2},
            Titles.PLAIN: {},
        }
        rows = {
            title: NoticeItem(
                user_id=owner_id,
                title=title,
                category="meeting",
                urgency=Urgency.DIGEST,
                fingerprint=title,
                group_id=GROUP_ID,
                confidence=0.9,
                start_at=start_at,
                source_text="",
                gmt_create=now,
                gmt_modified=now,
                **extra,
            )
            for title, extra in extras.items()
        }
        session.add_all([*messages, *rows.values()])
        await session.flush()
        moved_id = rows[Titles.MOVED].id
        session.add_all(
            [ItemSource(item_id=moved_id, raw_message_id=message.id, gmt_create=now) for message in messages]
        )
        session.add_all(
            [
                NotificationLog(
                    user_id=owner_id,
                    dedup_key=f"log-{result}",
                    item_id=moved_id,
                    channel=NotifyChannel.EMAIL,
                    kind=NotifyKind.IMMEDIATE,
                    result=result,
                    error=FAILED_ERROR if result == NotifyResult.FAILED else "",
                    gmt_create=now,
                )
                for result in (NotifyResult.SENT, NotifyResult.FAILED)
            ]
        )
        await session.commit()
        ids = {title: row.id for title, row in rows.items()}
    return web.client, context, ids, web.csrf


async def test_detail_sections_and_hotkeys(pages) -> None:
    client, _, ids, _ = pages
    html = (await client.get(f"/items/{ids[Titles.MOVED]}")).text
    for text in (
        "detail-when",
        "A301",
        "需要做",
        "摘要",
        "判断理由",
        "来源群",
        "来源消息",
        "这件事和你有关吗？",
        "推送记录",
    ):
        assert text in html, text
    assert 'data-width="wide"' in html and "detail-feedback" in html and "detail-actions" in html
    assert sorted(HOTKEY_PATTERN.findall(html)) == sorted(["Y", "E", "R"])
    # 外壳里「快速设置」的阅读窗格表单回到列表，不算详情内容；详情里的表单都回到详情页
    detail_html = READING_PANE_FORM_PATTERN.sub("", html)
    assert detail_html != html
    assert set(RETURN_TO_PATTERN.findall(detail_html)) == {"detail"}
    assert 'class="chip numeric"' in html
    # 宽版有两份周条：时间块里的（窄屏显示）与右栏「本周」卡片里的（宽屏显示），各 7 天
    assert html.count('class="detail-week-day"') == 2 * 7 and 'data-state="anchor"' in html
    assert FAILED_ERROR in html and 'data-result="failed"' in html and 'data-result="sent"' in html


async def test_detail_reschedule_compare_with_and_without_previous(pages) -> None:
    client, _, ids, _ = pages
    moved = (await client.get(f"/items/{ids[Titles.MOVED]}")).text
    assert "reschedule-compare" in moved and "<s>" in moved
    legacy = (await client.get(f"/items/{ids[Titles.MOVED_LEGACY]}")).text
    assert "reschedule-compare" not in legacy and "改期 2" in legacy
    plain = (await client.get(f"/items/{ids[Titles.PLAIN]}")).text
    assert "reschedule-compare" not in plain and "改期 " not in plain


async def test_detail_sources_are_masked_and_escaped(pages) -> None:
    client, _, ids, _ = pages
    html = (await client.get(f"/items/{ids[Titles.MOVED]}")).text
    assert "<img src=x>" not in html and "&lt;img src=x&gt;" in html
    for raw_id in (GROUP_ID, SENDER_ID, UNNAMED_SENDER_ID):
        assert str(raw_id) not in html
    assert "群公告" in html and "班长" in html and "发送者 *" in html


@pytest.mark.parametrize("tab", list(SettingsTab))
async def test_settings_tab_renders_only_own_forms(pages, tab: SettingsTab) -> None:
    client, _, _, _ = pages
    html = (await client.get(f"/settings?tab={tab.value}")).text
    assert 'aria-current="page"' in html
    for other, actions in TAB_FORM_ACTIONS.items():
        for action in actions:
            assert (f'action="{action}"' in html) == (other == tab), (tab, action)


async def test_appearance_form_fields_and_current_values(pages) -> None:
    client, _, _, token = pages
    data = {
        "csrf_token": token,
        "reading_pane": ReadingPane.RIGHT.value,
        "default_home": HomePage.INBOX.value,
        "calendar_show_ignored": "on",
    }
    assert (await client.post("/settings/appearance", data=data)).status_code == HTTP_SEE_OTHER
    html = (await client.get("/settings?tab=appearance")).text
    assert re.search(r'name="reading_pane" value="right"\s+checked', html)
    assert not re.search(r'name="reading_pane" value="none"\s+checked', html)
    assert re.search(r'value="inbox"\s+selected', html)
    assert re.search(r'name="calendar_show_ignored"\s+checked', html)
    for marker in ('data-theme-choice="system"', 'data-density-choice="default"', 'data-density-choice="compact"'):
        assert marker in html
    assert "data-accent" not in html
    # 主题与密度是一组普通按钮：role="radio" 要配方向键，这里没有
    assert 'role="radio"' not in html and html.count('class="segmented-item" aria-pressed="false"') == 6


async def test_script_only_choices_are_hidden_without_js(pages) -> None:
    client, *_ = pages
    page = (await client.get("/settings?tab=appearance")).text
    assert '<div class="setting-row js-only">' in page
    assert '<div class="segmented js-only" role="group" aria-labelledby="density-label">' in page
    assert page.count('class="qs-section js-only"') == 2
    assert "暂时不能切换" in re.search(r"<noscript>.*?</noscript>", page, re.S).group(0)


async def test_groups_stats_and_tier_buttons(pages) -> None:
    client, context, _, token = pages
    html = (await client.get("/groups")).text
    assert "共 2 个群" in html and "今日模型调用" in html and "<progress" in html
    assert (
        "班级通知" in html
        and "虚构闲聊群" in html
        and f">*{str(GROUP_ID)[-4:]}<" in html
        and f">{GROUP_ID}" not in html
    )
    assert _tier_count_pattern(GroupTier.FULL, 1).search(html) and _tier_count_pattern(GroupTier.IGNORE, 1).search(html)
    assert html.count('aria-pressed="true"') == 2
    assert 'role="row" data-tier="ignore"' in html
    data = {"csrf_token": token, "tier": GroupTier.NOTICE_ONLY.value}
    assert (await client.post(f"/groups/{GROUP_ID}/tier", data=data)).status_code == HTTP_SEE_OTHER
    async with context.session_factory() as session:
        group = await session.get(GroupInfo, {"user_id": context.operator_id, "group_id": GROUP_ID})
        assert group.tier == GroupTier.NOTICE_ONLY
    after = (await client.get("/groups")).text
    assert _tier_count_pattern(GroupTier.NOTICE_ONLY, 1).search(after)
    assert _tier_count_pattern(GroupTier.FULL, 0).search(after)
