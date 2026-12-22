"""站内公告：每个页面顶部显示生效中的公告（最多 ``MAX_ACTIVE_ANNOUNCEMENTS`` 条）。

公告是纯文本，模板自动转义输出；发布、启停、删除需要 ``announcement.manage``，每个动作写审计。
"""

import logging

from starlette.requests import Request

from note_cue.clock import now_millis
from note_cue.consts.auth_consts import MAX_ACTIVE_ANNOUNCEMENTS, MAX_ANNOUNCEMENT_LENGTH, AuditAction, Permission
from note_cue.dao import announcement_dao
from note_cue.dao.database import SessionFactory
from note_cue.model.orm import Announcement
from note_cue.service.audit_service import AuditService
from note_cue.service.errors import InvalidInputError
from note_cue.service.user_admin_service import AdminActor, AdminPage, AdminTargetNotFoundError, load_actor

logger = logging.getLogger(__name__)

WINDOWS_NEWLINE = "\r\n"
NEWLINE = "\n"


def clean_announcement_body(body: str) -> str:
    """去掉首尾空白并统一换行；空串或超长时抛异常。

    Raises:
        InvalidInputError: 正文为空或超过 ``MAX_ANNOUNCEMENT_LENGTH``。
    """
    text = body.replace(WINDOWS_NEWLINE, NEWLINE).strip()
    if not text or len(text) > MAX_ANNOUNCEMENT_LENGTH:
        raise InvalidInputError("announcement body empty or too long")
    return text


class AnnouncementService:
    """公告服务（单例）。"""

    def __init__(self, session_factory: SessionFactory, audit: AuditService) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
            audit: 审计服务。
        """
        self._session_factory = session_factory
        self._audit = audit

    async def list_active(self) -> list[Announcement]:
        """生效中的公告，新的在前，最多 ``MAX_ACTIVE_ANNOUNCEMENTS`` 条。"""
        async with self._session_factory() as session:
            return await announcement_dao.list_active(session, MAX_ACTIVE_ANNOUNCEMENTS)

    async def list_page(self, actor: AdminActor, page: int, page_size: int) -> AdminPage[Announcement]:
        """分页列出全部公告（含已停用的），新的在前。

        Raises:
            AdminForbiddenError: 没有 ``announcement.manage``。
        """
        await load_actor(self._session_factory, actor.id, Permission.ANNOUNCEMENT_MANAGE)
        async with self._session_factory() as session:
            rows, total = await announcement_dao.list_page(session, page, page_size)
        return AdminPage(rows, total, page, page_size)

    async def create(self, actor: AdminActor, body: str, request: Request | None = None) -> int:
        """发布公告（立即生效）。

        Returns:
            新公告的 id。

        Raises:
            AdminForbiddenError: 没有 ``announcement.manage``。
            InvalidInputError: 正文为空或超长。
        """
        text = clean_announcement_body(body)
        actor_row = await load_actor(self._session_factory, actor.id, Permission.ANNOUNCEMENT_MANAGE)
        now = now_millis()
        announcement = Announcement(
            body=text, is_active=True, created_by=actor_row.id, gmt_create=now, gmt_modified=now
        )
        async with self._session_factory() as session:
            announcement = await announcement_dao.insert_announcement(session, announcement)
            announcement_id = announcement.id
            await self._audit.record_in(
                session,
                AuditAction.ANNOUNCEMENT_CREATE,
                actor=actor_row,
                detail={"announcement_id": announcement_id},
                request=request,
            )
            await session.commit()
        logger.info("announcement created: actor=%s id=%s", actor_row.id, announcement_id)
        return announcement_id

    async def toggle(self, actor: AdminActor, announcement_id: int, request: Request | None = None) -> bool:
        """启用 / 停用公告（取反）。

        Returns:
            切换后是否生效。

        Raises:
            AdminForbiddenError: 没有 ``announcement.manage``。
            AdminTargetNotFoundError: 公告不存在。
        """
        actor_row = await load_actor(self._session_factory, actor.id, Permission.ANNOUNCEMENT_MANAGE)
        async with self._session_factory() as session:
            announcement = await announcement_dao.get_announcement(session, announcement_id)
            if announcement is None:
                raise AdminTargetNotFoundError(str(announcement_id))
            is_active = not announcement.is_active
            await announcement_dao.set_active(session, announcement_id, is_active=is_active, now=now_millis())
            await self._audit.record_in(
                session,
                AuditAction.ANNOUNCEMENT_UPDATE,
                actor=actor_row,
                detail={"announcement_id": announcement_id, "is_active": is_active},
                request=request,
            )
            await session.commit()
        return is_active

    async def delete(self, actor: AdminActor, announcement_id: int, request: Request | None = None) -> None:
        """删除公告。

        Raises:
            AdminForbiddenError: 没有 ``announcement.manage``。
            AdminTargetNotFoundError: 公告不存在。
        """
        actor_row = await load_actor(self._session_factory, actor.id, Permission.ANNOUNCEMENT_MANAGE)
        async with self._session_factory() as session:
            if not await announcement_dao.delete_announcement(session, announcement_id):
                raise AdminTargetNotFoundError(str(announcement_id))
            await self._audit.record_in(
                session,
                AuditAction.ANNOUNCEMENT_DELETE,
                actor=actor_row,
                detail={"announcement_id": announcement_id},
                request=request,
            )
            await session.commit()
