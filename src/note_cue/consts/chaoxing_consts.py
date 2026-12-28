"""学习通（超星）的接口地址、页面标记与读取预算。

「实测」指 2026-12-28 未登录探测过；其余来自公开资料（jiajia-jun/catcher、linpigeon/UniversityTodos、
study-deadline 的接口文档），没有用真实账号核对过。
"""

import re

from note_cue.consts.study_consts import StudyTaskState
from note_cue.consts.time_consts import MILLIS_PER_DAY, MILLIS_PER_HOUR, MILLIS_PER_MINUTE, MILLIS_PER_SECOND

CHAOXING_COOKIE_DOMAIN = "chaoxing.com"
PASSPORT_HOST = "passport2.chaoxing.com"
CHAOXING_HOSTS = frozenset(
    {
        PASSPORT_HOST,
        "v1.chaoxing.com",
        "i.chaoxing.com",
        "mooc1.chaoxing.com",
        "mooc1-1.chaoxing.com",
        "mooc1-2.chaoxing.com",
        "mooc1-api.chaoxing.com",
        "mooc2-ans.chaoxing.com",
    }
)

PASSPORT_ROOT = f"https://{PASSPORT_HOST}"
LOGIN_URL = f"{PASSPORT_ROOT}/fanyalogin"
"""用 chaoxing.com 而不是 xuexitong.com：作业接口都在 chaoxing.com，后者下发的 Cookie 按域名规则发不过去。"""
LOGIN_PAGE_PATH_PREFIX = "/login"
QR_PAGE_URL = f"{PASSPORT_ROOT}/cloudscanlogin"
QR_IMAGE_URL = f"{PASSPORT_ROOT}/createqr"
QR_STATUS_URL = f"{PASSPORT_ROOT}/getauthstatus"
QR_LANDING_URL = "https://v1.chaoxing.com/backSchool/toLogin?source=num8"
"""扫码成功后的落地页；登录 Cookie 可能在这一步才下发齐。"""
QR_MOBILE_TIP = "电脑端登录确认"
QR_IMAGE_FID = "-1"
QR_UUID_INPUT = "uuid"
QR_ENC_INPUT = "enc"
QR_FIELD_PATTERN = re.compile(r"[0-9A-Za-z_\-]{8,128}")
MOOC_API_ROOT = "https://mooc1-api.chaoxing.com"
COURSES_URL = f"{MOOC_API_ROOT}/mycourse/backclazzdata?view=json&rss=1"
WORK_LIST_URL = f"{MOOC_API_ROOT}/work/stu-work"
COURSE_PAGE_URL = "https://mooc1.chaoxing.com/visit/stucoursemiddle"
"""课程页，平台会跳到带签名的最终地址；自己不带签名，所以可以长期保存。"""
COURSE_PAGE_FIXED_PARAMS = {"ismooc2": "1", "pageHeader": "8", "v": "2"}
"""``pageHeader=8`` 是「作业」标签页。"""

LOGIN_FORM_CIPHER_SEED = b"u2oh6Vu^HWe4_AES"
"""登录表单 AES-128-CBC 的密钥，同时也是 IV。**不是秘密**：它是学习通登录页前端脚本里的公开常量，所有人都一样，
只用来按平台要求的格式编码表单（来源：jiajia-jun/catcher 接口文档 ①A、study-deadline 文档 1.4）。"""
LOGIN_FIXED_FORM = {
    "fid": "-1",
    "refer": "https://i.chaoxing.com",
    "t": "true",
    "forbidotherlogin": "0",
    "validate": "",
    "doubleFactorLogin": "0",
    "independentId": "0",
    "independentNameId": "0",
}
USER_ID_COOKIES = ("_uid", "UID")

RESULT_LOGGED_IN = 1
RESULT_LOGGED_OUT = 0
QR_TYPE_MISMATCH = "1"
"""uuid 与 enc 对不上。"""
QR_TYPE_EXPIRED = "2"
QR_TYPE_WAITING = "3"
QR_TYPE_SCANNED = "4"
QR_TYPE_CANCELLED = "6"
"""``2`` ``3`` 实测过；``4`` ``6`` 只有登录页源码的依据。"""

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
JPEG_SIGNATURE = b"\xff\xd8\xff"
PNG_MEDIA_TYPE = "image/png"
JPEG_MEDIA_TYPE = "image/jpeg"

