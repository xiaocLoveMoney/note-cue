"""用户自定义邮件模板在单独的子进程里渲染：占满 CPU 的模板拖不住主进程，也拖不住别人的邮件；读不到主进程的环境变量。"""

import asyncio
import json
import os
import secrets
import sys
import time
from asyncio.subprocess import Process
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
from markupsafe import Markup

from note_cue.consts.app_consts import AppEnv
from note_cue.consts.mail_template_consts import RENDER_TIMEOUT_GRACE_SECONDS, RENDER_TIMEOUT_SECONDS
from note_cue.service import template_runner
from note_cue.service.mail_template_service import (
    MailTemplateError,
    MailTemplateService,
    default_template,
    env_banner_html,
    sample_context,
)
from note_cue.service.template_runner import TemplateRunner
from note_cue.service.template_sandbox import TemplateBudgetError, render_template
from note_cue.service.template_worker import decode_request, encode_request
from tests.conftest import WebEnv
from tests.test_mail_template_limits import TZ

PREVIEW = "/settings/mail/template/preview"
OK, BAD_REQUEST = 200, 400
HEARTBEAT_SECONDS = 0.02
MAX_LOOP_STALL_SECONDS = 1.0
"""事件循环最多停顿多久；平时在几十毫秒以内，并行跑测试时会高一些。"""
SLACK_SECONDS = 2.0
ATTACKS = 2
"""同时提交几次：原来只有两个渲染线程，两次就能占满。"""
HEAD_START_SECONDS = 0.3
CPU_HOG_TEMPLATES = {
    "reverse_find": "{% set s = 'a' * 400000 %}{% set p = 'ab' + 'a' * 200000 %}{{ s.rfind(p) }}",
    "reverse_partition": "{% set s = 'a' * 400000 %}{% set p = 'ab' + 'a' * 200000 %}{{ s.rpartition(p) | length }}",
    "huge_modulo": (
        "{% set a = ('f' * 1000000) | int(0, 16) %}{% set b = ('f' * 500000) | int(0, 16) %}{{ a is divisibleby(b) }}"
    ),
    "select_in": "{% set l = range(60000) | list %}{{ ([-1] * 60000) | select('in', l) | first }}",
    # 比较运算不经过沙箱回调，只有子进程的时限拦得住
    "compare_chain": (
        "{% set a = ['x' * 2] * 190000 %}{% set b = ['x' ~ 'x'] * 190000 %}{{ "
        + " and ".join(["a" + " == b == a" * 400] * 12)
        + " }}"
    ),
}


class _Stall:
    """事件循环两次心跳之间最长隔了多久。"""

    longest = 0.0


@asynccontextmanager
async def _heartbeat() -> AsyncIterator[_Stall]:
    stall = _Stall()

    async def beat() -> None:
        last = time.monotonic()
        while True:
            await asyncio.sleep(HEARTBEAT_SECONDS)
            now = time.monotonic()
            stall.longest = max(stall.longest, now - last)
            last = now

    task = asyncio.create_task(beat())
    try:
        await asyncio.sleep(HEARTBEAT_SECONDS)
        yield stall
        await asyncio.sleep(2 * HEARTBEAT_SECONDS)
    finally:
        task.cancel()


@pytest.mark.parametrize("source", CPU_HOG_TEMPLATES.values(), ids=CPU_HOG_TEMPLATES.keys())
async def test_cpu_hog_is_stopped_and_blocks_nobody(web: WebEnv, source: str) -> None:
    started = time.monotonic()
    async with _heartbeat() as stall:
        form = {"csrf_token": web.csrf, "template": source}
        attacks = [asyncio.create_task(web.client.post(PREVIEW, data=form)) for _ in range(ATTACKS)]
        await asyncio.sleep(HEAD_START_SECONDS)
        html = await MailTemplateService().render(web.owner.id, sample_context(TZ))
        responses = await asyncio.gather(*attacks)
    assert "商校访谈分组" in html
    assert [response.status_code for response in responses] == [BAD_REQUEST] * ATTACKS
    limit = ATTACKS * (RENDER_TIMEOUT_SECONDS + RENDER_TIMEOUT_GRACE_SECONDS) + SLACK_SECONDS
    assert time.monotonic() - started < limit
    assert stall.longest < MAX_LOOP_STALL_SECONDS


# ---------------------------------------------------------------- 子进程的生命周期与环境

USER_ID, OTHER_USER_ID = 1, 2
MARK_BYTES = 8
NAP_SECONDS = 0.3
READ_INPUT = "import json, os, sys, time; sys.stdin.buffer.read(); "


@pytest.fixture
def workers(monkeypatch: pytest.MonkeyPatch) -> list[Process]:
    """记下测试期间启动的渲染子进程。"""
    started: list[Process] = []
    original = asyncio.create_subprocess_exec

    async def record(*args, **kwargs) -> Process:
        process = await original(*args, **kwargs)
        started.append(process)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", record)
    return started


def _use_worker(monkeypatch: pytest.MonkeyPatch, code: str) -> None:
    """把渲染子进程换成一段代码，其余（环境、管道、时限）不变。"""
    monkeypatch.setattr(template_runner, "WORKER_COMMAND", (sys.executable, "-c", READ_INPUT + code))


