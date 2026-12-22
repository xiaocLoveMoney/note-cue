"""账号常量：角色层级、权限点、用户名 / 邮箱格式、令牌有效期。"""

import pytest

from note_cue.consts.auth_consts import (
    ADMIN_ASSIGNABLE_ROLES,
    AUTH_TOKEN_TTL_MILLIS,
    EMAIL_PATTERN,
    MANAGEMENT_ROLES,
    MAX_EMAIL_LENGTH,
    MAX_IDENTIFIER_LENGTH,
    MAX_USERNAME_LENGTH,
    MIN_USERNAME_LENGTH,
    ROLE_PERMISSIONS,
    ROLE_RANK,
    USERNAME_PATTERN,
    AuditAction,
    AuthTokenPurpose,
    Permission,
    Role,
    has_permission,
    outranks,
)

ORDERED_ROLES = (Role.USER, Role.STAFF, Role.ADMIN, Role.OWNER)
REDOS_PROBE_REPEAT = 50_000


def test_role_rank_is_strictly_increasing() -> None:
    ranks = [ROLE_RANK[role] for role in ORDERED_ROLES]
    assert ranks == sorted(ranks) and len(set(ranks)) == len(ranks)
    assert set(ROLE_RANK) == set(Role)


def test_higher_roles_include_lower_permissions() -> None:
    for lower, higher in zip(ORDERED_ROLES, ORDERED_ROLES[1:], strict=False):
        assert ROLE_PERMISSIONS[lower] < ROLE_PERMISSIONS[higher]
    assert ROLE_PERMISSIONS[Role.USER] == frozenset()
    assert ROLE_PERMISSIONS[Role.OWNER] == frozenset(Permission)


@pytest.mark.parametrize(
    ("role", "permission", "expected"),
    [
        (Role.USER, Permission.USER_VIEW_META, False),
        (Role.STAFF, Permission.USER_APPROVE, True),
        (Role.STAFF, Permission.USER_CHANGE_ROLE, False),
        (Role.STAFF, Permission.AUDIT_VIEW, False),
        (Role.ADMIN, Permission.SYSTEM_SETTINGS, True),
        (Role.ADMIN, Permission.USER_GRANT_ADMIN, False),
        (Role.ADMIN, Permission.OWNER_TRANSFER, False),
        (Role.OWNER, Permission.OWNER_TRANSFER, True),
    ],
)
def test_has_permission(role: Role, permission: Permission, expected: bool) -> None:
    assert has_permission(role, permission) is expected


def test_outranks_is_strict() -> None:
    assert outranks(Role.ADMIN, Role.STAFF)
    assert outranks(Role.OWNER, Role.ADMIN)
    for role in Role:
        assert not outranks(role, role)
    assert not outranks(Role.STAFF, Role.ADMIN)


def test_role_groups() -> None:
    assert {Role.STAFF, Role.ADMIN, Role.OWNER} == MANAGEMENT_ROLES
    assert Role.ADMIN not in ADMIN_ASSIGNABLE_ROLES and Role.OWNER not in ADMIN_ASSIGNABLE_ROLES


@pytest.mark.parametrize("name", ["abc", "user_01", "a" * MAX_USERNAME_LENGTH])
def test_username_pattern_accepts(name: str) -> None:
    assert USERNAME_PATTERN.fullmatch(name)


@pytest.mark.parametrize(
    "name",
    ["a" * (MIN_USERNAME_LENGTH - 1), "a" * (MAX_USERNAME_LENGTH + 1), "Abc", "ab-c", "ab c", "用户名", "abc\n"],
)
def test_username_pattern_rejects(name: str) -> None:
    assert USERNAME_PATTERN.fullmatch(name) is None


@pytest.mark.parametrize("email", ["a@example.com", "first.last+tag@mail.example.edu.cn", "x_y%z@a-b.io"])
def test_email_pattern_accepts(email: str) -> None:
    assert EMAIL_PATTERN.fullmatch(email)


@pytest.mark.parametrize(
    "email", ["plain", "@example.com", "a@", "a@localhost", "a b@example.com", "a@example.com\n", "A@EXAMPLE.COM"]
)
def test_email_pattern_rejects(email: str) -> None:
    assert EMAIL_PATTERN.fullmatch(email) is None


def test_email_pattern_has_no_catastrophic_backtracking() -> None:
    # 长串且末尾不匹配：回溯型正则会卡死，这里必须立即返回
    probe = "a@" + "a." * REDOS_PROBE_REPEAT + "!"
    assert EMAIL_PATTERN.fullmatch(probe) is None


def test_identifier_limit_covers_email() -> None:
    assert MAX_IDENTIFIER_LENGTH >= MAX_EMAIL_LENGTH >= MAX_USERNAME_LENGTH


def test_every_token_purpose_has_ttl() -> None:
    assert set(AUTH_TOKEN_TTL_MILLIS) == set(AuthTokenPurpose)
    ttl = AUTH_TOKEN_TTL_MILLIS
    assert ttl[AuthTokenPurpose.PASSWORD_RESET] < ttl[AuthTokenPurpose.ADMIN_RESET] < ttl[AuthTokenPurpose.EMAIL_VERIFY]


def test_enum_values_are_unique_and_stable() -> None:
    assert len({action.value for action in AuditAction}) == len(AuditAction)
    assert AuditAction.LOGIN_FAILURE == "login.failure"
    assert Permission.USER_RESET_PASSWORD_LINK == "user.reset_password"
