"""app_user 表数据访问。

这里的函数按目标账号 id 操作，本身不做权限与等级校验：调用方（``AuthService`` / ``UserAdminService``）负责。
状态与角色的变更一律用带条件的 UPDATE，判断与写入在同一条语句里，不依赖 SQLite 的单写者串行。
"""

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from enum import StrEnum

from sqlalchemy import ColumnElement, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.consts.auth_consts import IDENTIFIER_EMAIL_MARKER, Role, UserStatus
from note_cue.dao.errors import wrap_dao_errors
from note_cue.model.account_orm import AppUser


class UserSort(StrEnum):
    """管理端用户列表的排序：字段名，倒序在前面加 ``-``。取值就是查询参数的白名单。"""

    CREATED = "created"
    CREATED_DESC = "-created"
    LAST_LOGIN = "last_login"
    LAST_LOGIN_DESC = "-last_login"
    USERNAME = "username"
    USERNAME_DESC = "-username"


@dataclass(frozen=True, slots=True)
class UserQuery:
    """管理端用户列表的查询条件（Query 对象）。分页参数与关键词长度由 Web 层校验上限。"""

    status: UserStatus | None
    role: Role | None
    keyword: str
    """按用户名、昵称、邮箱包含匹配（不区分大小写）；空串表示不限。"""
    page: int
    page_size: int
    sort: UserSort = UserSort.CREATED_DESC


# 注册先后就是 id 的先后。没登录过的显式排最后：SQLite 与 PostgreSQL 对 NULL 的缺省顺序不同
_SORT_COLUMNS: dict[UserSort, ColumnElement] = {
    UserSort.CREATED: AppUser.id.asc(),
    UserSort.CREATED_DESC: AppUser.id.desc(),
    UserSort.LAST_LOGIN: AppUser.last_login_at.asc().nulls_last(),
    UserSort.LAST_LOGIN_DESC: AppUser.last_login_at.desc().nulls_last(),
    UserSort.USERNAME: AppUser.username.asc(),
    UserSort.USERNAME_DESC: AppUser.username.desc(),
}


@wrap_dao_errors
async def get_user(session: AsyncSession, user_id: int) -> AppUser | None:
    """按 id 查询账号。"""
    return await session.scalar(select(AppUser).where(AppUser.id == user_id))


@wrap_dao_errors
async def get_by_username(session: AsyncSession, username: str) -> AppUser | None:
    """按用户名查询（转小写后精确匹配）。"""
    return await session.scalar(select(AppUser).where(AppUser.username == username.lower()))


@wrap_dao_errors
async def get_by_email(session: AsyncSession, email: str) -> AppUser | None:
    """按邮箱查询（转小写后精确匹配）。"""
    return await session.scalar(select(AppUser).where(AppUser.email == email.lower()))


@wrap_dao_errors
async def get_by_identifier(session: AsyncSession, identifier: str) -> AppUser | None:
    """按登录标识查询：含 ``@`` 按邮箱查，否则按用户名查；都转小写。"""
    lowered = identifier.strip().lower()
    column = AppUser.email if IDENTIFIER_EMAIL_MARKER in lowered else AppUser.username
    return await session.scalar(select(AppUser).where(column == lowered))


@wrap_dao_errors
async def get_by_calendar_token_hash(session: AsyncSession, token_hash: str) -> AppUser | None:
    """按日历订阅 token 的摘要查询账号。"""
    return await session.scalar(select(AppUser).where(AppUser.calendar_token_hash == token_hash))


@wrap_dao_errors
async def get_owner(session: AsyncSession) -> AppUser | None:
    """唯一的 owner 账号；按 id 取最早的一个。"""
    statement = select(AppUser).where(AppUser.role == Role.OWNER).order_by(AppUser.id).limit(1)
    return await session.scalar(statement)


@wrap_dao_errors
async def insert_user(session: AsyncSession, user: AppUser) -> AppUser:
    """新增账号并刷新出 id（调用方负责提交）。用户名与邮箱由调用方转好小写；重复时因唯一约束失败。"""
    session.add(user)
    await session.flush()
    return user


