"""发布物校验的异常。"""


class ReleaseError(Exception):
    """发布物不可用。"""


class ManifestError(ReleaseError):
    """清单不符合格式。"""


class SignatureError(ReleaseError):
    """签名不对，或没能生成签名。"""


class SignatureToolError(ReleaseError):
    """``ssh-keygen`` 缺失、超时或异常退出，签名对不对没有结论；一律按没通过处理。"""


class FetchError(ReleaseError):
    """文件没能下载完整，或下载地址不允许访问。"""


class BundleError(ReleaseError):
    """发布包损坏，或含有不允许的内容。"""
