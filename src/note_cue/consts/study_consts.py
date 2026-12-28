"""学习平台（学习通、U校园）作业监督的常量与枚举。"""

from enum import StrEnum


class StudyPlatform(StrEnum):
    """学习平台；取值也用作页面路径与数据库里的平台标识。"""

    CHAOXING = "chaoxing"
    """学习通（超星）。"""
    UNIPUS = "unipus"
    """U校园；新旧两版共用一次绑定。"""


class StudyEdition(StrEnum):
    """平台版本，只有 U校园区分。"""

    NONE = "none"
    UNIPUS_NEW = "new"
    """``uai.unipus.cn`` / ``ucloud.unipus.cn``：一条任务是一个单元。"""
    UNIPUS_OLD = "old"
    """``u.unipus.cn``：一条任务是一份作业。"""


class StudyAccountState(StrEnum):
    """平台账号的状态。没有绑定记录时，页面按 ``UNBOUND`` 显示，不入库。"""

    UNBOUND = "unbound"
    SYNCING = "first_sync"
    """已绑定，还没有成功同步过一次。"""
    OK = "ok"
    CREDENTIAL_REJECTED = "credential_rejected"
    """账号或密码错误；停止自动登录，等用户处理。"""
    CAPTCHA_REQUIRED = "captcha_required"
    """平台要求人工验证；停止自动登录，等用户处理。"""
    SESSION_EXPIRED = "session_expired"
    """登录失效，且没有可用的密码（扫码绑定的账号）；等用户处理。"""
    UNREACHABLE = "unreachable"
    """连不上平台或平台报错；自动重试。"""
    PAGE_CHANGED = "page_changed"
    """平台的页面或接口结构变了；自动低频重试。"""


BLOCKED_ACCOUNT_STATES = frozenset(
    {
        StudyAccountState.CREDENTIAL_REJECTED,
        StudyAccountState.CAPTCHA_REQUIRED,
        StudyAccountState.SESSION_EXPIRED,
    }
)
"""要用户处理才能继续的状态：定时任务跳过，各发一封提醒邮件。"""


class StudyTaskState(StrEnum):
    """作业在平台上的状态。"""

    TODO = "todo"
    RETURNED = "returned"
    """被退回，要重做。"""
    SUBMITTED = "submitted"
    """学生这边已经做完：已提交、待批阅、已批阅、必修全部完成。"""
    UNKNOWN = "unknown"
    """平台给的状态不认识：只在页面显示，不生成事务也不提醒。"""


OPEN_TASK_STATES = frozenset({StudyTaskState.TODO, StudyTaskState.RETURNED})
"""还要用户做的状态，「待交」按它统计。"""


class StudyTaskFilter(StrEnum):
    """监督页的状态标签。"""

    OPEN = "open"
    SUBMITTED = "submitted"
    ALL = "all"


class StudyView(StrEnum):
    """监督页的布局，每个平台各自记住。"""

    LIST = "list"
    """时间列表。"""
    COURSES = "courses"
    """课程卡片。"""
    UNITS = "units"
    """单元进度，只有 U校园有。"""


PLATFORM_VIEWS: dict[StudyPlatform, tuple[StudyView, ...]] = {
    StudyPlatform.CHAOXING: (StudyView.LIST, StudyView.COURSES),
    StudyPlatform.UNIPUS: (StudyView.LIST, StudyView.COURSES, StudyView.UNITS),
}
"""各平台可选的布局，按页面上的先后。"""
DEFAULT_VIEWS: dict[StudyPlatform, StudyView] = {
    StudyPlatform.CHAOXING: StudyView.LIST,
    StudyPlatform.UNIPUS: StudyView.UNITS,
}


class QrLoginState(StrEnum):
    """学习通扫码登录的进展。"""

    WAITING = "waiting"
    SCANNED = "scanned"
    """已扫码，等手机上确认。"""
    CONFIRMED = "confirmed"
    EXPIRED = "expired"
    CANCELLED = "cancelled"


SYNC_INTERVAL_MINUTES = 30
"""正常情况下每个账号的同步间隔。"""
SYNC_JITTER_MINUTES = 5
"""同步间隔的随机错开幅度（正负），避免所有账号同时请求平台。"""
SYNC_SCAN_MINUTES = 2
"""定时任务多久检查一次有没有到点的账号。"""
MAX_BACKOFF_MINUTES = 360
"""连续失败时同步间隔逐次加倍，最长到这么久。"""
SYNC_TIMEOUT_SECONDS = 90
"""一次同步（含登录）的总时限。"""
MANUAL_SYNC_COOLDOWN_SECONDS = 60
PARTIAL_NOTICE_HOURS = 6
"""绑定后或上次读全后，超过这么久一直没读全，页面提示可能有课程没读到；偶尔一次没读全不提示。"""
PARTIAL_RELOGIN_HOURS = 12
"""只有一部分登录失效时，用保存的密码重新登录的最短间隔：有的学生只有一版账号，不能每次同步都去登录。"""
BIND_MAX_PER_WINDOW = 5
BIND_WINDOW_SECONDS = 600
"""每个用户在窗口内最多提交这么多次绑定（账号密码与重新登录合计），避免把平台账号试到锁定。"""
QR_START_COOLDOWN_SECONDS = 5
QR_TICKET_TTL_SECONDS = 150
"""二维码在服务器内存里最多保留这么久；平台可能更早判定过期。"""
QR_POLL_SECONDS = 3
QR_IMAGE_MAX_BYTES = 256 * 1024

REMOVED_AFTER_COMPLETE_SYNCS = 2
"""连续这么多次完整同步都没再出现的作业，才当作老师撤销了。"""
MAX_SINGLE_PUSHES = 5
"""一次同步新增的作业多于这么多条时，不逐条推送，合成一条汇总。"""
UNVERIFIED_GRACE_HOURS = 2
"""截止时间一直确认不了、但平台显示还没截止的新作业，最多等这么久再生成事务（此后按没有截止时间处理）。

平台也没显示剩余时间的一直等到确认为止：多半是早就截止的旧作业。
"""
STALE_OVERDUE_DAYS = 30
"""逾期超过这么久还没交的作业不再计入「待交」，只在「全部」里显示。"""
DIGEST_STUDY_DAYS = 7
"""每日摘要另外列出这么多天内截止、还没交的作业。"""
WEEK_DAYS = 7

MAX_STUDY_ACCOUNT_LENGTH = 64
MAX_STUDY_PASSWORD_LENGTH = 128
MAX_COURSE_NAME_LENGTH = 128
MAX_UNIT_NAME_LENGTH = 128
MAX_TASK_TITLE_LENGTH = 200
MAX_EXTERNAL_KEY_LENGTH = 160
MAX_COURSE_KEY_LENGTH = 128
MAX_TASK_URL_LENGTH = 500
MAX_TASKS_PER_ACCOUNT = 1000
"""一个平台账号最多保存的作业数；超出时算不完整的同步，并记日志。"""
