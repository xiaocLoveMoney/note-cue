"""从严解析 JSON 用的小工具，事务前台与管理后台共用。"""

from typing import Any


def reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """``json.loads`` 的 ``object_pairs_hook``：对象里有重复的键就拒绝。

    标准库默认取最后一个，两处代码可能因此把同一段内容读成不同的意思。

    Raises:
        ValueError: 有重复的键；不带键名与内容。
    """
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate key")
    return fields
