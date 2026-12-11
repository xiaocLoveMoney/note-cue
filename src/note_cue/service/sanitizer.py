"""OneBot 事件脱敏：把录制的真实事件转成可入库的测试样本。

规则：QQ 号/群号替换为稳定假名（同一次脱敏内同一号码映射一致，保留消息间关联）；
昵称、群名片、群名替换为占位符；文本中的手机号与 5 位以上数字串打码；媒体 URL 清空。
脱敏为尽力而为，入库前仍需人工抽查。
"""

import copy
import hashlib
import re
from typing import Any

ID_VISIBLE_DIGITS = 4
ID_FIELDS = frozenset({"user_id", "group_id", "self_id", "target_id", "operator_id", "sender_id", "peer_id", "qq"})
NAME_FIELDS = frozenset({"nickname", "card", "group_name", "name", "title"})
TEXT_FIELDS = frozenset({"text", "raw_message", "content"})
URL_FIELDS = frozenset({"url", "file", "path"})

AT_ALL_VALUE = "all"
MASKED_NAME = "<masked>"
MASKED_PHONE = "1**********"
MASKED_NUMBER = "<num>"
MASKED_URL = ""
PSEUDO_ID_BASE = 10_000_000
PSEUDO_ID_SPAN = 90_000_000
PSEUDO_ID_HEX_DIGITS = 12

PHONE_PATTERN = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
LONG_NUMBER_PATTERN = re.compile(r"(?<!\d)\d{5,}(?!\d)")


class EventSanitizer:
    """事件脱敏器；同一实例内的假名映射保持一致。"""

    def __init__(self, salt: bytes) -> None:
        """
        Args:
            salt: 假名哈希盐；每次脱敏用新的随机盐，样本中的假名就无法反推真实号码。
        """
        self._salt = salt

    def sanitize(self, event: dict[str, Any]) -> dict[str, Any]:
        """返回脱敏后的事件深拷贝，不修改入参。

        Args:
            event: 原始 OneBot 事件或动作响应。

        Returns:
            脱敏后的新字典。
        """
        return self._walk(copy.deepcopy(event))

    def pseudo_id(self, value: int | str) -> int:
        """把号码映射为稳定的 8 位假号码。

        Args:
            value: 原始 QQ 号或群号。

        Returns:
            假号码；同一盐下相同输入得到相同输出。
        """
        digest = hashlib.sha256(self._salt + str(value).encode()).hexdigest()
        return PSEUDO_ID_BASE + int(digest[:PSEUDO_ID_HEX_DIGITS], 16) % PSEUDO_ID_SPAN

    def _walk(self, node: Any) -> Any:
        if isinstance(node, list):
            return [self._walk(item) for item in node]
        if not isinstance(node, dict):
            return node
        return {key: self._sanitize_field(key, value) for key, value in node.items()}

    def _sanitize_field(self, key: str, value: Any) -> Any:
        if isinstance(value, dict | list):
            return self._walk(value)
        if key in ID_FIELDS:
            return self._sanitize_id(value)
        if key in NAME_FIELDS and isinstance(value, str) and value:
            return MASKED_NAME
        if key in TEXT_FIELDS and isinstance(value, str):
            return mask_text(value)
        if key in URL_FIELDS and isinstance(value, str):
            return MASKED_URL
        return value

    def _sanitize_id(self, value: Any) -> Any:
        is_at_all = value == AT_ALL_VALUE
        is_number = isinstance(value, int) or (isinstance(value, str) and value.isdigit())
        if is_at_all or not is_number:
            return value
        pseudo = self.pseudo_id(value)
        return str(pseudo) if isinstance(value, str) else pseudo


def mask_text(text: str) -> str:
    """文本打码：手机号与 5 位以上的数字串（多为 QQ 号）。

    Args:
        text: 原始文本。

    Returns:
        打码后的文本；日期、时间等短数字保留，以免破坏时间抽取测试。
    """
    return LONG_NUMBER_PATTERN.sub(MASKED_NUMBER, PHONE_PATTERN.sub(MASKED_PHONE, text))


def mask_id(value: int | str) -> str:
    """号码只保留尾号，如 ``*1234``。"""
    return f"*{str(value)[-ID_VISIBLE_DIGITS:]}"
