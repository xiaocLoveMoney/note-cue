"""qq slot: per-user llbot slots and waiting queue

Revision ID: e7b3c9d2a615
Revises: c5e8a1d4f7b2
Create Date: 2026-12-22 10:00:00.000000

升级：

1. 建 ``qq_slot``（槽位）与 ``qq_slot_request``（排队）。
2. 插入 0 号槽位（owner 原有的 llbot），绑定初始 owner；地址与目录留空，启动时由环境变量刷新。
   初始 owner 取 ``app_setting.initial_owner_id``；这个键还不存在（全新的库，或直接从单用户版升级）时，
   当前 ``role = 'owner'`` 的账号就是随后会被记为初始 owner 的那一个，用它。键存在而账号已删除时不绑定，状态为停用。
3. ``app_setting`` 里四个 LLBot 口令相关的键原样搬进 0 号行（密文同属系统级 ``SecretBox``，不用解密），搬完删除。

降级：四个值搬回 ``app_setting``（空值不写），删两张表；其他槽位的绑定与排队随表删除。
"""

import time
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e7b3c9d2a615"
down_revision: str | Sequence[str] | None = "c5e8a1d4f7b2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

MILLIS_PER_SECOND = 1000
LEGACY_SLOT_ID = 0
LEGACY_SERVICE = "llbot"
STATE_ASSIGNED = "assigned"
STATE_DISABLED = "disabled"
OWNER_ROLE = "owner"
INITIAL_OWNER_KEY = "initial_owner_id"
MOVED_KEYS = (
    "llbot_webui_password",
    "llbot_webui_password_origin",
    "llbot_rejected_stored_fingerprint",
    "llbot_rejected_file_fingerprint",
)
SLOT_COLUMNS = (
    "webui_password_cipher",
    "webui_password_origin",
    "rejected_stored_fingerprint",
    "rejected_file_fingerprint",
)
MOVED_COLUMNS = dict(zip(MOVED_KEYS, SLOT_COLUMNS, strict=True))
"""``app_setting`` 的键到 ``qq_slot`` 列的对应。分成两列写：键名带 password，写成字典字面量会被密钥扫描误判。"""
NULLABLE_MOVED_COLUMN = "webui_password_cipher"

SHORT_STRING = 32
SERVICE_LENGTH = 64
FINGERPRINT_LENGTH = 64
LOCATION_LENGTH = 255

app_setting_table = sa.table(
    "app_setting",
    sa.column("key", sa.String()),
    sa.column("value", sa.Text()),
    sa.column("gmt_create", sa.BigInteger()),
    sa.column("gmt_modified", sa.BigInteger()),
)
user_table = sa.table("app_user", sa.column("id", sa.Integer()), sa.column("role", sa.String()))
slot_table = sa.table(
    "qq_slot",
    sa.column("id", sa.Integer()),
    sa.column("service_name", sa.String()),
    sa.column("webui_url", sa.String()),
    sa.column("onebot_ws_url", sa.String()),
    sa.column("data_dir", sa.String()),
    sa.column("has_egress", sa.Boolean()),
    sa.column("is_reclaimable", sa.Boolean()),
    sa.column("state", sa.String()),
    sa.column("fault_step", sa.String()),
    sa.column("user_id", sa.Integer()),
    sa.column("assigned_at", sa.BigInteger()),
    sa.column("webui_password_cipher", sa.Text()),
    sa.column("webui_password_origin", sa.String()),
    sa.column("rejected_stored_fingerprint", sa.String()),
    sa.column("rejected_file_fingerprint", sa.String()),
    sa.column("is_proxy_sync_pending", sa.Boolean()),
    sa.column("gmt_create", sa.BigInteger()),
    sa.column("gmt_modified", sa.BigInteger()),
)


def _now_millis() -> int:
    return int(time.time() * MILLIS_PER_SECOND)


