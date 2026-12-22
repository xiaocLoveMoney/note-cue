"""前台与管理后台共用的断言：表单字段超长时，422 响应里没有提交的原值，也不会被缓存；404、405 是友好错误页。"""

import re
import secrets

import httpx

from note_cue.consts.auth_consts import MAX_PASSWORD_LENGTH

HTTP_UNPROCESSABLE = 422
NO_STORE = "no-store"
PROBE_API_PATH = "/api/probe"
HTTP_NOT_FOUND = 404
HTTP_METHOD_NOT_ALLOWED = 405
MISSING_PATH = "/no-such-page"
CSRF_VALUE_PATTERN = re.compile(r'(name="csrf_token" value=")[^"]*')


def page_without_csrf(response: httpx.Response) -> tuple[int, str]:
    """状态码与去掉随机 CSRF 值的正文，用来比较两个页面是不是完全相同。"""
    return response.status_code, CSRF_VALUE_PATTERN.sub(r"\1", response.text)


async def assert_friendly_http_errors(client: httpx.AsyncClient, post_only_path: str) -> None:
    """网址不存在与方法不对：页面给友好错误页，``/api/`` 与静态文件仍是 JSON。"""
    missing = await client.get(MISSING_PATH)
    assert missing.status_code == HTTP_NOT_FOUND and "页面不存在" in missing.text
    wrong_method = await client.get(post_only_path)
    assert wrong_method.status_code == HTTP_METHOD_NOT_ALLOWED and "不能直接打开" in wrong_method.text
    assert wrong_method.headers["allow"] == "POST"
    for response in (missing, wrong_method):
        assert response.headers["content-type"].startswith("text/html")
        assert NO_STORE in response.headers["cache-control"] and "content-security-policy" in response.headers
        assert 'href="/"' in response.text and "返回" in response.text
    for path in ("/api/no-such-api", "/static/no-such-file.js"):
        response = await client.get(path)
        assert response.status_code == HTTP_NOT_FOUND and response.json() == {"detail": "Not Found"}, path


async def assert_long_password_is_not_echoed(client: httpx.AsyncClient) -> None:
    """登录表单里的口令超长：友好的错误页，不带原值。"""
    presented = secrets.token_hex(MAX_PASSWORD_LENGTH)
    form = {"csrf_token": "x", "identifier": "someone", "password": presented}
    response = await client.post("/login", data=form)
    assert response.status_code == HTTP_UNPROCESSABLE
    assert response.headers["content-type"].startswith("text/html")
    assert NO_STORE in response.headers["cache-control"]
    assert presented not in response.text and "提交的内容不正确" in response.text


async def assert_api_error_has_no_input(client: httpx.AsyncClient) -> None:
    """``/api/`` 下仍是 JSON，只说哪个字段不对；``PROBE_API_PATH`` 由测试挂上，参数 ``size`` 是整数。"""
    presented = secrets.token_hex()
    response = await client.get(PROBE_API_PATH, params={"size": presented})
    assert response.status_code == HTTP_UNPROCESSABLE
    assert response.headers["cache-control"] == NO_STORE
    detail = response.json()["detail"]
    assert [item["loc"] for item in detail] == [["query", "size"]]
    assert set(detail[0]) == {"type", "loc", "msg"}
    assert presented not in response.text


async def probe_api(size: int) -> dict[str, int]:
    """挂在 ``PROBE_API_PATH`` 上的路由。"""
    return {"size": size}
