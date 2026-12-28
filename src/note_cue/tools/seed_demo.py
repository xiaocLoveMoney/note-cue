"""演示数据工具：往一个空库里写入合成的群、消息、事务、学习平台作业、反馈、推送记录与模型用量，方便看板截图与手动验证。

运行：``python -m note_cue.tools.seed_demo``；加 ``--multi-qq`` 写成接了两个 QQ、另有一个已停用的，
用来看切换器与来源标注（缺省只有一个 QQ）。读取 ``DATABASE_URL``，先迁移到最新版本再写入；
数据全部写在 owner 名下（迁移会建好 owner 账号）。
库里已经有事务时拒绝写入并以非 0 退出码结束，防止把演示数据混进真实数据库。

全部内容虚构：群名、人名、正文都是编的，群号与 QQ 号用 9000000xx / 8000000xx 这类明显的假号。
时间都相对「现在」计算，任何时候运行都能看到各个时间分组。
"""

import argparse
import asyncio
import logging
import random
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from note_cue.clock import day_key, from_local, now_millis, to_local
from note_cue.config import Settings
from note_cue.consts.compose_consts import MANUAL_CONFIDENCE, MANUAL_FINGERPRINT
from note_cue.consts.group_consts import GroupTier
from note_cue.consts.item_consts import FeedbackVerdict, ItemCategory, ItemOrigin, ItemStatus, Urgency
from note_cue.consts.message_consts import PrefilterResult
from note_cue.consts.notify_consts import NotifyChannel, NotifyKind, NotifyResult
from note_cue.consts.qq_consts import MIN_QQ_SEQ
from note_cue.consts.snooze_consts import SNOOZE_MORNING_HOUR
from note_cue.consts.study_consts import StudyAccountState, StudyEdition, StudyPlatform, StudyTaskState
from note_cue.consts.time_consts import MILLIS_PER_DAY, MILLIS_PER_HOUR, MILLIS_PER_MINUTE
from note_cue.consts.web_consts import DAYS_PER_WEEK
from note_cue.dao import user_dao, user_qq_dao
from note_cue.dao.database import create_engine, create_session_factory
from note_cue.dao.migration import upgrade_to_head
from note_cue.model.orm import (
    Feedback,
    GroupInfo,
    ItemSource,
    LlmUsage,
    NoticeItem,
    NotificationLog,
    RawMessage,
    RawMessageQq,
    StudyAccount,
    StudyTask,
    UserQq,
    UserQqGroup,
)
from note_cue.service.study_task_merger import (
    STUDY_CONFIDENCE,
    STUDY_FINGERPRINT,
    item_action,
    item_summary,
    item_title,
)

logger = logging.getLogger(__name__)

EXIT_NOT_EMPTY = 2
RANDOM_SEED = 20261218
"""固定种子：同一时刻运行得到同样的消息分布（只用于造数据，与安全无关）。"""
SUNDAY_WEEKDAY = 6
FIRST_MESSAGE_HOUR = 8
LAST_MESSAGE_HOUR = 23
MINUTES_PER_HOUR = 60
SOURCE_GAP_MINUTES = 3
"""同一事务的几条来源消息之间相隔的分钟数。"""
CREATED_AFTER_SOURCE_MINUTES = 2
"""事务在最后一条来源消息之后多久整理出来。"""
DEFAULT_LEAD_DAYS = 2
"""事务默认在锚点时间之前多少天整理出来（不会晚于现在）。"""
RESURFACED_MINUTES_AGO = 20
"""「已到点」的那条事务是多久之前到点的；要比最近一条事务的整理时间晚，才会重新算未读。"""
DEFAULT_CONFIDENCE = 0.9
DEMO_MODEL = "deepseek-chat"
SELF_SENDER_ID = 800000001


@dataclass(frozen=True, slots=True)
class DemoGroup:
    """一个演示群及其近 7 天每天的消息量范围。"""

    group_id: int
    name: str
    note: str
    tier: GroupTier
    daily_min: int
    daily_max: int


CLASS_GROUP = DemoGroup(900000011, "软工 3 班", "班级群", GroupTier.FULL, 12, 30)
NOTICE_GROUP = DemoGroup(900000012, "计算机学院 2023 级通知", "年级通知群", GroupTier.NOTICE_ONLY, 3, 8)
STUDY_GROUP = DemoGroup(900000013, "期末复习互助", "", GroupTier.FULL, 6, 14)
CHAT_GROUP = DemoGroup(900000014, "七号楼夜聊", "宿舍闲聊", GroupTier.IGNORE, 70, 140)
MARKET_GROUP = DemoGroup(900000015, "校园跳蚤市场", "", GroupTier.IGNORE, 1, 4)
DEMO_GROUPS = (CLASS_GROUP, NOTICE_GROUP, STUDY_GROUP, CHAT_GROUP, MARKET_GROUP)


@dataclass(frozen=True, slots=True)
class DemoQq:
    """一个演示 QQ 及它所在的群。"""

    self_id: int | None
    """None 表示还不知道号码，第一次真正登录时由程序填上。"""
    label: str | None
    groups: tuple[DemoGroup, ...]
    is_retired: bool = False


