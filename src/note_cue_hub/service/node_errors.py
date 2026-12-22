"""服务器节点相关的业务异常。"""

from note_cue.service.errors import ServiceError


class NodeNotFoundError(ServiceError):
    """节点不存在，或不属于当前用户（两者不区分，一律按 404 处理）。"""


class InstallCommandLimitedError(ServiceError):
    """这个用户一小时内生成安装命令的次数已用满。"""


class NodeTokenInvalidError(ServiceError):
    """令牌不能用：不存在、过期、用过、已吊销或主人不是启用状态，都不区分。"""


class HeartbeatLimitedError(ServiceError):
    """这个节点令牌一小时内上报的次数已用满。"""
