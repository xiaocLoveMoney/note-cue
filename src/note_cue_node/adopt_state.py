"""``adopt.json``：接管旧部署走到了哪一步。不改 ``state.json`` 的格式。"""

from dataclasses import asdict, dataclass
from enum import Enum
from pathlib import Path

from note_cue_node.consts import ADOPT_FORMAT, MAX_ADOPT_BYTES, PRIVATE_FILE_MODE
from note_cue_node.errors import StateError
from note_cue_node.files import (
    dump_json,
    parse_object,
    read_limited,
    require_enum,
    require_int,
    require_text,
    write_atomic,
)
from note_cue_node.patterns import ADOPT_PATH_PATTERN, DOMAIN_PATTERN, OLD_TAG_PATTERN
from note_cue_release.consts import MAX_SEQUENCE
from note_cue_release.patterns import VERSION_PATTERN

_MAX_OWNER_ID = 2**32 - 1
_MAX_MILLIS = 253_402_300_799_999
"""公元 9999 年末。"""


class AdoptStage(str, Enum):
    """走到了哪一步。动手之前写入，表示「可能已经做到这一步」。"""

    STOPPING = "stopping"
    BACKING_UP = "backing_up"
    MOVING = "moving"
    CONFIGURING = "configuring"
    INSTALLING = "installing"
    VERIFYING = "verifying"
    DONE = "done"
    UNDOING = "undoing"
    UNDONE = "undone"


SETTLED_STAGES = frozenset({AdoptStage.DONE, AdoptStage.UNDONE})
"""没有做到一半的现场。"""


@dataclass(frozen=True)
class AdoptRecord:
    """``adopt.json`` 的内容。"""

    stage: AdoptStage
    source_dir: str
    source_uid: int
    source_gid: int
    old_tag: str
    """旧应用的版本哈希。"""
    backup_dir: str
    domain: str
    version: str
    sequence: int
    started_at: int
    finished_at: int
    """毫秒时间戳，没有结束时为 0。"""


_ADOPT_KEYS = ("format", *AdoptRecord.__dataclass_fields__)


def load_adoption(path: Path) -> AdoptRecord | None:
    """读取接管进度；没有接管过时返回空值。

    Raises:
        StateError: 文件损坏或读不了。
    """
    try:
        fields = parse_object(read_limited(path, MAX_ADOPT_BYTES), _ADOPT_KEYS)
        if fields["format"] != ADOPT_FORMAT:
            raise ValueError("格式版本不支持")
        return AdoptRecord(
            stage=require_enum(fields["stage"], AdoptStage),
            source_dir=_absolute_path(fields["source_dir"]),
            source_uid=require_int(fields["source_uid"], _MAX_OWNER_ID),
            source_gid=require_int(fields["source_gid"], _MAX_OWNER_ID),
            old_tag=require_text(fields["old_tag"], OLD_TAG_PATTERN),
            backup_dir=_absolute_path(fields["backup_dir"]),
            domain=require_text(fields["domain"], DOMAIN_PATTERN),
            version=require_text(fields["version"], VERSION_PATTERN),
            sequence=require_int(fields["sequence"], MAX_SEQUENCE),
            started_at=require_int(fields["started_at"], _MAX_MILLIS),
            finished_at=require_int(fields["finished_at"], _MAX_MILLIS),
        )
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as error:
        raise StateError(f"接管进度文件 {path} 不可用（{error}）。请联系管理员，不要直接删除它") from error


def save_adoption(path: Path, record: AdoptRecord) -> None:
    """原子写入接管进度并刷盘。

    Raises:
        OSError: 写不进去，原文件不变。
    """
    write_atomic(path, dump_json({"format": ADOPT_FORMAT, **asdict(record)}), PRIVATE_FILE_MODE)


def _absolute_path(value: object) -> str:
    text = require_text(value, ADOPT_PATH_PATTERN)
    if ".." in Path(text).parts:
        raise ValueError("路径里不能有 ..")
    return text