SINGLE_QQ = (DemoQq(None, None, DEMO_GROUPS),)
MULTI_QQS = (
    DemoQq(SELF_SENDER_ID, None, (CLASS_GROUP, NOTICE_GROUP, CHAT_GROUP)),
    DemoQq(800000002, "社团号", (NOTICE_GROUP, STUDY_GROUP)),
    DemoQq(800000003, "旧号", (MARKET_GROUP,), is_retired=True),
)
"""年级通知群两个 QQ 都在：里面的事务应当标出两个来源，而不是出现两遍。"""

SENDERS = (
    (800000021, "林小舟"),
    (800000022, "周一然"),
    (800000023, "班长-陈默"),
    (800000024, "学委 唐果"),
    (800000025, "辅导员-许老师"),
    (800000026, "宋知秋"),
    (800000027, "韩栗"),
    (800000028, "顾北"),
)
CHAT_LINES = (
    "有人去食堂吗",
    "今晚的球赛谁看",
    "哈哈哈哈",
    "楼下快递柜又满了",
    "明天降温记得加衣服",
    "求一个充电宝",
    "这题有人会吗",
    "收到",
    "好的谢谢",
    "图书馆三楼还有位置",
    "宿舍热水几点停",
    "+1",
)


def _shift_same_week(day: date) -> date:
    """同一周里相邻的另一天：周一往后挪，其余往前挪。"""
    return day + timedelta(days=1) if day.weekday() == 0 else day - timedelta(days=1)


class Clock:
    """以「现在」为基准算各种演示时间。"""

    def __init__(self, now: int, tz: ZoneInfo) -> None:
        """
        Args:
            now: 当前毫秒时间戳。
            tz: 本地时区。
        """
        self.now = now
        self.tz = tz
        self.today = to_local(now, tz).date()

    def at(self, day_offset: int, hour: int, minute: int = 0) -> int:
        """今天起第 ``day_offset`` 天的本地 ``hour:minute``。"""
        day = self.today + timedelta(days=day_offset)
        return from_local(datetime(day.year, day.month, day.day, hour, minute), self.tz)

    def on(self, day: date, hour: int, minute: int = 0) -> int:
        """某一天的本地 ``hour:minute``。"""
        return from_local(datetime(day.year, day.month, day.day, hour, minute), self.tz)

    def later_today(self, minutes: int) -> int:
        """现在之后 ``minutes`` 分钟；跨过午夜时改为今天稍早的时刻，保证仍落在「今天」。"""
        candidate = self.now + minutes * MILLIS_PER_MINUTE
        if to_local(candidate, self.tz).date() == self.today:
            return candidate
        return max(self.at(0, 0), self.now - minutes * MILLIS_PER_MINUTE)

    @staticmethod
    def this_week_offset() -> int:
        """「本周」分组里的一天：后天。周一到周五运行时它在本周内；周六、周日没有这样的日子，会落到「之后」。"""
        return DEFAULT_LEAD_DAYS

    def later_offset(self) -> int:
        """「之后」分组里的一天：下周一再往后一天。"""
        return SUNDAY_WEEKDAY - self.today.weekday() + DEFAULT_LEAD_DAYS


TimeRule = Callable[[Clock], tuple[int | None, int | None]]
"""根据时钟算出 (开始时间, 截止时间)。"""


@dataclass(frozen=True, slots=True)
class DemoItem:
    """一条演示事务。``group`` 为 None 是手动新建的：没有来源消息。"""

    title: str
    summary: str
    category: ItemCategory
    urgency: Urgency
    status: ItemStatus
    group: DemoGroup | None
    times: TimeRule
    sources: tuple[str, ...]
    location: str | None = None
    action_required: str | None = None
    feedback: FeedbackVerdict | None = None
    reschedule: Callable[[Clock, int], int] | None = None
    """改期：给出原定开始时间（参数是新的开始时间）。"""
    notifications: tuple[tuple[NotifyChannel, NotifyKind, NotifyResult], ...] = field(default=())
    is_unread: bool = False
    is_starred: bool = False
    snooze: Callable[[Clock], int] | None = None
    """延后到什么时候；算出来早于现在就是已经到点的。"""


def _start(rule: Callable[[Clock], int]) -> TimeRule:
    return lambda clock: (rule(clock), None)


def _deadline(rule: Callable[[Clock], int]) -> TimeRule:
    return lambda clock: (None, rule(clock))


def _undated(_: Clock) -> tuple[int | None, int | None]:
    return None, None


def _same_week_previous(clock: Clock, start: int) -> int:
    moment = to_local(start, clock.tz)
    return clock.on(_shift_same_week(moment.date()), moment.hour, moment.minute)


def _next_week_previous(clock: Clock, start: int) -> int:
    return start + DAYS_PER_WEEK * MILLIS_PER_DAY


SENT_EMAIL = (NotifyChannel.EMAIL, NotifyKind.IMMEDIATE, NotifyResult.SENT)
FAILED_BARK = (NotifyChannel.BARK, NotifyKind.IMMEDIATE, NotifyResult.FAILED)
SENT_REMINDER = (NotifyChannel.BARK, NotifyKind.REMINDER, NotifyResult.SENT)
SENT_RESCHEDULE = (NotifyChannel.EMAIL, NotifyKind.RESCHEDULED, NotifyResult.SENT)

