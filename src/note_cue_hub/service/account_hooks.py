"""账号状态变化时处理名下的服务器节点。"""

import logging

from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.clock import now_millis
from note_cue.service.account_ports import AccountLifecycleHooks, AccountReleaseReason
from note_cue_hub.dao import node_dao

logger = logging.getLogger(__name__)


class HubAccountHooks(AccountLifecycleHooks):
    """禁用用户时撤下其节点令牌。节点上现有的版本继续运行，只是不能再上报与取推荐版本。

    重新启用账号不会恢复令牌，用户要在自己的服务器上重新登记。
    """

    async def release_for_user(self, user_id: int, *, reason: AccountReleaseReason) -> None:
        """删除账号前不用做什么：节点与安装令牌靠外键级联，和账号在同一条语句里删掉。"""

    async def on_user_disabling(self, session: AsyncSession, user_id: int) -> None:
        """与账号状态同一事务撤下全部节点令牌：禁用提交的那一刻起，这些令牌就不能用了。

        Raises:
            DAOError: 写库失败，账号也不会被禁用。
        """
        count = await node_dao.revoke_for_user(session, user_id, now_millis())
        logger.info("node tokens revoked with disabled user, user_id=%s, nodes=%d", user_id, count)

    async def on_user_disabled(self, user_id: int) -> None:
        """提交之后没有别的事要做：管理后台不连接节点。"""

    async def on_owner_transferred(self, from_user_id: int, to_user_id: int) -> None:
        """节点只跟着主人，不随角色变化。"""
