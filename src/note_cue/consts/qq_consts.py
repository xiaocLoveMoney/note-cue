"""QQ 档案与接入位置的常量（一个账号最多接三个 QQ）。规范见 ``docs/design/multi-user/CONTRACT-P2-multi-qq.md``。

两套编号不能混用：**位置**（``ordinal``，地址参数 ``slot``）释放后会再用，只用在 QQ 接入页；
**档案编号**（``seq``，地址参数 ``qq``）不复用，用在看板筛选、来源标注与导出。
"""

QQ_PARAM = "qq"
"""看板按 QQ 筛选的地址参数，值是 ``user_qq.seq``，可重复。"""
SLOT_PARAM = "slot"
"""QQ 接入页指定位置的地址参数，值是 ``qq_slot.ordinal``。"""

MIN_QQ_SEQ = 1
MAX_QQ_SEQ = 9999
"""地址里允许的最大档案编号；一个账号换号再多也到不了，只用来挡住异常输入。"""
MAX_QQ_FILTER_VALUES = 20
"""一次筛选最多勾选几个 QQ（含已停用的历史 QQ），去重之前计数。"""
MAX_QQ_LABEL_LENGTH = 32
"""备注名的长度上限。"""
QQ_DEFAULT_NAME = "QQ {seq}"
"""没写备注名时的显示名。"""