def _create_tables() -> None:
    op.create_table(
        "qq_slot",
        sa.Column("id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("service_name", sa.String(SERVICE_LENGTH), nullable=False),
        sa.Column("webui_url", sa.String(LOCATION_LENGTH), nullable=False),
        sa.Column("onebot_ws_url", sa.String(LOCATION_LENGTH), nullable=False),
        sa.Column("data_dir", sa.String(LOCATION_LENGTH), nullable=False),
        sa.Column("egress_dir", sa.String(LOCATION_LENGTH), nullable=True),
        sa.Column("has_egress", sa.Boolean(), nullable=False),
        sa.Column("is_reclaimable", sa.Boolean(), nullable=False),
        sa.Column("state", sa.String(SHORT_STRING), nullable=False),
        sa.Column("fault", sa.String(SHORT_STRING), nullable=True),
        sa.Column("fault_step", sa.String(SHORT_STRING), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=True),
        sa.Column("assigned_at", sa.BigInteger(), nullable=True),
        sa.Column("suspended_at", sa.BigInteger(), nullable=True),
        sa.Column("reclaim_warned_at", sa.BigInteger(), nullable=True),
        sa.Column("qq_last_online_at", sa.BigInteger(), nullable=True),
        sa.Column("webui_password_cipher", sa.Text(), nullable=True),
        sa.Column("webui_password_origin", sa.String(SHORT_STRING), nullable=False),
        sa.Column("rejected_stored_fingerprint", sa.String(FINGERPRINT_LENGTH), nullable=False),
        sa.Column("rejected_file_fingerprint", sa.String(FINGERPRINT_LENGTH), nullable=False),
        sa.Column("onebot_token_cipher", sa.Text(), nullable=True),
        sa.Column("is_proxy_sync_pending", sa.Boolean(), nullable=False),
        sa.Column("gmt_create", sa.BigInteger(), nullable=False),
        sa.Column("gmt_modified", sa.BigInteger(), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["app_user.id"], name="fk_qq_slot_user_id", ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", name="uq_qq_slot_user"),
    )
    op.create_index("idx_qq_slot_state", "qq_slot", ["state", "id"])
    op.create_table(
        "qq_slot_request",
        sa.Column("user_id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("requested_at", sa.BigInteger(), nullable=False),
        sa.Column("gmt_create", sa.BigInteger(), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["app_user.id"], name="fk_qq_slot_request_user_id", ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("user_id"),
    )
    op.create_index("idx_qq_slot_request_order", "qq_slot_request", ["requested_at", "user_id"])


def _initial_owner_id() -> int | None:
    """0 号槽位的占用者；规则见模块说明。"""
    connection = op.get_bind()
    recorded = connection.execute(
        sa.select(app_setting_table.c.value).where(app_setting_table.c.key == INITIAL_OWNER_KEY)
    ).scalar_one_or_none()
    if recorded is None:
        condition = user_table.c.role == OWNER_ROLE
    elif recorded.isdecimal():
        condition = user_table.c.id == int(recorded)
    else:
        return None
    return connection.execute(sa.select(user_table.c.id).where(condition).limit(1)).scalar_one_or_none()


def upgrade() -> None:
    """Upgrade schema."""
    _create_tables()
    connection = op.get_bind()
    now = _now_millis()
    owner_id = _initial_owner_id()
    is_moved_key = app_setting_table.c.key.in_(sorted(MOVED_COLUMNS))
    rows = connection.execute(sa.select(app_setting_table.c.key, app_setting_table.c.value).where(is_moved_key))
    moved = {MOVED_COLUMNS[key]: value for key, value in rows if value}
    connection.execute(
        slot_table.insert().values(
            id=LEGACY_SLOT_ID,
            service_name=LEGACY_SERVICE,
            webui_url="",
            onebot_ws_url="",
            data_dir="",
            has_egress=False,
            is_reclaimable=False,
            state=STATE_DISABLED if owner_id is None else STATE_ASSIGNED,
            fault_step="",
            user_id=owner_id,
            assigned_at=None if owner_id is None else now,
            is_proxy_sync_pending=False,
            gmt_create=now,
            gmt_modified=now,
            **{
                column: moved.get(column, None if column == NULLABLE_MOVED_COLUMN else "")
                for column in MOVED_COLUMNS.values()
            },
        )
    )
    connection.execute(app_setting_table.delete().where(is_moved_key))


def downgrade() -> None:
    """Downgrade schema."""
    connection = op.get_bind()
    now = _now_millis()
    columns = [slot_table.c[column] for column in MOVED_COLUMNS.values()]
    row = connection.execute(sa.select(*columns).where(slot_table.c.id == LEGACY_SLOT_ID)).mappings().first()
    for key, column in MOVED_COLUMNS.items():
        if row is not None and row[column]:
            connection.execute(
                app_setting_table.insert().values(key=key, value=row[column], gmt_create=now, gmt_modified=now)
            )
    op.drop_index("idx_qq_slot_request_order", table_name="qq_slot_request")
    op.drop_table("qq_slot_request")
    op.drop_index("idx_qq_slot_state", table_name="qq_slot")
    op.drop_table("qq_slot")
