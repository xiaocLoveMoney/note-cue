"""把录制的 JSON Lines 文件脱敏，输出为可入库的测试样本。

运行：``python -m note_cue.tools.sanitize_fixture data/records/events-20261121.jsonl tests/fixtures/events.jsonl``
入库前请人工抽查输出文件。
"""

import argparse
import json
import logging
import os
from pathlib import Path

from note_cue.service.sanitizer import EventSanitizer

logger = logging.getLogger(__name__)

SALT_BYTES = 16


def sanitize_file(source: Path, target: Path, sanitizer: EventSanitizer) -> int:
    """逐行脱敏 JSON Lines 文件。

    Args:
        source: 录制文件。
        target: 输出文件，已存在则覆盖。
        sanitizer: 脱敏器。

    Returns:
        写出的行数。

    Raises:
        OSError: 文件读写失败。
        json.JSONDecodeError: 输入行不是合法 JSON。
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    with source.open(encoding="utf-8") as src, target.open("w", encoding="utf-8") as dst:
        for line in src:
            if not line.strip():
                continue
            dst.write(json.dumps(sanitizer.sanitize(json.loads(line)), ensure_ascii=False) + "\n")
            count += 1
    return count


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description="脱敏录制文件")
    parser.add_argument("source", type=Path)
    parser.add_argument("target", type=Path)
    cli_args = parser.parse_args()
    written = sanitize_file(cli_args.source, cli_args.target, EventSanitizer(os.urandom(SALT_BYTES)))
    logger.info("sanitized %d lines -> %s", written, cli_args.target)