DEMO_ITEMS = (
    # 已逾期：自动过期、从未处理、在最近 7 天内
    DemoItem(
        "提交数据结构实验报告三",
        "实验三报告提交到课程平台，命名为 学号-姓名-实验三。",
        ItemCategory.DEADLINE,
        Urgency.IMMEDIATE,
        ItemStatus.EXPIRED,
        CLASS_GROUP,
        _deadline(lambda c: c.at(-2, 18)),
        ("@全体成员 数据结构实验三报告后天晚上六点前交到课程平台", "命名格式：学号-姓名-实验三，别交错班"),
        action_required="上传 PDF 到课程平台",
        is_unread=True,
    ),
    DemoItem(
        "动漫社招新面试",
        "动漫社本周招新面试，带一张自己的作品。",
        ItemCategory.ACTIVITY,
        Urgency.DIGEST,
        ItemStatus.EXPIRED,
        STUDY_GROUP,
        _start(lambda c: c.at(-1, 19)),
        ("动漫社招新面试明晚七点，学活 204，感兴趣的来",),
        location="学生活动中心 204",
    ),
    # 今天
    DemoItem(
        "班会：期末考试安排",
        "期末考试时间与考场安排说明，班长会点名。",
        ItemCategory.MEETING,
        Urgency.IMMEDIATE,
        ItemStatus.PENDING,
        CLASS_GROUP,
        _start(lambda c: c.later_today(120)),
        (
            "@全体成员 班会时间有变，改到今天，地点不变",
            "主要讲期末考试安排，务必到场",
            "请假的私聊班长",
        ),
        location="博学楼 B305",
        reschedule=_same_week_previous,
        notifications=(SENT_EMAIL, SENT_RESCHEDULE),
        is_unread=True,
    ),
    DemoItem(
        "图书馆借书到期",
        "《算法导论》借阅到期，可在线续借一次。",
        ItemCategory.DEADLINE,
        Urgency.BOARD_ONLY,
        ItemStatus.CONFIRMED,
        NOTICE_GROUP,
        _deadline(lambda c: c.later_today(300)),
        ("图书馆提醒：本周到期的图书请及时归还或续借",),
        feedback=FeedbackVerdict.RELEVANT,
    ),
    DemoItem(
        "数据库作业提交",
        "第六章习题 3、5、7，拍照上传。",
        ItemCategory.DEADLINE,
        Urgency.IMMEDIATE,
        ItemStatus.PENDING,
        STUDY_GROUP,
        _deadline(lambda c: c.later_today(-60)),
        ("数据库第六章作业今天交，3 5 7 三道", "拍照上传就行，字写清楚"),
        notifications=(FAILED_BARK,),
        is_unread=True,
    ),
    # 明天
    DemoItem(
        "高等数学期末考试",
        "闭卷，带学生证和黑色签字笔。",
        ItemCategory.EXAM,
        Urgency.IMMEDIATE,
        ItemStatus.CONFIRMED,
        NOTICE_GROUP,
        _start(lambda c: c.at(1, 9)),
        ("【考试通知】高等数学期末考试明天上午 9:00，考场见教务系统", "闭卷，带学生证"),
        location="综合楼 A101",
        feedback=FeedbackVerdict.RELEVANT,
        notifications=(SENT_REMINDER,),
        is_starred=True,
    ),
    DemoItem(
        "英语课教室调整",
        "明天下午的英语课换到 A203。",
        ItemCategory.SCHEDULE_CHANGE,
        Urgency.DIGEST,
        ItemStatus.PENDING,
        CLASS_GROUP,
        _start(lambda c: c.at(1, 14)),
        ("明天下午英语课教室换到 A203 了",),
        location="综合楼 A203",
        is_unread=True,
    ),
    # 本周
    DemoItem(
        "社区志愿服务报名截止",
        "周末社区敬老院志愿服务，名额 20 人。",
        ItemCategory.DEADLINE,
        Urgency.DIGEST,
        ItemStatus.PENDING,
        NOTICE_GROUP,
        _deadline(lambda c: c.at(c.this_week_offset(), 20)),
        ("志愿服务报名链接见群公告，名额有限", "截止前没报上的可以候补"),
        action_required="填写报名表",
    ),
    DemoItem(
        "年级大会",
        "年级大会提前一周召开，讨论寒假社会实践。",
        ItemCategory.MEETING,
        Urgency.IMMEDIATE,
        ItemStatus.CONFIRMED,
        NOTICE_GROUP,
        _start(lambda c: c.at(c.this_week_offset(), 15)),
        ("@全体成员 年级大会提前到本周，时间见公告", "地点改到报告厅"),
        location="图书馆报告厅",
        reschedule=_next_week_previous,
        feedback=FeedbackVerdict.RELEVANT,
        notifications=(SENT_RESCHEDULE,),
    ),
    # 之后
    DemoItem(
        "英语四级考试",
        "准考证打印入口已开放。",
        ItemCategory.EXAM,
        Urgency.IMMEDIATE,
        ItemStatus.PENDING,
        NOTICE_GROUP,
        _start(lambda c: c.at(c.later_offset() + 5, 9)),
        ("四级准考证可以打印了，考前一周截止打印",),
        location="见准考证",
        action_required="打印准考证",
        is_unread=True,
    ),
    DemoItem(
        "奖学金申请材料提交",
        "交成绩单、获奖证明复印件到学院 302。",
        ItemCategory.DEADLINE,
        Urgency.IMMEDIATE,
        ItemStatus.PENDING,
        CLASS_GROUP,
        _deadline(lambda c: c.at(c.later_offset(), 17)),
        ("奖学金申请材料下周交，成绩单去教务处打", "获奖证明交复印件", "有问题问学委"),
        location="学院 302",
        is_starred=True,
    ),
    DemoItem(
        "寒假离校登记",
        "离校前在学工系统登记去向。",
        ItemCategory.NOTICE,
        Urgency.DIGEST,
        ItemStatus.CONFIRMED,
        NOTICE_GROUP,
        _deadline(lambda c: c.at(c.later_offset() + 14, 23, 59)),
        ("寒假离校前请在学工系统完成去向登记",),
        feedback=FeedbackVerdict.RELEVANT,
    ),
    DemoItem(
        "校内编程竞赛选拔",
        "三人一队，报名后会拉进比赛群。",
        ItemCategory.ACTIVITY,
        Urgency.DIGEST,
        ItemStatus.PENDING,
        STUDY_GROUP,
        lambda c: (c.at(c.later_offset() + 10, 13, 30), c.at(c.later_offset() + 3, 22)),
        ("校内编程竞赛选拔开始报名了，三人一队", "报名截止前组好队"),
        location="实验楼 机房 4",
        is_unread=True,
    ),
    DemoItem(
        "元旦晚会彩排",
        "节目组成员全部到场。",
        ItemCategory.ACTIVITY,
        Urgency.BOARD_ONLY,
        ItemStatus.CONFIRMED,
        CLASS_GROUP,
        _start(lambda c: c.at(c.later_offset() + 4, 18, 30)),
        ("元旦晚会彩排时间定了，节目组的同学别迟到",),
        location="大礼堂",
    ),
    # 无日期
    DemoItem(
        "校园网账号实名认证",
        "未认证的账号下月起限速。",
        ItemCategory.NOTICE,
        Urgency.BOARD_ONLY,
        ItemStatus.PENDING,
        NOTICE_GROUP,
        _undated,
        ("还没做校园网实名认证的同学抓紧",),
    ),
    DemoItem(
        "失物招领：蓝色水杯",
        "在 B305 捡到一个蓝色保温杯。",
        ItemCategory.OTHER,
        Urgency.BOARD_ONLY,
        ItemStatus.PENDING,
        CLASS_GROUP,
        _undated,
        ("B305 有个蓝色保温杯，谁的", "放讲台上了"),
        is_unread=True,
    ),
    DemoItem(
        "实验室安全培训视频",
        "进实验室前要看完培训视频并答题。",
        ItemCategory.OTHER,
        Urgency.DIGEST,
        ItemStatus.CONFIRMED,
        STUDY_GROUP,
        _undated,
        ("实验室安全培训视频链接在群文件", "看完要答题，80 分过"),
        feedback=FeedbackVerdict.RELEVANT,
    ),
    # 延后：到点了的回到最上面重新算未读，没到点的只在「已延后」里
    DemoItem(
        "班费收取",
        "每人 50 元班费，转给生活委员并备注姓名。",
        ItemCategory.DEADLINE,
        Urgency.DIGEST,
        ItemStatus.PENDING,
        CLASS_GROUP,
        _deadline(lambda c: c.at(c.later_offset() + 1, 20)),
        ("这学期班费每人 50，转给生活委员备注姓名",),
        action_required="转账并备注姓名",
        snooze=lambda c: c.now - RESURFACED_MINUTES_AGO * MILLIS_PER_MINUTE,
    ),
    DemoItem(
        "教学评价问卷",
        "学期末网上评教，不评教暂时看不到成绩。",
        ItemCategory.NOTICE,
        Urgency.DIGEST,
        ItemStatus.PENDING,
        NOTICE_GROUP,
        _deadline(lambda c: c.at(c.later_offset() + 8, 23, 59)),
        ("网上评教开始了，没评教的暂时查不了成绩",),
        action_required="在教务系统完成评教",
        snooze=lambda c: c.at(1, SNOOZE_MORNING_HOUR),
    ),
    DemoItem(
        "社团招募宣讲",
        "几个社团联合宣讲，现场可以报名。",
        ItemCategory.ACTIVITY,
        Urgency.BOARD_ONLY,
        ItemStatus.CONFIRMED,
        STUDY_GROUP,
        _start(lambda c: c.at(c.later_offset() + 6, 16)),
        ("下周社团联合宣讲，感兴趣的去听听",),
        location="学生活动中心 一楼",
        is_starred=True,
        snooze=lambda c: c.at(DEFAULT_LEAD_DAYS, SNOOZE_MORNING_HOUR),
    ),
    # 手动新建
    DemoItem(
        "给家里寄东西",
        "",
        ItemCategory.OTHER,
        Urgency.BOARD_ONLY,
        ItemStatus.CONFIRMED,
        None,
        _start(lambda c: c.at(c.later_offset() + 2, 12, 30)),
        (),
        location="菜鸟驿站",
    ),
    # 已归档
    DemoItem(
        "二手教材转让",
        "转让高数、线代教材，九成新。",
        ItemCategory.OTHER,
        Urgency.BOARD_ONLY,
        ItemStatus.IGNORED,
        MARKET_GROUP,
        _start(lambda c: c.at(3, 12)),
        ("出高数线代教材，九成新，周末面交",),
        feedback=FeedbackVerdict.IRRELEVANT,
    ),
    DemoItem(
        "周末聚餐 AA",
        "宿舍周末聚餐，地点待定。",
        ItemCategory.ACTIVITY,
        Urgency.DIGEST,
        ItemStatus.IGNORED,
        CHAT_GROUP,
        _start(lambda c: c.at(1, 18)),
        ("周末聚餐去不去", "AA，地点再说"),
        feedback=FeedbackVerdict.IRRELEVANT,
    ),
    DemoItem(
        "体测补测",
        "上次缺测的同学补测。",
        ItemCategory.EXAM,
        Urgency.DIGEST,
        ItemStatus.EXPIRED,
        CLASS_GROUP,
        _start(lambda c: c.at(-3, 15)),
        ("体测补测时间出来了，缺测的同学去操场",),
        location="东操场",
        feedback=FeedbackVerdict.RELEVANT,
    ),
    DemoItem(
        "期中成绩复核申请",
        "对期中成绩有疑问的可以申请复核。",
        ItemCategory.DEADLINE,
        Urgency.BOARD_ONLY,
        ItemStatus.EXPIRED,
        NOTICE_GROUP,
        _deadline(lambda c: c.at(-12, 17)),
        ("期中成绩复核申请本周五截止",),
    ),
)