LOGIN_PAGE_MARKERS = ("用户登录</title>", 'id="loginBtn"')
"""会话失效时平台会用 200 返回登录页，只能认内容。"""
RISK_PATH_MARKER = "antispider"
RISK_PAGE_MARKERS = ("antispider", "【9010】")
RISK_SCAN_LENGTH = 2000
"""只在页面开头找风控标记：作业标题里也可能出现同样的字。"""

CAPTCHA_WORDS = ("验证码", "安全验证", "滑动", "短信", "人机", "二次验证", "设备", "异地")
CREDENTIAL_WORDS = ("密码", "用户名", "账号", "帐号", "用户不存在")
THROTTLE_WORDS = ("频繁", "稍后", "繁忙", "受限")

ARIA_TITLE_LABEL = "作业名称"
ARIA_STATUS_LABEL = "作业状态"
ARIA_COURSE_LABEL = "所属课程"
ARIA_REMAINING_LABEL = "剩余时间"
ARIA_SEPARATORS = " :：;；,，"
COURSE_NAME_QUOTES = "《》"
WORK_PAGE_MARKERS = ("haveMore", "goTask")
"""作业列表页自带的脚本片段；没有作业时靠它们确认打开的确实是这一页。"""
EMPTY_LIST_MARKER = "暂无"
HAVE_MORE_PATTERN = re.compile(r"haveMore\s{0,3}=\s{0,3}[\"']?([0-9A-Za-z]{1,8})")
NO_MORE_VALUES = frozenset({"0", "false"})
WORK_TYPE = "work"
"""``data`` 地址里的 ``type``；考试等其他类型不读。"""

STATUS_STATES: dict[str, StudyTaskState] = {
    "未提交": StudyTaskState.TODO,
    "未交": StudyTaskState.TODO,
    "待批阅": StudyTaskState.SUBMITTED,
    "已提交": StudyTaskState.SUBMITTED,
    "已批阅": StudyTaskState.SUBMITTED,
    "已完成": StudyTaskState.SUBMITTED,
    "待重做": StudyTaskState.RETURNED,
    "已退回": StudyTaskState.RETURNED,
}
"""页面上的状态 → 作业状态。「已结束」「已过期」故意不收：资料互相矛盾（一份当成已完成，一份说不能当成已交），
按不认识处理，免得把没交的显示成已交。退回的两个写法没见过实例，按字面意思收。"""

COUNTDOWN_PATTERN = re.compile(r"(\d{1,5})\s?(天|小时|分钟|分|秒)")
COUNTDOWN_UNITS = {
    "天": MILLIS_PER_DAY,
    "小时": MILLIS_PER_HOUR,
    "分钟": MILLIS_PER_MINUTE,
    "分": MILLIS_PER_MINUTE,
    "秒": MILLIS_PER_SECOND,
}

_MOMENT = (
    r"(?:(\d{4})\s?[-/.年]\s?)?(\d{1,2})\s?[-/.月]\s?(\d{1,2})\s?日?\s?"
    r"(\d{1,2})\s?[:：时]\s?(\d{1,2})(?:\s?[:：分]\s?\d{1,2}\s?秒?|\s?分)?"
)
"""年可省略，秒只跳过不取。各段都有长度上限，没有嵌套重复，不会回溯爆炸。"""
ANSWER_RANGE_PATTERN = re.compile(rf"作答时间\s?[:：]?\s?{_MOMENT}\s?(?:至|到|~|～|—|-)\s?{_MOMENT}")
DEADLINE_PATTERN = re.compile(rf"(?:截止|结束)(?:时间|日期)\s?[:：]?\s?{_MOMENT}")
NO_DEADLINE_PATTERN = re.compile(r"(?:作答|截止|结束)(?:时间|日期)\s?[:：]?\s?(?:不限|无限|无截止|未设置|未设定|长期)")

DETAIL_MAX_REQUESTS = 20
DETAIL_BUDGET_SECONDS = 40.0
"""一次同步最多读这么多个详情页、最多花这么久；没读到的下次接着读。"""
DETAIL_MAX_CONSECUTIVE_FAILURES = 2
DETAIL_RECHECK_HOURS = 12
"""待交作业的截止时间隔这么久重新确认一次。改期通常由列表上的倒计时当场发现，不用等。"""
COUNTDOWN_TOLERANCE_MILLIS = 3 * MILLIS_PER_MINUTE
"""倒计时算出的截止时间与已知的相差在此以内（另加倒计时自身的精度）算没变。"""
YEARLESS_FUTURE_DAYS = 60
"""详情页不写年份又没有倒计时的，下一个同月同日在这么多天以内才当作未来，否则当作最近一个过去的日期。"""
