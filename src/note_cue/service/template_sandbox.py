"""用户自定义邮件模板的受限 Jinja 环境。

在 Jinja 不可变沙箱之上限制资源，每一项都在分配之前估算，或在单步结果刚产生时检查，不等到渲染结束：

* 单个字符串不超过 ``MAX_RENDERED_LENGTH``，单个容器展开后不超过 ``MAX_TEMPLATE_ITEMS`` 个元素；
* 一次渲染累计产生的内容不超过 ``MAX_TOTAL_COST``；
* 每次运算、调用、过滤器、循环体都检查渲染时长。

``~``、切片、列表 / 字典字面量、``{% set %}`` 块和循环体不经过 Jinja 的沙箱回调，由自定义的代码生成器接入检查。

这些检查是第一道防线，也给出看得懂的报错；它们不可能列全，一次 C 调用中途也停不下来。真正的保证是用户模板只在
可以强杀的子进程里渲染（见 ``template_runner``）。
"""

import functools
import re
import time
from collections.abc import Callable, Iterable, Iterator, KeysView, Mapping, ValuesView
from collections.abc import Set as AbstractSet
from contextvars import ContextVar
from types import BuiltinMethodType, MethodType
from typing import Any, NamedTuple

from jinja2 import Template, TemplateError, nodes, pass_environment
from jinja2.compiler import CodeGenerator, Frame
from jinja2.filters import make_attrgetter
from jinja2.runtime import Context
from jinja2.sandbox import (
    ImmutableSandboxedEnvironment,
    SandboxedEscapeFormatter,
    SandboxedFormatter,
    safe_range,
)
from jinja2.utils import Namespace
from markupsafe import Markup, escape

from note_cue.consts.mail_template_consts import (
    FLOAT_TEXT_LENGTH,
    ITEM_COST,
    LIPSUM_WORD_LENGTH,
    MAX_ERROR_LENGTH,
    MAX_POWER_BITS,
    MAX_RENDERED_LENGTH,
    MAX_REVERSE_SEARCH_COST,
    MAX_SHARED_CHARS,
    MAX_SLOW_INPUT_LENGTH,
    MAX_TEMPLATE_ITEMS,
    MAX_TEMPLATE_NUMBER,
    MAX_TOTAL_COST,
    NODE_TEXT_COST,
    RENDER_TIMEOUT_SECONDS,
    URLIZE_LINK_OVERHEAD,
)

GROWING_OPERATORS = frozenset({"+", "*", "**", "%"})
FORBIDDEN_METHODS = frozenset({"encode", "to_bytes"})
"""``bytes`` 有自己的一套拼接与格式化，邮件模板用不到，不让它产生。"""
STR_FORMAT_METHODS = frozenset({"format", "format_map"})
STRUCTURAL_FILTERS = frozenset(
    {
        "attr", "batch", "count", "d", "default", "first", "items", "last", "length", "list", "map",
        "random", "reject", "rejectattr", "reverse", "select", "selectattr", "slice",
    }
)  # fmt: skip
"""只传递元素引用、不复制元素文本的过滤器。"""
CONSUMING_FILTERS = frozenset({"groupby", "join", "list", "max", "min", "slice", "sort", "unique"})
"""会把输入整个取出来的过滤器：输入是迭代器时先在上限内取成列表。"""
SLOW_FILTERS = frozenset({"pprint", "striptags", "title", "urlize", "wordwrap"})
SLOW_METHODS = frozenset({"rsplit", "split", "splitlines", "striptags", "unescape"})
"""逐段复制、或为每一小段新建对象的字符串方法。"""
CONTAINER_TYPES = (Mapping, list, tuple, AbstractSet, KeysView, ValuesView)
PRINTF_SPEC_PATTERN = re.compile(r"%(?P<key>\([^()]*\))?[-#0 +]*(?P<width>\*|[0-9]+)?(?:\.(?P<precision>\*|[0-9]+)?)?")
"""printf 风格的一个转换说明。各段字符互斥，不会回溯爆炸。"""
PRINTF_KEY_START = "%("
PRINTF_DYNAMIC = "*"
NUMBER_PATTERN = re.compile(r"[0-9]+")
DEFAULT_TAB_SIZE = 8
JOIN_METHOD = "join"
COMPARING_TESTS = frozenset(
    {
        "in", "==", "eq", "equalto", "!=", "ne", "<", "lt", "lessthan", "<=", "le",
        ">", "gt", "greaterthan", ">=", "ge",
    }
)  # fmt: skip
"""会逐个比较元素的测试（``is xxx``、``select('xxx')``），按参与比较的内容多少计费。"""
JINJA_CALL_ARGUMENTS = frozenset({"_loop_vars", "_block_vars"})


