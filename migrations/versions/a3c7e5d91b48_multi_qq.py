"""multi qq: up to three qq accounts per user

一个账号可以接多个 QQ（``docs/design/multi-user/CONTRACT-P2-multi-qq.md``）。

Revision ID: a3c7e5d91b48
Revises: f4d2b8a7c130
Create Date: 2026-12-22

升级：

1. 建 ``user_qq``（QQ 档案）、``user_qq_group``（取代 ``sync_cursor``）、``raw_message_qq``（消息来源）。
2. 有槽位、群、消息或游标的用户各建一条 ``seq = 1`` 的档案；号码还不知道，留空，下次登录时填上。
3. ``qq_slot`` 去掉「一人一个槽位」的唯一约束，加 ``ordinal``、``user_qq_id``、``is_token_sync_pending``；
   已占用的槽位是位置 1，指向第 2 步的档案。
4. ``sync_cursor`` 搬进 ``user_qq_group``，没有游标的群也补一行；然后删掉 ``sync_cursor``。
5. 每条已有的消息补一行来源。

降级：有用户占着两个以上槽位时拒绝，先释放再降级。同步进度取该用户各 QQ 里最小的那个：宁可重复拉取，也不漏。
0 是「没有同步过」而不是进度，不参与比较，否则补漏会只取最近一页。来源与备注名随表删除。
"""

import time
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a3c7e5d91b48"
down_revision: str | Sequence[str] | None = "f4d2b8a7c130"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

MILLIS_PER_SECOND = 1000
FIRST_NUMBER = 1
"""迁移建的档案编号与已占用槽位的位置都从 1 开始。"""
LABEL_LENGTH = 32

slot_table = sa.table(
    "qq_slot",
    sa.column("id", sa.Integer()),
    sa.column("user_id", sa.Integer()),
    sa.column("ordinal", sa.Integer()),
    sa.column("user_qq_id", sa.Integer()),
)
group_table = sa.table("group_info", sa.column("user_id", sa.Integer()), sa.column("group_id", sa.BigInteger()))
message_table = sa.table("raw_message", sa.column("id", sa.Integer()), sa.column("user_id", sa.Integer()))
cursor_table = sa.table(
    "sync_cursor",
    sa.column("user_id", sa.Integer()),
    sa.column("group_id", sa.BigInteger()),
    sa.column("last_message_seq", sa.BigInteger()),
    sa.column("last_notice_at", sa.BigInteger()),
    sa.column("gmt_modified", sa.BigInteger()),
)
qq_table = sa.table(
    "user_qq",
    sa.column("id", sa.Integer()),
    sa.column("user_id", sa.Integer()),
    sa.column("seq", sa.Integer()),
    sa.column("gmt_create", sa.BigInteger()),
    sa.column("gmt_modified", sa.BigInteger()),
)
qq_group_table = sa.table(
    "user_qq_group",
    sa.column("user_qq_id", sa.Integer()),
    sa.column("group_id", sa.BigInteger()),
    sa.column("is_joined", sa.Boolean()),
    sa.column("last_message_seq", sa.BigInteger()),
    sa.column("last_notice_at", sa.BigInteger()),
    sa.column("gmt_modified", sa.BigInteger()),
)
source_table = sa.table(
    "raw_message_qq", sa.column("raw_message_id", sa.Integer()), sa.column("user_qq_id", sa.Integer())
)


class MultipleSlotsError(RuntimeError):
    """有用户占着两个以上槽位，旧版本的表结构放不下。"""


def _now_millis() -> int:
    return int(time.time() * MILLIS_PER_SECOND)


