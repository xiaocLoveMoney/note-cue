"""看板与日历：登录门、CSRF、转义、反馈、群分级、邮件设置、ICS token（按当前用户取数）。

另提供给其他测试复用的 ``_settings`` ``_csrf`` ``_login`` ``make_owner``：``_login`` 以库里的 owner 登录
（没有 owner 时现建一个），代替单用户时代按 ``DASHBOARD_PASSWORD`` 登录的写法。
"""

import re
import secrets
from html import escape
from pathlib import Path

import httpx
import pytest
from icalendar import Calendar

from note_cue.api import settings_routes
from note_cue.api.app import create_app
from note_cue.api.deps import usd
from note_cue.api.security import CooldownLimiter
from note_cue.app_context import MissingConfigError, build_context
from note_cue.clock import now_millis
from note_cue.config import Settings
from note_cue.consts.app_consts import APP_ENV_LABEL, APP_ENV_NAME
from note_cue.consts.auth_consts import Role, UserStatus
from note_cue.consts.calendar_consts import CalendarSyncState
from note_cue.consts.group_consts import GroupTier
from note_cue.consts.item_consts import FeedbackVerdict, ItemCategory, ItemStatus, Urgency
from note_cue.consts.notify_consts import NotifyChannel, NotifyKind, NotifyResult, SmtpSecurity
from note_cue.consts.qq_device_consts import (
    DEVICE_CHANGE_PATH,
    PASSWORD_CANCEL_ROUTE,
    PASSWORD_CAPTCHA_ROUTE,
    PASSWORD_LOGIN_ROUTE,
    PASSWORD_NEW_DEVICE_ROUTE,
    PASSWORD_STATUS_ROUTE,
)
from note_cue.consts.setting_consts import SecretSource
from note_cue.consts.time_consts import MILLIS_PER_DAY
from note_cue.consts.web_consts import HomePage, ItemSortField, ReadingPane, SettingsTab, TimeTone
from note_cue.dao import user_dao
from note_cue.dao.database import SessionFactory
from note_cue.labels import KIND_LABELS, LABELS, SORT_LABELS, kind_label, label, sort_label
from note_cue.manager.password_hasher import token_digest
from note_cue.model.orm import Feedback, GroupInfo, ItemSource, NoticeItem, RawMessage
from note_cue.service.dashboard_service import NavCounts
from note_cue.service.errors import ItemNotFoundError
from note_cue.service.mail_template_service import default_template
from note_cue.service.user_settings_service import UiPreferences
from tests.fakes import ScriptedCompleter, TestUser, create_user, login_as
from tests.fakes_llbot import bind_legacy_slot, runtime_of
from tests.test_notify_service import RecordingNotifier
from tests.validation_support import assert_friendly_http_errors, page_without_csrf

SECRET_BYTES = 24
"""测试用随机口令 / token 的字节数；运行时生成，仓库里不出现像凭据的字面量。"""
PASSWORD = secrets.token_urlsafe(SECRET_BYTES)
CALENDAR_TOKEN = secrets.token_urlsafe(SECRET_BYTES)
SESSION_SECRET = secrets.token_urlsafe(SECRET_BYTES)
CSRF_PATTERN = re.compile(r'name="csrf_token" value="([^"]+)"')
XSS_TEXT = "<script>alert(1)</script> 周五晚7点直播"
INLINE_SCRIPT_PATTERN = re.compile(r"<script(?![^>]*\bsrc=)[^>]*>")
TEXTAREA_PATTERN = re.compile(r"<textarea.*?</textarea>", re.S)
INLINE_STYLE_PATTERN = re.compile(r"<style|\sstyle=|\son[a-z]+=")
LIST_PAGES = ("/today", "/inbox", "/starred", "/snoozed", "/items", "/archive")
SETTINGS_PAGES = tuple(f"/settings?tab={tab.value}" for tab in SettingsTab)
PAGES = (*LIST_PAGES, "/calendar", "/search?q=直播", "/groups", "/qq", *SETTINGS_PAGES)
LOGO_URL = "/static/img/logo.svg"
STATIC_ASSETS = (
    "css/tokens.css",
    "css/ui.css",
    "css/app-tokens.css",
    "css/shell.css",
    "css/icons-motion.css",
    "css/components.css",
    "css/front.css",
    "css/list.css",
    "css/day-strip.css",
    "css/calendar.css",
    "css/detail.css",
    "css/settings.css",
    "css/groups.css",
    "css/study.css",
    "fonts/google-sans-flex-latin.woff2",
    "js/front.js",
    "js/motion.js",
    "js/live.js",
    "js/day-strip.js",
    "js/keys.js",
    "js/groups.js",
    "js/study.js",
    "vendor/gsap/gsap.min.js",
    "vendor/gsap/Flip.min.js",
    "app.js",
    "theme-init.js",
)
DENSITIES = ("default", "comfortable", "compact")
NAV_PATHS = (
    "/inbox",
    "/starred",
    "/snoozed",
    "/today",
    "/calendar",
    "/items",
    "/archive",
    "/study/chaoxing",
    "/study/unipus",
    "/groups",
    "/qq",
    "/settings",
    "/admin/users",
)
"""侧栏导航的顺序；管理入口只给有权限的人。"""
SMTP_USER = "sender@example.com"
EXTERNAL_RESOURCE_PATTERN = re.compile(r"""(?:src|href|action)=["']?(?:https?:)?//""")
OWNER_USERNAME = "owner_board"
GROUP_ID = 900000001


