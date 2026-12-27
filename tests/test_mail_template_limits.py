"""邮件模板沙箱的资源上限：中间结果在产生之前或刚产生时就被拦下；正常写法的结果与 Jinja 沙箱一致。"""

import time
import tracemalloc
from zoneinfo import ZoneInfo

import pytest
from jinja2.sandbox import ImmutableSandboxedEnvironment

from note_cue.consts.mail_template_consts import MAX_ERROR_LENGTH, MAX_RENDERED_LENGTH, RENDER_TIMEOUT_SECONDS
from note_cue.service.mail_template_service import (
    MailTemplateError,
    MailTemplateService,
    render_template,
    sample_context,
)
from note_cue.service.template_sandbox import TemplateBudgetError

TZ = ZoneInfo("Asia/Shanghai")
USER_ID = 1
MAX_PEAK_BYTES = 40_000_000
"""攻击模板渲染时的内存峰值上限；没有拦截时，下面多数模板会用掉几百 MB 甚至更多。"""
TIMEOUT_SLACK_SECONDS = 3.0
"""``tracemalloc`` 会让渲染慢好几倍，机器慢时更明显；渲染时长的硬保证在 ``test_mail_template_isolation.py`` 里测。"""
DOUBLING = 40
"""翻倍次数：没有拦截时远远超出内存。"""


def _doubling(expression: str, start: str = "'a' * 1000", prefix: str = "") -> str:
    """把 ``ns.s`` 反复换成 ``expression`` 的模板。"""
    return (
        f"{prefix}{{% set ns = namespace(s={start}) %}}{{% for i in range({DOUBLING}) %}}"
        f"{{% set ns.s = {expression} %}}{{% endfor %}}{{{{ ns.s | length }}}}"
    )


