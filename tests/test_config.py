"""启动配置：样例文件可以直接用，留空的可选项等同于没设置。"""

from pathlib import Path

import pytest
from pydantic import ValidationError

from note_cue.config import Settings

ENV_EXAMPLE = Path(__file__).parent.parent / ".env.example"
PUSH_USER_ID_ENV = "QQ_PUSH_USER_ID"
PUSH_USER_ID = 800000101


def test_env_example_is_loadable(monkeypatch) -> None:
    """照抄 ``.env.example`` 的新部署能启动，留空的收件 QQ 号按未设置处理。"""
    monkeypatch.delenv(PUSH_USER_ID_ENV, raising=False)
    assert Settings(_env_file=ENV_EXAMPLE).qq_push_user_id is None


@pytest.mark.parametrize("blank", ["", "  "])
def test_blank_push_user_id_means_unset(monkeypatch, blank: str) -> None:
    monkeypatch.setenv(PUSH_USER_ID_ENV, blank)
    assert Settings(_env_file=None).qq_push_user_id is None


def test_push_user_id_is_still_checked(monkeypatch) -> None:
    monkeypatch.setenv(PUSH_USER_ID_ENV, str(PUSH_USER_ID))
    assert Settings(_env_file=None).qq_push_user_id == PUSH_USER_ID
    monkeypatch.setenv(PUSH_USER_ID_ENV, "abc")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)