@wrap_dao_errors
async def list_active_user_ids(session: AsyncSession) -> list[int]:
    """全部 ``active`` 账号的 id，按 id 升序（调度遍历用）。"""
    statement = select(AppUser.id).where(AppUser.status == UserStatus.ACTIVE).order_by(AppUser.id)
    return list(await session.scalars(statement))


def _user_filters(query: UserQuery) -> list[ColumnElement[bool]]:
    conditions: list[ColumnElement[bool]] = []
    if query.status is not None:
        conditions.append(AppUser.status == query.status)
    if query.role is not None:
        conditions.append(AppUser.role == query.role)
    if query.keyword:
        lowered = query.keyword.lower()
        conditions.append(
            or_(
                func.lower(AppUser.username).contains(lowered, autoescape=True),
                func.lower(AppUser.nickname).contains(lowered, autoescape=True),
                func.lower(AppUser.email).contains(lowered, autoescape=True),
            )
        )
    return conditions


@wrap_dao_errors
async def list_users_page(session: AsyncSession, query: UserQuery) -> tuple[list[AppUser], int]:
    """分页列出账号（管理端），按 ``query.sort`` 排序，缺省新注册的在前；并列的再按 id 倒序，翻页不重不漏。

    Returns:
        (当前页账号, 符合条件的总数)。
    """
    conditions = _user_filters(query)
    total = int(await session.scalar(select(func.count()).select_from(AppUser).where(*conditions)) or 0)
    statement = (
        select(AppUser)
        .where(*conditions)
        .order_by(_SORT_COLUMNS[query.sort], AppUser.id.desc())
        .offset((query.page - 1) * query.page_size)
        .limit(query.page_size)
    )
    return list(await session.scalars(statement)), total


@wrap_dao_errors
async def list_by_ids(session: AsyncSession, user_ids: Collection[int]) -> list[AppUser]:
    """按 id 批量取账号（管理端显示邀请人、审批人用），按 id 升序。"""
    if not user_ids:
        return []
    statement = select(AppUser).where(AppUser.id.in_(sorted(user_ids))).order_by(AppUser.id)
    return list(await session.scalars(statement))


@wrap_dao_errors
async def count_by_status(session: AsyncSession) -> dict[str, int]:
    """各状态账号数量。"""
    rows = await session.execute(select(AppUser.status, func.count()).group_by(AppUser.status))
    return {status: count for status, count in rows}


async def _update_user(session: AsyncSession, conditions: Sequence[ColumnElement[bool]], values: dict) -> bool:
    statement = update(AppUser).where(*conditions).values(values).execution_options(synchronize_session=False)
    return (await session.execute(statement)).rowcount > 0


@wrap_dao_errors
async def change_status(
    session: AsyncSession,
    user_id: int,
    *,
    from_statuses: Sequence[UserStatus],
    to_status: UserStatus,
    now: int,
    approved_by: int | None = None,
) -> bool:
    """当前状态在 ``from_statuses`` 之内且不是 owner 时，改为 ``to_status``（调用方负责提交）。

    状态变更同时把 ``session_version`` 加一（禁用、拒绝后旧会话立即失效）。``approved_by`` 非空时
    一并写入审批人与审批时间。

    Returns:
        是否更新了；False 表示账号不存在、是 owner，或当前状态不允许这个流转。
    """
    values: dict = {"status": to_status, "session_version": AppUser.session_version + 1, "gmt_modified": now}
    if approved_by is not None:
        values.update(approved_by=approved_by, approved_at=now)
    conditions = [AppUser.id == user_id, AppUser.role != Role.OWNER, AppUser.status.in_(list(from_statuses))]
    return await _update_user(session, conditions, values)


@wrap_dao_errors
async def bump_session_version(session: AsyncSession, user_id: int, now: int) -> bool:
    """会话版本号加一：该用户的全部会话失效（调用方负责提交）。

    Returns:
        是否更新了；False 表示账号不存在。
    """
    values = {"session_version": AppUser.session_version + 1, "gmt_modified": now}
    return await _update_user(session, [AppUser.id == user_id], values)


