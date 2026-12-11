"""读取 YAML 配置文件（个人画像、群分级）。"""

import logging
from pathlib import Path

import yaml
from pydantic import BaseModel, ValidationError

from note_cue.model.schemas import GroupsConfig, ProfileConfig

logger = logging.getLogger(__name__)


class ConfigFileError(Exception):
    """配置文件存在但格式不合法。"""


def _load_yaml_model[T: BaseModel](path: Path, model: type[T]) -> T:
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        logger.warning("config file not found, using defaults: %s", path)
        return model()
    try:
        data = yaml.safe_load(raw) or {}
        return model.model_validate(data)
    except (yaml.YAMLError, ValidationError) as e:
        raise ConfigFileError(f"invalid config file: {path}") from e


def load_profile(path: Path) -> ProfileConfig:
    """读取个人画像；文件不存在时返回空画像。

    Raises:
        ConfigFileError: YAML 语法错误或字段校验失败。
    """
    return _load_yaml_model(path, ProfileConfig)


def load_groups(path: Path) -> GroupsConfig:
    """读取群分级配置；文件不存在时全部群使用默认分级。

    Raises:
        ConfigFileError: YAML 语法错误或字段校验失败。
    """
    return _load_yaml_model(path, GroupsConfig)
