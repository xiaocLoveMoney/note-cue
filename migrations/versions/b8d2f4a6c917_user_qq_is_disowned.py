"""user_qq.is_disowned

停用的 QQ 可以标为「不再是我的号」，之后 @ 它不再算「@我」。已有的档案默认仍是本人的。

Revision ID: b8d2f4a6c917
Revises: a3c7e5d91b48
Create Date: 2026-12-22

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b8d2f4a6c917"
down_revision: str | Sequence[str] | None = "a3c7e5d91b48"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    with op.batch_alter_table("user_qq") as batch_op:
        batch_op.add_column(sa.Column("is_disowned", sa.Boolean(), server_default=sa.false(), nullable=False))


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table("user_qq") as batch_op:
        batch_op.drop_column("is_disowned")
