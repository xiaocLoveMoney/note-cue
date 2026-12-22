"""多个模块共用的格式。"""

import re

VERSION_PATTERN = re.compile(r"v(0|[1-9][0-9]{0,3})\.(0|[1-9][0-9]{0,3})\.(0|[1-9][0-9]{0,3})")
COMMIT_PATTERN = re.compile(r"[0-9a-f]{40}")
TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]{43}")
"""安装码与节点令牌的格式。"""
IMAGE_PREFIX_PATTERN = re.compile(r"[a-z0-9][a-z0-9._:/-]{0,254}")
"""粗略核对；拼镜像地址时由 ``note_cue_release`` 再从严核对一遍。"""
DOMAIN_PATTERN = re.compile(r"(?=.{4,253}\Z)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,61}[a-z0-9]")
