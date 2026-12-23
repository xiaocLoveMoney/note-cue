"""R-3 / R-4 / C-14：模板里不写死长度与换算常量；无人使用的过滤器已删。"""

import re
from pathlib import Path

from note_cue.api.deps import STATIC_DIR, TEMPLATE_DIR, build_templates
from note_cue.app_context import build_context
from note_cue.consts.item_consts import MAX_ACTION_LENGTH, MAX_LOCATION_LENGTH, MAX_TITLE_LENGTH
from note_cue.consts.llm_consts import MICRO_USD_PER_USD
from note_cue.consts.snooze_consts import UNSNOOZE_PRESETS
from note_cue.consts.web_consts import (
    ACCOUNT_PASSWORD_PATH,
    ACCOUNT_TOTP_PATH,
    DETAIL_NEXT_PARAM,
    DETAIL_PREVIOUS_PARAM,
    LOGIN_PATH,
    MAX_PASSWORD_LENGTH,
    MAX_SEARCH_LENGTH,
)
from tests.fakes import ScriptedCompleter, make_settings

LITERAL_MAXLENGTH_PATTERN = re.compile(r'maxlength="\d+"')
OWNED_TEMPLATES = ("login.html", "settings.html", "groups.html", "error.html", "base.html", "_item_detail.html")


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


def test_scripts_agree_with_server_consts() -> None:
    """脚本里抄了一份的常量：服务端改了而脚本没跟上时，就地提交会把没执行的操作当成成功。"""
    live = (STATIC_DIR / "js" / "live.js").read_text(encoding="utf-8")
    start = live.index("GATE_REASONS = {")
    gates = live[start : live.index("};", start)]
    for path in (LOGIN_PATH, ACCOUNT_PASSWORD_PATH, ACCOUNT_TOTP_PATH):
        assert f'"{path}": ' in gates, path
    assert f'NEIGHBOR_PARAMS = ["{DETAIL_PREVIOUS_PARAM}", "{DETAIL_NEXT_PARAM}"];' in live
    unsnooze = re.search(r"UNSNOOZE_TEXTS = \{(.*?)\};", live)
    assert unsnooze is not None and set(re.findall(r"(\w+): ", unsnooze.group(1))) == UNSNOOZE_PRESETS
    macros = (TEMPLATE_DIR / "_macros.html").read_text(encoding="utf-8")
    assert "{{ first }}–{{ last }} / 共 {{ listing.total }}</span>" in macros
    assert 'first + "–" + last + " / 共 " + total;' in live