class MailTemplateError(Exception):
    """自定义模板无法编译或渲染。"""


class TemplateBudgetError(MailTemplateError):
    """模板渲染超出内容大小或时长上限。"""


class RenderBudget:
    """一次渲染的额度：截止时刻与剩余可产生的内容量。"""

    __slots__ = ("_deadline", "_remaining")

    def __init__(self, timeout_seconds: float) -> None:
        """
        Args:
            timeout_seconds: 从现在起最多渲染多久。
        """
        self._deadline = time.monotonic() + timeout_seconds
        self._remaining = MAX_TOTAL_COST

    def spend(self, cost: int) -> None:
        """记下产生了 ``cost`` 个字符的内容，并检查时长。

        Raises:
            TemplateBudgetError: 超时或累计内容过多。
        """
        self._remaining -= cost
        if self._remaining < 0:
            raise TemplateBudgetError("渲染过程中产生的内容过多")
        if time.monotonic() > self._deadline:
            raise TemplateBudgetError("渲染超时")


render_budget: ContextVar[RenderBudget | None] = ContextVar("mail_template_budget", default=None)
"""当前渲染的额度，由渲染入口设置。"""


class _Size(NamedTuple):
    nodes: int
    chars: int
    depth: int


def _spend(cost: int = ITEM_COST) -> None:
    budget = render_budget.get()
    if budget is not None:
        budget.spend(cost)


def _check_length(length: int, limit: int = MAX_RENDERED_LENGTH) -> None:
    if length > limit:
        raise TemplateBudgetError(f"内容过长，超过 {limit} 个字符")


def _check_items(count: int) -> None:
    if count > MAX_TEMPLATE_ITEMS:
        raise TemplateBudgetError(f"列表或字典过大，超过 {MAX_TEMPLATE_ITEMS} 个元素")


def _check_number(value: object) -> None:
    if isinstance(value, int) and not isinstance(value, bool) and abs(value) > MAX_TEMPLATE_NUMBER:
        raise TemplateBudgetError("数值过大")


def _check_bits(value: object) -> None:
    """整数的位数：大整数的除法与取余是平方复杂度，在一次 C 调用里完成。"""
    if isinstance(value, int) and value.bit_length() > MAX_POWER_BITS:
        raise TemplateBudgetError("数值过大")


def _children(value: Any) -> Iterable[object]:
    """容器的直接元素。"""
    if isinstance(value, Mapping):
        return (*value.keys(), *value.values())
    if isinstance(value, Namespace):
        # Namespace 转文本时会带上全部属性，而它的属性随时可改，所以每次都要展开看
        attributes: dict[str, object] = object.__getattribute__(value, "_Namespace__attrs")
        return (*attributes.keys(), *attributes.values())
    return value


def _measure(value: object, char_limit: int = MAX_RENDERED_LENGTH) -> _Size:
    """值展开（同一个对象被引用几次就算几次）后的元素数、文本长度与嵌套深度。

    展开后的大小才是转成文本、比较、序列化的真实开销：``[x, x]`` 套 30 层只占几 KB，展开却有十亿个元素。

    Raises:
        TemplateBudgetError: 元素数或文本长度超限；一超限就停止展开。
    """
    if isinstance(value, str):
        _check_length(len(value), char_limit)
        return _Size(1, len(value), 0)
    count = chars = deepest = 0
    pending: list[tuple[object, int]] = [(value, 0)]
    while pending:
        current, depth = pending.pop()
        count += 1
        chars += NODE_TEXT_COST
        deepest = max(deepest, depth)
        if isinstance(current, str):
            chars += len(current)
        elif isinstance(current, int):
            chars += current.bit_length() // 3
        elif isinstance(current, (Namespace, *CONTAINER_TYPES)):
            if not isinstance(current, Namespace):
                _check_items(count + len(pending) + len(current))
            pending.extend((child, depth + 1) for child in _children(current))
        _check_items(count + len(pending))
        _check_length(chars, char_limit)
    return _Size(count, chars, deepest)


