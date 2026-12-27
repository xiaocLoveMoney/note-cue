"""「我的服务器」与接入向导的页面：五屏走完、失败与恢复、跳步、越权、CSRF、二次验证、页面用词。"""

import asyncio
import re
import secrets
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import httpx
import pyotp
import pytest
from sqlalchemy import update

from note_cue.api.security import LoginRateLimiter
from note_cue.clock import now_millis
from note_cue.consts.time_consts import MILLIS_PER_MINUTE
from note_cue.consts.web_consts import LOGIN_MAX_FAILURES
from note_cue_hub.api import admin_reauth, node_routes
from note_cue_hub.api.render import HUB_STATIC_DIR, HUB_TEMPLATE_DIR
from note_cue_hub.consts.node_consts import (
    INSTALL_COMMAND_MAX_PER_HOUR,
    INSTALL_TOKEN_TTL_MINUTES,
    MAX_NODE_NAME_LENGTH,
    MAX_NODES_PER_USER,
    NODE_STALE_MINUTES,
    WIZARD_SLOW_MINUTES,
    UpdateErrorCode,
)
from note_cue_hub.model.orm import Node, NodeInstallToken
from note_cue_hub.service.node_state import NodeStatus
from tests.fakes import TestUser
from tests.hub.conftest import HubWebEnv, MakeHubUser, MakeNode, hub_login
from tests.hub.node_api_helpers import load_node, report_body
from tests.hub.test_node_service import add_release

FORBIDDEN_WORDS = ("公钥", "私钥", "令牌", "签名", "摘要", "容器", "镜像", "心跳")
HTTP_BAD_REQUEST = 400
XSS_TEXT = "<script>alert(1)</script>"
CODE_PATTERN = re.compile(r'id="node-code"[^>]*>([^<]+)<')
STEP_PATTERN = re.compile(r'data-testid="wizard-step-(\d)"')
CSRF_VALUE_PATTERN = re.compile(r'name="csrf_token" value="[^"]*"')
SCRIPT_PATHS = (HUB_STATIC_DIR / "js" / "node-wizard.js", HUB_STATIC_DIR / "js" / "hub.js")