def _assert_reaped(process: Process) -> None:
    assert process.returncode is not None
    with pytest.raises(ProcessLookupError):
        os.kill(process.pid, 0)


async def test_context_survives_the_trip() -> None:
    """元组仍是元组、色条仍是 ``Markup``；用户内容里写成标签的样子也只是普通字符串。"""
    context = sample_context(TZ, AppEnv.PROD)
    item = context["items"][0]
    item["title"] = '<b>{"markup": "x"}</b> 😀 \ud83d'
    item["markup"] = "<i>"
    item["single"] = {"markup": "<i>"}
    source, restored = decode_request(encode_request("{{ heading }}", context))
    assert (source, restored) == ("{{ heading }}", context)
    assert isinstance(restored["env_banner"], Markup)
    assert isinstance(restored["items"][0]["fields"][0], tuple)
    assert not isinstance(restored["items"][0]["title"], Markup)
    assert not isinstance(restored["items"][0]["single"]["markup"], Markup)
    with pytest.raises(TypeError):
        encode_request("", {"service": object()})


async def test_worker_renders_like_the_sandbox() -> None:
    context = sample_context(TZ, AppEnv.PROD)
    context["items"][0]["title"] = "<script>"
    source = default_template() + "<!-- 改过 -->{{ items[0].fields }}"
    html = await MailTemplateService().render_source(USER_ID, source, context)
    assert html == render_template(source, context)
    assert html.count(str(env_banner_html(AppEnv.PROD))) == 1 and "<script>" not in html


async def test_worker_sees_no_parent_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    mark = secrets.token_hex(MARK_BYTES)
    monkeypatch.setenv(f"NOTE_CUE_{mark}", mark)
    _use_worker(monkeypatch, "print(json.dumps({'html': json.dumps([dict(os.environ), os.getcwd()])}))")
    environment, directory = json.loads(await TemplateRunner().render(USER_ID, "", {}))
    assert mark not in json.dumps(environment) and directory == "/"
    # macOS 自己会加上 __CF_USER_TEXT_ENCODING，Python 在 C 语言环境下会加 LC_CTYPE
    assert set(environment) <= {"PATH", "LANG", "LC_ALL", "PYTHONPATH", "LC_CTYPE", "__CF_USER_TEXT_ENCODING"}


async def test_timed_out_worker_is_killed_and_reaped(workers: list[Process]) -> None:
    with pytest.raises(TemplateBudgetError, match="渲染超时"):
        await TemplateRunner().render(USER_ID, CPU_HOG_TEMPLATES["compare_chain"], {})
    (process,) = workers
    _assert_reaped(process)


async def test_cancelled_render_leaves_no_worker(monkeypatch: pytest.MonkeyPatch, workers: list[Process]) -> None:
    _use_worker(monkeypatch, "time.sleep(60)")
    runner = TemplateRunner()
    task = asyncio.create_task(runner.render(USER_ID, "", {}))
    await asyncio.sleep(NAP_SECONDS)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    (process,) = workers
    _assert_reaped(process)


@pytest.mark.parametrize(
    "code",
    [
        "sys.exit(3)",
        "os.abort()",
        "print('oops')",
        "print(json.dumps({'html': 1}))",
        "print(json.dumps([]))",
        "[sys.stdout.write('x' * 1000000) for _ in iter(int, 1)]",
    ],
    ids=["exit", "abort", "not_json", "wrong_type", "wrong_shape", "endless_output"],
)
async def test_broken_worker_is_a_template_error(
    monkeypatch: pytest.MonkeyPatch, workers: list[Process], code: str
) -> None:
    _use_worker(monkeypatch, code)
    with pytest.raises(MailTemplateError):
        await TemplateRunner().render(USER_ID, "", {})
    _assert_reaped(workers[0])


async def test_worker_that_cannot_start_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(template_runner, "WORKER_COMMAND", ("/nonexistent/python",))

    async def custom(_user_id: int) -> str:
        return "<p>{{ heading }}</p>"

    assert "商校访谈分组" in await MailTemplateService(custom).render(USER_ID, sample_context(TZ))


async def test_one_worker_per_user(monkeypatch: pytest.MonkeyPatch) -> None:
    """同一个人的排队逐个进行，别人的不用等他。"""
    _use_worker(monkeypatch, f"time.sleep({NAP_SECONDS}); print(json.dumps({{'html': str(time.time())}}))")
    runner = TemplateRunner()
    first, second, other = map(
        float, await asyncio.gather(*(runner.render(user, "", {}) for user in (USER_ID, USER_ID, OTHER_USER_ID)))
    )
    assert second - first >= NAP_SECONDS
    assert other < second


async def test_waiting_for_a_slot_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    _use_worker(monkeypatch, "time.sleep(1); print(json.dumps({'html': ''}))")
    monkeypatch.setattr(template_runner, "RENDER_QUEUE_TIMEOUT_SECONDS", 0.1)
    runner = TemplateRunner()
    running = asyncio.create_task(runner.render(USER_ID, "", {}))
    await asyncio.sleep(0)
    with pytest.raises(TemplateBudgetError, match="太多"):
        await runner.render(USER_ID, "", {})
    assert await running == ""
    # 等不到名额的那次没有把锁带走
    assert await runner.render(USER_ID, "", {}) == ""
