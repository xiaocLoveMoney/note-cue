"""手动新建事务与侧边面板的常量。"""

from note_cue.consts.item_consts import ItemCategory, Urgency

COMPOSE_PATH = "/items/new"
"""手动新建事务的页面与提交地址。"""
PANEL_PATH = "/panel"
"""侧边面板的地址。"""

COMPOSE_MAX_PER_HOUR = 60
"""每个用户每小时最多手动新建多少条。"""
DEFAULT_COMPOSE_CATEGORY = ItemCategory.OTHER
DEFAULT_COMPOSE_URGENCY = Urgency.BOARD_ONLY
"""自己写下的事默认不再放进每日摘要；开始前、截止前的提醒与紧急度无关，照常发。"""

MANUAL_CONFIDENCE = 1.0
"""手动新建的事务是用户自己写的，置信度取满。"""
MANUAL_FINGERPRINT = ""
"""手动新建的事务没有原文。空串不会等于任何消息的指纹，群消息因此不会按指纹归并进来。"""

MANUAL_SOURCE_FIELD = "来源"
"""推送与邮件里来源字段的标签，只在手动新建的事务上出现。"""
MANUAL_SOURCE_LABEL = "手动新建"
