"""更新程序的异常。``str(e)`` 都可以直接显示给用户，不含令牌、安装码与开通码。"""

from note_cue_node.consts import (
    EXIT_ADOPT_REFUSED,
    EXIT_ADOPT_RESTORE_FAILED,
    EXIT_ADOPT_RESTORED,
    EXIT_FAILED,
    UpdateErrorCode,
)


class NodeError(Exception):
    """操作没有完成。"""

    exit_code = EXIT_FAILED
    """命令行因这个异常结束时的退出码。"""


class UsageError(NodeError):
    """命令行参数不对。"""


class BusyError(NodeError):
    """另一个操作正在进行。"""


class ConfigError(NodeError):
    """本机配置缺失或不合法。"""


class NoTerminalError(NodeError):
    """要提问，但没有终端可用。"""


class InterruptedOperationError(NodeError):
    """收到停止信号；正在运行的部署脚本要先停下再处理。"""


class AdoptRefusedError(NodeError):
    """接管的预检没过，什么都没改。"""

    exit_code = EXIT_ADOPT_REFUSED


class AdoptRestoredError(NodeError):
    """接管没有成功，旧部署已恢复运行。"""

    exit_code = EXIT_ADOPT_RESTORED


class AdoptRestoreFailedError(NodeError):
    """旧部署没能恢复，网站可能打不开。"""

    exit_code = EXIT_ADOPT_RESTORE_FAILED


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