def _settle(result: Any, char_limit: int = MAX_RENDERED_LENGTH) -> Any:
    """检查刚产生的结果并记入额度，原样返回。

    Raises:
        TemplateBudgetError: 结果过大或额度用完。
    """
    if isinstance(result, str):
        _check_length(len(result))
        _spend(ITEM_COST + len(result))
    elif isinstance(result, CONTAINER_TYPES):
        _measure(result, char_limit)
        _spend(ITEM_COST * (1 + len(result)))
    else:
        _check_bits(result)
    return result


def _materialize(value: Any) -> Any:
    """把迭代器在上限内取成列表；其他值原样返回。

    Raises:
        TemplateBudgetError: 元素过多。
    """
    if isinstance(value, str):
        _check_items(len(value))
    if not isinstance(value, Iterator):
        return value
    items: list[Any] = []
    for item in value:
        _spend()
        items.append(item)
        _check_items(len(items))
    return items


# ---- 各个会放大内容的操作：执行前估算结果长度。参数名与对应的过滤器 / 方法一致，以便按关键字传参 ----


def _check_printf(template: object, arguments: object) -> None:
    """``%`` 格式化：宽度、精度、同一个键重复引用都会放大结果。"""
    if not isinstance(template, str):
        return
    specs = widths = dynamic = 0
    for match in PRINTF_SPEC_PATTERN.finditer(template):
        if match["key"] is None and template.startswith(PRINTF_KEY_START, match.start()):
            raise TemplateBudgetError("格式串里的键名不能含括号")
        specs += 1
        for number in (match["width"], match["precision"]):
            if number == PRINTF_DYNAMIC:
                dynamic += 1
            elif number:
                widths += int(number)
    if isinstance(arguments, Mapping):
        values = tuple(arguments.values())
        text_length = specs * max(map(_printf_argument_length, values), default=0)
    else:
        values = arguments if isinstance(arguments, tuple) else (arguments,)
        text_length = sum(map(_printf_argument_length, values))
    if dynamic:
        widths += dynamic * max((abs(value) for value in values if isinstance(value, int)), default=0)
    _check_length(len(template) + widths + text_length)


def _printf_argument_length(value: object) -> int:
    return FLOAT_TEXT_LENGTH if isinstance(value, float) else _measure(value).chars


def _check_format(value: object, *args: Any, **kwargs: Any) -> None:
    _check_printf(str(value), kwargs or args)


def _check_join(value: Any, d: Any = "", attribute: Any = None) -> None:
    count = len(value) if hasattr(value, "__len__") else 0
    _check_length(_measure(value).chars + _measure(d).chars * count)


def _check_replace(s: Any, old: Any, new: Any, count: int | None = None) -> None:
    has_markup = any(isinstance(value, Markup) for value in (s, old, new))
    hits = str(s).count(str(old))
    if has_markup:
        # 自动转义时先转义原文再替换，转义后的文本里可能多出匹配
        hits = max(hits, str(escape(s)).count(str(old)))
    if count is not None and count >= 0:
        hits = min(hits, count)
    _check_length(_measure(s).chars + hits * _measure(new).chars)


def _check_indent(s: Any, width: int | str = 4, first: bool = False, blank: bool = False) -> None:
    text = str(s)
    _check_length(len(text) + (len(text.splitlines()) + 1) * _indent_length(width))


def _indent_length(indent: int | str | None) -> int:
    """缩进参数可以是空格数，也可以是用来缩进的文本。"""
    return len(indent) if isinstance(indent, str) else abs(indent or 0)


def _check_wordwrap(
    s: Any,
    width: int = 79,
    break_long_words: bool = True,
    wrapstring: str | None = None,
    break_on_hyphens: bool = True,
) -> None:
    _check_length(len(str(s)) * (1 + len(wrapstring or "\n")))


def _check_urlize(
    value: Any,
    trim_url_limit: int | None = None,
    nofollow: bool = False,
    target: str | None = None,
    rel: str | None = None,
    extra_schemes: Any = None,
) -> None:
    text = str(value)
    attributes = len(target or "") + len(rel or "") + URLIZE_LINK_OVERHEAD
    _check_length(3 * len(text) + len(text.split()) * attributes)


def _check_tojson(value: Any, indent: int | str | None = None) -> None:
    size = _measure(value)
    _check_length(size.chars + 2 * size.nodes * size.depth * _indent_length(indent))


