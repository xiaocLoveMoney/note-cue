"""多个模块共用的格式；版本号与提交哈希的格式在 ``note_cue_release.patterns``。"""

import re

TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]{43}")
"""安装码与节点令牌的格式。"""
IMAGE_PREFIX_PATTERN = re.compile(r"[a-z0-9][a-z0-9._:/-]{0,254}")
"""粗略核对；拼镜像地址时由 ``note_cue_release`` 再从严核对一遍。"""
DOMAIN_PATTERN = re.compile(r"(?=.{4,253}\Z)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,61}[a-z0-9]")
OLD_TAG_PATTERN = re.compile(r"[0-9a-f]{7,40}")
"""旧部署的镜像标签：提交哈希，可以是缩写。"""
ADOPT_PATH_PATTERN = re.compile(r"/[^\x00-\x1f\x7f]{1,1023}")
USERNAME_PATTERN = re.compile(r"[a-z0-9_]{3,32}")
"""与事务前台相同，由测试核对。"""
EMAIL_PATTERN = re.compile(r"(?=.{1,254}\Z)[a-z0-9._+-]{1,64}@[a-z0-9-]{1,63}(?:\.[a-z0-9-]{1,63}){1,8}")
"""事务前台的规则去掉 ``%``：它在 ``.env`` 里要转义，不支持。"""
