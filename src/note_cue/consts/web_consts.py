"""Web 看板相关常量。"""

import re
from enum import StrEnum

# 口令长度上限的定义在 auth_consts，这里转出，保持原有的导入路径可用
from note_cue.consts.auth_consts import MAX_PASSWORD_LENGTH as MAX_PASSWORD_LENGTH


class ItemSortField(StrEnum):
    """事务列表允许的排序字段（白名单）。"""

    CREATED = "created"
    START = "start"
    DEADLINE = "deadline"


class InboxSortField(StrEnum):
    """收件箱允许的排序方式（白名单）。默认按时间紧迫度分组；其余两种不再分组，平铺排序（与 ``/items`` 一致）。"""

    URGENCY = "urgency"
    """时间紧迫度：按 已逾期 / 今天 / 明天 / 本周 / 之后 / 无日期 分组，组内按时间先后。"""
    DEADLINE = "deadline"
    """截止时间早的在前，没有截止时间的最后。"""
    CREATED = "created"
    """新建的在前。"""


class NavKey(StrEnum):
    """侧边栏导航项，用于高亮当前页面。"""

    TODAY = "today"
    INBOX = "inbox"
    STARRED = "starred"
    SNOOZED = "snoozed"
    CALENDAR = "calendar"
    CHAOXING = "chaoxing"
    UNIPUS = "unipus"
    ITEMS = "items"
    ARCHIVE = "archive"
    GROUPS = "groups"
    SETTINGS = "settings"
    QQ = "qq"
    ACCOUNT = "account"
    ADMIN = "admin"


class AdminSection(StrEnum):
    """管理后台的分区，用于管理页内的二级导航高亮。"""

    USERS = "users"
    INVITES = "invites"
    AUDIT = "audit"
    SYSTEM = "system"
    ANNOUNCEMENTS = "announcements"
    SLOTS = "slots"
    UPDATE = "update"
    """系统更新，只在节点模式出现。"""


class ReadingPane(StrEnum):
    """列表页的阅读窗格，在快速设置或「设置 › 外观」切换。"""

    NONE = "none"
    """不分屏：点开一条进入它的详情页。"""
    RIGHT = "right"
    """右侧分屏：列表收窄，详情在右侧打开。"""


class HomePage(StrEnum):
    """登录后与访问 ``/`` 时进入的页面。"""

    TODAY = "today"
    INBOX = "inbox"
    CALENDAR = "calendar"


class ListScope(StrEnum):
    """事务列表页。"""

    TODAY = "today"
    """全部活跃事务（不含延后中的），按时间分组。"""
    INBOX = "inbox"
    """只看待确认（不含延后中的），按时间分组。"""
    STARRED = "starred"
    """已加星标，不论状态，分页。"""
    SNOOZED = "snoozed"
    """延后中，按到点时间升序，分页。"""
    ITEMS = "items"
    """全部事务，可按状态筛选、排序、分页。"""
    ARCHIVE = "archive"
    """已完成、已忽略与已过期，分页。"""


class AgendaBucket(StrEnum):
    """按时间分组的桶，顺序即页面上的展示顺序。"""

    RESURFACED = "resurfaced"
    """延后到点：排在所有分组之前，不论事务自己的时间。"""
    OVERDUE = "overdue"
    TODAY = "today"
    TOMORROW = "tomorrow"
    THIS_WEEK = "this_week"
    LATER = "later"
    UNDATED = "undated"


class TimeTone(StrEnum):
    """相对时间胶囊的语气，对应不同配色。"""

    DANGER = "danger"
    """已逾期。"""
    ACCENT = "accent"
    """今天、明天。"""
    INFO = "info"
    """更远的将来。"""
    MUTED = "muted"
    """没有时间。"""


class CalendarView(StrEnum):
    """日历页的视图。"""

    WEEK = "week"
    AGENDA = "agenda"


class ReturnTo(StrEnum):
    """反馈提交后回到哪里（白名单，不接受任意地址，防开放重定向）。"""

    DETAIL = "detail"
    TODAY = "today"
    INBOX = "inbox"
    STARRED = "starred"
    SNOOZED = "snoozed"
    ITEMS = "items"
    ARCHIVE = "archive"
    CALENDAR = "calendar"
    SEARCH = "search"
    """搜索结果页；带回搜索词（``q``）与页码。"""