def _check_pprint(value: Any) -> None:
    size = _measure(value)
    _check_length(size.chars + 2 * size.nodes * size.depth)


def _check_batch(value: Any, linecount: int, fill_with: Any = None) -> None:
    _check_items(linecount)


def _check_slice(value: Any, slices: int, fill_with: Any = None) -> None:
    _check_items(slices)


def _check_round(value: Any, precision: int = 0, method: str = "common") -> None:
    _check_power(10, precision)


FILTER_CHECKS: Mapping[str, Callable[..., None]] = {
    "batch": _check_batch,
    "format": _check_format,
    "indent": _check_indent,
    "join": _check_join,
    "pprint": _check_pprint,
    "replace": _check_replace,
    "round": _check_round,
    "slice": _check_slice,
    "tojson": _check_tojson,
    "urlize": _check_urlize,
    "wordwrap": _check_wordwrap,
}


def _check_expandtabs(text: str, tabsize: int = DEFAULT_TAB_SIZE) -> None:
    _check_length(len(text) + text.count("\t") * tabsize)


def _check_translate(text: str, table: Any) -> None:
    replacements = table.values() if isinstance(table, Mapping) else table
    longest = max((len(value) for value in replacements if isinstance(value, str)), default=1)
    _check_length(len(text) * max(longest, 1))


def _check_method_join(separator: str, iterable: Any) -> None:
    _check_join(iterable, separator)


def _check_reverse_search(text: str, sep: Any = None, *_args: Any, **_kwargs: Any) -> None:
    """从右往左查找没有线性算法兜底，最坏要比较「两段长度之积」次。"""
    if isinstance(sep, str) and len(text) * len(sep) > MAX_REVERSE_SEARCH_COST:
        raise TemplateBudgetError("查找的内容过长")


METHOD_CHECKS: Mapping[str, Callable[..., None]] = {
    "expandtabs": _check_expandtabs,
    "join": _check_method_join,
    "replace": _check_replace,
    "rfind": _check_reverse_search,
    "rindex": _check_reverse_search,
    "rpartition": _check_reverse_search,
    "rsplit": _check_reverse_search,
    "translate": _check_translate,
}


def _check_power(left: object, right: object) -> None:
    if isinstance(left, int) and isinstance(right, int) and left.bit_length() * right > MAX_POWER_BITS:
        raise TemplateBudgetError("数值过大")


def _check_add(left: Any, right: Any) -> None:
    if isinstance(left, str) and isinstance(right, str):
        _check_length(len(left) + len(right))
    elif isinstance(left, list | tuple) and isinstance(right, list | tuple):
        _check_items(len(left) + len(right))


def _check_multiply(left: Any, right: Any) -> None:
    sequence, times = (right, left) if isinstance(left, int) else (left, right)
    if not isinstance(times, int):
        return
    if isinstance(sequence, str):
        _check_length(len(sequence) * times)
    elif isinstance(sequence, list | tuple):
        _check_items(len(sequence) * times)


def _bounded_filter(name: str, function: Callable[..., Any]) -> Callable[..., Any]:
    """包装过滤器：执行前检查参数并估算结果大小，执行后把结果记入额度。"""
    injected = 1 if hasattr(function, "jinja_pass_arg") else 0
    char_limit = MAX_SHARED_CHARS if name in STRUCTURAL_FILTERS else MAX_RENDERED_LENGTH
    if name in SLOW_FILTERS:
        char_limit = MAX_SLOW_INPUT_LENGTH
    result_limit = max(char_limit, MAX_RENDERED_LENGTH)
    check = FILTER_CHECKS.get(name)

    @functools.wraps(function)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        _spend()
        head, values = args[:injected], list(args[injected:])
        if values and name in CONSUMING_FILTERS:
            values[0] = _materialize(values[0])
        for value in (*values, *kwargs.values()):
            _check_number(value)
            _measure(value, char_limit)
        if check is not None:
            check(*values, **kwargs)
        result = function(*head, *values, **kwargs)
        if not isinstance(result, str):
            # 把字符串拆成元素时，每一段都是新的文本
            _spend(sum(len(value) for value in values if isinstance(value, str)))
        return _settle(result, result_limit)

    return wrapper


