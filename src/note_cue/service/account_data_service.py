"""账号数据：导出自己的数据、自助注销账号。

导出只含自己的事务、反馈、群分级、画像、QQ 档案（号码脱敏）、学习平台的作业与账号资料，不含任何密钥、口令哈希、
令牌摘要、TOTP 密钥、LLBot Auth Token，也不含学习平台的账号、密码与登录会话。
注销靠外键 ON DELETE CASCADE（``user_dao.delete_user``）删掉全部业务数据；owner 不可注销。
"""

from itertools import batched
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request

from note_cue.clock import now_millis
from note_cue.consts.auth_consts import AccountReleaseReason, AuditAction
from note_cue.consts.study_consts import StudyPlatform
from note_cue.dao import feedback_dao, group_dao, item_dao, study_dao, user_dao, user_qq_dao
from note_cue.dao.database import SessionFactory
from note_cue.manager.password_hasher import PasswordHasher
from note_cue.model.orm import Feedback, GroupInfo, NoticeItem, StudyAccount, UserQq
from note_cue.service.account_ports import (
    AccountLifecycleHooks,
    account_section,
    delete_own_account,
    verify_deletion,
)
from note_cue.service.account_ports import DeleteRequest as DeleteRequest
from note_cue.service.account_ports import DeleteResult as DeleteResult
from note_cue.service.audit_service import AuditActor, AuditService
from note_cue.service.profile_service import ProfileService
from note_cue.service.sanitizer import mask_id
from note_cue.service.totp_service import TotpService

EXPORT_FORMAT_VERSION = 3
"""导出 JSON 的格式版本，结构变了就加一。

版本 2 加了 ``qqs``，以及事务与群的 ``qq_seqs``；版本 3 加了 ``study`` 与事务的 ``origin``。
"""
EXPORT_SOURCE_BATCH_SIZE = 1000
"""每次查多少条事务的来源 QQ：编号逐个作为绑定参数传入，数据库对参数个数有上限。"""
MAX_EXPORT_ITEMS = 50_000
"""一次导出的事务条数上限（防无界查询；个人使用远到不了）。"""
MAX_EXPORT_FEEDBACK = 50_000
"""一次导出的反馈条数上限。"""
EXPORT_ITEM_FIELDS = (
    "id",
    "title",
    "summary",
    "category",
    "start_at",
    "deadline_at",
    "location",
    "action_required",
    "reason",
    "is_relevant",
    "is_direct",
    "confidence",
    "urgency",
    "status",
    "origin",
    "group_id",
    "reschedule_count",
    "previous_start_at",
    "previous_deadline_at",
    "gmt_create",
    "gmt_modified",
)
"""导出的事务字段（白名单）：不含来源原文与指纹。``origin`` 见 ``ItemOrigin``，不是群消息来的 ``group_id`` 为 null。"""
EXPORT_FEEDBACK_FIELDS = ("id", "item_id", "verdict", "expected", "gmt_create")
EXPORT_GROUP_FIELDS = ("group_id", "name", "note", "tier", "gmt_create", "gmt_modified")
EXPORT_STUDY_ACCOUNT_FIELDS = ("platform", "state", "bound_at", "last_success_at")
"""导出的学习平台账号字段（白名单）：账号、密码、会话的密文也不导出。"""
EXPORT_STUDY_TASK_FIELDS = (
    "course_name",
    "unit_name",
    "title",
    "edition",
    "state",
    "start_at",
    "deadline_at",
    "done_count",
    "total_count",
    "submitted_at",
    "return_count",
    "url",
    "item_id",
    "gmt_create",
    "gmt_modified",
)
"""导出的作业字段（白名单）：不含平台内部的键与同步过程用的计数。"""


def _pick(row: Any, fields: tuple[str, ...]) -> dict[str, Any]:
    return {name: getattr(row, name) for name in fields}


def _qq_section(account: UserQq) -> dict[str, Any]:
    """QQ 档案：只给账号内编号、备注名与脱敏号码；还不知道号码时 ``masked_id`` 为 None。"""
    return {
        "seq": account.seq,
        "label": account.label,
        "masked_id": None if account.self_id is None else mask_id(account.self_id),
    }


async def _study_section(session: AsyncSession, account: StudyAccount) -> dict[str, Any]:
    """一个学习平台：账号状态与作业列表。"""
    tasks = await study_dao.list_tasks(session, account.user_id, StudyPlatform(account.platform))
    return {
        **_pick(account, EXPORT_STUDY_ACCOUNT_FIELDS),
        "tasks": [_pick(task, EXPORT_STUDY_TASK_FIELDS) for task in tasks],
    }