DEMO_BOUND_DAYS_AGO = 14
"""两个平台是多少天前绑定的。"""
DEMO_SYNCED_MINUTES_AGO = 12
DEMO_SUBMITTED_HOURS_AGO = 5
"""已交的作业是多久之前发现交了的。"""


@dataclass(frozen=True, slots=True)
class DemoTask:
    """一份演示作业。``item_status`` 为 None 的只在监督页显示，没有对应的事务。"""

    platform: StudyPlatform
    course: str
    title: str
    state: StudyTaskState
    deadline: Callable[[Clock], int | None]
    item_status: ItemStatus | None
    unit: str = ""
    edition: StudyEdition = StudyEdition.NONE
    progress: tuple[int, int] | None = None
    """U校园新版的（已完成, 总数）必修任务。"""
    urgency: Urgency = Urgency.DIGEST
    return_count: int = 0
    is_unread: bool = False


DEMO_TASKS = (
    DemoTask(
        StudyPlatform.CHAOXING,
        "高等数学（下）",
        "第九章作业",
        StudyTaskState.TODO,
        lambda c: c.at(1, 22),
        ItemStatus.PENDING,
        urgency=Urgency.IMMEDIATE,
        is_unread=True,
    ),
    DemoTask(
        StudyPlatform.CHAOXING,
        "数据库原理",
        "实验二：多表查询",
        StudyTaskState.RETURNED,
        lambda c: c.at(DEFAULT_LEAD_DAYS, 23, 59),
        ItemStatus.PENDING,
        return_count=1,
        is_unread=True,
    ),
    DemoTask(
        StudyPlatform.CHAOXING,
        "大学物理",
        "第五次作业",
        StudyTaskState.TODO,
        lambda c: c.at(-1, 23, 59),
        ItemStatus.EXPIRED,
    ),
    DemoTask(
        StudyPlatform.CHAOXING,
        "高等数学（下）",
        "第八章作业",
        StudyTaskState.SUBMITTED,
        lambda c: c.at(1, 12),
        ItemStatus.DONE,
    ),
    DemoTask(
        StudyPlatform.CHAOXING,
        "写作与沟通",
        "读书报告",
        StudyTaskState.TODO,
        lambda _: None,
        ItemStatus.CONFIRMED,
    ),
    DemoTask(
        StudyPlatform.UNIPUS,
        "大学英语（三）",
        "听力练习 4",
        StudyTaskState.TODO,
        lambda c: c.at(3, 20),
        ItemStatus.PENDING,
        edition=StudyEdition.UNIPUS_OLD,
    ),
    DemoTask(
        StudyPlatform.UNIPUS,
        "大学英语（三）",
        "作文 2",
        StudyTaskState.SUBMITTED,
        lambda c: c.at(DEFAULT_LEAD_DAYS, 20),
        ItemStatus.DONE,
        edition=StudyEdition.UNIPUS_OLD,
    ),
    DemoTask(
        StudyPlatform.UNIPUS,
        "综合英语教程 2",
        "Unit 2",
        StudyTaskState.SUBMITTED,
        lambda c: c.at(-3, 23, 59),
        None,
        unit="Unit 2",
        edition=StudyEdition.UNIPUS_NEW,
        progress=(10, 10),
    ),
    DemoTask(
        StudyPlatform.UNIPUS,
        "综合英语教程 2",
        "Unit 3",
        StudyTaskState.TODO,
        lambda c: c.at(4, 23, 59),
        ItemStatus.PENDING,
        unit="Unit 3",
        edition=StudyEdition.UNIPUS_NEW,
        progress=(5, 12),
    ),
    DemoTask(
        StudyPlatform.UNIPUS,
        "综合英语教程 2",
        "Unit 4",
        StudyTaskState.TODO,
        lambda _: None,
        None,
        unit="Unit 4",
        edition=StudyEdition.UNIPUS_NEW,
        progress=(0, 11),
    ),
)