def _settings(tmp_path: Path, **overrides) -> Settings:
    values = dict(
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'web.db'}",
        profile_path=tmp_path / "missing-profile.yaml",
        groups_path=tmp_path / "missing-groups.yaml",
        dashboard_password=PASSWORD,
        session_secret=SESSION_SECRET,
        calendar_token=CALENDAR_TOKEN,
    )
    return Settings(_env_file=None, **{**values, **overrides})


async def make_owner(session_factory: SessionFactory, settings: Settings) -> TestUser:
    """建 owner（已开 TOTP、不要求改口令）；``settings`` 里配了日历 token 时把它的摘要存给 owner。"""
    owner = await create_user(
        session_factory,
        role=Role.OWNER,
        username=OWNER_USERNAME,
        session_secret=settings.session_secret.get_secret_value(),
    )
    token = settings.calendar_token.get_secret_value()
    if token:
        async with session_factory() as session:
            await user_dao.set_calendar_token_hash(session, owner.id, token_digest(token), now_millis())
            await session.commit()
    return owner


async def ensure_owner(session_factory: SessionFactory, settings: Settings | None = None) -> int:
    """库里 owner 的 id；还没有 owner 时现建一个（给了 ``settings`` 时同 ``make_owner``）。"""
    async with session_factory() as session:
        owner = await user_dao.get_owner(session)
    if owner is not None:
        return owner.id
    if settings is None:
        return (await create_user(session_factory, role=Role.OWNER, username=OWNER_USERNAME)).id
    return (await make_owner(session_factory, settings)).id


async def _login(client: httpx.AsyncClient) -> None:
    """以库里的 owner 登录（直接种会话 Cookie）；库里还没有 owner 时现建一个。"""
    context = client._transport.app.state.context  # noqa: SLF001 - 测试替身：取被测应用的上下文
    owner_id = await ensure_owner(context.session_factory, context.settings)
    if context.operator_id is None:
        # 与 main 一致：库里第一个 owner 就是初始 owner（QQ 接入的归属者）
        context.operator_id = owner_id
    async with context.session_factory() as session:
        owner = await user_dao.get_user(session, owner_id)
    if runtime_of(context, context.operator_id) is None:
        # 与 main 一致：初始 owner 占着 0 号槽位，启动时建好运行时
        await bind_legacy_slot(context, context.operator_id)
    await login_as(client, owner)


@pytest.fixture
def mail_notifier() -> RecordingNotifier:
    return RecordingNotifier(channel=NotifyChannel.EMAIL)


@pytest.fixture
async def web(
    tmp_path: Path,
    database_url: str,
    session_factory: SessionFactory,
    mail_notifier: RecordingNotifier,
    monkeypatch: pytest.MonkeyPatch,
):
    for name in ("test_mail_limiter", "test_bark_limiter", "test_llm_limiter"):
        monkeypatch.setattr(settings_routes, name, CooldownLimiter(60))
    settings = _settings(
        tmp_path,
        database_url=database_url,
        mail_to="env@example.com",
        smtp_host="smtp.example.com",
        smtp_user=SMTP_USER,
    )
    owner = await make_owner(session_factory, settings)
    context = build_context(
        settings, completer=ScriptedCompleter(["{}"]), notifiers=[mail_notifier], operator_id=owner.id
    )
    now = now_millis()
    async with context.session_factory() as session:
        session.add(
            GroupInfo(
                user_id=owner.id,
                group_id=GROUP_ID,
                name="虚构群",
                note="班级群",
                tier="full",
                gmt_create=now,
                gmt_modified=now,
            )
        )
        raw = RawMessage(
            user_id=owner.id,
            group_id=GROUP_ID,
            message_id="1",
            sender_id=800000011,
            sent_at=now,
            segments=[],
            plain_text=XSS_TEXT,
            prefilter_result="candidate",
            gmt_create=now,
            gmt_modified=now,
        )
        item = NoticeItem(
            user_id=owner.id,
            title="<b>直播</b>",
            category="activity",
            urgency=Urgency.DIGEST,
            fingerprint="f",
            group_id=GROUP_ID,
            confidence=0.9,
            start_at=now + MILLIS_PER_DAY,
            source_text=XSS_TEXT,
            gmt_create=now,
            gmt_modified=now,
        )
        session.add_all([raw, item])
        await session.flush()
        session.add(ItemSource(item_id=item.id, raw_message_id=raw.id, gmt_create=now))
        await session.commit()
    app = create_app(context)
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            yield client, context, item.id
    finally:
        await context.close()


