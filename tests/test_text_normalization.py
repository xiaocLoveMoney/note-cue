"""事务指纹与讨论归一化去掉哪些字符：按 Unicode 类别的写法与原来的正则逐码点等价，库里已有的指纹不变。"""

import hashlib
import re
import sys

import pytest

from note_cue.consts.item_consts import FINGERPRINT_LENGTH
from note_cue.service.item_service import fingerprint
from note_cue.service.prefilter_service import discussion_key, letters_and_numbers

LEGACY_FINGERPRINT_PATTERN = re.compile(r"[\s\W_]+", re.UNICODE)
"""存量指纹算出来时用的正则。"""
LEGACY_DISCUSSION_PATTERN = re.compile(r"[\W_]+", re.UNICODE)
SURROGATES = range(0xD800, 0xE000)
TITLES = [
    "【通知】明天（12月24日）下午 3:00，在主楼 A-301 开班会！",
    "关于2026—2027学年第一学期期末考试安排的通知",
    "①提交材料 ②现场确认 ③领取证书；Ⅳ级以上免试，费用½",
    "⚠️ 紧急❗️今晚 23:59 前填完问卷 👉 https://example.com/a_b?c=1",
    "@全体成员\n收到请回复1️⃣，　全角空格\t制表符\u200b零宽",
    "Ｆｕｌｌｗｉｄｔｈ ＡＢＣ１２３ 与 ABC123",
    "补考名单_最终版__v2.xlsx",
    "naïve café İstanbul ΟΔΟΣ e\u0301",
    "𠮷野家 〇〇年 々 ㊗️ ㍿ ﷼ १२३",
    "[图片][文件]",
    "",
]


def test_matches_the_legacy_patterns_for_every_code_point() -> None:
    mismatched = [
        hex(code)
        for code in range(sys.maxunicode + 1)
        if code not in SURROGATES
        and not (
            letters_and_numbers(char := chr(code))
            == LEGACY_FINGERPRINT_PATTERN.sub("", char)
            == LEGACY_DISCUSSION_PATTERN.sub("", char)
        )
    ]
    assert mismatched == []


@pytest.mark.parametrize("title", TITLES)
def test_existing_fingerprints_do_not_change(title: str) -> None:
    normalized = LEGACY_FINGERPRINT_PATTERN.sub("", title).lower()
    legacy = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:FINGERPRINT_LENGTH]
    assert fingerprint(title) == legacy


def test_characters_other_languages_disagree_on() -> None:
    """``\\W`` 在 Python 与 Rust 里判定不同的几类：带圈数字、分数留下，变体选择符、组合附标、连接符去掉。"""
    assert letters_and_numbers("①½Ⅳ㊀ \ufe0f\u0301\u200d_‿") == "①½Ⅳ㊀"
    assert discussion_key("收到👌🏻️~ OK_") == "收到ok"