@pytest.fixture(autouse=True)
def fresh_reauth_limiter(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(admin_reauth, "reauth_limiter", LoginRateLimiter())


@dataclass(slots=True)
class Visitor:
    """已登录的普通用户。"""

    env: HubWebEnv
    client: httpx.AsyncClient
    user: TestUser
    csrf: str

    async def post(self, path: str, **fields: str) -> httpx.Response:
        return await self.client.post(path, data={"csrf_token": self.csrf, **fields})

    async def create(self, name: str = "书房") -> str:
        """登记一台，返回它的详情页地址。"""
        response = await self.post("/nodes", name=name)
        assert response.status_code == 303
        return response.headers["location"].removesuffix("/setup")

    async def current_step(self, url: str) -> int:
        page = await self.client.get(f"{url}/setup")
        assert page.status_code == 200
        return shown_step(page)

    async def change_node(self, url: str, **values: Any) -> None:
        async with self.env.context.session_factory() as session:
            await session.execute(update(Node).where(Node.public_id == url.rpartition("/")[2]).values(**values))
            await session.commit()

    async def age_tokens(self, minutes: int) -> None:
        """把安装码的生成与过期时间都往前挪。"""
        shift = minutes * MILLIS_PER_MINUTE
        async with self.env.context.session_factory() as session:
            await session.execute(
                update(NodeInstallToken).values(
                    gmt_create=NodeInstallToken.gmt_create - shift, expires_at=NodeInstallToken.expires_at - shift
                )
            )
            await session.commit()


def shown_step(page: httpx.Response) -> int:
    match = STEP_PATTERN.search(page.text)
    assert match is not None
    assert f"第 {match.group(1)} 步，共 5 步" in page.text
    return int(match.group(1))


async def visit(env: HubWebEnv, user: TestUser) -> Visitor:
    client = env.open_client()
    return Visitor(env, client, user, await hub_login(client, user))


@pytest.fixture
async def visitor(hub_web: HubWebEnv, make_hub_user: MakeHubUser) -> AsyncIterator[Visitor]:
    yield await visit(hub_web, await make_hub_user())


async def test_walk_through_all_five_screens(visitor: Visitor) -> None:
    """用真实的登记与上报接口推着向导走；每一步退出再进来都是同一屏。"""
    await add_release(visitor.env.context)
    machine = visitor.env.open_client()
    assert "/nodes/new" in (await visitor.client.get("/nodes")).text
    first = await visitor.client.get("/nodes/new")
    assert shown_step(first) == 1
    assert "一个域名" in first.text and "先备案" in first.text

    url = await visitor.create()
    second = await visitor.client.get(f"{url}/setup")
    assert shown_step(second) == 2 and "node-code" not in second.text
    issued = await visitor.post(f"{url}/command")
    assert (issued.status_code, shown_step(issued)) == (200, 2)
    assert issued.headers["cache-control"] == "no-store"
    assert "30 分钟内有效，只能用一次" in issued.text
    assert "https://notice.xiaoclab.top/releases/</strong> 开头，不是的话不要运行" in issued.text
    assert "第一次安装，请再到 GitHub 发布页核对一次校验值。" in issued.text
    code = CODE_PATTERN.search(issued.text)
    assert code is not None
    assert issued.text.count(code.group(1)) == 1

    assert await visitor.current_step(url) == 3
    assert code.group(1) not in (await visitor.client.get(f"{url}/setup")).text

    registered = await machine.post("/api/node/register", json={"token": code.group(1), "arch": "amd64"})
    assert (await visitor.client.get(f"{url}/progress")).json() == {"step": 3, "status": "connected", "error": ""}
    headers = {"Authorization": f"Bearer {registered.json()['node_token']}"}

    async def report(**values: Any) -> None:
        response = await machine.post("/api/node/heartbeat", json=report_body(**values), headers=headers)
        assert response.status_code == 200

    empty = {"version": "", "sequence": 0, "highest_sequence": 0, "is_healthy": False}
    await report(**empty)
    fourth = await visitor.client.get(f"{url}/setup")
    assert shown_step(fourth) == 4
    assert "服务器已经报到。接下来请回到终端，按提示填你的域名。" in fourth.text

    failure = {"sequence": 12, "result": "failed", "error_code": "disk_full", "finished_at": now_millis()}
    await report(**empty, last_update=failure)
    assert "服务器硬盘不够了，请清理出至少 10 GB" in (await visitor.client.get(f"{url}/setup")).text
    await report(is_healthy=False)
    assert "正在启动" in (await visitor.client.get(f"{url}/setup")).text
    assert "还没装好" not in (await visitor.client.get(url)).text

    await report()
    fifth = await visitor.client.get(f"{url}/setup")
    assert shown_step(fifth) == 5
    assert "和本站的账号无关" in fifth.text and "sudo note-cue-node setup-code" in fifth.text
    assert f'href="{url}"' in fifth.text
    detail = (await visitor.client.get(url)).text
    assert "v1.3.0" in detail and "正常" in detail and "用了 1 个，共 3 个" in detail


@pytest.mark.parametrize(
    ("name", "message"),
    [("", "名字要在 1 到 32 个字之间"), ("字" * 33, "名字要在 1 到 32 个字之间"), ("a\tb", "看不见的特殊字符")],
)
async def test_bad_names_stay_on_the_first_screen(visitor: Visitor, name: str, message: str) -> None:
    response = await visitor.post("/nodes", name=name)
    assert (response.status_code, shown_step(response)) == (400, 1)
    assert message in response.text


async def test_at_most_three_servers(visitor: Visitor) -> None:
    for index in range(MAX_NODES_PER_USER):
        await visitor.create(f"n{index}")
    refused = await visitor.post("/nodes", name="again")
    assert refused.status_code == 409
    assert "每人最多登记 3 台" in refused.text
    assert "每人最多登记 3 台" in (await visitor.client.get("/nodes/new")).text
    listing = (await visitor.client.get("/nodes")).text
    assert "/nodes/new" not in listing and "每人最多登记 3 台" in listing


async def test_names_are_escaped(visitor: Visitor) -> None:
    url = await visitor.create(XSS_TEXT)
    for path in ("/nodes", url, f"{url}/setup"):
        page = (await visitor.client.get(path)).text
        assert XSS_TEXT not in page and "&lt;script&gt;" in page
    assert XSS_TEXT not in (await visitor.post("/nodes", name=XSS_TEXT * 2)).text


async def test_command_failures(visitor: Visitor) -> None:
    url = await visitor.create()
    missing = await visitor.post(f"{url}/command")
    assert (missing.status_code, shown_step(missing)) == (409, 2)
    assert "还没有准备好可安装的版本，请联系管理员" in missing.text
    await add_release(visitor.env.context)
    for _ in range(INSTALL_COMMAND_MAX_PER_HOUR):
        assert (await visitor.post(f"{url}/command")).status_code == 200
    limited = await visitor.post(f"{url}/command")
    assert (limited.status_code, shown_step(limited)) == (429, 2)
    assert "生成得太频繁了，请过一会儿再试" in limited.text
    assert CODE_PATTERN.search(limited.text) is None


async def test_slow_expired_and_regenerated(visitor: Visitor) -> None:
    await add_release(visitor.env.context)
    url = await visitor.create()
    await visitor.post(f"{url}/command")
    await visitor.age_tokens(WIZARD_SLOW_MINUTES + 1)
    slow = (await visitor.client.get(f"{url}/setup")).text
    assert "还没有收到你的服务器的消息" in slow and "写着「失败」就照它说的做" in slow
    await visitor.age_tokens(INSTALL_TOKEN_TTL_MINUTES)
    expired = await visitor.client.get(f"{url}/setup")
    assert shown_step(expired) == 3 and "安装码过期了，请回上一步重新生成" in expired.text
    assert "data-wizard-poll" not in expired.text
    back = await visitor.client.get(f"{url}/setup", params={"step": 2})
    assert shown_step(back) == 2 and "生成安装命令" in back.text
    await visitor.post(f"{url}/command")
    assert (await visitor.client.get(f"{url}/progress")).json()["status"] == "waiting"


async def test_skipping_is_brought_back(visitor: Visitor) -> None:
    url = await visitor.create()
    for step in (1, 3, 4, 5, 99, -1):
        response = await visitor.client.get(f"{url}/setup", params={"step": step})
        assert (response.status_code, response.headers["location"]) == (303, f"{url}/setup")
    assert (await visitor.client.get(f"{url}/setup", params={"step": 2})).status_code == 200


async def test_progress_is_private_json(visitor: Visitor) -> None:
    url = await visitor.create()
    response = await visitor.client.get(f"{url}/progress")
    assert response.json() == {"step": 2, "status": "todo", "error": ""}
    assert response.headers["cache-control"] == "no-store"
    assert (await visitor.env.open_client().get(f"{url}/progress")).headers["location"] == "/login"


async def test_other_peoples_servers_look_like_missing_ones(
    visitor: Visitor, make_hub_user: MakeHubUser, make_node: MakeNode
) -> None:
    owner = await make_hub_user()
    node = await make_node(owner, name="别人的书房")
    missing_ids = (secrets.token_hex(16), "x", "a" * 500, "%00")

    async def answers(public_id: str) -> list[tuple[int, str]]:
        url = f"/nodes/{public_id}"
        fields = {"name": "", "current_password": visitor.user.password}
        responses = [
            *[await visitor.client.get(url + suffix) for suffix in ("", "/setup", "/setup?step=5", "/progress")],
            *[await visitor.post(url + suffix, **fields) for suffix in ("/command", "/rename", "/revoke", "/delete")],
        ]
        return [(response.status_code, CSRF_VALUE_PATTERN.sub("", response.text)) for response in responses]

    foreign = await answers(node.public_id)
    assert {status for status, _ in foreign} == {404}
    for public_id in missing_ids:
        assert await answers(public_id) == foreign
    # 二次验证锁定期间也不能区分
    for _ in range(LOGIN_MAX_FAILURES):
        admin_reauth.reauth_limiter.record_failure(str(visitor.user.id))
    assert await answers(node.public_id) == foreign
    assert (await load_node(visitor.env.context, node.id)).token_hash == node.token_hash
    assert "别人的书房" not in (await visitor.client.get("/nodes")).text


async def test_managers_cannot_use_the_user_pages_for_others(
    hub_web: HubWebEnv, make_hub_user: MakeHubUser, make_node: MakeNode
) -> None:
    node = await make_node(await make_hub_user())
    assert (await hub_web.client.get(f"/nodes/{node.public_id}")).status_code == 404


async def test_every_post_checks_csrf(visitor: Visitor) -> None:
    url = await visitor.create()
    fields = {"name": "改了", "current_password": visitor.user.password}
    for path in ("/nodes", *(f"{url}/{action}" for action in ("command", "rename", "revoke", "delete"))):
        # 空的字段在表单解析时就被当作缺失拒绝，走不到比对那一步
        for token, status_code in (("", 422), (secrets.token_urlsafe(), 403)):
            response = await visitor.client.post(path, data={"csrf_token": token, **fields})
            assert response.status_code == status_code
    nodes = await visitor.env.context.nodes.list_nodes(visitor.user.id)
    assert [node.name for node in nodes] == ["书房"]


async def test_login_is_required_everywhere(visitor: Visitor) -> None:
    url = await visitor.create()
    guest = visitor.env.open_client()
    for route in node_routes.router.routes:
        path = route.path.replace("/nodes/{public_id}", url)
        for method in route.methods - {"HEAD"}:
            response = await guest.request(method, path, data={"csrf_token": "x"} if method == "POST" else None)
            assert (response.status_code, response.headers["location"]) == (303, "/login"), path


async def test_rename(visitor: Visitor) -> None:
    url = await visitor.create()
    response = await visitor.post(f"{url}/rename", name=" 学校 ")
    assert response.headers["location"] == f"{url}?notice=renamed"
    assert "学校" in (await visitor.client.get(url)).text
    too_long = "名" * (MAX_NODE_NAME_LENGTH + 1)
    refused = await visitor.post(f"{url}/rename", name=too_long)
    assert refused.status_code == HTTP_BAD_REQUEST
    assert 'id="rename-error"' in refused.text and f'value="{too_long}"' in refused.text
    assert [node.name for node in await visitor.env.context.nodes.list_nodes(visitor.user.id)] == ["学校"]


async def test_concurrent_reauth_does_not_add_guesses(
    hub_web: HubWebEnv, make_hub_user: MakeHubUser, make_node: MakeNode
) -> None:
    person = await visit(hub_web, await make_hub_user())
    url = f"/nodes/{(await make_node(person.user)).public_id}"
    wrong = {"current_password": secrets.token_hex(4)}
    attempts = [person.post(f"{url}/{action}", **wrong) for action in ["revoke", "delete"] * LOGIN_MAX_FAILURES]
    places = [reply.headers["location"] for reply in await asyncio.gather(*attempts)]
    assert places.count(f"{url}?notice=reauth_failed") == LOGIN_MAX_FAILURES
    assert places.count(f"{url}?notice=reauth_locked") == LOGIN_MAX_FAILURES


async def test_revoke_and_delete_need_reauth(
    hub_web: HubWebEnv, make_hub_user: MakeHubUser, make_node: MakeNode
) -> None:
    person = await visit(hub_web, await make_hub_user(totp=True))
    node = await make_node(person.user, version="v1.3.0", last_seen_at=now_millis())
    url = f"/nodes/{node.public_id}"
    page = (await person.client.get(url)).text
    assert page.count('name="current_password"') == 2 and page.count('name="totp_code"') == 2
    for action in ("revoke", "delete"):
        response = await person.post(f"{url}/{action}", current_password=person.user.password, totp_code="000")
        assert response.headers["location"] == f"{url}?notice=reauth_failed"
    code = pyotp.TOTP(person.user.totp_seed).now()
    response = await person.post(f"{url}/revoke", current_password=person.user.password, totp_code=code)
    assert response.headers["location"] == f"{url}?notice=revoked"
    assert (await load_node(hub_web.context, node.id)).token_hash is None
    page = (await person.client.get(url)).text
    assert "已断开" in page and f"{url}/revoke" not in page and "重新接入" in page


async def test_delete_and_lockout(visitor: Visitor) -> None:
    url = await visitor.create()
    for _ in range(LOGIN_MAX_FAILURES):
        await visitor.post(f"{url}/delete", current_password=secrets.token_urlsafe())
    locked = await visitor.post(f"{url}/delete", current_password=visitor.user.password)
    assert locked.headers["location"] == f"{url}?notice=reauth_locked"
    assert (await visitor.client.get(url)).status_code == 200
    admin_reauth.reauth_limiter.reset(str(visitor.user.id))
    done = await visitor.post(f"{url}/delete", current_password=visitor.user.password)
    assert done.headers["location"] == "/nodes?notice=deleted"
    assert "已删除" in (await visitor.client.get("/nodes?notice=deleted")).text
    assert (await visitor.client.get(url)).status_code == 404


async def test_detail_troubleshooting(visitor: Visitor) -> None:
    url = await visitor.create()
    now = now_millis()
    await visitor.change_node(url, version="v1.3.0", is_healthy=True, last_seen_at=now, registered_at=now)
    assert "troubleshooting" not in (await visitor.client.get(url)).text
    await visitor.change_node(url, last_seen_at=now - (NODE_STALE_MINUTES + 1) * MILLIS_PER_MINUTE)
    stale = (await visitor.client.get(url)).text
    assert "很久没有消息" in stale and "sudo note-cue-node doctor" in stale
    await visitor.change_node(url, last_seen_at=now, is_healthy=False)
    assert "不正常" in (await visitor.client.get(url)).text


@pytest.mark.parametrize("code", list(UpdateErrorCode))
async def test_every_error_code_has_its_own_words(visitor: Visitor, code: UpdateErrorCode) -> None:
    ui = visitor.client._transport.app.state.templates.env.get_template("nodes/_nodes.html").module
    install, updated = ui.ERRORS[code.value]
    assert install and updated
    await add_release(visitor.env.context)
    url = await visitor.create()
    await visitor.post(f"{url}/command")
    now = now_millis()
    async with visitor.env.context.session_factory() as session:
        await session.execute(update(NodeInstallToken).values(used_at=now))
        await session.commit()
    failure = {"last_update_result": "failed", "last_update_error": code.value, "last_update_at": now}
    await visitor.change_node(url, last_seen_at=now, **failure)
    assert install in (await visitor.client.get(f"{url}/setup")).text
    assert updated in (await visitor.client.get(url)).text


async def test_reconnecting_an_installed_server(visitor: Visitor, make_node: MakeNode) -> None:
    node = await make_node(visitor.user, version="v1.3.0", is_healthy=True, last_seen_at=now_millis())
    url = f"/nodes/{node.public_id}"
    page = (await visitor.post(f"{url}/command")).text
    assert "sudo note-cue-node enroll https://" in page and "node-install" not in page
    await add_release(visitor.env.context)
    page = (await visitor.post(f"{url}/command")).text
    assert "node-install" in page and "重装过系统" in page
    # 新的还没连上：详情页照常显示正常
    assert "还差几步" not in (await visitor.client.get(url)).text


async def test_registered_but_unfinished_server_gets_both_commands(visitor: Visitor, make_node: MakeNode) -> None:
    """安装脚本对登记过的服务器会跳过登记，只给安装命令的话新安装码永远用不掉。"""
    await add_release(visitor.env.context)
    node = await make_node(visitor.user)
    page = (await visitor.post(f"/nodes/{node.public_id}/command")).text
    assert "sudo bash note-cue-install.sh" in page
    assert "已经登记过，跳过" in page and "sudo note-cue-node enroll https://" in page


async def test_adopt_command_is_only_for_unfinished_servers(visitor: Visitor, make_node: MakeNode) -> None:
    await add_release(visitor.env.context)
    fresh = await make_node(visitor.user, token_hash=None, registered_at=None)
    registered = await make_node(visitor.user)
    for node in (fresh, registered):
        page = (await visitor.post(f"/nodes/{node.public_id}/command")).text
        assert "这台服务器上已经在用 notice·cue？" in page
        assert re.search(r'id="node-adopt"[^>]*>[^<]* --adopt ~/note-cue</code>', page)
        assert "先在命令末尾加" in page and "--check" in page and "只检查，不改动" in page
    installed = await make_node(visitor.user, version="v1.3.0", is_healthy=True, last_seen_at=now_millis())
    page = (await visitor.post(f"/nodes/{installed.public_id}/command")).text
    assert "node-install" in page and "--adopt" not in page and "已经在用" not in page


async def test_labels_cover_every_value(visitor: Visitor) -> None:
    ui = visitor.client._transport.app.state.templates.env.get_template("nodes/_nodes.html").module
    assert set(ui.STATUSES) == set(NodeStatus)
    assert set(ui.SETUP_ERRORS) == set(node_routes.SetupError)
    assert set(ui.NOTICES) == set(node_routes.NodeNotice)
    assert set(ui.ERRORS) == set(UpdateErrorCode)


def test_wording_and_unsafe_calls() -> None:
    """硬约束 55：模板与脚本的源码里（连注释）都没有禁用的词；也不绕过转义。"""
    templates = sorted((HUB_TEMPLATE_DIR / "nodes").glob("*.html"))
    assert len(templates) >= len(node_routes.STEP_TEMPLATES) + 2
    for path in (*templates, *SCRIPT_PATHS):
        text = path.read_text(encoding="utf-8")
        assert [word for word in FORBIDDEN_WORDS if word in text] == [], path.name
        assert not re.search(r"\|\s*safe|innerHTML|outerHTML|insertAdjacentHTML|document\.write", text), path.name
    routes = (HUB_TEMPLATE_DIR.parent / "api" / "node_routes.py").read_text(encoding="utf-8")
    assert not any(
        word in message for message in re.findall(r'MESSAGE = "([^"]+)"', routes) for word in FORBIDDEN_WORDS
    )


async def test_script_and_styles_are_served(visitor: Visitor) -> None:
    for path in ("/static/js/node-wizard.js", "/static/js/hub.js", "/static/css/nodes.css", "/static/css/hub.css"):
        assert (await visitor.client.get(path)).status_code == 200
