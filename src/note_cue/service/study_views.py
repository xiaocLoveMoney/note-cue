"""作业监督页的展示数据；由 ``StudyPageService`` 算出，模板直接使用。"""

from dataclasses import dataclass

from note_cue.consts.study_consts import (
    StudyAccountState,
    StudyEdition,
    StudyPlatform,
    StudyTaskFilter,
    StudyTaskState,
    StudyView,
)
from note_cue.consts.web_consts import AgendaBucket, TimeTone


@dataclass(frozen=True, slots=True)
class StudyAccountView:
    """平台账号的展示数据，不含密码与会话。"""

    state: StudyAccountState
    masked_account: str = ""
    """脱敏后的账号；扫码绑定的为空串。"""
    has_password: bool = False
    """保存了密码，会话失效时能自动重新登录。"""
    last_success_at: int | None = None
    next_sync_at: int | None = None
    is_partial: bool = False
    """状态正常，但已经好一阵没有读全，可能有课程没读到。"""
    is_running: bool = False
    """此刻正在同步。"""

    @property
    def is_bound(self) -> bool:
        """是否绑定过。"""
        return self.state != StudyAccountState.UNBOUND


@dataclass(frozen=True, slots=True)
class StudyTaskView:
    """一份作业的展示数据。"""

    id: int
    course_key: str
    course_name: str
    unit_name: str
    title: str
    state: StudyTaskState
    edition: StudyEdition
    deadline_at: int | None
    deadline_text: str
    """如「今天 22:00」「1月9日 23:59」「未设截止时间」。"""
    relative_text: str
    """如「逾期 2 天」「还有 6 小时」；已交或没有截止时间时为空串。"""
    tone: TimeTone
    is_overdue: bool
    is_due_soon: bool
    """24 小时内截止且还没交。"""
    done_count: int | None
    total_count: int | None
    url: str
    item_id: int | None
    """对应的事务；没有生成事务时为 None。"""


@dataclass(frozen=True, slots=True)
class StudyTaskSection:
    """时间列表里的一组；``bucket`` 为 None 表示不按时间分组（已交）。"""

    bucket: AgendaBucket | None
    tasks: tuple[StudyTaskView, ...]


@dataclass(frozen=True, slots=True)
class StudyCourseView:
    """一门课：课程卡片与单元进度共用。计数与筛选无关，``tasks`` 按当前筛选。"""

    course_key: str
    name: str
    edition: StudyEdition
    done: int
    total: int
    """U校园新版是必修小任务数，其余是作业份数。"""
    has_overdue: bool
    tasks: tuple[StudyTaskView, ...]


@dataclass(frozen=True, slots=True)
class StudyStats:
    """页面顶部的数字，不受筛选影响。"""

    open: int
    due_soon: int
    overdue: int
    submitted_this_week: int


@dataclass(frozen=True, slots=True)
class StudyPage:
    """监督页的全部数据。"""

    platform: StudyPlatform
    account: StudyAccountView
    stats: StudyStats
    status: StudyTaskFilter
    view: StudyView
    course_key: str | None
    """只看哪门课；None 表示全部。"""
    course_options: tuple[tuple[str, str], ...]
    """（course_key, 课程名），下拉框用。"""
    sections: tuple[StudyTaskSection, ...]
    courses: tuple[StudyCourseView, ...]
