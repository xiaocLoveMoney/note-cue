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
MAX_REVERSE_SEARCH_COST = 10_000_000
"""``rfind`` 一类反向查找允许的「文本长度 × 要找的内容长度」。最坏情况要比较这么多次，而且在一次 C 调用里完成。"""
RENDER_TIMEOUT_SECONDS = 2.0
"""单次渲染的时长上限，由模板代码自己检查；一次 C 调用里的运算检查不到，靠下面的宽限到时强杀子进程。"""
RENDER_TIMEOUT_GRACE_SECONDS = 1.0
"""从启动子进程算起，超过渲染时长上限后再等多久就强杀；包含启动解释器的时间。"""
RENDER_PROCESSES = 2
"""自定义模板的渲染子进程全局同时最多几个；每个用户同时最多一个。"""
RENDER_QUEUE_TIMEOUT_SECONDS = 10.0
"""排队等渲染名额最多等多久。"""

WORKER_CPU_SECONDS = 4
"""渲染子进程的 CPU 时间上限（秒），略大于上面两个时限之和：主进程万一没来得及强杀，由内核结束它。"""
WORKER_MEMORY_BYTES = 256 * 1024 * 1024
"""渲染子进程的地址空间上限。"""
WORKER_OPEN_FILES = 32
WORKER_NICENESS = 10
"""渲染子进程降低调度优先级，单核机器上也不和主进程抢 CPU。"""
WORKER_CWD = "/"
WORKER_ENV_NAMES = ("PATH", "LANG", "LC_ALL")
"""子进程只继承这几个环境变量；主进程的密钥、数据库地址等都不传。"""
WORKER_OUTPUT_BYTES = 6 * MAX_RENDERED_LENGTH + 64 * 1024
"""子进程输出的字节数上限：JSON 里一个字符最多写成 6 个字节，另给错误说明等字段留余量。"""
WORKER_READ_CHUNK_BYTES = 64 * 1024
MAX_ERROR_LENGTH = 300
"""模板错误说明的长度上限：异常文字里可能带着整段变量内容。"""