async def _csrf(client: httpx.AsyncClient, path: str) -> str:
    match = CSRF_PATTERN.search((await client.get(path)).text)
    assert match, path
    return match.group(1)


async def test_requires_login(web) -> None:
    # 口令登录本身归账号模块（test_auth_*），这里只看看板页面的登录门与登录表单的 CSRF
    client, _, item_id = web
    assert (await client.get("/")).headers["location"] == "/login"
    assert (await client.get(f"/items/{item_id}")).status_code == 303
    assert (await client.get("/calendar")).status_code == 303
    assert (await client.get("/qq")).status_code == 303
    await _csrf(client, "/login")
    forged = {"csrf_token": "bad", "identifier": OWNER_USERNAME, "password": PASSWORD}
    assert (await client.post("/login", data=forged)).status_code == 403
    response = await client.get("/healthz")
    assert response.json()["status"] == "ok"
    assert response.headers["x-frame-options"] == "DENY"


async def test_escaping_and_feedback(web) -> None:
    client, context, item_id = web
    await _login(client)
    home = await client.get("/")
    assert home.status_code == 303 and home.headers["location"] == "/today"
    page = (await client.get("/items")).text
    assert "<b>直播</b>" not in page and "&lt;b&gt;直播&lt;/b&gt;" in page
    detail = (await client.get(f"/items/{item_id}")).text
    owner_id = context.operator_id
    view = (await context.dashboard.item_detail(owner_id, item_id)).view
    assert view.item.id == item_id and view.anchor_at is not None and not view.is_deadline_anchor
    assert view.tone == TimeTone.ACCENT and view.relative_text == "明天" and not view.is_overdue
    assert view.group_label == "班级群"
    week = (await context.dashboard.item_detail(owner_id, item_id)).week
    assert len(week) == 7 and sum(cell.is_anchor for cell in week) == 1
    assert week[0].day.weekday() == 0 and not any(cell.is_previous for cell in week)
    # 紧急度与推送类型的取值重名（digest），标签不能串
    assert ">摘要</span>" in detail and "每日摘要" not in detail
    assert "<script>alert(1)</script>" not in detail and "&lt;script&gt;" in detail
    assert "800000011" not in detail and "*0011" in detail

    # 缺 CSRF token 的提交被拒绝
    rejected = await client.post(f"/items/{item_id}/feedback", data={"verdict": "irrelevant", "csrf_token": "x"})
    assert rejected.status_code == 403
    token = await _csrf(client, f"/items/{item_id}")
    response = await client.post(f"/items/{item_id}/feedback", data={"verdict": "irrelevant", "csrf_token": token})
    assert response.status_code == 303
    async with context.session_factory() as session:
        item = await session.get(NoticeItem, item_id)
        feedback = (await session.execute(Feedback.__table__.select())).first()
    assert item.status == ItemStatus.IGNORED and feedback.expected["is_relevant"] is False


async def test_correction_validation_and_paging_limits(web) -> None:
    client, context, item_id = web
    await _login(client)
    token = await _csrf(client, f"/items/{item_id}")
    bad = await client.post(
        f"/items/{item_id}/feedback", data={"verdict": "corrected", "csrf_token": token, "title": "", "start_time": "x"}
    )
    assert bad.status_code == 400
    blank = await client.post(
        f"/items/{item_id}/feedback", data={"verdict": "corrected", "csrf_token": token, "title": "   "}
    )
    assert blank.status_code == 400 and "标题没有保存" in blank.text
    good = await client.post(
        f"/items/{item_id}/feedback",
        data={
            "verdict": "corrected",
            "csrf_token": token,
            "title": "期末答疑",
            "start_time": "2027-01-05T19:00",
            "location": "C105",
        },
    )
    assert good.status_code == 303
    async with context.session_factory() as session:
        item = await session.get(NoticeItem, item_id)
    assert item.title == "期末答疑" and item.location == "C105" and item.status == ItemStatus.CONFIRMED
    assert (await client.get("/items?page_size=1000")).status_code == 422
    assert (await client.get("/items?sort=gmt_create;drop")).status_code == 422
    assert (await client.get("/archive?page=0")).status_code == 422