def _bounded_test(name: str, function: Callable[..., bool]) -> Callable[..., bool]:
    """包装测试（``is xxx``）：每次调用计费并检查时长，操作数里的整数不能过大。"""
    is_comparing = name in COMPARING_TESTS

    @functools.wraps(function)
    def wrapper(*args: Any, **kwargs: Any) -> bool:
        values = (*args, *kwargs.values())
        for value in values:
            _check_bits(value)
        compared = sum(len(value) for value in values if isinstance(value, (str, *CONTAINER_TYPES)))
        _spend(ITEM_COST + (compared if is_comparing else 0))
        return function(*args, **kwargs)

    return wrapper


@pass_environment
def _bounded_sum(
    environment: "BoundedSandboxedEnvironment", iterable: Any, attribute: Any = None, start: Any = 0
) -> Any:
    """``sum`` 过滤器：逐步相加，每一步都检查大小（列表也能相加）。"""
    get_value = make_attrgetter(environment, attribute)
    total = start
    for item in iterable:
        total = environment.checked_binop("+", total, get_value(item))
    return total


def _bounded_range(*args: int) -> Iterator[int]:
    """沙箱的 ``range``（元素个数有上限）再加上逐个检查渲染时长。"""
    for value in safe_range(*args):
        _spend(0)
        yield value


def _bounded_lipsum(function: Callable[..., str]) -> Callable[..., str]:
    @functools.wraps(function)
    def wrapper(n: int = 5, html: bool = True, min: int = 20, max: int = 100) -> str:
        _check_length(n * (min + max) * LIPSUM_WORD_LENGTH)
        return function(n=n, html=html, min=min, max=max)

    return wrapper


class _BoundedFormatter(SandboxedFormatter):
    """``str.format``：格式说明里的宽度（含 ``{:{width}}`` 动态宽度）有上限。"""

    def convert_field(self, value: Any, conversion: Any) -> Any:
        _measure(value)
        return super().convert_field(value, conversion)

    def format_field(self, value: Any, format_spec: str) -> str:
        _measure(value)
        _check_length(sum(int(number) for number in NUMBER_PATTERN.findall(format_spec)))
        return _settle(super().format_field(value, format_spec))


class _BoundedEscapeFormatter(_BoundedFormatter, SandboxedEscapeFormatter):
    """``Markup.format``：在上面的限制之外转义参数。"""


class _BoundedCodeGenerator(CodeGenerator):
    """把不经过沙箱回调的操作（输出、``~``、切片、容器字面量、循环体）接到环境的检查方法上。"""

    def blockvisit(self, nodes: Iterable[nodes.Node], frame: Frame) -> None:
        """每个代码块（循环体、宏、分支）开头检查一次时长与额度。"""
        self.writeline("environment.enter_block()")
        super().blockvisit(nodes, frame)

    def visit_Concat(self, node: nodes.Concat, frame: Frame) -> None:
        """``a ~ b``：拼接前先算总长。"""
        if frame.eval_ctx.volatile:
            function = "(markup_join if context.eval_ctx.volatile else str_join)"
        else:
            function = "markup_join" if frame.eval_ctx.autoescape else "str_join"
        self.write(f"environment.checked_join({function}, (")
        for part in node.nodes:
            self.visit(part, frame)
            self.write(", ")
        self.write("))")

    def visit_Getitem(self, node: nodes.Getitem, frame: Frame) -> None:
        """切片会复制内容，而 Jinja 生成的代码直接取切片，不经过环境。"""
        if not isinstance(node.arg, nodes.Slice):
            super().visit_Getitem(node, frame)
            return
        self.write("environment.checked_result(")
        super().visit_Getitem(node, frame)
        self.write(")")

    def visit_List(self, node: nodes.List, frame: Frame) -> None:
        """列表字面量。"""
        self.write("environment.checked_result(")
        super().visit_List(node, frame)
        self.write(")")

    def visit_Dict(self, node: nodes.Dict, frame: Frame) -> None:
        """字典字面量。"""
        self.write("environment.checked_result(")
        super().visit_Dict(node, frame)
        self.write(")")

    def visit_Tuple(self, node: nodes.Tuple, frame: Frame) -> None:
        """元组字面量；赋值目标（``for a, b in``）不是取值，保持原样。"""
        if node.ctx != "load":
            super().visit_Tuple(node, frame)
            return
        self.write("environment.checked_result(")
        super().visit_Tuple(node, frame)
        self.write(")")

    def _output_child_pre(self, node: nodes.Expr, frame: Frame, finalize: Any) -> None:
        """``{{ x }}`` 转成文本前先算大小：嵌套容器展开后可能比本身大得多。"""
        if frame.eval_ctx.volatile:
            function = "(escape if context.eval_ctx.autoescape else str)"
        else:
            function = "escape" if frame.eval_ctx.autoescape else "str"
        self.write(f"environment.checked_text({function}, ")

    def _output_child_post(self, node: nodes.Expr, frame: Frame, finalize: Any) -> None:
        self.write(")")


