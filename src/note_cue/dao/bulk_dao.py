"""bulk_batch / bulk_batch_item 表数据访问（按用户隔离）。

``bulk_batch_item`` 不带 ``user_id``：读取与删除都经 ``bulk_batch.user_id`` 校验归属。
"""

from collections.abc import Sequence

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.dao.errors import wrap_dao_errors
from note_cue.model.orm import BulkBatch, BulkBatchItem


@wrap_dao_errors
async def insert_batch(session: AsyncSession, batch: BulkBatch, entries: Sequence[BulkBatchItem]) -> BulkBatch:
    """新增批次及其明细并刷新出批次 id（调用方负责提交）。明细的 ``batch_id`` 由这里填上；
    批次的 ``user_id`` 由调用方填，明细里的事务也由调用方保证属于同一用户。
    """
    session.add(batch)
    await session.flush()
    for entry in entries:
        entry.batch_id = batch.id
    session.add_all(entries)
    await session.flush()
    return batch


@wrap_dao_errors
async def get_batch(session: AsyncSession, user_id: int, batch_id: int) -> BulkBatch | None:
    """按 id 查询该用户的批次；不存在或不是该用户的都返回 None。直接读库，覆盖会话里的旧对象。"""
    statement = select(BulkBatch).where(BulkBatch.user_id == user_id, BulkBatch.id == batch_id)
    return await session.scalar(statement.execution_options(populate_existing=True))


@wrap_dao_errors
async def list_entries(session: AsyncSession, user_id: int, batch_id: int) -> list[BulkBatchItem]:
    """该用户某个批次的全部明细。"""
    statement = (
        select(BulkBatchItem)
        .join(BulkBatch, BulkBatch.id == BulkBatchItem.batch_id)
        .where(BulkBatch.user_id == user_id, BulkBatchItem.batch_id == batch_id)
        .order_by(BulkBatchItem.item_id)
    )
    return list(await session.scalars(statement))


@wrap_dao_errors
async def claim_undo(session: AsyncSession, user_id: int, batch_id: int, created_after: int, now: int) -> bool:
    """把该用户的批次标记为已撤销：只有存在、没撤销过、且创建时间晚于 ``created_after`` 的才标记（调用方负责提交）。

    判断与写入在同一条 UPDATE 里，同一批次被并发撤销两次时只有一次能成功。

    Returns:
        是否标记成功。
    """
    statement = (
        update(BulkBatch)
        .where(
            BulkBatch.user_id == user_id,
            BulkBatch.id == batch_id,
            BulkBatch.undone_at.is_(None),
            BulkBatch.gmt_create > created_after,
        )
        .values(undone_at=now, gmt_modified=now)
        .execution_options(synchronize_session=False)
    )
    result = await session.execute(statement)
    return result.rowcount > 0


@wrap_dao_errors
async def set_restored_count(session: AsyncSession, user_id: int, batch_id: int, restored_count: int) -> None:
    """记下撤销时实际恢复的事务数（调用方负责提交）。"""
    statement = (
        update(BulkBatch)
        .where(BulkBatch.user_id == user_id, BulkBatch.id == batch_id)
        .values(restored_count=restored_count)
        .execution_options(synchronize_session=False)
    )
    await session.execute(statement)


@wrap_dao_errors
async def delete_created_before(session: AsyncSession, user_id: int, cutoff: int) -> int:
    """删掉该用户早于 ``cutoff`` 创建的批次及明细（已过了撤销时限，留着没用；调用方负责提交）。

    Returns:
        删除的批次数。
    """
    is_expired = (BulkBatch.user_id == user_id, BulkBatch.gmt_create < cutoff)
    expired = select(BulkBatch.id).where(*is_expired)
    await session.execute(
        delete(BulkBatchItem).where(BulkBatchItem.batch_id.in_(expired)).execution_options(synchronize_session=False)
    )
    result = await session.execute(delete(BulkBatch).where(*is_expired).execution_options(synchronize_session=False))
    return result.rowcount
