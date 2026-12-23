"""邮件：正文格式与脱敏、收件人动态读取、假 SMTP 服务端收信、设置服务。"""

import asyncio
from email import message_from_bytes, policy
from zoneinfo import ZoneInfo

from note_cue.clock import now_millis
from note_cue.config import Settings
from note_cue.consts.item_consts import Urgency
from note_cue.consts.notify_consts import NotifyKind, SmtpSecurity
from note_cue.manager.egress import EgressPolicy
from note_cue.manager.mailer import MailRoute, SmtpConfig
from note_cue.manager.notifier import EmailNotifier, NotifyError, NotifyMessage
from note_cue.manager.secret_box import SecretBox
from note_cue.model.orm import NoticeItem, RawMessage
from note_cue.service.notify_service import format_item_mail, mail_subject
from note_cue.service.system_settings_service import SystemSettingsService
from note_cue.service.user_settings_service import UserSettingsService
from tests.fakes import SESSION_SECRET

TZ = ZoneInfo("Asia/Shanghai")
MAIL_LABELS = ["环境", "类型", "标题", "类别", "开始", "截止", "地点", "需要做", "紧急度", "状态", "置信度", "事务编号"]
RECIPIENT = "reader@example.com"
MAIL_USER_ID = 1
"""渠道测试不落库，用户 id 只是传给配置提供者的参数。"""
SENDER = "bot@example.com"
DATA_TERMINATOR = b"\r\n.\r\n"


class FakeSmtpServer:
    """只实现收一封信所需命令的 SMTP 假服务端。"""

    def __init__(self) -> None:
        self.mails: list[tuple[str, bytes]] = []
        self._server: asyncio.Server | None = None

    async def __aenter__(self) -> "FakeSmtpServer":
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        return self

    async def __aexit__(self, *_exc: object) -> None:
        self._server.close()
        await self._server.wait_closed()

    @property
    def port(self) -> int:
        return self._server.sockets[0].getsockname()[1]

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        async def reply(line: str) -> None:
            writer.write(f"{line}\r\n".encode())
            await writer.drain()

        recipient = ""
        await reply("220 fake")
        while line := (await reader.readline()).decode():
            command = line.strip().upper()
            if command.startswith("EHLO"):
                await reply("250 fake")
            elif command.startswith("RCPT"):
                recipient = line.strip()[len("RCPT TO:<") : -1]
                await reply("250 ok")
            elif command == "DATA":
                await reply("354 go")
                data = await reader.readuntil(DATA_TERMINATOR)
                self.mails.append((recipient, data.removesuffix(DATA_TERMINATOR)))
                await reply("250 queued")
            elif command == "QUIT":
                await reply("221 bye")
                break
            else:
                await reply("250 ok")
        writer.close()


def _item() -> NoticeItem:
    now = now_millis()
    return NoticeItem(
        id=17,
        title="班会",
        summary="周五开班会",
        category="meeting",
        urgency=Urgency.DIGEST,
        status="pending",
        confidence=0.92,
        reschedule_count=0,
        start_at=now,
        location="A301",
        fingerprint="f",
        group_id=1,
    )


def _source(text: str, is_announcement: bool = False) -> RawMessage:
    return RawMessage(sent_at=now_millis(), plain_text=text, is_announcement=is_announcement)


def test_mail_body_has_fixed_labels_and_masks_sources() -> None:
    sources = [_source("班会改到 A301，联系 13800138000 或加群 987654321", is_announcement=True)]
    body = format_item_mail(_item(), NotifyKind.IMMEDIATE, sources, TZ)
    lines = body.splitlines()
    assert [line.split(": ", 1)[0] for line in lines[: len(MAIL_LABELS)]] == MAIL_LABELS
    assert (
        "环境: DEV" in lines
        and "紧急度: 摘要" in lines
        and "类型: 新通知" in lines
        and "类别: 会议" in lines
        and "置信度: 0.92" in lines
        and "截止: —" in lines
    )
    assert "(Asia/Shanghai)" in body and "--- 来源消息（已脱敏）---" in body and "群公告" in body
    assert "13800138000" not in body and "987654321" not in body and "A301" in body
    assert "--- 来源消息" not in format_item_mail(_item(), NotifyKind.DIGEST, (), TZ)


async def test_email_notifier_delivers_to_current_recipient() -> None:
    recipient: list[str | None] = [RECIPIENT]

    async with FakeSmtpServer() as server:

        async def route(_user_id: int) -> MailRoute | None:
            if recipient[0] is None:
                return None
            config = SmtpConfig("127.0.0.1", server.port, SENDER, "", SmtpSecurity.PLAIN)
            return MailRoute(config, recipient[0], is_system=False)

        notifier = EmailNotifier(route)
        message = NotifyMessage(
            title="【新通知】班会",
            body="短正文",
            kind=NotifyKind.IMMEDIATE,
            user_id=MAIL_USER_ID,
            item_id=17,
            mail_subject=mail_subject(NotifyKind.IMMEDIATE, "班会\r\nBcc: evil@example.com"),
            mail_body="类型: 新通知\n标题: 班会",
        )
        assert await notifier.send(message) is True
        # 看板上关闭或清空收件人后不再发送，也不报错
        recipient[0] = None
        assert await notifier.send(message) is False
        assert len(server.mails) == 1

    rcpt, data = server.mails[0]
    mail = message_from_bytes(data, policy=policy.default)
    assert rcpt == RECIPIENT and mail["To"] == RECIPIENT and mail["From"] == SENDER
    # 标题里的换行被压成空格，不会多出一个 Bcc 头
    assert mail["Subject"] == "【DEV】[notice·cue][新通知] 班会 Bcc: evil@example.com" and mail["Bcc"] is None
    assert mail["X-Note-Cue-Kind"] == "immediate" and mail["X-Note-Cue-Item-Id"] == "17"
    assert "标题: 班会" in mail.get_content()


async def test_email_notifier_reports_connection_failure() -> None:
    async with FakeSmtpServer() as server:
        closed_port = server.port

    async def route(_user_id: int) -> MailRoute | None:
        config = SmtpConfig("127.0.0.1", closed_port, SENDER, "", SmtpSecurity.PLAIN)
        return MailRoute(config, RECIPIENT, is_system=False)

    notifier = EmailNotifier(route)
    try:
        await notifier.send(NotifyMessage("t", "b", NotifyKind.TEST, MAIL_USER_ID))
        raise AssertionError("expected NotifyError")
    except NotifyError as e:
        assert RECIPIENT not in str(e)


async def test_settings_service_fallback_update_and_disable(session_factory, owner_user) -> None:
    env = Settings(_env_file=None, mail_to="env@example.com")
    box = SecretBox(SESSION_SECRET)
    service = UserSettingsService(
        session_factory, env, box, SystemSettingsService(session_factory, env, box), EgressPolicy()
    )
    user_id = owner_user.id
    assert await service.current_recipient(user_id) == "env@example.com"
    await service.update_mail_settings(user_id, "new@example.com", True)
    assert await service.current_recipient(user_id) == "new@example.com"
    await service.update_mail_settings(user_id, "new@example.com", False)
    assert await service.current_recipient(user_id) is None
    settings = await service.get_mail_settings(user_id)
    assert settings.mail_to == "new@example.com" and settings.is_enabled is False
    # 清空后不再回退到环境变量里的旧地址
    await service.update_mail_settings(user_id, "", True)
    assert await service.current_recipient(user_id) is None
    assert await service.list_recent_mail_logs(user_id) == []
