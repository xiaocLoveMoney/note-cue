"""个人画像：按用户保存与读取、设置页编辑（每行一项、条数与长度上限）、保存后下一次判断用新画像。"""

import json
import secrets

import pytest

from note_cue.consts.setting_consts import MAX_PROFILE_ENTRIES, MAX_PROFILE_ENTRY_LENGTH
from note_cue.model.schemas import Candidate, ProfileConfig
from note_cue.service.profile_service import (
    ProfileService,
    profile_from_text,
    profile_to_text,
    split_profile_lines,
)
from tests.fakes import DEFAULT_JUDGEMENT
from tests.test_settings import (
    HTTP_BAD_REQUEST,
    HTTP_SEE_OTHER,
    SettingsWeb,
    settings_web_fixture,  # noqa: F401 - 夹具 settings_web：两个已登录用户的设置页
)

GROUP_ID = 900000071
SENDER_ID = 800000071


def _candidate(text: str) -> Candidate:
    return Candidate(GROUP_ID, SENDER_ID, [], text, 0, 0, False, False, "班级群")


def test_split_profile_lines_strips_blanks_and_duplicates() -> None:
    text = "  软件工程 3 班 \r\n\n计算机学院\n软件工程 3 班\n   \n"
    assert split_profile_lines(text) == ["软件工程 3 班", "计算机学院"]
    assert split_profile_lines("") == []


def test_profile_text_round_trip_and_limits() -> None:
    profile = profile_from_text({"identity": "a\nb", "interests": "竞赛"})
    assert profile == ProfileConfig(identity=["a", "b"], interests=["竞赛"])
    assert profile_to_text(profile)["identity"] == "a\nb" and profile_to_text(profile)["roles"] == ""
    too_many = "\n".join(f"项{index}" for index in range(MAX_PROFILE_ENTRIES + 1))
    with pytest.raises(ValueError):
        profile_from_text({"interests": too_many})
    with pytest.raises(ValueError):
        profile_from_text({"roles": "长" * (MAX_PROFILE_ENTRY_LENGTH + 1)})


async def test_profile_is_per_user(session_factory, make_user) -> None:
    service = ProfileService(session_factory)
    alice, bob = await make_user(), await make_user()
    assert await service.get_profile(alice.id) == ProfileConfig()
    await service.update_profile(alice.id, ProfileConfig(interests=["竞赛"], alert_keywords=["张三"]))
    assert (await service.get_profile(alice.id)).interests == ["竞赛"]
    assert await service.get_profile(bob.id) == ProfileConfig()
    await service.update_profile(alice.id, ProfileConfig(roles=["学习委员"]))
    assert await service.get_profile(alice.id) == ProfileConfig(roles=["学习委员"])


async def test_profile_tab_saves_and_shows_own_profile(settings_web: SettingsWeb) -> None:
    web = settings_web
    marker = f"关注主题{secrets.token_hex(4)}"
    data = {
        "csrf_token": web.member_csrf,
        "identity": "计算机学院 2023 级\n软件工程 3 班",
        "roles": "学习委员",
        "interests": f"{marker}\n{marker}\n\n考试",
        "ignore_topics": "二手交易",
        "alert_keywords": "张三",
    }
    response = await web.member.post("/settings/profile", data=data)
    assert response.headers["location"] == "/settings?tab=profile&notice=saved"
    profile = await web.context.profiles.get_profile(web.member_user.id)
    assert profile.interests == [marker, "考试"] and profile.alert_keywords == ["张三"]
    page = (await web.member.get("/settings?tab=profile")).text
    assert marker in page and "软件工程 3 班" in page and 'action="/settings/profile"' in page
    # 别人的设置页、别人的画像都不受影响
    assert marker not in (await web.owner.get("/settings?tab=profile")).text
    assert await web.context.profiles.get_profile(web.owner_user.id) == ProfileConfig()


@pytest.mark.parametrize(
    "field_text",
    [
        "\n".join(f"兴趣{index}" for index in range(MAX_PROFILE_ENTRIES + 1)),
        "长" * (MAX_PROFILE_ENTRY_LENGTH + 1),
    ],
)
async def test_profile_over_limit_is_rejected_and_draft_kept(settings_web: SettingsWeb, field_text: str) -> None:
    web = settings_web
    await web.context.profiles.update_profile(web.member_user.id, ProfileConfig(interests=["原来的"]))
    data = {"csrf_token": web.member_csrf, "interests": field_text, "roles": "草稿里的职务"}
    response = await web.member.post("/settings/profile", data=data)
    assert response.status_code == HTTP_BAD_REQUEST
    assert "画像超出上限" in response.text and "草稿里的职务" in response.text
    assert await web.context.profiles.get_profile(web.member_user.id) == ProfileConfig(interests=["原来的"])


async def test_next_classify_uses_saved_profile(settings_web: SettingsWeb) -> None:
    web = settings_web
    web.completer.script[:] = [json.dumps(DEFAULT_JUDGEMENT, ensure_ascii=False)]
    old_interest = f"旧兴趣{secrets.token_hex(4)}"
    new_interest = f"新兴趣{secrets.token_hex(4)}"
    keyword = f"关键词{secrets.token_hex(4)}"
    await web.context.profiles.update_profile(web.member_user.id, ProfileConfig(interests=[old_interest]))
    await web.context.classify.classify(web.member_user.id, _candidate("明天下午三点开会"))
    assert old_interest in web.completer.calls[-1][0]

    data = {"csrf_token": web.member_csrf, "interests": new_interest, "alert_keywords": keyword}
    assert (await web.member.post("/settings/profile", data=data)).status_code == HTTP_SEE_OTHER
    await web.context.classify.classify(web.member_user.id, _candidate("明天下午三点开会"))
    system_prompt = web.completer.calls[-1][0]
    assert new_interest in system_prompt and old_interest not in system_prompt
    # 提醒关键词只在本地匹配，不发给模型
    assert keyword not in system_prompt
    # 另一个用户的判断用的是他自己的（空）画像
    await web.context.classify.classify(web.owner_user.id, _candidate("明天下午三点开会"))
    assert new_interest not in web.completer.calls[-1][0]