def test_usd_filter() -> None:
    assert usd(12300) == "$0.0123"
    assert usd(0) == "$0.0000"
    assert usd(1_234_567) == "$1.2346"
    assert usd(50) == "$0.0001" and usd(49) == "$0.0000"
    assert usd(None) == "—"


async def test_group_tier_update(web) -> None:
    client, context, _ = web
    await _login(client)
    page = await client.get("/groups")
    assert page.status_code == 200 and "虚构群" in page.text
    token = await _csrf(client, "/groups")
    response = await client.post(f"/groups/{GROUP_ID}/tier", data={"tier": "ignore", "csrf_token": token})
    assert response.status_code == 303
    async with context.session_factory() as session:
        assert (await session.get(GroupInfo, (context.operator_id, GROUP_ID))).tier == "ignore"
    missing = await client.post("/groups/900000009/tier", data={"tier": "ignore", "csrf_token": token})
    assert missing.status_code == 404


async def test_calendar_feed(web) -> None:
    client, context, item_id = web
    assert (await client.get(f"/calendar/{secrets.token_urlsafe(SECRET_BYTES)}.ics")).status_code == 404
    response = await client.get(f"/calendar/{CALENDAR_TOKEN}.ics")
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/calendar")
    events = Calendar.from_ical(response.content).events
    assert [str(event["summary"]) for event in events] == ["<b>直播</b>"]
    # 被忽略后不再出现在日历中
    async with context.session_factory() as session:
        (await session.get(NoticeItem, item_id)).status = ItemStatus.IGNORED
        await session.commit()
    assert Calendar.from_ical((await client.get(f"/calendar/{CALENDAR_TOKEN}.ics")).content).events == []


async def test_weak_secrets_rejected(tmp_path: Path) -> None:
    context = build_context(
        _settings(tmp_path, calendar_token="short"), completer=ScriptedCompleter(["{}"]), notifiers=[]
    )
    with pytest.raises(MissingConfigError):
        create_app(context)
    await context.close()


def test_label_tables_have_no_colliding_values() -> None:
    # StrEnum 的值相同就是同一个字典键：同一张表里出现重名会悄悄互相覆盖
    general = [GroupTier, ItemStatus, Urgency, ItemCategory, FeedbackVerdict, NotifyResult, SecretSource, SmtpSecurity]
    values = [member.value for enum in general for member in enum]
    assert len(values) == len(set(values)) == len(LABELS)
    assert set(KIND_LABELS) == set(NotifyKind) and set(SORT_LABELS) == set(ItemSortField)
    assert label("deadline") == "截止" and sort_label("deadline") == "截止时间"
    assert label("digest") == "摘要" and kind_label("digest") == "每日摘要"


async def test_pages_follow_strict_csp(web) -> None:
    client, context, item_id = web
    login_page = await client.get("/login")
    policy = login_page.headers["content-security-policy"]
    assert "script-src 'self'" in policy and "style-src 'self'" in policy and "unsafe" not in policy
    assert (
        INLINE_SCRIPT_PATTERN.search(login_page.text) is None and INLINE_STYLE_PATTERN.search(login_page.text) is None
    )
    await _login(client)
    # 分屏时列表页多渲染一份详情，两种都要检查
    for pane in ReadingPane:
        await context.user_settings.update_ui_preferences(
            context.operator_id, UiPreferences(pane, HomePage.TODAY, False)
        )
        # 登录页的检查在上面（未登录时）；已登录再打开 /login 会被送回看板
        for path in (*PAGES, f"/items/{item_id}", f"/today?item={item_id}"):
            response = await client.get(path)
            assert response.status_code == 200, (pane, path)
            # 邮件模板编辑框里是转义后的模板源码（文本，不是标记），检查前去掉
            page = TEXTAREA_PATTERN.sub("", response.text)
            # 策略不允许内联脚本、内联样式和事件属性，页面里也不能出现
            assert INLINE_SCRIPT_PATTERN.search(page) is None, (pane, path)
            assert INLINE_STYLE_PATTERN.search(page) is None, (pane, path)
            assert EXTERNAL_RESOURCE_PATTERN.search(page) is None, (pane, path)
            assert f'data-reading-pane="{pane.value}"' in page, (pane, path)
    # 快速设置里的密度：三档各一个按钮；无 JS 时 <html> 按默认档显示
    page = (await client.get("/today")).text
    choices = re.findall(r'data-density-choice="([a-z]+)"', page)
    assert choices == list(DENSITIES) and 'data-density="default"' in page
    for asset in STATIC_ASSETS:
        assert (await client.get(f"/static/{asset}")).status_code == 200, asset
    assert (await client.get("/static/app.css")).status_code == 404
    # 标志：标签页图标与页面上的标志用同一个文件
    logo = await client.get(LOGO_URL)
    assert logo.status_code == 200 and logo.headers["content-type"].startswith("image/svg+xml")
    assert f'<link rel="icon" type="image/svg+xml" href="{LOGO_URL}">' in login_page.text
    assert 'class="brand-mark"' in login_page.text and 'class="brand-mark"' in page
    # 字标由 _brand.html 画，读屏读到的是完整名称；标签页标题用同一个名称
    for html in (login_page.text, page):
        assert 'class="brand-word" role="img" aria-label="notice·cue"' in html
        assert "· notice·cue</title>" in html and "· note-cue</title>" not in html
    assert "../img/logo.svg" in (await client.get("/static/css/shell.css")).text
    # 密度的存储键、取值与 token 在脚本和样式里都在
    init_script = (await client.get("/static/theme-init.js")).text
    app_script = (await client.get("/static/app.js")).text
    tokens = (await client.get("/static/css/app-tokens.css")).text
    assert "note-cue-density" in init_script and "note-cue-density" in app_script
    assert "data-density-choice" in app_script
    for density in DENSITIES:
        assert density in init_script and density in app_script and f'[data-density="{density}"]' in tokens
    for token in ("--space-row", "--space-gap", "--space-section", "--space-card"):
        assert tokens.count(f"{token}:") == 3, token


