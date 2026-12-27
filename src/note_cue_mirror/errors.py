"""镜像站同步程序的异常。"""


class MirrorError(Exception):
    """同步没能完成。"""


class ConfigError(MirrorError):
    """配置项的取值不对。"""


class UpstreamError(MirrorError):
    """没能取得上游的版本列表，或内容不符合约定。"""


class ImageCopyError(MirrorError):
    """镜像没能复制到常驻仓库。"""


class RegistryError(MirrorError):
    """常驻仓库连不上，或返回了意料之外的结果。"""


class BusyError(MirrorError):
    """另一次同步或垃圾回收正在进行。"""


class UsageError(MirrorError):
    """命令行参数不对。"""
