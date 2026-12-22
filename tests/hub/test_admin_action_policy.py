"""用户详情页的显示策略：与共享服务的等级规则一致，不显示注定被拒的按钮。"""

from dataclasses import dataclass

import pytest

from note_cue.consts.auth_consts import Role, UserStatus
from note_cue_hub.service.user_action_policy import build_user_action_view

VIEWER_ID = 1
TARGET_ID = 2


@dataclass(frozen=True, slots=True)
class Account:
    """``PolicyViewer`` 与 ``PolicyTarget`` 的最小实现。"""

    id: int
    role: Role
    status: UserStatus = UserStatus.ACTIVE


@pytest.mark.parametrize(
    ("viewer", "target", "can_operate", "assignable"),
    [
        (Role.USER, Role.USER, False, ()),
        (Role.STAFF, Role.USER, True, ()),
        (Role.STAFF, Role.STAFF, False, ()),
        (Role.STAFF, Role.OWNER, False, ()),
        (Role.ADMIN, Role.USER, True, (Role.STAFF,)),
        (Role.ADMIN, Role.STAFF, True, (Role.USER,)),
        (Role.ADMIN, Role.ADMIN, False, ()),
        (Role.ADMIN, Role.OWNER, False, ()),
        (Role.OWNER, Role.USER, True, (Role.STAFF, Role.ADMIN)),
        (Role.OWNER, Role.STAFF, True, (Role.USER, Role.ADMIN)),
        (Role.OWNER, Role.ADMIN, True, (Role.USER, Role.STAFF)),
    ],
)
def test_rank_decides_actions(viewer: Role, target: Role, can_operate: bool, assignable: tuple[Role, ...]) -> None:
    view = build_user_action_view(Account(VIEWER_ID, viewer), Account(TARGET_ID, target))
    assert (view.can_operate, view.assignable_roles) == (can_operate, assignable)
    assert view.can_transfer == (viewer == Role.OWNER)


@pytest.mark.parametrize("role", list(Role))
def test_nothing_on_own_page(role: Role) -> None:
    view = build_user_action_view(Account(VIEWER_ID, role), Account(VIEWER_ID, role))
    assert (view.can_operate, view.can_transfer, view.assignable_roles) == (False, False, ())


@pytest.mark.parametrize("status", [UserStatus.PENDING, UserStatus.DISABLED, UserStatus.REJECTED])
def test_ownership_only_goes_to_active_accounts(status: UserStatus) -> None:
    view = build_user_action_view(Account(VIEWER_ID, Role.OWNER), Account(TARGET_ID, Role.USER, status))
    assert not view.can_transfer
