"""邮件里的运行环境标记：APP_ENV 配置、各类邮件的主题 / 纯文本 / HTML，以及不受影响的其他渠道。"""

import re
import secrets

import pytest
from pydantic import ValidationError

from note_cue.config import Settings
from note_cue.consts.app_consts import APP_ENV_LABEL, APP_ENV_NAME, ENV_BANNER_COLORS, AppEnv
from note_cue.consts.notify_consts import MAIL_KIND_LABEL, MAX_MAIL_SUBJECT_LENGTH, NotifyChannel, NotifyKind
from note_cue.manager.mailer import SmtpConfig
from note_cue.manager.notifier import EmailNotifier, NotifyMessage
from note_cue.service.mail_template_service import (
    MailTemplateService,
    default_template,
    render_template,
    sample_context,
)
from note_cue.service.notify_service import TITLE_PREFIX, NotifyService, mail_subject
from tests.test_notify_service import TZ, RecordingNotifier
from tests.test_notify_service import _item as _stored_item

ITEM_KINDS = (NotifyKind.IMMEDIATE, NotifyKind.RESCHEDULED, NotifyKind.REMINDER)
LEGACY_TEMPLATE = "<p>{{ heading }}：{% for item in items %}{{ item.title }}{% endfor %}</p>"
LEGACY_PAGE = '<html><body style="margin:0"><p>{{ heading }}</p></body></html>'
BANNER_PATTERN = re.compile(r"<table[^>]*>\s*<tr><td[^>]*>([^<]*)</td></tr>\s*</table>")
BODY_OPEN_PATTERN = re.compile(r"<body[^>]*>\s*")
HEX_COLOR_LENGTH = 6
AA_CONTRAST = 4.5
SENDER = "bot@example.com"
RECIPIENT = "reader@example.com"
TEMPLATE_USER_ID = 1
"""模板渲染测试不落库，用户 id 只是传给模板提供者的参数。"""
SMTP_PORT = 465


def _subject_prefix(env: AppEnv, kind: NotifyKind) -> str:
    return f"【{APP_ENV_LABEL[env]}】[notice·cue][{MAIL_KIND_LABEL[kind]}] "


def _banner_text(env: AppEnv) -> str:
    return f"{APP_ENV_LABEL[env]} · {APP_ENV_NAME[env]}"


def _text_heading(env: AppEnv) -> str:
    return f"【{_banner_text(env)}】"


def _assert_text_body(body: str, env: AppEnv) -> None:
    lines = body.splitlines()
    assert lines[0] == _text_heading(env) and lines[1] == ""
    assert lines[2] == f"环境: {APP_ENV_LABEL[env]}"


def _banner_at_top(html: str) -> str:
    """色条必须是 body 里（没有 body 时是整段输出里）的第一个元素，返回色条文字。"""
    body = BODY_OPEN_PATTERN.search(html)
    rest = html[body.end() :] if body else html
    match = BANNER_PATTERN.match(rest)
    assert match is not None, rest[:200]
    return match.group(1)


def _luminance(color: str) -> float:
    channels = [int(color.lstrip("#")[i : i + 2], 16) / 255 for i in range(0, HEX_COLOR_LENGTH, 2)]
    linear = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


async def _item(session_factory, title: str = "班会") -> int:
    return await _stored_item(session_factory, title=title, fingerprint=secrets.token_hex(4))


def test_app_env_defaults_to_dev(monkeypatch) -> None:
    monkeypatch.delenv("APP_ENV", raising=False)
    assert Settings(_env_file=None).app_env == AppEnv.DEV


def test_app_env_reads_environment(monkeypatch) -> None:
    monkeypatch.setenv("APP_ENV", "prod")
    assert Settings(_env_file=None).app_env == AppEnv.PROD


def test_invalid_app_env_is_a_clear_config_error(monkeypatch) -> None:
    monkeypatch.setenv("APP_ENV", "staging")
    with pytest.raises(ValidationError) as excinfo:
        Settings(_env_file=None)
    message = str(excinfo.value)
    assert "APP_ENV" in message and "dev" in message and "prod" in message and "staging" in message