async def test_shell_keeps_every_entry_and_works_without_scripts(web) -> None:
    client, _, item_id = web
    await _login(client)
    page = (await client.get("/inbox")).text
    sidebar = re.search(r'<aside class="sidebar".*?</aside>', page, re.S).group()
    # 手机上才显示的「日程概览」不算在导航顺序里
    links = [path for path in re.findall(r'<a class="nav-item" href="([^"]+)"', sidebar) if path != "/panel"]
    assert links == list(NAV_PATHS)
    assert re.search(r'href="/inbox" aria-current="page"', sidebar) and 'data-live="nav"' in sidebar
    # 齿轮、新建、日程概览都是链接，没有脚本也能用；只有脚本能用的按钮带 js-only，由样式藏起来
    assert re.search(r'href="/settings\?tab=appearance" data-quick-settings', page)
    assert re.search(r'href="/items/new\?from=inbox" data-compose-open', page)
    assert re.search(r'href="/panel" data-panel-open="agenda"', page)
    for marker in ("data-nav-toggle", "data-shortcut-help", "data-drawer-close aria-label"):
        assert re.search(rf'<button type="button" class="icon-btn js-only" {marker}', page), marker
    # 旧侧栏上的其他入口：账号、退出、QQ 状态、主题三选一
    assert 'class="menu-item" href="/account"' in page and 'action="/logout"' in page
    assert re.search(r'<a class="status" href="/qq"', page)
    assert re.findall(r'data-theme-choice="([a-z]+)"', page) == ["light", "dark", "system"]
    # 设置、账号等页面没有来源列表，新建后不带来源；看事务的页面才有手机上的悬浮按钮
    account = (await client.get("/account")).text
    assert 'href="/items/new" data-compose-open' in account and 'class="compose-fab"' not in account
    assert 'class="compose-fab"' in (await client.get(f"/items/{item_id}")).text


async def test_reading_pane_switch_marks_the_current_choice(web) -> None:
    client, context, _ = web
    await _login(client)
    for pane in ReadingPane:
        await context.user_settings.update_ui_preferences(
            context.operator_id, UiPreferences(pane, HomePage.TODAY, False)
        )
        page = (await client.get("/today")).text
        form = re.search(r'<form method="post" action="/settings/reading-pane">.*?</form>', page, re.S).group()
        assert re.findall(r'value="([a-z]+)" data-autosubmit checked', form) == [pane.value]
        assert 'name="csrf_token"' in form and 'name="return_to" value="today"' in form