class SettingsTab(StrEnum):
    """设置页的标签。"""

    APPEARANCE = "appearance"
    LLM = "llm"
    MAIL = "mail"
    BARK = "bark"
    PROFILE = "profile"
    CALENDAR = "calendar"
    NETWORK = "network"


class SettingsNotice(StrEnum):
    """设置页操作后的提示（经查询参数传递，取值走白名单）。"""

    SAVED = "saved"
    COOLDOWN = "cooldown"
    MAIL_TEST_RATE_LIMITED = "mail_test_rate_limited"
    MAIL_TEST_SENT = "mail_test_sent"
    MAIL_TEST_SKIPPED = "mail_test_skipped"
    MAIL_TEST_FAILED = "mail_test_failed"
    BARK_TEST_SENT = "bark_test_sent"
    BARK_TEST_SKIPPED = "bark_test_skipped"
    BARK_TEST_FAILED = "bark_test_failed"
    LLM_TEST_OK = "llm_test_ok"
    LLM_TEST_SKIPPED = "llm_test_skipped"
    LLM_TEST_FAILED = "llm_test_failed"
    TEMPLATE_INVALID = "template_invalid"
    TEMPLATE_RATE_LIMITED = "template_rate_limited"
    TEMPLATE_RESET = "template_reset"
    EGRESS_DENIED = "egress_denied"
    """服务地址或代理地址指向内网 / 不允许的协议与端口。"""
    PROXY_CLEARED = "proxy_cleared"
    PROXY_TEST_OK = "proxy_test_ok"
    PROXY_TEST_FAILED = "proxy_test_failed"
    CALENDAR_RESET = "calendar_reset"


class QqNotice(StrEnum):
    """QQ 接入页操作后的提示（经查询参数传递，取值走白名单）。"""

    TOKEN_SUBMITTED = "token_submitted"
    PASSWORD_SAVED = "password_saved"
    PASSWORD_CLEARED = "password_cleared"
    CONFIRM_REQUIRED = "confirm_required"
    QRCODE_REFRESHED = "qrcode_refreshed"
    QUICK_LOGIN_STARTED = "quick_login_started"
    LOGGED_OUT = "logged_out"
    INVALID = "invalid"
    LLBOT_FAILED = "llbot_failed"


DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 100
MAX_PAGE_NUMBER = 10_000
MAX_CSRF_FIELD_LENGTH = 256
"""CSRF 表单字段的长度上限；token 由 ``CSRF_TOKEN_BYTES`` 字节编码而来，远短于此，超长直接拒绝。"""
MAX_FEEDBACK_FIELD_LENGTH = 256
"""反馈表单里纠正字段进入 ``CorrectionForm`` 细校验之前的粗上限（各字段的精确上限见 ``api/forms.py``）。"""

