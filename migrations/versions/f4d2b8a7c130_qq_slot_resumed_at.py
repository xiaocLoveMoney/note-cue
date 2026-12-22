"""qq slot: remember when a suspended slot was last resumed

``qq_slot`` 加 ``resumed_at``：不活跃从「最近登录看板、QQ 最近在线、最近一次恢复」中最晚的算起，
刚恢复的槽位不会第二天又被暂停。
已有的行为空，按没有恢复过处理。

Revision ID: f4d2b8a7c130
Revises: e7b3c9d2a615
Create Date: 2026-12-22
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f4d2b8a7c130"
down_revision: str | Sequence[str] | None = "e7b3c9d2a615"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """加一列，不改数据。"""
    with op.batch_alter_table("qq_slot") as batch_op:
        batch_op.add_column(sa.Column("resumed_at", sa.BigInteger(), nullable=True))


def downgrade() -> None:
    """去掉这一列；恢复时间随之丢失。"""
    with op.batch_alter_table("qq_slot") as batch_op:
        batch_op.drop_column("resumed_at")