BIG = "{% set b = 'a' * 1000000 %}"
GROWING_TEMPLATES = {
    "concat": _doubling("ns.s ~ ns.s"),
    "plus": _doubling("ns.s + ns.s"),
    "multiply": _doubling("ns.s * 2"),
    "join_filter": _doubling("[ns.s, ns.s] | join"),
    "join_method": _doubling("''.join([ns.s, ns.s])"),
    "join_generator": BIG + "{{ (range(100000) | join(b)) | length }}",
    "join_shared_items": BIG + "{{ ([b] * 100000) | join | length }}",
    "replace_filter": _doubling("ns.s | replace('a', 'aa')"),
    "replace_method": _doubling("ns.s.replace('a', 'aa')"),
    "replace_escaped": "{{ ('<' * 100000) | replace('&' | safe, 'b' * 100000) | length }}",
    "format_filter": _doubling("'%s%s' | format(ns.s, ns.s)"),
    "format_named": BIG + "{{ ('%(a)s' * 100000) | format(a=b) | length }}",
    "format_operator": _doubling("'%s%s' % (ns.s, ns.s)"),
    "format_from_list": "{{ ['%999999999d'] | first | format(1) }}{{ ['%999999999d'] | format(1) }}",
    "str_format": "{{ '{:>999999999}'.format('') }}",
    "str_format_dynamic": "{{ '{:>{w}}'.format('', w=999999999) }}",
    "str_format_repeat": BIG + "{{ ('{0}' * 100000).format(b) | length }}",
    "str_format_subscript": "{{ '{:>999999999}'['format']('') }}",
    "width_named": "{{ '%(a)999999999d' | format(a=1) }}",
    "precision": "{{ '%.999999999f' | format(1.0) }}",
    "width_star": "{{ ('%*d' * 1000) | format(*([1900000] * 2000)) }}",
    "width_repeated": "{{ ('%1500000d' * 1000) | format(*range(1000)) }}",
    "bytes": "{{ '%999999999d'.encode() % 1 }}",
    "int_bytes": "{{ (1).to_bytes(2000000) * 1000 }}",
    "center": "{{ '' | center(999999999) }}",
    "ljust": "{{ 'a'.ljust(999999999) }}",
    "ljust_many": "{% set x %}{% for i in range(100000) %}{{ 'a'.ljust(1900000) }}{% endfor %}{% endset %}",
    "expandtabs": "{{ ('\\t' * 100000).expandtabs(1000000) }}",
    "translate": BIG + "{{ ('a' * 100000).translate({97: b}) }}",
    "indent": "{{ ('\\n' * 100000) | indent(1000000, blank=true) }}",
    "indent_text": BIG + "{{ ('\\n' * 100000) | indent(b, blank=true) }}",
    "wordwrap": BIG + "{{ ('a ' * 10000) | wordwrap(1, wrapstring=b) }}",
    "urlize": BIG + "{{ ('www.a.cn ' * 10000) | urlize(target=b) }}",
    "tojson": "{{ [[1] * 100000] | tojson(indent=1000000) }}",
    "tojson_text": BIG + "{{ [[1] * 100000] | tojson(indent=b) }}",
    "lipsum": "{{ lipsum(1000000) }}",
    "batch": "{% for i in range(1000) %}{% set x = [1] | batch(1900000, 0) | list %}{% endfor %}",
    "slice": "{{ [1] | slice(1900000) | list | length }}",
    "sum_lists": "{{ ([[1] * 100000] * 100000) | sum(start=[]) | length }}",
    "reverse_find": "{{ ('a' * 1900000).rfind('ab' + 'a' * 950000) }}",
    "reverse_index": "{{ ('a' * 1900000).rindex('ab' + 'a' * 950000) }}",
    "reverse_partition": "{{ ('a' * 1900000).rpartition('ab' + 'a' * 950000) }}",
    "reverse_split": "{{ ('a' * 199000).rsplit('ab' + 'a' * 100000) }}",
    "reverse_split_named": "{{ ('a' * 199000).rsplit(sep='ab' + 'a' * 100000) }}",
    "huge_integer": "{% set a = ('f' * 1900000) | int(0, 16) %}{% set b = ('f' * 950000) | int(0, 16) %}{{ a % b }}",
    "huge_integer_test": "{{ (('f' * 1900000) | int(0, 16)) is divisibleby(('f' * 950000) | int(0, 16)) }}",
    "select_in": "{% set l = range(99999) | list %}{{ ([-1] * 99999) | select('in', l) | first }}",
    "reject_equal": BIG + "{{ ([b] * 20) | map('upper') | reject('==', b | upper) | first }}",
    "power": "{{ (1999999 ** 1999999) % 7 }}",
    "capture": (
        f"{{% set ns = namespace(s='a' * 1000) %}}{{% for i in range({DOUBLING}) %}}"
        "{% set x %}{{ ns.s }}{{ ns.s }}{% endset %}{% set ns.s = x %}{% endfor %}"
    ),
    "macro": _doubling("m(ns.s)", prefix="{% macro m(s) %}{{ s }}{{ s }}{% endmacro %}"),
    "capture_loop": BIG + "{% set x %}{% for i in range(100000) %}{{ b }}{% endfor %}{% endset %}",
    "capture_static": "{% set x %}{% for i in range(100000) %}" + "静" * 1000 + "{% endfor %}{% endset %}",
    "list_plus": _doubling("ns.s + ns.s", "[1]"),
    "list_multiply": _doubling("ns.s * 2", "[1]"),
    "list_nested": _doubling("[ns.s, ns.s]", "[1]"),
    "tuple_nested": _doubling("(ns.s, ns.s)", "(1,)"),
    "dict_nested": _doubling("{'a': ns.s, 'b': ns.s}", "{}"),
    "dict_call_nested": _doubling("dict(a=ns.s, b=ns.s)", "{}"),
    "unpacked_text": BIG + "{% macro m() %}{{ varargs | length }}{% endmacro %}{{ m(*b) }}",
    "slices_in_namespace": (
        BIG + "{% set ns = namespace(s=[]) %}{% for i in range(10000) %}"
        "{% set ns.s = [ns.s | length, b[i:]] %}{% endfor %}"
    ),
    "namespace_chain": (
        "{% set a = namespace(v=1) %}"
        + "".join(
            f"{{% set {new} = namespace(v=[{old}] * 100) %}}" for old, new in zip("abcdefgh", "bcdefghi", strict=True)
        )
        + "{{ i }}"
    ),
}