class BoundedSandboxedEnvironment(ImmutableSandboxedEnvironment):
    """在不可变沙箱之上限制内容大小与渲染时长，见模块说明。"""

    intercepted_binops = GROWING_OPERATORS
    code_generator_class = _BoundedCodeGenerator

    def __init__(self) -> None:
        super().__init__(autoescape=True)
        self.globals["range"] = _bounded_range
        self.globals["lipsum"] = _bounded_lipsum(self.globals["lipsum"])
        self.filters = {
            name: _bounded_filter(name, function) for name, function in {**self.filters, "sum": _bounded_sum}.items()
        }
        self.tests = {name: _bounded_test(name, function) for name, function in self.tests.items()}

    def _generate(self, source: nodes.Template, *args: Any, **kwargs: Any) -> str:
        """``f(*values)`` 改成 ``f(*(values | list))``，让展开的参数个数也受限。"""
        for node in source.find_all((nodes.Call, nodes.Filter, nodes.Test)):
            if node.dyn_args is not None:
                node.dyn_args = nodes.Filter(
                    node.dyn_args, "list", [], [], None, None, lineno=node.lineno, environment=self
                )
        return super()._generate(source, *args, **kwargs)

    # ---- 由生成的模板代码调用 ----

    def enter_block(self) -> None:
        """进入一个代码块：检查时长与额度。

        Raises:
            TemplateBudgetError: 超时或额度用完。
        """
        _spend()

    def checked_result(self, value: Any) -> Any:
        """检查刚产生的切片或容器，原样返回。

        Raises:
            TemplateBudgetError: 过大。
        """
        return _settle(value)

    def checked_text(self, convert: Callable[[Any], str], value: Any) -> str:
        """把要输出的值转成文本。

        Raises:
            TemplateBudgetError: 展开后过大。
        """
        _measure(value)
        return _settle(convert(value))

    def checked_join(self, join: Callable[[Any], str], parts: tuple[Any, ...]) -> str:
        """``a ~ b ~ c``。

        Raises:
            TemplateBudgetError: 拼接后过长。
        """
        _check_length(sum(_measure(part).chars for part in parts))
        return _settle(join(parts))

    def concat(self, parts: Iterable[str]) -> str:
        """合并 ``{% set %}`` 块、宏、``{% block %}`` 捕获的输出。

        Raises:
            TemplateBudgetError: 合并后过长。
        """
        pieces: list[str] = []
        length = 0
        for piece in parts:
            length += len(piece)
            _check_length(length)
            pieces.append(piece)
        return _settle("".join(pieces))

    # ---- 沙箱回调 ----

    def call_binop(self, context: Context, operator: str, left: Any, right: Any) -> Any:
        """``+`` ``*`` ``**`` ``%`` 先检查操作数，避免一个表达式就分配几百 MB。

        Raises:
            TemplateBudgetError: 操作数或结果过大。
        """
        return self.checked_binop(operator, left, right)

    def checked_binop(self, operator: str, left: Any, right: Any) -> Any:
        """执行一次受限的二元运算。

        Raises:
            TemplateBudgetError: 操作数或结果过大。
        """
        _spend()
        if operator == "+":
            _check_add(left, right)
        else:
            _check_number(left)
            _check_number(right)
        if operator == "*":
            _check_multiply(left, right)
        elif operator == "**":
            _check_power(left, right)
        elif operator == "%":
            _check_printf(left, right)
        return _settle(self.binop_table[operator](left, right))

    def is_safe_attribute(self, obj: Any, attr: str, value: Any) -> bool:
        """在沙箱规则之外禁止产生 ``bytes`` 的方法。"""
        return attr not in FORBIDDEN_METHODS and super().is_safe_attribute(obj, attr, value)

    def wrap_str_format(self, value: Any) -> Callable[..., str] | None:
        """``str.format`` / ``str.format_map`` 换成受限的实现；其他值返回 None。"""
        if not isinstance(value, MethodType | BuiltinMethodType) or value.__name__ not in STR_FORMAT_METHODS:
            return None
        template = value.__self__
        if not isinstance(template, str):
            return None
        formatter = (
            _BoundedEscapeFormatter(self, escape=template.escape)
            if isinstance(template, Markup)
            else _BoundedFormatter(self)
        )

        def format_text(*args: Any, **kwargs: Any) -> str:
            return type(template)(formatter.vformat(template, args, kwargs))

        def format_map(mapping: Mapping[str, Any], /) -> str:
            return type(template)(formatter.vformat(template, (), mapping))

        return format_map if value.__name__ == "format_map" else format_text

    def call(__self, __context: Context, __obj: Any, *args: Any, **kwargs: Any) -> Any:
        """调用方法、宏与全局函数：整数参数有上限，会放大文本的字符串方法先估算结果。

        Raises:
            TemplateBudgetError: 参数或结果过大，或渲染超时。
        """
        _spend()
        for value in (*args, *kwargs.values()):
            _check_number(value)
        owner = getattr(__obj, "__self__", None)
        if not isinstance(owner, str):
            return _settle(super().call(__context, __obj, *args, **kwargs))
        name = __obj.__name__
        if name == JOIN_METHOD:
            args = tuple(_materialize(value) for value in args)
        # 循环或块里的调用会带上 Jinja 自己的内部参数，Context.call 会取走它们，不属于字符串方法
        options = {key: value for key, value in kwargs.items() if key not in JINJA_CALL_ARGUMENTS}
        for value in (*args, *options.values()):
            _measure(value)
        if name in SLOW_METHODS:
            _check_length(len(owner), MAX_SLOW_INPUT_LENGTH)
        check = METHOD_CHECKS.get(name)
        if check is not None:
            check(owner, *args, **options)
        result = super().call(__context, __obj, *args, **kwargs)
        if not isinstance(result, str):
            _spend(len(owner))
        return _settle(result)