async def test_mail_settings_validation_and_save(web) -> None:
    client, context, _ = web
    assert (await client.get("/settings")).headers["location"] == "/login"
    await _login(client)
    page = (await client.get("/settings?tab=mail")).text
    # 环境变量里的 SMTP_* 现在是系统 SMTP，个人邮件页只显示「可用」，不显示系统发信账号
    assert 'value="env@example.com"' in page and "可用" in page and SMTP_USER not in page
    rejected = await client.post("/settings/mail", data={"csrf_token": "x", "mail_to": "a@example.com"})
    assert rejected.status_code == 403
    token = await _csrf(client, "/settings?tab=mail")
    for bad in ("not-an-email", "a@example.com\nBcc: b@example.com", "a b@example.com", "<x>@example.com"):
        response = await client.post("/settings/mail", data={"csrf_token": token, "mail_to": bad, "enabled": "on"})
        # 就地报错：写在收件邮箱旁边，已填的内容（转义后）与开关留着
        assert response.status_code == 400 and 'id="mail_to-error"' in response.text, bad
        assert escape(bad) in response.text and "<x>@example.com" not in response.text
        assert re.search(r'name="enabled" checked', response.text)
    assert await context.user_settings.current_recipient(context.operator_id) == "env@example.com"
    too_long = "a" * 250 + "@example.com"
    assert (await client.post("/settings/mail", data={"csrf_token": token, "mail_to": too_long})).status_code == 422

    saved = await client.post(
        "/settings/mail", data={"csrf_token": token, "mail_to": " reader@example.com ", "enabled": "on"}
    )
    assert saved.headers["location"] == "/settings?tab=mail&notice=saved"
    assert await context.user_settings.current_recipient(context.operator_id) == "reader@example.com"
    assert 'value="reader@example.com"' in (await client.get("/settings?tab=mail&notice=saved")).text
    # 不勾选开关即关闭
    await client.post("/settings/mail", data={"csrf_token": token, "mail_to": "reader@example.com"})
    assert await context.user_settings.current_recipient(context.operator_id) is None
    assert (await client.get("/settings?notice=bogus")).status_code == 422
    assert (await client.get("/settings?tab=bogus")).status_code == 422
    # 各表单只在自己的标签下渲染：其它标签看不到邮件收件地址
    assert 'value="reader@example.com"' not in (await client.get("/settings?tab=llm")).text


async def test_test_mail_is_rate_limited(web, mail_notifier: RecordingNotifier) -> None:
    client, _, _ = web
    await _login(client)
    token = await _csrf(client, "/settings?tab=mail")
    assert (await client.post("/settings/mail/test", data={"csrf_token": "x"})).status_code == 403
    first = await client.post("/settings/mail/test", data={"csrf_token": token})
    assert first.headers["location"] == "/settings?tab=mail&notice=mail_test_sent"
    second = await client.post("/settings/mail/test", data={"csrf_token": token})
    assert second.headers["location"] == "/settings?tab=mail&notice=cooldown"
    assert [message.kind for message in mail_notifier.messages] == [NotifyKind.TEST]
    page = (await client.get("/settings?tab=mail")).text
    assert "测试邮件" in page and "成功" in page


async def test_test_mail_skipped_without_recipient(web, mail_notifier: RecordingNotifier) -> None:
    client, context, _ = web
    await _login(client)
    await context.user_settings.update_mail_settings(context.operator_id, "", True)
    token = await _csrf(client, "/settings?tab=mail")
    response = await client.post("/settings/mail/test", data={"csrf_token": token})
    assert (
        response.headers["location"] == "/settings?tab=mail&notice=mail_test_skipped" and mail_notifier.messages == []
    )


async def test_mail_template_edit_preview_and_reset(web) -> None:
    client, context, _ = web
    await _login(client)
    page = (await client.get("/settings?tab=mail")).text
    assert "邮件模板" in page and "&lt;!DOCTYPE html&gt;" in page
    token = await _csrf(client, "/settings?tab=mail")
    assert (await client.post("/settings/mail/template", data={"csrf_token": "x", "template": "a"})).status_code == 403

    # 出错或试图越出沙箱的模板不保存，错误与草稿留在页面上
    for bad in ("{% for item in items %}", "{{ heading.__class__.__mro__ }}"):
        response = await client.post("/settings/mail/template", data={"csrf_token": token, "template": bad})
        assert response.status_code == 200 and "模板错误" in response.text, bad
        assert await context.user_settings.get_mail_template(context.operator_id) == ""

    custom = "<p>{{ heading }}</p>{% for item in items %}<h1>{{ item.title }}</h1>{% endfor %}"
    saved = await client.post("/settings/mail/template", data={"csrf_token": token, "template": custom})
    assert saved.headers["location"] == "/settings?tab=mail&notice=saved"
    assert await context.user_settings.get_mail_template(context.operator_id) == custom

    preview = await client.post(
        "/settings/mail/template/preview", data={"csrf_token": token, "template": custom + "<script>x</script>"}
    )
    assert preview.status_code == 200 and "<h1>" in preview.text
    # 预览与真实发送一样：旧模板没引用色条时自动补上，默认模板自带色条
    banner = f"{APP_ENV_LABEL[context.settings.app_env]} · {APP_ENV_NAME[context.settings.app_env]}"
    assert preview.text.startswith("<table") and banner in preview.text
    default_preview = await client.post("/settings/mail/template/preview", data={"csrf_token": token, "template": ""})
    assert default_preview.text.count(banner) == 1
    assert "env_label" in page and "env_banner" in page
    policy = preview.headers["content-security-policy"]
    assert "sandbox" in policy and "default-src 'none'" in policy and "script-src" not in policy

    reset = await client.post("/settings/mail/template/reset", data={"csrf_token": token})
    assert reset.headers["location"] == "/settings?tab=mail&notice=template_reset"
    assert await context.user_settings.get_mail_template(context.operator_id) == ""