def _create_tables() -> None:
    op.create_table(
        "user_qq",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("user_id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("self_id", sa.BigInteger(), nullable=True),
        sa.Column("label", sa.String(LABEL_LENGTH), nullable=True),
        sa.Column("gmt_create", sa.BigInteger(), nullable=False),
        sa.Column("gmt_modified", sa.BigInteger(), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["app_user.id"], name="fk_user_qq_user_id", ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", "seq", name="uq_user_qq_user_seq"),
        sa.UniqueConstraint("user_id", "self_id", name="uq_user_qq_user_self"),
    )
    op.create_table(
        "user_qq_group",
        sa.Column("user_qq_id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("group_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("is_joined", sa.Boolean(), nullable=False),
        sa.Column("last_message_seq", sa.BigInteger(), nullable=False),
        sa.Column("last_notice_at", sa.BigInteger(), nullable=False),
        sa.Column("gmt_modified", sa.BigInteger(), nullable=False),
        sa.ForeignKeyConstraint(["user_qq_id"], ["user_qq.id"], name="fk_user_qq_group_user_qq_id", ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("user_qq_id", "group_id", name="pk_user_qq_group"),
    )
    op.create_table(
        "raw_message_qq",
        sa.Column("raw_message_id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("user_qq_id", sa.Integer(), autoincrement=False, nullable=False),
        sa.ForeignKeyConstraint(
            ["raw_message_id"], ["raw_message.id"], name="fk_raw_message_qq_raw_message_id", ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["user_qq_id"], ["user_qq.id"], name="fk_raw_message_qq_user_qq_id", ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("raw_message_id", "user_qq_id", name="pk_raw_message_qq"),
    )
    op.create_index("idx_raw_message_qq_qq_message", "raw_message_qq", ["user_qq_id", "raw_message_id"])


def _insert_first_accounts(now: int) -> None:
    owners = sa.union(
        sa.select(slot_table.c.user_id).where(slot_table.c.user_id.is_not(None)),
        sa.select(group_table.c.user_id),
        sa.select(message_table.c.user_id),
        sa.select(cursor_table.c.user_id),
    ).subquery()
    op.execute(
        qq_table.insert().from_select(
            ["user_id", "seq", "gmt_create", "gmt_modified"],
            sa.select(
                owners.c.user_id,
                sa.literal(FIRST_NUMBER, sa.Integer()),
                sa.literal(now, sa.BigInteger()),
                sa.literal(now, sa.BigInteger()),
            ),
        )
    )


def _move_cursors(now: int) -> None:
    columns = ["user_qq_id", "group_id", "is_joined", "last_message_seq", "last_notice_at", "gmt_modified"]
    is_mine = qq_table.c.user_id == cursor_table.c.user_id
    op.execute(
        qq_group_table.insert().from_select(
            columns,
            sa.select(
                qq_table.c.id,
                cursor_table.c.group_id,
                sa.true(),
                cursor_table.c.last_message_seq,
                cursor_table.c.last_notice_at,
                cursor_table.c.gmt_modified,
            ).select_from(cursor_table.join(qq_table, is_mine)),
        )
    )
    has_cursor = sa.exists().where(
        cursor_table.c.user_id == group_table.c.user_id, cursor_table.c.group_id == group_table.c.group_id
    )
    never_synced = sa.literal(0, sa.BigInteger())
    op.execute(
        qq_group_table.insert().from_select(
            columns,
            sa.select(
                qq_table.c.id,
                group_table.c.group_id,
                sa.true(),
                never_synced,
                never_synced,
                sa.literal(now, sa.BigInteger()),
            )
            .select_from(group_table.join(qq_table, qq_table.c.user_id == group_table.c.user_id))
            .where(~has_cursor),
        )
    )


def upgrade() -> None:
    """Upgrade schema."""
    now = _now_millis()
    _create_tables()
    _insert_first_accounts(now)
    with op.batch_alter_table("qq_slot") as batch_op:
        batch_op.drop_constraint("uq_qq_slot_user", type_="unique")
        batch_op.add_column(sa.Column("ordinal", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("user_qq_id", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("is_token_sync_pending", sa.Boolean(), server_default=sa.false(), nullable=False))
        batch_op.create_foreign_key("fk_qq_slot_user_qq_id", "user_qq", ["user_qq_id"], ["id"], ondelete="SET NULL")
        batch_op.create_unique_constraint("uq_qq_slot_user_ordinal", ["user_id", "ordinal"])
        batch_op.create_unique_constraint("uq_qq_slot_user_qq", ["user_qq_id"])
    first_qq = sa.select(qq_table.c.id).where(qq_table.c.user_id == slot_table.c.user_id).scalar_subquery()
    op.execute(
        slot_table.update()
        .where(slot_table.c.user_id.is_not(None))
        .values(ordinal=sa.literal(FIRST_NUMBER, sa.Integer()), user_qq_id=first_qq)
    )
    _move_cursors(now)
    op.drop_table("sync_cursor")
    op.execute(
        source_table.insert().from_select(
            ["raw_message_id", "user_qq_id"],
            sa.select(message_table.c.id, qq_table.c.id).select_from(
                message_table.join(qq_table, qq_table.c.user_id == message_table.c.user_id)
            ),
        )
    )


def _refuse_multiple_slots() -> None:
    """
    Raises:
        MultipleSlotsError: 有用户占着两个以上槽位。
    """
    crowded = (
        sa.select(slot_table.c.user_id)
        .where(slot_table.c.user_id.is_not(None))
        .group_by(slot_table.c.user_id)
        .having(sa.func.count() > 1)
        .order_by(slot_table.c.user_id)
    )
    user_ids = list(op.get_bind().execute(crowded).scalars())
    if user_ids:
        raise MultipleSlotsError(f"有用户占着两个以上槽位，请先释放到每人一个再降级，user_id={user_ids}")


def _lowest_progress(column: sa.ColumnElement[int]) -> sa.ColumnElement[int]:
    return sa.func.coalesce(sa.func.min(sa.case((column > 0, column))), 0)


def downgrade() -> None:
    """Downgrade schema.

    Raises:
        MultipleSlotsError: 有用户占着两个以上槽位。
    """
    _refuse_multiple_slots()
    op.create_table(
        "sync_cursor",
        sa.Column("user_id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("group_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("last_message_seq", sa.BigInteger(), nullable=False),
        sa.Column("last_notice_at", sa.BigInteger(), nullable=False),
        sa.Column("gmt_modified", sa.BigInteger(), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["app_user.id"], name="fk_sync_cursor_user_id", ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("user_id", "group_id", name="pk_sync_cursor"),
    )
    progress = qq_group_table.c
    is_synced = sa.or_(progress.last_message_seq > 0, progress.last_notice_at > 0)
    op.execute(
        cursor_table.insert().from_select(
            ["user_id", "group_id", "last_message_seq", "last_notice_at", "gmt_modified"],
            sa.select(
                qq_table.c.user_id,
                progress.group_id,
                _lowest_progress(progress.last_message_seq),
                _lowest_progress(progress.last_notice_at),
                sa.func.max(progress.gmt_modified),
            )
            .select_from(qq_group_table.join(qq_table, qq_table.c.id == progress.user_qq_id))
            .where(is_synced)
            .group_by(qq_table.c.user_id, progress.group_id),
        )
    )
    with op.batch_alter_table("qq_slot") as batch_op:
        batch_op.drop_constraint("uq_qq_slot_user_qq", type_="unique")
        batch_op.drop_constraint("uq_qq_slot_user_ordinal", type_="unique")
        batch_op.drop_constraint("fk_qq_slot_user_qq_id", type_="foreignkey")
        batch_op.drop_column("is_token_sync_pending")
        batch_op.drop_column("user_qq_id")
        batch_op.drop_column("ordinal")
        batch_op.create_unique_constraint("uq_qq_slot_user", ["user_id"])
    op.drop_index("idx_raw_message_qq_qq_message", table_name="raw_message_qq")
    op.drop_table("raw_message_qq")
    op.drop_table("user_qq_group")
    op.drop_table("user_qq")