@pytest.mark.parametrize("env", list(AppEnv))
@pytest.mark.parametrize("kind", list(NotifyKind))
def test_subject_has_env_after_tag(env: AppEnv, kind: NotifyKind) -> None:
    assert mail_subject(kind, "标题", env) == f"{_subject_prefix(env, kind)}标题"


def test_subject_example_format() -> None:
    assert mail_subject(NotifyKind.IMMEDIATE, "班会", AppEnv.DEV) == "【DEV】[notice·cue][新通知] 班会"
    assert mail_subject(NotifyKind.DIGEST, "3 条", AppEnv.PROD) == "【PROD】[notice·cue][每日摘要] 3 条"


@pytest.mark.parametrize("env", list(AppEnv))
def test_long_title_truncation_keeps_env_marker(env: AppEnv) -> None:
    message = NotifyMessage(
        title="短标题",
        body="短正文",
        kind=NotifyKind.IMMEDIATE,
        user_id=TEMPLATE_USER_ID,
        mail_subject=mail_subject(NotifyKind.IMMEDIATE, "很长的标题" * 100, env),
    )
    config = SmtpConfig("smtp.example.com", SMTP_PORT, SENDER, "")
    subject = EmailNotifier._build(message, config, RECIPIENT)["Subject"]
    assert len(subject) <= MAX_MAIL_SUBJECT_LENGTH
    assert subject.startswith(_subject_prefix(env, NotifyKind.IMMEDIATE))


@pytest.mark.parametrize("env", list(AppEnv))
@pytest.mark.parametrize("kind", ITEM_KINDS)
async def test_item_mail_marks_env_but_bark_does_not(
    session_factory, owner_user, env: AppEnv, kind: NotifyKind
) -> None:
    item_id = await _item(session_factory)
    bark, mail = RecordingNotifier(), RecordingNotifier(channel=NotifyChannel.EMAIL)
    service = NotifyService(session_factory, [bark, mail], TZ, env=env)
    assert await service.notify_item(owner_user.id, item_id, kind) == 2
    sent = mail.messages[0]
    assert sent.mail_subject == f"{_subject_prefix(env, kind)}班会"
    _assert_text_body(sent.mail_body, env)
    assert _banner_at_top(sent.mail_html) == _banner_text(env)
    pushed = bark.messages[0]
    assert pushed.title == f"{TITLE_PREFIX[kind]}班会"
    assert all(label not in pushed.title + pushed.body for label in APP_ENV_LABEL.values())


@pytest.mark.parametrize("env", list(AppEnv))
async def test_digest_mail_marks_env(session_factory, owner_user, env: AppEnv) -> None:
    await _item(session_factory, "班会")
    await _item(session_factory, "讲座")
    bark, mail = RecordingNotifier(), RecordingNotifier(channel=NotifyChannel.EMAIL)
    service = NotifyService(session_factory, [bark, mail], TZ, env=env)
    assert await service.send_digest(owner_user.id) == 2
    sent = mail.messages[0]
    env_label = APP_ENV_LABEL[env]
    assert sent.mail_subject == f"{_subject_prefix(env, NotifyKind.DIGEST)}2 条"
    _assert_text_body(sent.mail_body, env)
    assert sent.mail_body.count(f"环境: {env_label}") == 2
    assert sent.mail_body.count(_text_heading(env)) == 1
    assert _banner_at_top(sent.mail_html) == _banner_text(env)
    assert all(label not in bark.messages[0].title + bark.messages[0].body for label in APP_ENV_LABEL.values())


@pytest.mark.parametrize("env", list(AppEnv))
async def test_test_mail_marks_env(session_factory, owner_user, env: AppEnv) -> None:
    bark, mail = RecordingNotifier(), RecordingNotifier(channel=NotifyChannel.EMAIL)
    service = NotifyService(session_factory, [bark, mail], TZ, env=env)
    assert await service.send_test(owner_user.id, NotifyChannel.EMAIL) is True
    assert await service.send_test(owner_user.id, NotifyChannel.BARK) is True
    sent = mail.messages[0]
    assert sent.mail_subject == f"{_subject_prefix(env, NotifyKind.TEST)}测试邮件"
    _assert_text_body(sent.mail_body, env)
    assert _banner_at_top(sent.mail_html) == _banner_text(env)
    assert all(label not in bark.messages[0].title + bark.messages[0].body for label in APP_ENV_LABEL.values())