async def test_saving_default_template_clears_custom(web) -> None:
    """原样提交默认模板（浏览器换行是 CRLF）时清掉已有的自定义模板，标签显示「默认」。"""
    client, context, _ = web
    await _login(client)
    token = await _csrf(client, "/settings?tab=mail")
    custom = "<p>{{ heading }}</p>"
    await client.post("/settings/mail/template", data={"csrf_token": token, "template": custom})
    assert await context.user_settings.get_mail_template(context.operator_id) == custom
    browser_default = default_template().replace("\n", "\r\n")
    saved = await client.post("/settings/mail/template", data={"csrf_token": token, "template": browser_default})
    assert saved.headers["location"] == "/settings?tab=mail&notice=saved"
    assert await context.user_settings.get_mail_template(context.operator_id) == ""
    page = (await client.get("/settings?tab=mail")).text
    assert "已自定义" not in page


async def test_pages_survive_absurd_stored_times(web) -> None:
    # 报告 M-3：旧版本可能把 0001-01-01 这样的时间存进库，页面要显示占位符而不是 500
    client, context, item_id = web
    async with context.session_factory() as session:
        item = await session.get(NoticeItem, item_id)
        item.start_at = -62135625943000
        item.deadline_at = 10**15
        item.previous_start_at = -62135625943000
        await session.commit()
    await _login(client)
    for path in (*PAGES, f"/items/{item_id}", "/items?status=expired", "/archive", f"/today?item={item_id}"):
        response = await client.get(path)
        assert response.status_code == 200, path


# ---------------- 多用户：看板只出当前用户的数据 ----------------

OWNER_TITLE_ESCAPED = "&lt;b&gt;直播&lt;/b&gt;"
QQ_APPLY_MARKER = 'data-slot-panel="apply"'
QQ_WIZARD_MARKER = "data-current-step"
QQ_NO_RUNTIME_LOCATION = "/qq?slot_notice=no_runtime"
QQ_PASSWORD_PATHS = ("/qq/password", "/qq/password/clear")
"""LLBot 管理口令：只对 0 号槽位的占用者存在。"""
QQ_POST_PATHS = (
    "/qq/token",
    "/qq/qrcode/refresh",
    "/qq/quick-login",
    "/qq/logout",
    DEVICE_CHANGE_PATH,
    PASSWORD_LOGIN_ROUTE,
    PASSWORD_CAPTCHA_ROUTE,
    PASSWORD_NEW_DEVICE_ROUTE,
    PASSWORD_CANCEL_ROUTE,
)
QQ_POLL_PATHS = ("/qq/status", PASSWORD_STATUS_ROUTE)


async def _set_calendar_token(context, user_id: int) -> str:
    """给用户设一个新的日历订阅 token，返回明文。"""
    token = secrets.token_urlsafe(SECRET_BYTES)
    async with context.session_factory() as session:
        await user_dao.set_calendar_token_hash(session, user_id, token_digest(token), now_millis())
        await session.commit()
    return token


async def test_other_user_sees_only_own_board(web, make_user) -> None:
    client, context, item_id = web
    other = await make_user(role=Role.USER)
    csrf = await login_as(client, other)
    for path in (*LIST_PAGES, "/calendar", "/search?q=直播", "/groups"):
        response = await client.get(path)
        assert response.status_code == 200, path
        assert OWNER_TITLE_ESCAPED not in response.text and "虚构群" not in response.text, path
    assert await context.dashboard.nav_counts(other.id) == NavCounts(today=0, inbox=0)
    assert (await context.dashboard.stats(other.id)).status_counts == {}
    # 按 id 访问别人的事务、群：与不存在一样是 404，不写任何东西
    missing_item = item_id + 1000
    for target in (item_id, missing_item):
        assert (await client.get(f"/items/{target}")).status_code == 404, target
        feedback = await client.post(f"/items/{target}/feedback", data={"csrf_token": csrf, "verdict": "irrelevant"})
        assert feedback.status_code == 404, target
    for group_id in (GROUP_ID, GROUP_ID + 1):
        tier = await client.post(f"/groups/{group_id}/tier", data={"csrf_token": csrf, "tier": "ignore"})
        assert tier.status_code == 404, group_id
    with pytest.raises(ItemNotFoundError):
        await context.dashboard.item_detail(other.id, item_id)
    with pytest.raises(ItemNotFoundError):
        await context.feedback.submit(other.id, item_id, FeedbackVerdict.RELEVANT)
    async with context.session_factory() as session:
        item = await session.get(NoticeItem, item_id)
        group = await session.get(GroupInfo, (context.operator_id, GROUP_ID))
        feedback_count = len((await session.execute(Feedback.__table__.select())).all())
    assert item.status == ItemStatus.PENDING and group.tier == "full" and feedback_count == 0
    # owner 自己照常看得到
    await _login(client)
    assert OWNER_TITLE_ESCAPED in (await client.get("/items")).text
    assert (await client.get(f"/items/{item_id}")).status_code == 200


