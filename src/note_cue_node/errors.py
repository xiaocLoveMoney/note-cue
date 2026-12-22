"""更新程序的异常。``str(e)`` 都可以直接显示给用户，不含令牌、安装码与开通码。"""

from note_cue_node.consts import UpdateErrorCode


class NodeError(Exception):
    """操作没有完成。"""


class UsageError(NodeError):
    """命令行参数不对。"""


class BusyError(NodeError):
    """另一个操作正在进行。"""


class ConfigError(NodeError):
    """本机配置缺失或不合法。"""


class StateError(NodeError):
    """状态文件不可用。最高序号记在里面，读不出来时不能当作全新安装，否则防降级就失效了。"""


class HubError(NodeError):
    """管理后台暂时不可用。"""


class HubRejectedError(HubError):
    """管理后台不认识这个令牌。"""


class InstallCodeError(NodeError):
    """安装码无效、过期或已经用过。"""


class RecoveryError(NodeError):
    """上次中断的操作还没有恢复。"""


class UpdateRefusedError(NodeError):
    """还没改动正在运行的版本，更新就停下了。"""

    def __init__(self, code: UpdateErrorCode, message: str) -> None:
        super().__init__(message)
        self.code = code
