"""app setting

Revision ID: 35ab0a3f282f
Revises: 58fe4435d706
Create Date: 2026-12-11 16:40:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "35ab0a3f282f"
down_revision: str | Sequence[str] | None = "58fe4435d706"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "app_setting",
        sa.Column("key", sa.String(length=64), nullable=False),
        sa.Column("value", sa.Text(), nullable=False),
        sa.Column("gmt_create", sa.BigInteger(), nullable=False),
        sa.Column("gmt_modified", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("key"),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table("app_setting")
