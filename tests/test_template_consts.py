"""R-3 / R-4 / C-14：模板里不写死长度与换算常量；无人使用的过滤器已删；强调色走白名单。"""

import re
from pathlib import Path

from note_cue.api.deps import STATIC_DIR, TEMPLATE_DIR, build_templates
from note_cue.app_context import build_context
from note_cue.consts.item_consts import MAX_ACTION_LENGTH, MAX_LOCATION_LENGTH, MAX_TITLE_LENGTH
from note_cue.consts.llm_consts import MICRO_USD_PER_USD
from note_cue.consts.web_consts import MAX_PASSWORD_LENGTH, MAX_SEARCH_LENGTH
from tests.fakes import ScriptedCompleter, make_settings

LITERAL_MAXLENGTH_PATTERN = re.compile(r'maxlength="\d+"')
ACCENT_LIST_PATTERN = re.compile(r"ACCENT_VALUES = \[([^\]]+)\]")
TEMPLATE_ACCENTS_PATTERN = re.compile(r"for accent in \[([^\]]+)\]")
OWNED_TEMPLATES = ("login.html", "settings.html", "groups.html", "error.html", "base.html", "_item_detail.html")


def _names(raw: str) -> list[str]:
    return re.findall(r"""['"]([a-z]+)['"]""", raw)


def test_template_globals_expose_form_limits(tmp_path: Path) -> None:
    context = build_context(make_settings(tmp_path), completer=ScriptedCompleter([]), notifiers=[])
    env = build_templates(context).env
    expected = {
        "password": MAX_PASSWORD_LENGTH,
        "search": MAX_SEARCH_LENGTH,
        "title": MAX_TITLE_LENGTH,
        "location": MAX_LOCATION_LENGTH,
        "action": MAX_ACTION_LENGTH,
    }
    assert expected.items() <= env.globals["form_limits"].items()
    assert env.globals["MICRO_USD_PER_USD"] == MICRO_USD_PER_USD
    assert "mask_email" not in env.filters


def test_owned_templates_have_no_literal_limits() -> None:
    for name in OWNED_TEMPLATES:
        source = (TEMPLATE_DIR / name).read_text(encoding="utf-8")
        assert LITERAL_MAXLENGTH_PATTERN.search(source) is None, name
        assert "1000000" not in source, name


def test_accent_whitelist_matches_settings_swatches() -> None:
    swatches = _names(TEMPLATE_ACCENTS_PATTERN.search((TEMPLATE_DIR / "settings.html").read_text()).group(1))
    for script in ("theme-init.js", "app.js"):
        source = (STATIC_DIR / script).read_text(encoding="utf-8")
        assert "/^[a-z]+$/" not in source, script
        assert _names(ACCENT_LIST_PATTERN.search(source).group(1)) == swatches, script