def _local_hour(millis: int, tz: ZoneInfo) -> int:
    return to_local(millis, tz).hour


class Seeder:
    """把演示数据写进一个会话。"""

    def __init__(self, session: AsyncSession, clock: Clock, user_id: int) -> None:
        """
        Args:
            session: 数据库会话，由调用方提交。
            clock: 演示时钟。
            user_id: 演示数据所属用户。
        """
        self._session = session
        self._user_id = user_id
        self._clock = clock
        self._random = random.Random(RANDOM_SEED)  # noqa: S311 只用于造演示数据
        self._next_message_id = 1
        self._messages: list[RawMessage] = []
        self._qq_ids_by_group: dict[int, list[int]] = {}

    def _message(self, group: DemoGroup, sent_at: int, text: str, result: PrefilterResult) -> RawMessage:
        sender_id, sender_name = self._random.choice(SENDERS)
        message = RawMessage(
            user_id=self._user_id,
            group_id=group.group_id,
            message_id=str(self._next_message_id),
            message_seq=self._next_message_id,
            sender_id=sender_id,
            sender_name=sender_name,
            sent_at=sent_at,
            segments=[{"type": "text", "data": {"text": text}}],
            plain_text=text,
            prefilter_result=result,
            is_processed=True,
            gmt_create=sent_at,
            gmt_modified=sent_at,
        )
        self._next_message_id += 1
        self._session.add(message)
        self._messages.append(message)
        return message

    async def add_qqs(self, qqs: tuple[DemoQq, ...]) -> None:
        """写入 QQ 档案与各自所在的群；已停用的不再算在群里，但它收到过的消息仍归它。"""
        now = self._clock.now
        for seq, qq in enumerate(qqs, start=MIN_QQ_SEQ):
            # 迁移可能已给 owner 建好第一条无号码的档案，直接用它
            account = await user_qq_dao.get_by_seq(self._session, self._user_id, seq)
            if account is None:
                account = UserQq(user_id=self._user_id, seq=seq, gmt_create=now)
                self._session.add(account)
            account.self_id, account.label, account.gmt_modified = qq.self_id, qq.label, now
            await self._session.flush()
            for group in qq.groups:
                self._qq_ids_by_group.setdefault(group.group_id, []).append(account.id)
                self._session.add(
                    UserQqGroup(
                        user_qq_id=account.id,
                        group_id=group.group_id,
                        is_joined=not qq.is_retired,
                        gmt_modified=now,
                    )
                )

    async def add_message_sources(self) -> None:
        """给写入的每条消息记下来源 QQ；没有来源的消息，按 QQ 筛选时看不到。"""
        await self._session.flush()
        self._session.add_all(
            RawMessageQq(raw_message_id=message.id, user_qq_id=user_qq_id)
            for message in self._messages
            for user_qq_id in self._qq_ids_by_group.get(message.group_id, ())
        )

    def add_groups(self) -> None:
        """写入群。"""
        now = self._clock.now
        for group in DEMO_GROUPS:
            self._session.add(
                GroupInfo(
                    user_id=self._user_id,
                    group_id=group.group_id,
                    name=group.name,
                    note=group.note,
                    tier=group.tier,
                    gmt_create=now,
                    gmt_modified=now,
                )
            )

    def add_chatter(self) -> int:
        """近 7 天的日常消息，各群每天的量在各自范围内随机。

        Returns:
            写入的消息数。
        """
        clock, total = self._clock, 0
        span_minutes = (LAST_MESSAGE_HOUR - FIRST_MESSAGE_HOUR) * MINUTES_PER_HOUR
        for group in DEMO_GROUPS:
            for day_offset in range(1 - DAYS_PER_WEEK, 1):
                day_start = clock.at(day_offset, FIRST_MESSAGE_HOUR)
                for _ in range(self._random.randint(group.daily_min, group.daily_max)):
                    sent_at = day_start + self._random.randrange(span_minutes) * MILLIS_PER_MINUTE
                    if sent_at >= clock.now:
                        continue
                    self._message(group, sent_at, self._random.choice(CHAT_LINES), PrefilterResult.CANDIDATE)
                    total += 1
        return total

    async def add_item(self, spec: DemoItem, index: int) -> NoticeItem:
        """写入一条事务及其来源消息、反馈、推送记录。"""
        clock = self._clock
        start_at, deadline_at = spec.times(clock)
        anchor = start_at or deadline_at or clock.now
        created_at = min(clock.now - (index + 1) * MILLIS_PER_HOUR, anchor - DEFAULT_LEAD_DAYS * MILLIS_PER_DAY)
        first_source_at = created_at - (len(spec.sources) * SOURCE_GAP_MINUTES + CREATED_AFTER_SOURCE_MINUTES) * (
            MILLIS_PER_MINUTE
        )
        is_manual = spec.group is None
        messages = (
            []
            if spec.group is None
            else [
                self._message(
                    spec.group,
                    first_source_at + offset * SOURCE_GAP_MINUTES * MILLIS_PER_MINUTE,
                    text,
                    PrefilterResult.DIRECT if offset == 0 else PrefilterResult.FOLLOW_UP,
                )
                for offset, text in enumerate(spec.sources)
            ]
        )
        read_at = created_at + CREATED_AFTER_SOURCE_MINUTES * MILLIS_PER_MINUTE
        previous_start_at = spec.reschedule(clock, start_at) if spec.reschedule and start_at else None
        item = NoticeItem(
            user_id=self._user_id,
            title=spec.title,
            summary=spec.summary,
            category=spec.category,
            start_at=start_at,
            deadline_at=deadline_at,
            location=spec.location,
            action_required=spec.action_required,
            reason="" if is_manual else "演示数据",
            is_relevant=spec.status != ItemStatus.IGNORED,
            is_direct=not is_manual,
            confidence=MANUAL_CONFIDENCE if is_manual else DEFAULT_CONFIDENCE,
            urgency=spec.urgency,
            status=spec.status,
            fingerprint=MANUAL_FINGERPRINT if is_manual else f"demo{index:04d}",
            source_text="" if is_manual else spec.sources[0],
            group_id=spec.group.group_id if spec.group is not None else None,
            origin=ItemOrigin.MANUAL if is_manual else ItemOrigin.GROUP,
            reschedule_count=1 if previous_start_at else 0,
            previous_start_at=previous_start_at,
            read_at=None if spec.is_unread else read_at,
            snoozed_until=spec.snooze(clock) if spec.snooze is not None else None,
            is_starred=spec.is_starred,
            gmt_create=created_at,
            gmt_modified=created_at,
        )
        self._session.add(item)
        await self._session.flush()
        for message in messages:
            self._session.add(ItemSource(item_id=item.id, raw_message_id=message.id, gmt_create=created_at))
        if spec.feedback is not None:
            self._session.add(
                Feedback(
                    user_id=self._user_id,
                    item_id=item.id,
                    verdict=spec.feedback,
                    source_text=spec.sources[0],
                    expected={"is_relevant": spec.feedback != FeedbackVerdict.IRRELEVANT},
                    gmt_create=created_at + MILLIS_PER_HOUR,
                )
            )
        for channel, kind, result in spec.notifications:
            self._session.add(
                NotificationLog(
                    user_id=self._user_id,
                    dedup_key=f"demo:{item.id}:{kind}:{channel}:{result}",
                    item_id=item.id,
                    channel=channel,
                    kind=kind,
                    result=result,
                    error="" if result == NotifyResult.SENT else "HTTP 503 Service Unavailable",
                    gmt_create=created_at + CREATED_AFTER_SOURCE_MINUTES * MILLIS_PER_MINUTE,
                )
            )
        return item

    def add_study_accounts(self) -> None:
        """两个平台的账号：没有账号、密码与会话，也不排下次同步，程序跑起来不会真的去连平台。"""
        now = self._clock.now
        bound_at = now - DEMO_BOUND_DAYS_AGO * MILLIS_PER_DAY
        synced_at = now - DEMO_SYNCED_MINUTES_AGO * MILLIS_PER_MINUTE
        for platform in StudyPlatform:
            self._session.add(
                StudyAccount(
                    user_id=self._user_id,
                    platform=platform,
                    state=StudyAccountState.OK,
                    state_changed_at=bound_at,
                    bound_at=bound_at,
                    first_synced_at=bound_at,
                    last_success_at=synced_at,
                    last_complete_at=synced_at,
                    next_sync_at=None,
                    gmt_create=bound_at,
                    gmt_modified=now,
                )
            )

    async def add_task(self, spec: DemoTask, index: int) -> NoticeItem | None:
        """写入一份作业及它对应的事务。

        Returns:
            写入的事务；只在监督页显示的作业返回 None。
        """
        now = self._clock.now
        done_count, total_count = spec.progress or (None, None)
        created_at = now - (index + 1) * MILLIS_PER_DAY
        is_done = spec.item_status == ItemStatus.DONE
        task = StudyTask(
            user_id=self._user_id,
            platform=spec.platform,
            external_key=f"demo:{index}",
            course_key=f"demo:{spec.course}",
            course_name=spec.course,
            unit_name=spec.unit,
            title=spec.title,
            edition=spec.edition,
            state=spec.state,
            deadline_at=spec.deadline(self._clock),
            done_count=done_count,
            total_count=total_count,
            checked_at=now,
            submitted_at=now - DEMO_SUBMITTED_HOURS_AGO * MILLIS_PER_HOUR if is_done else None,
            return_count=spec.return_count,
            gmt_create=created_at,
            gmt_modified=now,
        )
        self._session.add(task)
        if spec.item_status is None:
            return None
        item = NoticeItem(
            user_id=self._user_id,
            title=item_title(task.course_name, task.title),
            summary=item_summary(task),
            category=ItemCategory.DEADLINE,
            deadline_at=task.deadline_at,
            action_required=item_action(task),
            is_relevant=True,
            confidence=STUDY_CONFIDENCE,
            urgency=spec.urgency,
            status=spec.item_status,
            fingerprint=STUDY_FINGERPRINT,
            source_text="",
            group_id=None,
            origin=ItemOrigin(spec.platform.value),
            reschedule_count=0,
            read_at=None if spec.is_unread else created_at + MILLIS_PER_HOUR,
            gmt_create=created_at,
            gmt_modified=now,
        )
        self._session.add(item)
        await self._session.flush()
        task.item_id = item.id
        return item

    def add_digest_logs(self) -> None:
        """今天的每日摘要：邮件发送失败一次，重试成功。"""
        now = self._clock.now
        attempts = ((NotifyResult.FAILED, "SMTP timeout", 2), (NotifyResult.SENT, "", 1))
        for result, error, hours_ago in attempts:
            self._session.add(
                NotificationLog(
                    user_id=self._user_id,
                    dedup_key=f"demo:digest:{result}",
                    item_id=None,
                    channel=NotifyChannel.EMAIL,
                    kind=NotifyKind.DIGEST,
                    result=result,
                    error=error,
                    gmt_create=now - hours_ago * MILLIS_PER_HOUR,
                )
            )

    def add_usage(self) -> None:
        """今天的模型调用用量，含一次失败。"""
        clock = self._clock
        today = day_key(clock.now, clock.tz)
        calls = ((1200, 3400, 260, 1830, True), (0, 2900, 210, 1360, True), (2100, 800, 180, 640, True))
        calls += ((0, 3100, 0, 870, False),)
        for offset, (hit, miss, completion, cost, is_success) in enumerate(calls):
            self._session.add(
                LlmUsage(
                    user_id=self._user_id,
                    day=today,
                    model=DEMO_MODEL,
                    cache_hit_tokens=hit,
                    cache_miss_tokens=miss,
                    completion_tokens=completion,
                    cost_micro_usd=cost,
                    is_success=is_success,
                    gmt_create=max(clock.at(0, 0), clock.now - (offset + 1) * MILLIS_PER_MINUTE),
                )
            )


