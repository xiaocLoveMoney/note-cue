"""事务列表批量处理（仿 Gmail 勾选 + 操作栏）相关常量。"""

from enum import StrEnum

from note_cue.consts.item_consts import FeedbackVerdict
from note_cue.consts.web_consts import MAX_AGENDA_ITEMS, MAX_OVERDUE_ITEMS


class FeedbackSource(StrEnum):
    """一条反馈是怎么产生的。few-shot 只取单条人工反馈：批量操作是「清理」而不是「示范」，
    几百条同样的忽略灌进 few-shot 会把模型推向一律判无关，还会挤掉真正有信息量的人工纠正。"""

    SINGLE = "single"
    """在详情页或列表行上逐条点的确认 / 忽略 / 纠正。"""
    BULK = "bulk"
    """批量操作产生的。"""


class BulkAction(StrEnum):
    """批量操作的种类（表单字段 ``action``）。确认、忽略建批次、可撤销；其余只改标记，不建批次。"""

    RELEVANT = "relevant"
    IRRELEVANT = "irrelevant"
    READ = "read"
    UNREAD = "unread"
    STAR = "star"
    UNSTAR = "unstar"
    SNOOZE = "snooze"
    """延后；另带 ``preset``（与 ``until``），``preset=none`` 是取消延后。"""


class SelectMode(StrEnum):
    """列表页地址里的 ``select`` 参数：没有 JS 时由服务端按它渲染勾选状态。"""

    ALL = "all"
    """勾选本页全部。"""
    NONE = "none"
    """全不选。"""
    PENDING = "pending"
    """只选待确认。"""
    CONFIRMED = "confirmed"
    """只选已确认（含已过期但人工确认过相关的）。"""
    READ = "read"
    """只选已读。"""
    UNREAD = "unread"
    """只选未读。"""
    STARRED = "starred"
    """只选已加星标。"""
    MATCHING = "matching"
    """选择全部符合当前筛选的事务（不止本页）；提交的是筛选条件，服务端重新计算集合。"""


class BulkNotice(StrEnum):
    """不建批次的批量操作或没有脚本时的单条操作做完之后，以及批量操作没有执行时的提示（经查询参数传递，取值走白名单）。"""

    EMPTY = "empty"
    """没有勾选任何事务就提交了。"""
    TOO_MANY = "too_many"
    """逐条勾选的事务超过单次上限（正常页面勾不出这么多，多半是伪造的表单）。"""
    UNDO_EXPIRED = "undo_expired"
    """撤销时批次已过期或已撤销过（批次不存在或是别人的一律 404）。"""
    MARKED_READ = "marked_read"
    MARKED_UNREAD = "marked_unread"
    STARRED = "starred"
    UNSTARRED = "unstarred"
    SNOOZED = "snoozed"
    UNSNOOZED = "unsnoozed"
    DISMISSED = "dismissed"
    """移出了「延后到点」。"""
    CONFIRMED = "confirmed"
    IGNORED = "ignored"
    CORRECTED = "corrected"
    """保存了纠正的字段。"""
    NOT_SNOOZABLE = "not_snoozable"
    """要延后的事务都已忽略或过期，一条也没有延后。"""


MAX_BULK_ITEMS = MAX_AGENDA_ITEMS + MAX_OVERDUE_ITEMS
"""单次批量操作最多处理的事务数，等于「今天」页一次最多列出的条数，保证任何一页全选都能一次提交。

「选择全部符合条件的」超过这个数时按页面同样的先后顺序只处理前这么多条，提示还剩多少条、可再次提交继续：
选择分批而不是拒绝，是因为 QQ 刚登录时正是成百上千条待确认涌进来的场景，拒绝等于让用户退回逐页处理；
每一批各自成为一个可撤销的批次，事务仍在一次数据库事务里完成。"""
BULK_MAX_PER_HOUR = 600
"""每个用户每小时最多提交多少次批量操作，撤销也算一次。每次最多改 ``MAX_BULK_ITEMS`` 条，手动整理远到不了这个数。"""
BULK_UNDO_WINDOW_SECONDS = 10 * 60
"""批量操作完成后可以撤销的时长。超过后批次记录在下一次批量操作时清理掉。"""
BULK_BATCH_PARAM = "bulk"
"""批量操作完成后跳回列表页时带的批次 id 参数，页面据此显示「已忽略 N 条 · 撤销」。"""
BULK_NOTICE_PARAM = "bulk_notice"
"""跳回列表页带的提示参数（``BulkNotice``）。"""
SELECT_PARAM = "select"
"""列表页地址里的勾选模式参数（``SelectMode``）。"""
MAX_SELECT_PARAM_LENGTH = 16
"""``select`` 与 ``bulk_notice`` 参数的粗上限，超长按缺省处理。"""
BULK_FORM_ID = "bulk-form"
"""批量表单的 id；行内复选框用 ``form=`` 属性挂到它上面（行内已有反馈表单，不能嵌套）。"""
BULK_VERDICTS: dict[BulkAction, FeedbackVerdict] = {
    BulkAction.RELEVANT: FeedbackVerdict.RELEVANT,
    BulkAction.IRRELEVANT: FeedbackVerdict.IRRELEVANT,
}
"""走批次与撤销的批量操作对应的反馈。纠正要逐条填字段，不支持批量。"""
BULK_STATE_NOTICES: dict[BulkAction, BulkNotice] = {
    BulkAction.READ: BulkNotice.MARKED_READ,
    BulkAction.UNREAD: BulkNotice.MARKED_UNREAD,
    BulkAction.STAR: BulkNotice.STARRED,
    BulkAction.UNSTAR: BulkNotice.UNSTARRED,
    BulkAction.SNOOZE: BulkNotice.SNOOZED,
}
"""不建批次的批量操作做完后的提示；取消延后另用 ``UNSNOOZED``。"""
VERDICT_NOTICES: dict[FeedbackVerdict, BulkNotice] = {
    FeedbackVerdict.RELEVANT: BulkNotice.CONFIRMED,
    FeedbackVerdict.IRRELEVANT: BulkNotice.IGNORED,
    FeedbackVerdict.CORRECTED: BulkNotice.CORRECTED,
}
"""单条反馈做完后的提示。"""
BULK_STATE_CHUNK_SIZE = 500
"""按筛选条件改标记时每条 UPDATE 带多少个 id，不超出两种库的绑定参数上限。"""
