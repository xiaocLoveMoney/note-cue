"""改写部署目录的 ``.env``：只动指定的几项，其余行原样保留。"""

import re
from collections.abc import Mapping
from pathlib import Path

from note_cue_node.consts import MAX_ENV_FILE_BYTES, PRIVATE_FILE_MODE
from note_cue_node.errors import ConfigError
from note_cue_node.files import read_limited, write_atomic

_ASSIGNMENT_PATTERN = re.compile(r"\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)")
_PLAIN_VALUE_PATTERN = re.compile(r"[A-Za-z0-9._:/@+-]*")
_COMMENT_PATTERN = re.compile(r"\s#.*")
_QUOTES = "\"'"


def set_env_values(path: Path, values: Mapping[str, str]) -> None:
    """改写若干变量：已有的行换成新值，重复的行删掉，没有的加在末尾。

    Args:
        path: ``.env``，必须已存在（由安装脚本生成）。
        values: 变量名与值；值只能含字母、数字与 ``._:/@+-``，不需要转义。

    Raises:
        ConfigError: 文件不存在、读写失败。
        ValueError: 值里有不允许的字符。
    """
    if any(_PLAIN_VALUE_PATTERN.fullmatch(value) is None for value in values.values()):
        raise ValueError("环境变量的值含有不允许的字符")
    remaining = dict(values)
    lines = []
    for line in _read_lines(path):
        name = _assigned_name(line)
        if name not in values:
            lines.append(line)
        elif name in remaining:
            lines.append(f"{name}={remaining.pop(name)}")
    lines.extend(f"{name}={value}" for name, value in remaining.items())
    try:
        write_atomic(path, "".join(f"{line}\n" for line in lines).encode(), PRIVATE_FILE_MODE)
    except OSError as error:
        raise ConfigError(f"{path} 写不进去：{error}") from error


def read_env_value(path: Path, name: str) -> str:
    """读取一个变量，取最后一次赋值；没有时返回空串。引号与行尾注释的规则同 ``deploy/lib.sh`` 的 ``env_value``。

    Raises:
        ConfigError: 文件不存在或读不了。
    """
    value = ""
    for line in _read_lines(path):
        match = _ASSIGNMENT_PATTERN.fullmatch(line)
        if match is not None and match.group(1) == name:
            value = _plain_value(match.group(2).strip())
    return value


def _plain_value(text: str) -> str:
    """去掉成对的引号；没加引号时去掉行尾的「 # 注释」。"""
    if text[:1] and text[0] in _QUOTES:
        return text[1:].split(text[0], 1)[0]
    if text.startswith("#"):
        return ""
    return _COMMENT_PATTERN.sub("", text, count=1).rstrip()


def _assigned_name(line: str) -> str:
    match = _ASSIGNMENT_PATTERN.fullmatch(line)
    return match.group(1) if match is not None else ""


def _read_lines(path: Path) -> list[str]:
    try:
        return read_limited(path, MAX_ENV_FILE_BYTES).decode("utf-8").splitlines()
    except (OSError, ValueError) as error:
        raise ConfigError(f"{path} 不可用（{error}），请重新运行安装命令") from error