async def test_missing_pages_are_friendly(web, make_user) -> None:
    client, context, _ = web
    await assert_friendly_http_errors(client, "/logout")
    await login_as(client, await make_user(role=Role.USER))
    await assert_friendly_http_errors(client, "/logout")
    # 位置上是别人的槽位，与根本没有这个位置一样
    await bind_legacy_slot(context, context.operator_id)
    foreign = page_without_csrf(await client.get("/qq?slot=1"))
    assert foreign == page_without_csrf(await client.get("/qq?slot=2"))
    assert foreign[0] == 404 and "页面不存在" in foreign[1]


async def test_calendar_feed_is_per_user(web, make_user) -> None:
    client, context, _ = web
    other = await make_user(role=Role.USER)
    other_token = await _set_calendar_token(context, other.id)
    # 别人的 token 只导出别人的事务（这里是空的），拿不到 owner 的
    response = await client.get(f"/calendar/{other_token}.ics")
    assert response.status_code == 200 and Calendar.from_ical(response.content).events == []
    owner_events = Calendar.from_ical((await client.get(f"/calendar/{CALENDAR_TOKEN}.ics")).content).events
    assert [str(event["summary"]) for event in owner_events] == ["<b>直播</b>"]
    # 重置之后旧 token 失效
    await _set_calendar_token(context, context.operator_id)
    assert (await client.get(f"/calendar/{CALENDAR_TOKEN}.ics")).status_code == 404
    # 账号不是启用状态时订阅地址也失效
    disabled = await make_user(role=Role.USER, status=UserStatus.DISABLED)
    disabled_token = await _set_calendar_token(context, disabled.id)
    assert (await client.get(f"/calendar/{disabled_token}.ics")).status_code == 404


async def test_detail_calendar_card_follows_users_own_token(web, make_user) -> None:
    _, context, item_id = web
    detail = await context.dashboard.item_detail(context.operator_id, item_id)
    assert await context.calendar.sync_state(context.operator_id, detail.item) == CalendarSyncState.SYNCED
    async with context.session_factory() as session:
        await user_dao.set_calendar_token_hash(session, context.operator_id, None, now_millis())
        await session.commit()
    assert await context.calendar.sync_state(context.operator_id, detail.item) == CalendarSyncState.NO_FEED


async def test_qq_without_slot_touches_no_slot(web, make_user, unreachable_llbot) -> None:
    """没有槽位的用户只看到开通页：操作、轮询都不执行，口令路由不存在，owner 的 LLBot 收不到任何请求。"""
    client, context, _ = web
    await bind_legacy_slot(context, context.operator_id)
    other = await make_user(role=Role.USER)
    csrf = await login_as(client, other)
    page = await client.get("/qq")
    assert page.status_code == 200 and QQ_APPLY_MARKER in page.text and QQ_WIZARD_MARKER not in page.text
    assert INLINE_STYLE_PATTERN.search(page.text) is None
    for path in QQ_POST_PATHS:
        response = await client.post(path, data={"csrf_token": csrf})
        assert response.status_code == 303 and response.headers["location"] == QQ_NO_RUNTIME_LOCATION, path
    for path in QQ_PASSWORD_PATHS:
        assert (await client.post(path, data={"csrf_token": csrf})).status_code == 404, path
    for path in QQ_POLL_PATHS:
        assert (await client.get(path)).status_code == 409, path
    # 没有槽位的用户的请求一条都没有发到 LLBot
    assert unreachable_llbot.requests == []
    # owner 照常使用自己的 0 号槽位
    await _login(client)
    owner_page = await client.get("/qq")
    assert owner_page.status_code == 200 and QQ_WIZARD_MARKER in owner_page.text
    assert QQ_APPLY_MARKER not in owner_page.text
    assert (await client.get("/qq/status")).status_code == 200
    assert unreachable_llbot.requests