@pytest.mark.parametrize("env", list(AppEnv))
async def test_preview_context_exposes_env_label(session_factory, owner_user, env: AppEnv) -> None:
    service = NotifyService(session_factory, [], TZ, env=env)
    assert (await service.preview_context(owner_user.id))["env_label"] == APP_ENV_LABEL[env]
    await _item(session_factory)
    assert (await service.preview_context(owner_user.id))["env_label"] == APP_ENV_LABEL[env]


def test_sample_context_env_label() -> None:
    assert sample_context(TZ)["env_label"] == APP_ENV_LABEL[AppEnv.DEV]
    assert sample_context(TZ, AppEnv.PROD)["env_label"] == APP_ENV_LABEL[AppEnv.PROD]


async def test_legacy_custom_template_still_renders() -> None:
    async def legacy(_user_id: int) -> str:
        return LEGACY_TEMPLATE

    html = await MailTemplateService(legacy).render(TEMPLATE_USER_ID, sample_context(TZ, AppEnv.PROD))
    assert html.endswith("<p>新通知：商校访谈分组</p>")


async def test_custom_template_can_use_env_label() -> None:
    async def custom(_user_id: int) -> str:
        return "<b>{{ env_label }}</b>"

    assert (await MailTemplateService(custom).render(TEMPLATE_USER_ID, sample_context(TZ, AppEnv.PROD))).endswith(
        "<b>PROD</b>"
    )


def test_default_template_renders_without_env_variables() -> None:
    context = sample_context(TZ)
    context.pop("env_label")
    context.pop("env_banner")
    html = render_template(default_template(), context)
    assert "商校访谈分组" in html and _banner_text(AppEnv.DEV) not in html


def test_banner_colors_differ_and_meet_wcag_aa() -> None:
    assert ENV_BANNER_COLORS[AppEnv.DEV] != ENV_BANNER_COLORS[AppEnv.PROD]
    assert ENV_BANNER_COLORS[AppEnv.DEV][0] != ENV_BANNER_COLORS[AppEnv.PROD][0]
    for background, foreground in ENV_BANNER_COLORS.values():
        light, dark = sorted((_luminance(background), _luminance(foreground)), reverse=True)
        assert (light + 0.05) / (dark + 0.05) >= AA_CONTRAST


@pytest.mark.parametrize("env", list(AppEnv))
async def test_default_template_starts_with_banner_once(env: AppEnv) -> None:
    html = await MailTemplateService().render(TEMPLATE_USER_ID, sample_context(TZ, env))
    assert _banner_at_top(html) == _banner_text(env)
    assert html.count(_banner_text(env)) == 1
    background, _ = ENV_BANNER_COLORS[env]
    assert f"background:{background}" in html


@pytest.mark.parametrize("env", list(AppEnv))
async def test_legacy_custom_template_gets_banner_injected(env: AppEnv) -> None:
    async def fragment(_user_id: int) -> str:
        return LEGACY_TEMPLATE

    async def page(_user_id: int) -> str:
        return LEGACY_PAGE

    html = await MailTemplateService(fragment).render(TEMPLATE_USER_ID, sample_context(TZ, env))
    assert _banner_at_top(html) == _banner_text(env) and html.endswith("<p>新通知：商校访谈分组</p>")
    html = await MailTemplateService(page).render(TEMPLATE_USER_ID, sample_context(TZ, env))
    assert html.startswith('<html><body style="margin:0">') and _banner_at_top(html) == _banner_text(env)
    assert html.count(_banner_text(env)) == 1


async def test_template_using_env_banner_is_not_injected_twice() -> None:
    async def custom(_user_id: int) -> str:
        return "<div>{{ env_banner }}</div><p>{{ heading }}</p>"

    html = await MailTemplateService(custom).render(TEMPLATE_USER_ID, sample_context(TZ, AppEnv.PROD))
    assert html.count(_banner_text(AppEnv.PROD)) == 1 and html.startswith("<div><table")


async def test_preview_render_injects_banner_for_legacy_template() -> None:
    html = await MailTemplateService().render_source(TEMPLATE_USER_ID, LEGACY_TEMPLATE, sample_context(TZ, AppEnv.PROD))
    assert _banner_at_top(html) == _banner_text(AppEnv.PROD)
