"""用户自定义邮件模板的渲染资源上限。模板由看板用户编辑，按不可信输入处理。"""

MAX_RENDERED_LENGTH = 2_000_000
"""渲染结果、以及渲染过程中任何一个字符串的字符数上限。默认模板下几十条事务的汇总邮件也只有几百 KB。"""
MAX_TEMPLATE_NUMBER = MAX_RENDERED_LENGTH
"""模板里作为重复次数、宽度传入的整数上限，超过就不可能产出合法长度的结果。"""
MAX_TEMPLATE_ITEMS = 200_000
"""一个列表 / 字典连同嵌套内容展开后的元素数上限。"""
MAX_TOTAL_COST = 10 * MAX_RENDERED_LENGTH
"""一次渲染累计产生的内容上限（字符数，列表元素按 ``ITEM_COST`` 折算），防止用许多合法大小的中间结果占满内存。"""
MAX_SHARED_CHARS = MAX_TOTAL_COST
"""只传递引用、不复制文本的操作（如 ``|length``、``|first``）允许的文本总长。"""
ITEM_COST = 16
"""一个列表元素、一次循环折算的字符数。"""
NODE_TEXT_COST = 4
"""容器转成文本时，每个元素的引号与分隔符约占的字符数。"""
FLOAT_TEXT_LENGTH = 330
"""``%f`` 输出一个浮点数最多约占的字符数（1e308 有 309 位整数）。"""
MAX_SLOW_INPUT_LENGTH = 200_000
"""交给耗时较长的过滤器（``striptags``、``urlize``、``wordwrap`` 等）的文本长度上限。"""
MAX_POWER_BITS = 65_536
"""整数乘方结果的二进制位数上限。大整数乘方在一次 C 调用里完成，中途停不下来。"""
URLIZE_LINK_OVERHEAD = 80
"""``urlize`` 给每个链接加的固定标签文字约占的字符数。"""
LIPSUM_WORD_LENGTH = 16
"""``lipsum`` 一个单词连同标点最多约占的字符数。"""
RENDER_TIMEOUT_SECONDS = 2.0
"""单次渲染的时长上限。"""
RENDER_TIMEOUT_GRACE_SECONDS = 1.0
"""线程内的超时检查是协作式的，等待线程结果时多给这么久再放弃。"""
RENDER_WORKERS = 2
MAX_ERROR_LENGTH = 300
"""模板错误说明的长度上限：异常文字里可能带着整段变量内容。"""