@pytest.mark.parametrize("source", GROWING_TEMPLATES.values(), ids=GROWING_TEMPLATES.keys())
def test_growing_template_is_stopped_before_it_uses_memory(source: str) -> None:
    started = time.monotonic()
    tracemalloc.start()
    try:
        with pytest.raises(MailTemplateError) as caught:
            render_template(source, {})
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert "MemoryError" not in str(caught.value) and len(str(caught.value)) <= MAX_ERROR_LENGTH + 1
    assert peak < MAX_PEAK_BYTES
    assert time.monotonic() - started < RENDER_TIMEOUT_SECONDS + TIMEOUT_SLACK_SECONDS


SLOW_TEMPLATES = {
    "silent_loops": "{% set l = range(3000) | list %}{% for a in l %}{% for b in l %}{% endfor %}{% endfor %}",
    "recursive_macro": "{% macro m(n) %}{% if n %}{{ m(n - 1) }}{{ m(n - 1) }}{% endif %}{% endmacro %}{{ m(60) }}",
    "compare_nested": (
        "{% set ns = namespace(a=[1], b=[1]) %}{% for i in range(60) %}"
        "{% set ns.a = [ns.a, ns.a] %}{% set ns.b = [ns.b, ns.b] %}{% endfor %}{{ ns.a == ns.b }}"
    ),
}


@pytest.mark.parametrize("source", SLOW_TEMPLATES.values(), ids=SLOW_TEMPLATES.keys())
def test_slow_template_without_output_is_stopped(source: str) -> None:
    started = time.monotonic()
    with pytest.raises(TemplateBudgetError):
        render_template(source, {})
    assert time.monotonic() - started < RENDER_TIMEOUT_SECONDS + TIMEOUT_SLACK_SECONDS


