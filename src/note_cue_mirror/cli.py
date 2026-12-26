"""命令行入口：``sync`` 同步一次，``status`` 查看本机的状态。

退出码：0 成功，64 用法错误，75 正忙，1 其他失败。日志写到标准错误，由 systemd 收进系统日志。
"""

import argparse
import logging
import os
import sys
from collections.abc import Callable, Sequence
from typing import NoReturn

from note_cue_mirror.config import MirrorConfig, load_config
from note_cue_mirror.consts import EXIT_BUSY, EXIT_FAILED, EXIT_OK, EXIT_USAGE, GC_MARKER_NAME, PROGRAM_NAME
from note_cue_mirror.errors import BusyError, MirrorError, UsageError
from note_cue_mirror.images import ImageRegistry
from note_cue_mirror.plan import plan_images, select_resident
from note_cue_mirror.store import ReleaseStore
from note_cue_mirror.sync import run_sync
from note_cue_release.errors import ReleaseError

_LOG_FORMAT = "%(levelname)s %(message)s"

_logger = logging.getLogger(__name__)


class _ArgumentParser(argparse.ArgumentParser):
    """参数不对时抛异常，由入口统一换成退出码 64。"""

    def error(self, message: str) -> NoReturn:
        """报告用法错误。"""
        raise UsageError(message)


def main(argv: Sequence[str] | None = None) -> int:
    """程序入口。

    Args:
        argv: 不含程序名的参数；空值表示取自 ``sys.argv``。

    Returns:
        退出码。
    """
    logging.basicConfig(level=logging.INFO, format=_LOG_FORMAT, stream=sys.stderr)
    try:
        arguments = _build_parser().parse_args(argv)
        handler: Callable[[MirrorConfig], int] = arguments.handler
        return handler(load_config(os.environ))
    except UsageError as error:
        print(f"用法不对：{error}", file=sys.stderr)
        return EXIT_USAGE
    except BusyError as error:
        _logger.info("%s，下次再试", error)
        return EXIT_BUSY
    except (MirrorError, ReleaseError, OSError, UnicodeDecodeError) as error:
        _logger.error("失败：%s", error)
        return EXIT_FAILED


def _build_parser() -> argparse.ArgumentParser:
    parser = _ArgumentParser(prog=PROGRAM_NAME, description="note-cue 发布镜像站")
    commands = parser.add_subparsers(dest="command", metavar="<命令>", required=True)
    commands.add_parser("sync", help="同步一次，由定时器调用").set_defaults(handler=_sync)
    commands.add_parser("status", help="查看本机有哪些版本与镜像").set_defaults(handler=_status)
    return parser


def _sync(config: MirrorConfig) -> int:
    report = run_sync(config)
    if not report.is_successful:
        _logger.error("同步没有全部完成，%d 处失败，见上", len(report.failures))
        return EXIT_FAILED
    _logger.info(
        "同步完成：最新版本 %s，新存入 %d 个版本，复制 %d 个镜像，删除 %d 个镜像",
        report.latest_version or "无",
        len(report.added_versions),
        len(report.copied_images),
        len(report.removed_images),
    )
    return EXIT_OK


def _status(config: MirrorConfig) -> int:
    """只看本机，不访问上游，也不取锁。"""
    store = ReleaseStore(config.releases_dir)
    manifests = store.list_manifests()
    latest_version = store.get_latest()
    print(f"最新版本：{latest_version or '还没有'}")
    if latest_version is None:
        return EXIT_OK
    resident = select_resident(manifests, latest_version, config.history_versions)
    registry = ImageRegistry(config.upstream_image_prefix, config.pinned_image_prefix)
    for manifest in manifests:
        if manifest not in resident:
            print(f"{manifest.version}（序号 {manifest.sequence}）：只有文件")
            continue
        images = plan_images((manifest,), ()).required
        present_count = sum(registry.has(name, digest) for name, digest in images)
        print(f"{manifest.version}（序号 {manifest.sequence}）：常驻，镜像 {present_count}/{len(images)}")
    print(f"等待垃圾回收：{'是' if (config.state_dir / GC_MARKER_NAME).exists() else '否'}")
    return EXIT_OK