DEFAULT_READING_PANE = ReadingPane.NONE
DEFAULT_HOME_PAGE = HomePage.TODAY
HOME_PATHS: dict[HomePage, str] = {
    HomePage.TODAY: "/today",
    HomePage.INBOX: "/inbox",
    HomePage.CALENDAR: "/calendar",
}
LIST_PATHS: dict[ListScope, str] = {
    ListScope.TODAY: "/today",
    ListScope.INBOX: "/inbox",
    ListScope.STARRED: "/starred",
    ListScope.SNOOZED: "/snoozed",
    ListScope.ITEMS: "/items",
    ListScope.ARCHIVE: "/archive",
}
RETURN_PATHS: dict[ReturnTo, str] = {
    **{ReturnTo(scope.value): path for scope, path in LIST_PATHS.items()},
    ReturnTo.CALENDAR: "/calendar",
    ReturnTo.SEARCH: "/search",
}
"""全部列表页加上日历与搜索。``ReturnTo.DETAIL`` 不在表里：它回到该事务自己的详情页。"""
RETURN_QUERY_KEYS: dict[ReturnTo, tuple[str, ...]] = {
    ReturnTo.ITEMS: ("status", "sort", "page"),
    ReturnTo.ARCHIVE: ("page",),
    ReturnTo.STARRED: ("page",),
    ReturnTo.SNOOZED: ("page",),
    ReturnTo.INBOX: ("urgency", "sort"),
    ReturnTo.SEARCH: ("q", "page"),
}
"""提交后回到列表页时可以带回去的查询参数（白名单）。表单字段名为 ``return_`` 加参数名，服务端校验后重新拼接。
详情页带的是来源列表的那几个（加上 ``DETAIL_ORIGIN_PARAM``），用来算上一条 / 下一条和返回链接。"""
RETURN_ITEM_TARGETS: frozenset[ReturnTo] = frozenset(ReturnTo(scope.value) for scope in LIST_PATHS)
"""可以带回右侧分屏选中项（``item`` 参数）的去向：全部列表页。"""
RETURN_ITEM_KEY = "item"
RETURN_SORT_FIELDS: dict[ReturnTo, type[StrEnum]] = {
    ReturnTo.ITEMS: ItemSortField,
    ReturnTo.INBOX: InboxSortField,
}
"""回到列表页时 ``return_sort`` 按去向各自的排序白名单校验：两页的排序取值不通用。"""
MAX_SORT_FIELD_LENGTH = 16
"""``return_sort`` 表单字段进入白名单校验前的粗上限。"""
DETAIL_ORIGIN_PARAM = "from"
"""详情页地址里标明来源列表的查询参数，取值为 ``ReturnTo``（``DETAIL`` 除外），决定返回链接去哪。"""
DETAIL_PREVIOUS_PARAM = "prev"
DETAIL_NEXT_PARAM = "next"
"""详情页地址里记着的上一条 / 下一条 id：在详情页处理之后，这条事务可能已离开来源列表，算不出位置，就用处理前的。"""
RAIL_MONTH_PARAM = "month"
"""侧边面板的月历显示哪个月的查询参数，写法 ``YYYY-MM``。"""
RAIL_MONTH_PATTERN = re.compile(r"([0-9]{4})-([0-9]{2})")
"""``month`` 参数的写法；年份范围与日历页一致（``MIN_CALENDAR_YEAR``–``MAX_CALENDAR_YEAR``），月份 1–12。"""

MAX_AGENDA_ITEMS = 500
"""「今天」「收件箱」一次最多载入的活跃事务数；个人使用远到不了这个量，只是防止无界查询。"""
OVERDUE_LOOKBACK_DAYS = 7
"""「已逾期」分组只看最近这些天内过期、且没有任何反馈的事务。"""
MAX_OVERDUE_ITEMS = 50
UPCOMING_TIMELINE_DAYS = 14
"""侧边面板「未来 N 天」时间轴的天数。"""
DAYS_PER_WEEK = 7
CALENDAR_HEATMAP_WEEKS = 4
"""日历页底部热力条覆盖的周数。"""
MAX_CALENDAR_ITEMS = 500
MAX_SEARCH_LENGTH = 60
"""搜索词长度上限，与事务标题长度上限一致。"""
NUL = "\x00"
"""PostgreSQL 的文本列与文本参数不接受 NUL，浏览器正常提交也不会有；用户输入里出现就拒绝。"""
NUL_FREE_PATTERN = r"^[^\x00]*$"
GROUP_ACTIVITY_DAYS = 7
"""群分级页「近 N 天消息」柱状图的天数。"""
ACTIVITY_BAR_LEVELS = 10
"""迷你柱状图的高度档位数。页面不能写内联样式，高度只能落在预定义的 CSS class 上。"""
ISO_DATE_LENGTH = len("2026-12-31")

SESSION_COOKIE_NAME = "note_cue_session"
SESSION_MAX_AGE_SECONDS = 7 * 24 * 3600
SESSION_USER_ID_KEY = "user_id"
"""会话里记录的登录用户 id；升级前签发、只有 ``logged_in`` 标记的旧 Cookie 一律按未登录处理。"""
SESSION_PENDING_TOTP_KEY = "pending_totp_user_id"
"""口令已过、等待 TOTP 验证码的用户 id。"""
SESSION_PENDING_TOTP_AT_KEY = "pending_totp_at"
SESSION_PENDING_TOTP_ACCOUNT_KEY = "pending_totp_account_key"
"""等待验证码的账号的 ``account_key``：数字 id 在前台与管理后台各自编号，不足以说明是哪一个账号。"""
"""写入待验证标记的时刻（毫秒），超过 ``PENDING_TOTP_TTL_SECONDS`` 作废。"""
SESSION_CSRF_KEY = "csrf_token"
CSRF_FORM_FIELD = "csrf_token"
CSRF_TOKEN_BYTES = 32