class DemoDatabaseNotEmptyError(Exception):
    """目标库里已经有事务，拒绝写入演示数据。"""


class DemoOwnerMissingError(Exception):
    """目标库里没有 owner 账号（迁移后应当总有），无处挂演示数据。"""


async def seed(database_url: str, tz: ZoneInfo, now: int | None = None, *, is_multi_qq: bool = False) -> int:
    """迁移数据库并写入演示数据。

    Args:
        database_url: 目标数据库地址。
        tz: 本地时区。
        now: 「现在」的毫秒时间戳，缺省取当前时间。
        is_multi_qq: 写成接了多个 QQ 的样子；缺省只有一个。

    Returns:
        写入的事务数，含学习平台作业对应的事务。

    Raises:
        DemoDatabaseNotEmptyError: 库里已经有事务。
        DemoOwnerMissingError: 库里没有 owner 账号。
    """
    await upgrade_to_head(database_url)
    engine = create_engine(database_url)
    try:
        async with create_session_factory(engine)() as session:
            if await session.scalar(select(func.count(NoticeItem.id))):
                raise DemoDatabaseNotEmptyError("notice_item is not empty, refusing to seed demo data")
            owner = await user_dao.get_owner(session)
            if owner is None:
                raise DemoOwnerMissingError("no owner account to attach demo data to")
            seeder = Seeder(session, Clock(now or now_millis(), tz), owner.id)
            seeder.add_groups()
            await seeder.add_qqs(MULTI_QQS if is_multi_qq else SINGLE_QQ)
            message_count = seeder.add_chatter()
            for index, spec in enumerate(DEMO_ITEMS):
                await seeder.add_item(spec, index)
            seeder.add_study_accounts()
            task_items = [await seeder.add_task(task, index) for index, task in enumerate(DEMO_TASKS)]
            await seeder.add_message_sources()
            seeder.add_digest_logs()
            seeder.add_usage()
            await session.commit()
    finally:
        await engine.dispose()
    item_count = len(DEMO_ITEMS) + sum(1 for item in task_items if item is not None)
    logger.info(
        "seeded %d groups, %d chat messages, %d items, %d study tasks",
        len(DEMO_GROUPS),
        message_count,
        item_count,
        len(DEMO_TASKS),
    )
    return item_count


def main(argv: Sequence[str] = ()) -> int:
    """命令行入口；返回进程退出码。

    Args:
        argv: 命令行参数，不含程序名。
    """
    parser = argparse.ArgumentParser(description="往空库里写入演示数据")
    parser.add_argument("--multi-qq", action="store_true", help="写成接了两个 QQ、另有一个已停用的")
    arguments = parser.parse_args(argv)
    settings = Settings()
    try:
        asyncio.run(seed(settings.database_url, settings.tz, is_multi_qq=arguments.multi_qq))
    except DemoDatabaseNotEmptyError:
        logger.error("refusing to seed: the database already has items; point DATABASE_URL at an empty database")
        return EXIT_NOT_EMPTY
    except DemoOwnerMissingError:
        logger.error("refusing to seed: no owner account found after migration")
        return EXIT_NOT_EMPTY
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    sys.exit(main(sys.argv[1:]))
