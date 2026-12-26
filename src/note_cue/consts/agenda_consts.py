"""看板上时间分组与相对时间文案相关的常量。"""

from note_cue.consts.web_consts import AgendaBucket

BUCKET_ORDER: tuple[AgendaBucket, ...] = (
    AgendaBucket.RESURFACED,
    AgendaBucket.OVERDUE,
    AgendaBucket.TODAY,
    AgendaBucket.TOMORROW,
    AgendaBucket.THIS_WEEK,
    AgendaBucket.LATER,
    AgendaBucket.UNDATED,
)
"""分组在页面上的展示顺序。"""

WEEKDAY_TEXTS = ("一", "二", "三", "四", "五", "六", "日")
"""周一到周日的单字名，下标与 ``date.weekday()`` 一致。"""
SUNDAY_WEEKDAY = 6
MINUTES_PER_HOUR = 60
HOURS_PER_DAY = 24
YEAR_OMIT_DAYS = 180
"""与今天相距不到这些天的日期不写年份（12 月看 1 月的考试不需要写「2027 年」）。"""

TIME_FORMAT = "{hour:02d}:{minute:02d}"
DATE_FORMAT = "{month}月{day}日"
SECTION_DATE_FORMAT = "{date} {weekday}"
"""分组标题与日概要条里的日期，如「12月24日 周四」。"""
DATE_WITH_YEAR_FORMAT = "{year}年{month}月{day}日"
MONTH_TITLE_FORMAT = "{year}年{month}月"
MONTH_PARAM_FORMAT = "{year:04d}-{month:02d}"
"""右栏月历翻月用的 ``month`` 查询参数写法。"""
MONTHS_PER_YEAR = 12
TODAY_TEXT = "今天"
TOMORROW_TEXT = "明天"
DEADLINE_PREFIX = "截止 "
UNDATED_TIME_TEXT = "无明确时间"
UNDATED_RELATIVE_TEXT = "未定"
OVERDUE_DAYS_TEXT = "逾期 {days} 天"
OVERDUE_HOURS_TEXT = "逾期 {hours} 小时"
OVERDUE_MINUTES_TEXT = "逾期 {minutes} 分钟"
OVERDUE_JUST_NOW_TEXT = "刚刚逾期"
PASSED_DAYS_TEXT = "已过 {days} 天"
PASSED_TODAY_TEXT = "已开始"
REMAINING_DAYS_TEXT = "还有 {days} 天"
COUNTDOWN_DAYS_TEXT = "{days} 天"
COUNTDOWN_DAYS_HOURS_TEXT = "{days} 天 {hours} 小时"
COUNTDOWN_HOURS_MINUTES_TEXT = "{hours} 小时 {minutes} 分"
COUNTDOWN_HOURS_TEXT = "{hours} 小时"
"""整点时省略「0 分」。"""
COUNTDOWN_MINUTES_TEXT = "{minutes} 分钟"
COUNTDOWN_NOW_TEXT = "现在"
COUNTDOWN_SUFFIX = "后"
GROUP_LABEL_FALLBACK = "群 {masked}"
"""没有备注也没有群名时，只显示群号尾号。"""