LOGIN_MAX_FAILURES = 5
"""同一来源 IP、或同一账号在同一来源 IP 上连续失败多少次后锁定。"""
LOGIN_ACCOUNT_GLOBAL_MAX_FAILURES = 50
"""同一账号不分来源连续失败多少次后锁定：远高于单来源阈值，别人从一个来源反复猜错锁不住你。"""
LOGIN_ACCOUNT_KEY_USER = "user:{user_id}"
LOGIN_ACCOUNT_KEY_UNKNOWN = "name:{identifier}"
"""账号计数键：查得到账号时用用户 id（用户名与邮箱共用一份计数），查不到时用登录标识。"""
LOGIN_ACCOUNT_IP_KEY = "{account}|{ip}"
LOGIN_LOCK_SECONDS = 300
LOGIN_TRACKED_CLIENTS_LIMIT = 1024
"""登录失败计数表的容量上限，防止伪造大量来源撑爆内存。"""

TEST_ACTION_COOLDOWN_SECONDS = 60
"""测试邮件、测试推送、测试模型连接各自两次之间的最小间隔，防止被当作发信 / 计费接口滥用。"""
EXPORT_COOLDOWN_SECONDS = 60
"""账号数据导出两次之间的最小间隔（按用户）。"""
MAIL_TEST_ACCOUNT_MAX_PER_HOUR = 5
"""设置页发信测试每个账号每小时的上限（另有上面的冷却）：多个账号叠加也不能把站点邮箱刷进黑名单。"""
MAIL_TEST_IP_MAX_PER_HOUR = 10
"""设置页发信测试每个来源 IP 每小时的上限。"""
MAIL_TEMPLATE_RENDER_MAX_PER_HOUR = 120
"""邮件模板的保存与预览合计每个账号每小时的上限：两者都要在沙箱里渲染一遍，单次最长占一个渲染线程数秒。"""
CHECKBOX_ON = "on"
"""浏览器提交已勾选复选框时的默认值。"""

MIN_SECRET_LENGTH = 16
"""看板口令、会话密钥、日历 token 的最小长度。"""
MIN_DASHBOARD_PASSWORD_LENGTH = MIN_SECRET_LENGTH
"""在看板上修改口令时新口令的最小长度，不低于启动校验对 .env 口令的要求。"""
DATETIME_INPUT_FORMAT = "%Y-%m-%dT%H:%M"
DATETIME_DISPLAY_FORMAT = "%Y-%m-%d %H:%M"
MAIL_PREVIEW_CSP = (
    "default-src 'none'; style-src 'unsafe-inline'; img-src data:; "
    "form-action 'none'; base-uri 'none'; frame-ancestors 'none'; sandbox"
)
"""邮件模板预览页的 CSP：页面是用户写的 HTML，邮件依赖内联样式，所以只放行内联样式，其余一律禁止。"""
CSP_HEADER = "Content-Security-Policy"
SECURITY_HEADERS = {
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    # 只允许同源的脚本与样式文件：没有内联脚本、内联样式，也不加载任何第三方资源；
    # data: 图片仅用于组件样式里内嵌的下拉箭头图标
    CSP_HEADER: (
        "default-src 'self'; style-src 'self'; script-src 'self'; img-src 'self' data:; "
        "form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
    ),
}