@wrap_dao_errors
async def update_password_hash(
    session: AsyncSession, user_id: int, password_hash: str, *, must_change_password: bool, now: int
) -> bool:
    """写入新的口令哈希并把会话版本号加一（所有设备下线，调用方随后可为当前请求重新 ``start_session``）。

    Returns:
        是否更新了；False 表示账号不存在。
    """
    values = {
        "password_hash": password_hash,
        "must_change_password": must_change_password,
        "session_version": AppUser.session_version + 1,
        "gmt_modified": now,
    }
    return await _update_user(session, [AppUser.id == user_id], values)


@wrap_dao_errors
async def initialize_owner(session: AsyncSession, *, username: str, email: str, password_hash: str, now: int) -> bool:
    """owner 还没有口令时，一次写入用户名、邮箱（转小写）与口令哈希（调用方负责提交）。节点首次建管理员用。

    Returns:
        是否更新了；False 表示没有 owner，或已经有口令（并发提交时只有一个得到 True）。
        用户名或邮箱与别的账号重复时因唯一约束失败。
    """
    values = {
        "username": username.lower(),
        "email": email.lower(),
        "is_email_verified": False,
        "password_hash": password_hash,
        "must_change_password": False,
        "session_version": AppUser.session_version + 1,
        "gmt_modified": now,
    }
    return await _update_user(session, [AppUser.role == Role.OWNER, AppUser.password_hash == ""], values)


@wrap_dao_errors
async def rehash_password(session: AsyncSession, user_id: int, old_hash: str, new_hash: str, now: int) -> bool:
    """哈希参数升级后无感替换口令哈希：只在库里仍是 ``old_hash`` 时写入，不动会话版本号。

    Returns:
        是否更新了。
    """
    values = {"password_hash": new_hash, "gmt_modified": now}
    return await _update_user(session, [AppUser.id == user_id, AppUser.password_hash == old_hash], values)


@wrap_dao_errors
async def change_role(
    session: AsyncSession, user_id: int, *, from_roles: Collection[Role], to_role: Role, now: int
) -> bool:
    """当前角色在 ``from_roles`` 之内时改为 ``to_role``，并把会话版本号加一（调用方负责提交）。

    Returns:
        是否更新了；False 表示账号不存在或当前角色不在允许范围内。
    """
    values = {"role": to_role, "session_version": AppUser.session_version + 1, "gmt_modified": now}
    return await _update_user(session, [AppUser.id == user_id, AppUser.role.in_(sorted(from_roles))], values)


@wrap_dao_errors
async def transfer_owner(session: AsyncSession, from_user_id: int, to_user_id: int, now: int) -> bool:
    """转让 owner：目标（须为 active）升为 owner，原 owner 降为 admin；两步在调用方的同一事务里（调用方负责提交）。

    任一步没有命中都返回 False，调用方应回滚。

    Returns:
        两步是否都成功。
    """
    promote = {"role": Role.OWNER, "session_version": AppUser.session_version + 1, "gmt_modified": now}
    target = [AppUser.id == to_user_id, AppUser.role != Role.OWNER, AppUser.status == UserStatus.ACTIVE]
    if not await _update_user(session, target, promote):
        return False
    demote = {"role": Role.ADMIN, "session_version": AppUser.session_version + 1, "gmt_modified": now}
    return await _update_user(session, [AppUser.id == from_user_id, AppUser.role == Role.OWNER], demote)


@wrap_dao_errors
async def update_identity(
    session: AsyncSession, user_id: int, *, username: str, email: str, nickname: str, now: int
) -> bool:
    """改用户名、邮箱、昵称（用户名与邮箱转小写存；改邮箱的调用方负责把 ``is_email_verified`` 置假）。

    Returns:
        是否更新了；False 表示账号不存在。重复的用户名 / 邮箱因唯一约束失败。
    """
    values = {"username": username.lower(), "email": email.lower(), "nickname": nickname, "gmt_modified": now}
    return await _update_user(session, [AppUser.id == user_id], values)