_environment = BoundedSandboxedEnvironment()


@functools.lru_cache(maxsize=1)
def _compile(source: str) -> Template:
    # 主进程里只渲染内置的默认模板，缓存一份就够；子进程渲染一次就退出
    return _environment.from_string(source)


def _render_bounded(source: str, context: Mapping[str, Any], budget: RenderBudget) -> str:
    parts: list[str] = []
    length = 0
    for chunk in _compile(source).generate(**context):
        length += len(chunk)
        if length > MAX_RENDERED_LENGTH:
            raise TemplateBudgetError(f"渲染结果过长，超过 {MAX_RENDERED_LENGTH} 个字符")
        budget.spend(ITEM_COST)
        parts.append(chunk)
    return "".join(parts)


def _shorten(message: str) -> str:
    """异常文字里可能带着整段变量内容，只留开头，避免撑大页面和日志。"""
    return message if len(message) <= MAX_ERROR_LENGTH else f"{message[:MAX_ERROR_LENGTH]}…"


def render_template(source: str, context: Mapping[str, Any]) -> str:
    """在沙箱中同步渲染模板，输出长度与时长有上限。

    在主进程里只能用来渲染内置的默认模板；用户写的模板走 ``template_runner.TemplateRunner``。

    Raises:
        MailTemplateError: 语法错误、访问了不允许的属性、渲染时出错、超出长度或时长上限。
    """
    budget = RenderBudget(RENDER_TIMEOUT_SECONDS)
    token = render_budget.set(budget)
    try:
        return _render_bounded(source, context, budget)
    except MailTemplateError:
        raise
    except TemplateError as exc:
        line = getattr(exc, "lineno", None)
        where = f"第 {line} 行：" if line else ""
        raise MailTemplateError(_shorten(f"{where}{exc.message or type(exc).__name__}")) from exc
    except Exception as exc:
        # 用户写的模板在渲染时可以抛出任意异常（除零、类型错误、递归过深……），
        # 统一转成模板错误，调用方才能退回默认模板而不是把整次推送弄丢
        raise MailTemplateError(_shorten(f"{type(exc).__name__}: {exc}")) from exc
    finally:
        render_budget.reset(token)