ORDINARY_TEMPLATES = [
    "{{ heading ~ '：' ~ items | length ~ ' <条>' }}{{ '<b>' | safe ~ heading }}",
    "{% for item in items %}{{ loop.index }}/{{ loop.length }} {{ item.title.upper() }}"
    "{{ item.title.replace('分组', '<分组>') }}{{ ', '.join(['a', '<b>']) }}{{ item.summary[:5] ~ '…' }}{% endfor %}",
    "{% for label, value in items[0].fields if value != '-' %}{{ label }}={{ value }};{% else %}无{% endfor %}",
    "{% set ns = namespace(n=0, l=[]) %}{% for s in items[0].sources %}{% set ns.n = ns.n + 1 %}"
    "{% set ns.l = ns.l + [s.speaker] %}{% endfor %}{{ ns.n }} {{ ns.l | join('、') }} {{ ns.l }}",
    "{{ '%s 共 %d 条，%.1f%%，%05d' | format(heading, 3, 99.5, 7) }}{{ '%(a)s-%(a)s' % {'a': '<x>'} }}",
    "{{ '{} {:>5} {:.2f} {a[0]} {b!r}'.format(heading, 'x', 1.5, a=[1], b='<y>') }}",
    "{{ ('<i>{}</i>' | safe).format('<z>') }}{{ '{k}'.format_map({'k': 1}) }}",
    "{% macro card(t, extra='') %}<p>{{ t }}{{ extra }}{{ caller() if caller else '' }}</p>{% endmacro %}"
    "{{ card(heading) }}{% call card('x', extra='<e>') %}<u>{{ heading }}</u>{% endcall %}{{ card(*['q', 'w']) }}",
    "{% set body %}<h1>{{ heading }}</h1>{% endset %}{{ body }}{{ body | length }}{{ body | striptags }}",
    "{% block head %}[{{ heading }}]{% endblock %}{{ self.head() }}{% filter upper %}abc {{ heading }}{% endfilter %}",
    "{% autoescape false %}{{ '<a>' }}{{ '<a>' ~ heading }}{{ '&' + '<' }}{% endautoescape %}{{ '<a>' + '&' }}",
    "{{ items | map(attribute='title') | list }}{{ items[0].sources | groupby('group') | length }}"
    "{{ items[0].sources | selectattr('is_initiator') | map(attribute='text') | join(' | ') }}",
    "{{ [3, 1, 2] | sort | join(',') }} {{ [1, 2, 3] | sum }} {{ items | sum(attribute='id', start=5) }}"
    "{{ range(5) | batch(2, 0) | list }}{{ range(5) | slice(2) | list }}"
    "{{ 'abc' | reverse }}{{ [1, 1] | unique | list }}",
    "{{ {'a': 1, 'b': (1, 2)} | dictsort }}{{ {'a': '<'} | tojson(indent=2) }}{{ {'c': 1}.items() | list }}"
    "{{ {'class': 'x', 'id': none} | xmlattr }}{{ [1, 'a'] | pprint }}",
    "{{ 'a b c d' | wordwrap(3) }}{{ 'x\\ny' | indent(2) }}{{ 'see www.example.com' | urlize }}{{ 'a' | center(5) }}"
    "{{ 'one two' | title }}{{ 'long text here' | truncate(8, true) }}{{ 'a,b'.split(',') }}{{ 3.14159 | round(2) }}",
    "{{ missing }}{{ missing | default('无') }}{{ none }}{{ 2 ** 10 }}{{ 7 % 3 }}{{ 'ab' * 3 }}{{ -items[0].id }}",
    "{% set a, b = 1, '<2>' %}{{ a }}{{ b }}{% if a in [1, 2] and b is string %}ok{% endif %}"
    "{% with c = [a] %}{{ c }}{% endwith %}",
    "{{ 'a.b.c'.rsplit('.', 1) }}{{ 'a.b'.rpartition('.') }}{{ 'abab'.rfind('b') }}{{ 'a b'.rsplit() }}"
    "{{ [1, 2, 3] | select('in', [2, 3]) | list }}{{ items | selectattr('id', 'ge', 0) | list | length }}"
    "{{ 2147483647 is divisibleby(3) }}{{ 'b' is in 'abc' }}",
    "{% for i in range(3) recursive %}{{ i }}{{ loop.cycle('x', 'y') }}{{ loop([]) }}{% endfor %}"
    "{% set c = cycler('o', 'e') %}{{ c.next() }}{{ c.next() }}",
]


@pytest.mark.parametrize("source", ORDINARY_TEMPLATES)
def test_ordinary_template_renders_like_plain_sandbox(source: str) -> None:
    context = sample_context(TZ)
    expected = ImmutableSandboxedEnvironment(autoescape=True).from_string(source).render(context)
    assert render_template(source, context) == expected


def test_large_but_allowed_template_still_renders() -> None:
    """几百条事务、几百 KB 的汇总邮件远在上限之内。"""
    item = sample_context(TZ)["items"][0]
    source = (
        "{% set ns = namespace(rows='', n=0) %}{% for item in items %}{% set ns.n = ns.n + item.sources | length %}"
        "{% for s in item.sources %}<p>{{ s.speaker ~ '：' ~ s.text }}</p>{% endfor %}{% endfor %}{{ ns.n }}"
    )
    html = render_template(source, {"items": [item] * 500})
    assert html.endswith("1500") and len(html) < MAX_RENDERED_LENGTH


async def test_save_preview_and_send_share_the_limits() -> None:
    source = GROWING_TEMPLATES["concat"]
    context = sample_context(TZ)
    service = MailTemplateService()
    with pytest.raises(TemplateBudgetError):
        await service.normalize(USER_ID, source, TZ)
    with pytest.raises(TemplateBudgetError):
        await service.render_source(USER_ID, source, context)

    async def custom(_user_id: int) -> str:
        return source

    assert "商校访谈分组" in await MailTemplateService(custom).render(USER_ID, context)


def test_error_message_does_not_echo_huge_content() -> None:
    with pytest.raises(MailTemplateError) as caught:
        render_template("{{ {}[('a' * 1000000)].x }}", {})
    assert len(str(caught.value)) <= MAX_ERROR_LENGTH + 1
