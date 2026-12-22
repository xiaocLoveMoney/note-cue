"""发布物里各字段的格式，管理后台、更新程序与发布工具共用。"""

import re

VERSION_REGEX = r"v(0|[1-9][0-9]{0,3})\.(0|[1-9][0-9]{0,3})\.(0|[1-9][0-9]{0,3})"
VERSION_PATTERN = re.compile(VERSION_REGEX)
COMMIT_PATTERN = re.compile(r"[0-9a-f]{40}")
SHA256_PATTERN = re.compile(r"[0-9a-f]{64}")
IMAGE_DIGEST_PATTERN = re.compile(r"sha256:[0-9a-f]{64}")
CREATED_AT_PATTERN = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
CREATED_AT_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
"""``strptime`` 会接受不补零的写法，解析前先用 ``CREATED_AT_PATTERN`` 核对。"""
