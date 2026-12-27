"""item read / starred / snoozed state, manual items, reading pane setting

事务加已读、星标、延后三个状态；来源群改为可空（空即手动新建）；批量明细记下操作前的延后时间，供撤销恢复；
个人设置「板式」改为「阅读窗格」。

Revision ID: d7b4e8f1c203
Revises: c1f6a9e3d724
Create Date: 2026-12-23

"""

from collections.abc import Mapping, Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d7b4e8f1c203"
down_revision: str | Sequence[str] | None = "c1f6a9e3d724"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ITEM_TABLE = "notice_item"
BATCH_ITEM_TABLE = "bulk_batch_item"
STATUS_PENDING = "pending"
UNKNOWN_GROUP_ID = 0
"""降级后的列不允许为空：手动新建的事务没有来源群，填 0。"""

OLD_SETTING_KEY = "ui_layout"
NEW_SETTING_KEY = "reading_pane"
PANE_BY_LAYOUT = {"focus": "none", "triage": "right"}
LAYOUT_BY_PANE = {pane: layout for layout, pane in PANE_BY_LAYOUT.items()}

_item = sa.table(
    ITEM_TABLE,
    sa.column("status", sa.String()),
    sa.column("group_id", sa.BigInteger()),
    sa.column("read_at", sa.BigInteger()),
    sa.column("gmt_modified", sa.BigInteger()),
)
_setting = sa.table("user_setting", sa.column("key", sa.String()), sa.column("value", sa.Text()))


def _rename_setting(old_key: str, new_key: str, values: Mapping[str, str]) -> None:
    """设置项改名并换算取值；不认识的取值原样保留，读取时按缺省处理。"""
    op.execute(
        _setting.update()
        .where(_setting.c.key == old_key)
        .values(key=new_key, value=sa.case(values, value=_setting.c.value, else_=_setting.c.value))
    )


def upgrade() -> None:
    """Upgrade schema：已有事务里只有待确认的算未读，其余当作在最后一次改动时读过。"""
    with op.batch_alter_table(ITEM_TABLE) as batch_op:
        batch_op.add_column(sa.Column("read_at", sa.BigInteger(), nullable=True))
        batch_op.add_column(sa.Column("snoozed_until", sa.BigInteger(), nullable=True))
        batch_op.add_column(sa.Column("is_starred", sa.Boolean(), server_default=sa.false(), nullable=False))
        batch_op.alter_column("group_id", existing_type=sa.BigInteger(), nullable=True)
    op.execute(_item.update().where(_item.c.status != STATUS_PENDING).values(read_at=_item.c.gmt_modified))
    with op.batch_alter_table(BATCH_ITEM_TABLE) as batch_op:
        batch_op.add_column(sa.Column("previous_snoozed_until", sa.BigInteger(), nullable=True))
    _rename_setting(OLD_SETTING_KEY, NEW_SETTING_KEY, PANE_BY_LAYOUT)


def downgrade() -> None:
    """Downgrade schema：已读、星标、延后丢弃；手动新建的事务保留，来源群填 0。"""
    _rename_setting(NEW_SETTING_KEY, OLD_SETTING_KEY, LAYOUT_BY_PANE)
    with op.batch_alter_table(BATCH_ITEM_TABLE) as batch_op:
        batch_op.drop_column("previous_snoozed_until")
    op.execute(_item.update().where(_item.c.group_id.is_(None)).values(group_id=UNKNOWN_GROUP_ID))
    with op.batch_alter_table(ITEM_TABLE) as batch_op:
        batch_op.alter_column("group_id", existing_type=sa.BigInteger(), nullable=False)
        batch_op.drop_column("is_starred")
        batch_op.drop_column("snoozed_until")
        batch_op.drop_column("read_at")
