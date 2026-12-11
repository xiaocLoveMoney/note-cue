"""原始事件录制：按天追加写入 JSON Lines 文件。"""

import json
import time
from datetime import datetime
from pathlib import Path
from typing import Any

RECORD_FILE_DATE_FORMAT = "%Y%m%d"
RECORD_FILE_SUFFIX = ".jsonl"


class RecordStore:
    """把事件与动作响应追加到 ``<record_dir>/<kind>-<日期>.jsonl``。"""

    def __init__(self, record_dir: Path) -> None:
        """
        Args:
            record_dir: 录制目录，不存在时在首次写入时创建。
        """
        self._record_dir = record_dir

    def append(self, kind: str, payload: dict[str, Any]) -> Path:
        """追加一条记录。

        Args:
            kind: 记录类别，作为文件名前缀，如 ``events``、``probe``。
            payload: 要写入的内容。

        Returns:
            写入的文件路径。

        Raises:
            OSError: 目录创建或文件写入失败。
        """
        self._record_dir.mkdir(parents=True, exist_ok=True)
        now_millis = int(time.time() * 1000)
        day = datetime.fromtimestamp(now_millis / 1000).strftime(RECORD_FILE_DATE_FORMAT)
        path = self._record_dir / f"{kind}-{day}{RECORD_FILE_SUFFIX}"
        line = json.dumps({"received_at": now_millis, "payload": payload}, ensure_ascii=False)
        with path.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
        return path
