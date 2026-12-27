"""HTML 邮件模板：默认模板渲染、转义、沙箱拦截与出错回退。"""

from email import message_from_bytes, policy
from zoneinfo import ZoneInfo

import pytest

from note_cue.clock import now_millis
from note_cue.consts.item_consts import Urgency
from note_cue.consts.notify_consts import NotifyKind
from note_cue.manager.mailer import SmtpConfig
from note_cue.manager.notifier import EmailNotifier, NotifyMessage
from note_cue.model.orm import NoticeItem, RawMessage
from note_cue.service.mail_template_service import (
    MailTemplateError,
    MailTemplateService,
    default_template,
    is_default_template,
    item_view,
    render_template,
    sample_context,
)

TZ = ZoneInfo("Asia/Shanghai")
TEMPLATE_USER_ID = 1
"""模板测试不落库，用户 id 只是传给模板提供者的参数。"""
SMTP_PORT = 465
GROUP_ID = 900000002
INITIATOR = 20002
MEMBER = 30003


def _item() -> NoticeItem:
    return NoticeItem(
        id=17,
        title="访谈 <b>分组</b>",
        summary="后天中午去商校",
        category="activity",
        urgency=Urgency.IMMEDIATE,
        status="pending",
        confidence=0.8,
        reschedule_count=1,
        start_at=now_millis(),
        location="商校",
        fingerprint="f",
        group_id=GROUP_ID,
    )


def _sources() -> list[RawMessage]:
    now = now_millis()
    return [
        RawMessage(id=1, group_id=GROUP_ID, sender_id=INITIATOR, sender_name="小王", sent_at=now,
                   plain_text="后天中午记得搞访谈，电话 13800138000", is_announcement=False),
        RawMessage(id=2, group_id=GROUP_ID, sender_id=MEMBER, sender_name="", sent_at=now + 1000,
                   plain_text="<script>alert(1)</script>要不两两分吧", is_announcement=False),
    ]  # fmt: skip


def test_default_template_renders_item_with_sources() -> None:
    view = item_view(_item(), NotifyKind.IMMEDIATE, "新通知", _sources(), {GROUP_ID: "软件工程 3 班"}, TZ)
    html = render_template(default_template(), {"heading": "新通知", "items": [view]})
    assert "软件工程 3 班" in html and "小王（发起人）" in html and "成员A" in html
    assert "已改期 1 次" in html and "商校" in html
    # 模型输出和群消息都会被转义，手机号脱敏，不含 QQ 号
    assert "<script>" not in html and "&lt;script&gt;" in html and "<b>分组</b>" not in html
    assert "13800138000" not in html and str(INITIATOR) not in html and str(GROUP_ID) not in html


@pytest.mark.parametrize(
    "source",
    [
        "{{ heading.__class__.__mro__ }}",
        "{% for x in items %}",
        "{{ ''.__class__.__base__.__subclasses__() }}",
    ],
)
def test_bad_or_unsafe_templates_are_rejected(source: str) -> None:
    with pytest.raises(MailTemplateError):
        render_template(source, sample_context(TZ))


async def test_broken_custom_template_falls_back_to_default() -> None:
    async def broken(_user_id: int) -> str:
        return "{{ items[0].title.__class__.__mro__ }}"

    html = await MailTemplateService(broken).render(TEMPLATE_USER_ID, sample_context(TZ))
    assert "商校访谈分组" in html and "notice·cue" in html


async def test_custom_template_is_used() -> None:
    async def custom(_user_id: int) -> str:
        return "<p>{{ heading }}：{% for item in items %}{{ item.title }}{% endfor %}</p>"

    html = await MailTemplateService(custom).render(TEMPLATE_USER_ID, sample_context(TZ))
    # 没引用 env_banner 的自定义模板，前面会自动补上环境色条
    assert html.startswith("<table") and "DEV · 开发环境" in html
    assert html.endswith("<p>新通知：商校访谈分组</p>")


def test_email_has_text_and_html_parts() -> None:
    message = NotifyMessage(
        title="t",
        body="b",
        kind=NotifyKind.IMMEDIATE,
        user_id=TEMPLATE_USER_ID,
        mail_body="类型: 新通知",
        mail_html="<p>新通知</p>",
    )
    mail = EmailNotifier._build(
        message, SmtpConfig("smtp.example.com", SMTP_PORT, "from@example.com", ""), "to@example.com"
    )
    parsed = message_from_bytes(mail.as_bytes(), policy=policy.default)
    assert parsed.get_content_type() == "multipart/alternative"
    assert parsed.get_body(("plain",)).get_content().strip() == "类型: 新通知"
    assert "<p>新通知</p>" in parsed.get_body(("html",)).get_content()


@pytest.mark.parametrize(
    "source", ["{{ 1 // items[0].reschedule_count }}", "{% include 'x' %}", "{{ items[0].id + 'a' }}"]
)
async def test_runtime_error_in_custom_template_falls_back(source: str) -> None:
    context = sample_context(TZ)
    with pytest.raises(MailTemplateError):
        render_template(source, context)

    async def custom(_user_id: int) -> str:
        return source

    assert "商校访谈分组" in await MailTemplateService(custom).render(TEMPLATE_USER_ID, context)


def test_nickname_is_masked_in_mail() -> None:
    sources = _sources()
    sources[1].sender_name = "李四 13800138000"
    view = item_view(_item(), NotifyKind.IMMEDIATE, "新通知", sources, {}, TZ)
    assert "13800138000" not in view["sources"][1]["speaker"]


async def test_default_template_submitted_by_browser_is_not_custom() -> None:
    """浏览器提交文本框会把换行改成 CRLF、可能带首尾空白：原样提交默认模板仍算默认，保存时存空串。"""
    browser_copy = "\n" + default_template().replace("\n", "\r\n") + "  "
    assert is_default_template(browser_copy)
    service = MailTemplateService()
    assert await service.normalize(TEMPLATE_USER_ID, browser_copy, TZ) == ""
    edited = default_template().replace("</body>", "<p>x</p></body>")
    assert not is_default_template(edited)
    assert await service.normalize(TEMPLATE_USER_ID, edited, TZ) == edited
