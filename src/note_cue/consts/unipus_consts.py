"""U校园新旧两版的接口地址、字段取值与读取预算。

新版接口来自公开资料（lxbsdsg/Unipus-Helper、fitchhitchditch-sudo/zuoyebang-android、Han-maker-wp/unipus-agent），
旧版由协调者提供；除旧版未登录时的跳转外，都没有用真实账号核对过。
"""

import re

from note_cue.consts.study_consts import StudyTaskState

UNIPUS_COOKIE_DOMAIN = "unipus.cn"
SSO_HOST = "sso.unipus.cn"
NEW_HOST = "uai.unipus.cn"
CONTENT_HOST = "ucontent.unipus.cn"
OLD_HOST = "u.unipus.cn"
UNIPUS_HOSTS = frozenset({SSO_HOST, NEW_HOST, CONTENT_HOST, OLD_HOST, "ucloud.unipus.cn"})

SSO_LOGIN_API = f"https://{SSO_HOST}/sso/0.1/sso/login"
CAS_LOGIN_URL = f"https://{SSO_HOST}/sso/login"
"""带着统一登录的 Cookie 访问它，会换成目标站点自己的登录。"""
NEW_SERVICE_URL = f"https://{NEW_HOST}/home"
OLD_SERVICE_URL = f"https://{OLD_HOST}/user/student"

NEW_USER_INFO_URL = f"https://{NEW_HOST}/api/account/user/info"
NEW_COURSES_URL = f"https://{NEW_HOST}/api/cmgt/course/getCourseListByStudent"
NEW_STRATEGY_URL = f"https://{NEW_HOST}/api/tla/courseStudyStrategy/detail"
NEW_UNITS_URL = f"https://{NEW_HOST}/api/tla/learningDetail/studyRecord/totalAndUnitSituation"
NEW_UNIT_TASKS_URL = f"https://{NEW_HOST}/api/tla/learningDetail/studyRecord/unitTaskSituation"
NEW_UNIT_TIMES_URL = f"https://{CONTENT_HOST}/course/api/v2/course_progress/{{instance}}/{{unit}}/{{user}}/default"
NEW_COURSE_PAGE_URL = f"https://{NEW_HOST}/app/cmgt/resource-detail/{{resource}}"
"""教程详情页，不带签名。"""
UNFORMATTED_PATH_CHARS = ":+"
"""教程实例 id 形如 ``course-v2:x+y+z``，拼进路径时这两个字符不转义。"""

OLD_COURSES_URL = f"https://{OLD_HOST}/user/student/index"
OLD_ROOT_URL = f"https://{OLD_HOST}/"
OLD_CATALOG_PATH = "/user/student/mycourse/courseCatalog"
OLD_HOMEWORK_PATH = "/user/student/homework/index"
OLD_HOMEWORK_LIST_PATH = "/user/student/homework/list"
OLD_HOMEWORK_LIST_URL = f"https://{OLD_HOST}{OLD_HOMEWORK_LIST_PATH}"
OLD_STABLE_PARAMS = ("courseId", "school_id", "eccId", "classId", "coursetype", "type")
"""作业列表页地址里保留的参数；其余可能是会过期的签名，不存。"""
OLD_TEST_TYPE = "2"
"""``type=2`` 是测试，不读。"""
OLD_HOMEWORK_TYPE = "1"
OLD_PAGE_SIZE = 10
OLD_MAX_PAGES = 30
OLD_FIRST_PAGE = 1

LOGIN_OK_FIELD = "rs"
CAPTCHA_WORDS = ("验证码", "滑块", "滑动", "短信", "安全验证", "人机", "设备")
CREDENTIAL_WORDS = ("密码", "用户名", "账号", "帐号", "用户不存在", "未注册")
THROTTLE_WORDS = ("频繁", "稍后", "繁忙")
LOGGED_OUT_WORDS = ("未登录", "请登录", "重新登录", "登录失效", "登录已失效", "登录过期", "登录已过期")
LOGGED_OUT_CODES = frozenset({401, 403})
OLD_LOGIN_SCRIPT_PATTERN = re.compile(r"location(?:\.href)?\s{0,3}=\s{0,3}[\"']/?login[\"'/?]")
LOGIN_FORM_PATTERN = re.compile(r"<input[^<>]{0,300}type\s{0,3}=\s{0,3}[\"']?password", re.IGNORECASE)
SSO_INTERSTITIAL_PATH = "/t"
"""旧版未登录时先跳到 ``u.unipus.cn/t?p=<统一登录地址>``（实测）。"""

FULL_PROGRESS = 100.0
MAX_NODE_DEPTH = 12
OLD_COURSE_CONTAINER_CLASSES = frozenset({"my_course_box", "my_course_list"})
OLD_COURSE_ITEM_CLASS = "my_course_item"
OLD_ACTIVE_COURSE_CLASS = "ite"
OLD_COURSE_LINK_CLASS = "hideurl"
OLD_COURSE_NAME_CLASS = "my_course_name"
EMPTY_COURSES_MARKER = "暂无"
OLD_HOMEWORK_LINK_PATTERN = re.compile(r"/user/student/homework/index\?[^\"'<>\s\\]{1,500}")
OLD_LIST_LINK_PATTERN = re.compile(r"/user/student/homework/list\?[^\"'<>\s\\]{1,500}")

OLD_STATES: dict[int, StudyTaskState] = {
    -1: StudyTaskState.RETURNED,
    0: StudyTaskState.TODO,
    2: StudyTaskState.SUBMITTED,
}
"""旧版 ``state`` → 作业状态。``newState`` 只说明作业是否已结束，不代表交没交，不参与判断。"""
FLAG_ON = 1

ENDED_COURSE_KEEP_DAYS = 30
"""课程结束超过这么多天就不再读，与「逾期太久不计入待交」的天数一致。"""
FETCH_BUDGET_SECONDS = 70.0
"""两个版本合计的总时限，给登录留出余量（一次同步总共 90 秒）。"""
NEW_BUDGET_SECONDS = 45.0
"""其中新版最多用这么久，免得旧版没有时间读。"""
