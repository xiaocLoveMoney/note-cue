"""租户隔离与权限矩阵测试共用的工具。

- ``list_route_keys``：从被测应用的路由表里枚举全部「方法 + 路径」，核对测试覆盖面。
  FastAPI 0.137 起 ``app.routes`` 是一棵延迟展开的路由树（被 include 的路由器不再拷平），
  按官方说明用 ``fastapi.routing.iter_route_contexts`` 遍历得到最终生效的路径操作。
- ``isolate_rate_limiters``：把各路由模块的模块级频控器换成副本，本测试的计数不影响别的测试。
"""

import copy

import pytest
from fastapi import FastAPI
from fastapi.routing import iter_route_contexts

from note_cue.api import (
    account_routes,
    admin_routes,
    auth_routes,
    calendar_routes,
    compose_routes,
    item_routes,
    qq_routes,
    settings_routes,
    study_routes,
)
from note_cue.api.security import CooldownLimiter, LoginRateLimiter, WindowRateLimiter

RouteKey = tuple[str, str]
"""``(HTTP 方法, 路径模板)``，如 ``("POST", "/items/{item_id}/feedback")``。"""
IGNORED_METHODS = frozenset({"HEAD", "OPTIONS"})
"""框架自动附带的方法，不算独立的路由。"""


def list_route_keys(app: FastAPI) -> set[RouteKey]:
    """应用里全部带 HTTP 方法的路由（不含静态文件挂载）。

    Args:
        app: ``create_app`` 建出的应用。

    Returns:
        ``(方法, 路径模板)`` 的集合。
    """
    keys: set[RouteKey] = set()
    for route in iter_route_contexts(app.routes):
        methods = route.methods or set()
        if route.path is None:
            continue
        keys.update((method, route.path) for method in methods if method not in IGNORED_METHODS)
    return keys


LIMITER_MODULES = (
    account_routes,
    admin_routes,
    auth_routes,
    calendar_routes,
    compose_routes,
    item_routes,
    qq_routes,
    settings_routes,
    study_routes,
)
"""持有模块级频控器的路由模块。"""
LIMITER_TYPES = (CooldownLimiter, LoginRateLimiter, WindowRateLimiter)


def isolate_rate_limiters(monkeypatch: pytest.MonkeyPatch) -> None:
    """把各路由模块里的频控器换成深拷贝；测试结束时 monkeypatch 自动换回原对象。

    频控器是模块级单例、按来源地址或用户 id 计数，而测试库里的用户 id 每个测试都从 1 开始，
    不换的话本测试的计数会让别的测试被误限流。
    """
    for module in LIMITER_MODULES:
        for name, value in list(vars(module).items()):
            if isinstance(value, LIMITER_TYPES):
                monkeypatch.setattr(module, name, copy.deepcopy(value))