class AccountDataService:
    """事务前台的账号数据服务（单例），实现 ``AccountDataPort``。"""

    def __init__(
        self,
        session_factory: SessionFactory,
        hasher: PasswordHasher,
        audit: AuditService,
        profiles: ProfileService,
        totp: TotpService,
        *,
        account_hooks: AccountLifecycleHooks | None = None,
    ) -> None:
        """
        Args:
            session_factory: 数据库会话工厂。
            hasher: 口令哈希器（注销要校验当前口令）。
            audit: 审计服务。
            profiles: 画像服务（导出画像）。
            totp: TOTP 服务（开了 TOTP 的账号注销时要验证码）。
            account_hooks: 注销时释放自己的全部 QQ 槽位；为空时跳过。
        """
        self._session_factory = session_factory
        self._hasher = hasher
        self._audit = audit
        self._profiles = profiles
        self._totp = totp
        self._account_hooks = account_hooks

    async def export(self, actor: AuditActor, request: Request | None = None) -> dict[str, Any]:
        """导出该用户的数据（JSON 可序列化），并写审计 ``account.export``。

        Args:
            actor: 当前用户（只导出他自己的数据）。
            request: 用来取来源 IP 写审计。

        Returns:
            ``{format_version, exported_at, account, profile, qqs, groups, items, feedback, study}``。
            ``qqs`` 是用过的 QQ（含已停用的）；事务的 ``qq_seqs`` 是收到它的 QQ，群的 ``qq_seqs`` 是现在在群里的 QQ，
            都是账号内编号，可为空。不是群消息来的事务 ``group_id`` 为 None、``qq_seqs`` 为空。
            ``study`` 每项是一个绑定了的学习平台：账号状态与作业列表，作业的 ``item_id`` 是它生成的事务。

        Raises:
            DAOError: 读写库失败。
        """
        user_id = actor.id
        async with self._session_factory() as session:
            user = await user_dao.get_user(session, user_id)
            items: list[NoticeItem] = await item_dao.list_all_for_export(session, user_id, MAX_EXPORT_ITEMS)
            feedback: list[Feedback] = await feedback_dao.list_for_export(session, user_id, MAX_EXPORT_FEEDBACK)
            groups: list[GroupInfo] = await group_dao.list_groups(session, user_id)
            accounts = await user_qq_dao.list_accounts(session, user_id)
            group_seqs = await user_qq_dao.map_group_seqs(session, user_id)
            item_seqs: dict[int, tuple[int, ...]] = {}
            for item_ids in batched((item.id for item in items), EXPORT_SOURCE_BATCH_SIZE):
                item_seqs |= await item_dao.map_item_qq_seqs(session, user_id, item_ids)
            study = [
                await _study_section(session, account) for account in await study_dao.list_accounts(session, user_id)
            ]
            await self._audit.record_in(session, AuditAction.ACCOUNT_EXPORT, actor=actor, request=request)
            await session.commit()
        profile = await self._profiles.get_profile(user_id)
        return {
            "format_version": EXPORT_FORMAT_VERSION,
            "exported_at": now_millis(),
            "account": account_section(user) if user is not None else {},
            "profile": profile.model_dump(mode="json"),
            "qqs": [_qq_section(account) for account in accounts],
            "groups": [
                {**_pick(group, EXPORT_GROUP_FIELDS), "qq_seqs": list(group_seqs.get(group.group_id, ()))}
                for group in groups
            ],
            "items": [
                {**_pick(item, EXPORT_ITEM_FIELDS), "qq_seqs": list(item_seqs.get(item.id, ()))} for item in items
            ],
            "feedback": [_pick(entry, EXPORT_FEEDBACK_FIELDS) for entry in feedback],
            "study": study,
        }

    async def delete_account(
        self, actor: AuditActor, form: DeleteRequest, request: Request | None = None
    ) -> DeleteResult:
        """自助注销：校验当前口令（开了 TOTP 的再校验验证码）后释放全部 QQ 槽位，再删除账号与全部数据。

        审计 ``account.delete`` 与删除在同一事务里；记录里的操作者 id 随账号删除被置空，名字快照保留。

        Raises:
            DAOError: 读写库失败。
        """
        refused = await verify_deletion(self._session_factory, self._hasher, self._totp, actor.id, form)
        if refused is not None:
            return refused
        if self._account_hooks is not None:
            await self._account_hooks.release_for_user(actor.id, reason=AccountReleaseReason.ACCOUNT_DELETED)
        return await delete_own_account(self._session_factory, self._audit, actor, request)