# ---------- 安全加固（W3）：只追加，不改上面的常量 ----------
MAX_REQUEST_BODY_BYTES = 1024 * 1024
"""请求体总大小上限（字节），超出返回 413。

最大的合法表单是邮件模板：最长 65536 个字符，全是 4 字节 UTF-8 字符且全部被百分号编码时约 768 KB，
再加上 CSRF 等字段，1 MB 留足余量。"""
PERMISSIONS_POLICY_HEADER = "Permissions-Policy"
PERMISSIONS_POLICY = (
    "accelerometer=(), autoplay=(), camera=(), display-capture=(), encrypted-media=(), fullscreen=(), "
    "geolocation=(), gyroscope=(), magnetometer=(), microphone=(), midi=(), payment=(), "
    "picture-in-picture=(), publickey-credentials-get=(), screen-wake-lock=(), usb=(), xr-spatial-tracking=()"
)
"""看板用不到这些浏览器能力，一律关闭。"""
CACHE_CONTROL_HEADER = "Cache-Control"
NO_STORE = "no-store"
HTML_CACHE_CONTROL = NO_STORE
"""HTML 页面含登录后的数据，不让浏览器或中间缓存保存。"""
HTML_MEDIA_TYPE = "text/html"
HSTS_HEADER = "Strict-Transport-Security"
HSTS_VALUE = "max-age=31536000"
"""只在 ``WEB_HTTPS_ONLY`` 开启时下发；不带 includeSubDomains，避免影响同域名下的其他服务。"""
STATIC_CACHE_CONTROL = "public, max-age=600"
"""静态资源缓存 10 分钟，过期后靠 ETag 条件请求重验证；文件名不带哈希，所以不能设太长。"""
GZIP_MINIMUM_BYTES = 500
"""小于这个大小的响应不压缩。"""
SESSION_ACCOUNT_KEY = "account_key"
"""会话里记录登录时的 ``app_user.account_key``；与库里不一致（id 被删号后的新账号复用）即视为失效。"""
SESSION_VERSION_KEY = "session_version"
"""会话里记录登录时的 ``app_user.session_version``；与库里的当前值不一致（登出、改口令、被禁用过）即视为失效。"""
CALENDAR_MAX_FAILURES = 10
"""同一来源猜错日历 token 的次数上限，达到后锁定 ``LOGIN_LOCK_SECONDS``。"""

# ---------- 多用户化第一期 ----------
LOGIN_PATH = "/login"
REGISTER_PATH = "/register"
INVITE_FRAGMENT_KEY = "invite"
"""注册链接片段（``#invite=…``）里邀请码的键名；``static/js/auth.js`` 里有同名常量，两边要一致。"""
LOGOUT_PATH = "/logout"
ACCOUNT_PASSWORD_PATH = "/account/password"
ACCOUNT_TOTP_PATH = "/account/totp"
STATIC_PATH_PREFIX = "/static/"
MUST_CHANGE_PASSWORD_ALLOWED_PATHS = frozenset({ACCOUNT_PASSWORD_PATH, LOGOUT_PATH})
"""``must_change_password`` 为真时还能访问的路径（静态资源不经过登录校验）。"""
TOTP_REQUIRED_ALLOWED_PATHS = frozenset({ACCOUNT_TOTP_PATH, ACCOUNT_PASSWORD_PATH, LOGOUT_PATH})
"""staff 及以上没开 TOTP 时还能访问的路径。"""
ALLOWED_PATH_PREFIX_SEPARATOR = "/"
"""放行路径的子路径（如 ``/account/totp/enable``）同样放行。"""
UNKNOWN_CLIENT_IP = "unknown"

# ---------- 反向代理后的客户端标识 ----------
MAX_CLIENT_IP_HEADER_LENGTH = 64
"""客户端 IP 请求头取值的长度上限。最长的合法文本 IPv6（带 IPv4 尾段）是 45 个字符，留出余量；超出直接视为非法。"""
IPV6_CLIENT_PREFIX_LENGTH = 64
"""IPv6 客户端按 /64 归并计数：运营商通常给一个用户分配整段 /64（甚至更大），用户能在段内随意换地址，
按单个地址计数等于没有频控。代价是同一 /64 下的设备共享计数；登录另有按账号的计数，互不牵连。"""
CLIENT_IP_HEADER_NAME_PATTERN = re.compile(r"^[A-Za-z0-9-]{0,64}$")
"""客户端 IP 请求头名的合法格式：HTTP 头名 token 的保守子集，留空表示不读取任何请求头。"""
