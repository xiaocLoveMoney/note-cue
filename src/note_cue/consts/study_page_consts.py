"""作业监督页（``/study``）的路由、提示与文案常量。平台、状态、布局等枚举在 ``study_consts``。"""

from enum import StrEnum

from note_cue.consts.study_consts import StudyPlatform
from note_cue.consts.web_consts import NavKey

STUDY_PREFIX = "/study"
STUDY_PATHS: dict[StudyPlatform, str] = {platform: f"{STUDY_PREFIX}/{platform.value}" for platform in StudyPlatform}
"""各平台监督页的地址。"""
STUDY_ACCOUNT_SUFFIX = "/account"
"""账号页：重新登录、解绑；没绑定时与监督页一样显示绑定表单。"""
STUDY_STATUS_PARAM = "status"
STUDY_COURSE_PARAM = "course"
STUDY_NOTICE_PARAM = "notice"
STUDY_NAV_KEYS: dict[StudyPlatform, NavKey] = {
    StudyPlatform.CHAOXING: NavKey.CHAOXING,
    StudyPlatform.UNIPUS: NavKey.UNIPUS,
}
QR_PLATFORM = StudyPlatform.CHAOXING
"""支持扫码登录的平台，只有学习通。"""
QR_MEDIA_TYPES = frozenset({"image/png", "image/jpeg"})
"""二维码图片允许的类型；平台给出别的类型一律不转发给浏览器。"""
NO_STORE_HEADERS = {"Cache-Control": "no-store"}
"""二维码与扫码进展不许缓存。"""
PLATFORM_HOME_URLS: dict[StudyPlatform, str] = {
    StudyPlatform.CHAOXING: "https://i.chaoxing.com",
    StudyPlatform.UNIPUS: "https://u.unipus.cn",
}
"""平台自己的首页：要人工验证、或暂时读不了时让用户自己去看。"""
TASK_URL_SCHEME = "https://"
"""「去平台」只渲染这种地址。"""
STATUS_POLL_SECONDS = 3
"""同步进行中，页面隔多久查一次结果。"""

REMAINING_HOURS_TEXT = "还有 {hours} 小时"
REMAINING_MINUTES_TEXT = "还有 {minutes} 分钟"
REMAINING_NOW_TEXT = "马上截止"
NO_DEADLINE_TEXT = "未设截止时间"
UNVERIFIED_DEADLINE_TEXT = "截止时间待确认"
"""平台列表里没写、详情页还没读到时的说法：不能说成没有截止时间。"""
JUST_NOW_TEXT = "刚刚"
MINUTES_AGO_TEXT = "{minutes} 分钟前"
HOURS_AGO_TEXT = "{hours} 小时前"

ACCOUNT_REQUIRED_MESSAGE = "请填写账号。"
ACCOUNT_INVALID_MESSAGE = "账号太长，或者含有不能识别的字符，请检查一下。"
PASSWORD_REQUIRED_MESSAGE = "请填写密码。"  # noqa: S105 - 界面文案，不是口令
PASSWORD_TOO_LONG_MESSAGE = "密码太长，请检查一下。"  # noqa: S105 - 界面文案，不是口令
CONSENT_REQUIRED_MESSAGE = "请先勾选这一项。"
BIND_LIMITED_MESSAGE = "试得太频繁了，先停一停，免得账号被{name}锁定。请过 {minutes} 分钟再试。"
MISMATCH_MESSAGE = "这不是之前绑定的那个账号。要换账号，请先解绑，再绑定新的。"
REJECTED_MESSAGE = "{name}说账号或密码不对，请核对后再试。"
CAPTCHA_MESSAGE = "{name}要求人工验证。请先在{name}的网页或 App 里正常登录一次，再回来试。"
PAGE_CHANGED_MESSAGE = "{name}的登录页面变了，暂时没法用密码登录，要等这个网站更新。"
UNREACHABLE_MESSAGE = "现在连不上{name}，账号密码还没有核对。请过一会儿再试。"


class StudyNotice(StrEnum):
    """监督页与账号页操作后的提示（经查询参数传递，取值走白名单）。"""

    BOUND = "bound"
    UNBOUND = "unbound"
    SYNC_STARTED = "sync_started"
    SYNC_RUNNING = "sync_running"
    SYNC_COOLDOWN = "sync_cooldown"
    SYNC_BLOCKED = "sync_blocked"
    """账号要先重新登录，同步不起作用。"""
    QR_FAILED = "qr_failed"
    QR_COOLDOWN = "qr_cooldown"
