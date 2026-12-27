"""渲染用户自定义邮件模板的子进程，由 ``template_runner`` 启动：``python -m note_cue.service.template_worker``。

从标准输入读一个 JSON 请求（``encode_request`` 的结果），收紧自己的资源上限，渲染一次，把 JSON 结果写到标准输出后退出。
这个模块只依赖沙箱，不导入数据库、配置等，启动快，进程里也没有可泄露的东西。
"""

import json
import os
import resource
import sys
from collections.abc import Mapping
from typing import Any

from markupsafe import Markup

from note_cue.consts.mail_template_consts import (
    WORKER_CPU_SECONDS,
    WORKER_MEMORY_BYTES,
    WORKER_NICENESS,
    WORKER_OPEN_FILES,
)
from note_cue.service.template_sandbox import MailTemplateError, TemplateBudgetError, render_template

SOURCE_KEY = "source"
CONTEXT_KEY = "context"
HTML_KEY = "html"
ERROR_KEY = "error"
IS_BUDGET_KEY = "is_budget"
MISSING_LIMITS_KEY = "missing_limits"

MARKUP_TAG = "markup"
TUPLE_TAG = "tuple"
MAPPING_TAG = "mapping"
ENCODING = "utf-8"
ENCODING_ERRORS = "surrogatepass"
"""消息原文里可能有落单的代理字符，原样往返，不让它中断渲染。"""

LIMITS: Mapping[str, int] = {
    "RLIMIT_CPU": WORKER_CPU_SECONDS,
    "RLIMIT_AS": WORKER_MEMORY_BYTES,
    "RLIMIT_NOFILE": WORKER_OPEN_FILES,
    # 不能再开进程或线程、不能写文件、崩溃时不留带着事务内容的内存转储
    "RLIMIT_NPROC": 0,
    "RLIMIT_FSIZE": 0,
    "RLIMIT_CORE": 0,
}


def _pack(value: Any) -> Any:
    """换成 JSON 能表示的形式：元组、``Markup`` 与字典都包一层标签。

    字典一律包标签，所以还原时见到的标签只可能是这里加的；用户内容只会是字符串，冒充不了 ``Markup``。

    Raises:
        TypeError: 上下文里有纯数据以外的东西。
    """
    if isinstance(value, Markup):
        return {MARKUP_TAG: str(value)}
    if value is None or isinstance(value, (str, int, float)):
        return value
    if isinstance(value, Mapping):
        return {MAPPING_TAG: {key: _pack(item) for key, item in value.items()}}
    if isinstance(value, tuple):
        return {TUPLE_TAG: [_pack(item) for item in value]}
    if isinstance(value, list):
        return [_pack(item) for item in value]
    raise TypeError(f"unsupported type in mail context: {type(value).__name__}")


def _unpack(value: Any) -> Any:
    if isinstance(value, list):
        return [_unpack(item) for item in value]
    if not isinstance(value, dict):
        return value
    ((tag, content),) = value.items()
    if tag == MARKUP_TAG:
        return Markup(content)  # noqa: S704 只还原主进程里本来就是 Markup 的值（程序生成并已转义的色条）
    if tag == TUPLE_TAG:
        return tuple(_unpack(item) for item in content)
    return {key: _unpack(item) for key, item in content.items()}


def _dump(value: Mapping[str, Any]) -> bytes:
    return json.dumps(value, ensure_ascii=False).encode(ENCODING, ENCODING_ERRORS)


def encode_request(source: str, context: Mapping[str, Any]) -> bytes:
    """主进程一侧：把模板与上下文编码成发给子进程的请求。

    Raises:
        TypeError: 上下文里有字典、列表、元组、字符串、数字以外的东西。
    """
    return _dump({SOURCE_KEY: source, CONTEXT_KEY: _pack(context)})


def decode_request(payload: bytes) -> tuple[str, dict[str, Any]]:
    """子进程一侧：还原模板与上下文，类型与编码前一致。"""
    request = json.loads(payload.decode(ENCODING, ENCODING_ERRORS))
    return request[SOURCE_KEY], _unpack(request[CONTEXT_KEY])


def decode_response(payload: bytes) -> dict[str, Any]:
    """主进程一侧：解析子进程的输出。

    Raises:
        ValueError: 输出不完整或不是约定的格式。
    """
    response = json.loads(payload.decode(ENCODING, ENCODING_ERRORS))
    if not isinstance(response, dict) or not isinstance(response.get(HTML_KEY, response.get(ERROR_KEY)), str):
        raise ValueError("malformed worker response")
    return response


def _apply_limits() -> list[str]:
    """收紧本进程的资源上限，返回系统不支持的那几项（macOS 设不了 ``RLIMIT_AS``），由主进程记日志。"""
    os.nice(WORKER_NICENESS)
    missing: list[str] = []
    for name, limit in LIMITS.items():
        try:
            resource.setrlimit(getattr(resource, name), (limit, limit))
        except (ValueError, OSError):
            missing.append(name)
    return missing


def main() -> None:
    """渲染一次并写出结果；模板出错也算正常结束，错误写在结果里。"""
    missing_limits = _apply_limits()
    source, context = decode_request(sys.stdin.buffer.read())
    result: dict[str, Any] = {MISSING_LIMITS_KEY: missing_limits}
    try:
        result[HTML_KEY] = render_template(source, context)
    except MailTemplateError as exc:
        result[ERROR_KEY] = str(exc)
        result[IS_BUDGET_KEY] = isinstance(exc, TemplateBudgetError)
    sys.stdout.buffer.write(_dump(result))
    sys.stdout.buffer.flush()


if __name__ == "__main__":
    main()