@wrap_dao_errors
async def set_email_verified(session: AsyncSession, user_id: int, *, is_verified: bool, now: int) -> bool:
    """设置邮箱是否已验证。"""
    return await _update_user(session, [AppUser.id == user_id], {"is_email_verified": is_verified, "gmt_modified": now})


@wrap_dao_errors
async def set_totp(
    session: AsyncSession, user_id: int, *, cipher: str | None, recovery_code_hashes: list[str], now: int
) -> bool:
    """开启（``cipher`` 为 TOTP 密钥的密文）或关闭（None）TOTP，同时替换恢复码摘要、清空最近使用的时间步。

    开启时带条件：只在还没开启时写入（已开启的不能被另一份待绑定密钥覆盖），返回 False 表示没写。
    """
    values = {
        "totp_secret": cipher,
        "totp_last_step": None,
        "recovery_code_hashes": recovery_code_hashes,
        "gmt_modified": now,
    }
    conditions = [AppUser.id == user_id]
    if cipher is not None:
        conditions.append(AppUser.totp_secret.is_(None))
    return await _update_user(session, conditions, values)


@wrap_dao_errors
async def advance_totp_step(session: AsyncSession, user_id: int, step: int, now: int) -> bool:
    """记下验证通过的 TOTP 时间步；只有比库里记录的更新时才写入（防重放，带条件的 UPDATE）。

    不改 ``gmt_modified``：它是恢复码乐观锁的版本。

    Returns:
        True 表示这个时间步第一次使用；False 表示已经用过（重放）或账号不存在。
    """
    is_newer = or_(AppUser.totp_last_step.is_(None), AppUser.totp_last_step < step)
    return await _update_user(session, [AppUser.id == user_id, is_newer], {"totp_last_step": step})


@wrap_dao_errors
async def replace_recovery_codes(
    session: AsyncSession, user_id: int, hashes: list[str], *, expected_modified: int, now: int
) -> bool:
    """用掉一个恢复码后写回剩余摘要；只在 ``gmt_modified`` 仍等于读出时的值时写入（乐观锁，防并发重复使用）。

    Returns:
        是否写入了；False 表示期间账号被改过，调用方应当按失败处理。
    """
    conditions = [AppUser.id == user_id, AppUser.gmt_modified == expected_modified]
    return await _update_user(session, conditions, {"recovery_code_hashes": hashes, "gmt_modified": now})


@wrap_dao_errors
async def set_calendar_token_hash(session: AsyncSession, user_id: int, token_hash: str | None, now: int) -> bool:
    """设置（或清除）日历订阅 token 的摘要。"""
    values = {"calendar_token_hash": token_hash, "gmt_modified": now}
    return await _update_user(session, [AppUser.id == user_id], values)


@wrap_dao_errors
async def touch_last_login(session: AsyncSession, user_id: int, now: int) -> None:
    """记录最近登录时间（不改 ``gmt_modified``：它是恢复码乐观锁的版本）。"""
    await _update_user(session, [AppUser.id == user_id], {"last_login_at": now})


@wrap_dao_errors
async def delete_user(session: AsyncSession, user_id: int) -> bool:
    """删除账号（owner 除外）；业务数据经外键 ON DELETE CASCADE 一并删除（调用方负责提交）。

    Returns:
        是否删除了；False 表示账号不存在或是 owner。
    """
    statement = delete(AppUser).where(AppUser.id == user_id, AppUser.role != Role.OWNER)
    return (await session.execute(statement)).rowcount > 0


@wrap_dao_errors
async def lock_user(session: AsyncSession, user_id: int) -> None:
    """占住该用户的账号行直到事务结束，让「先数数量再写入」（群数上限、邀请码上限）在并发下串行。

    用不改变任何值的 UPDATE，而不是 ``SELECT ... FOR UPDATE``：后者在 SQLite 上不起作用。
    """
    statement = (
        update(AppUser)
        .where(AppUser.id == user_id)
        .values(gmt_modified=AppUser.gmt_modified)
        .execution_options(synchronize_session=False)
    )
    await session.execute(statement)
