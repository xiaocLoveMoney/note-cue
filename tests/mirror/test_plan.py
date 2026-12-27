"""常驻版本的选择与镜像的增删计划。"""

import pytest

from note_cue_mirror.errors import MirrorError
from note_cue_mirror.plan import plan_images, select_resident

from .conftest import SHARED_IMAGES, image_keys, make_manifest, version_of


def resident_sequences(available: list[int], latest: int, history: int) -> list[int]:
    manifests = [make_manifest(sequence) for sequence in available]
    return [manifest.sequence for manifest in select_resident(manifests, version_of(latest), history)]


@pytest.mark.parametrize(
    ("available", "latest", "history", "expected"),
    [
        ([1], 1, 3, [1]),
        ([2, 1, 3], 3, 3, [3, 2, 1]),
        ([1, 2, 3, 4, 5, 6], 6, 3, [6, 5, 4, 3]),
        ([1, 2, 3], 3, 0, [3]),
        # 5 与 6 被撤回，最新版本退回 4
        ([1, 2, 3, 4, 5, 6], 4, 2, [4, 3, 2]),
        ([1, 9, 40], 40, 1, [40, 9]),
    ],
)
def test_latest_and_recent_history_are_resident(
    available: list[int], latest: int, history: int, expected: list[int]
) -> None:
    assert resident_sequences(available, latest, history) == expected


def test_unknown_latest_version_is_refused() -> None:
    with pytest.raises(MirrorError):
        resident_sequences([1, 2], 3, 3)


def test_images_are_planned_by_digest() -> None:
    known = [make_manifest(sequence) for sequence in (3, 2, 1)]
    plan = plan_images(known[:2], known)
    assert set(plan.required) == image_keys(3, 2)
    assert set(plan.removable) == image_keys(1) - image_keys(2)
    assert not {name for name, _ in plan.removable} & set(SHARED_IMAGES)
    for keys in (plan.required, plan.removable):
        assert len(keys) == len(set(keys))
    assert set(plan.required[: len(image_keys(3))]) == image_keys(3), "最新版本的镜像要先复制"
