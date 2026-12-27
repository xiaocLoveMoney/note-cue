"""``adopt`` 的六种用法：核对参数、补问缺的内容、处理上次没做完的现场，再交给各个步骤。"""

import argparse
import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from note_cue_node.adopt import Adoption, enable_node_units, guarded_signals, ignore_signals, quiet_say, require_passed
from note_cue_node.adopt_checks import AdoptChecks, AdoptInputs
from note_cue_node.adopt_host import AdoptHost
from note_cue_node.adopt_rehearsal import Rehearsal, clean_rehearsal
from note_cue_node.adopt_state import SETTLED_STAGES, AdoptRecord, AdoptStage, load_adoption
from note_cue_node.adopt_undo import AdoptUndo, create_files, utc_stamp
from note_cue_node.config import NodeConfig, NodePaths, load_config, normalize_base_url, require_image_prefix
from note_cue_node.consts import ADOPT_IMAGE_REPOSITORY, PROGRAM_NAME
from note_cue_node.context import NodeContext
from note_cue_node.errors import AdoptRestoredError, ConfigError, NodeError, NoTerminalError, UsageError
from note_cue_node.setup import SiteChecks
from note_cue_node.state import ReleaseTarget

_COMMAND = f"sudo {PROGRAM_NAME} adopt"
_MODES = ("check", "rehearse", "status", "undo", "finish")
_ADDRESS_OPTIONS = ("release_base_url", "image_prefix", "hub_url")
_OLD_SITE_OPTIONS = ("source_dir", "domain", "owner_username", "owner_email", "version", "sequence")
_OPTIONS = (*_OLD_SITE_OPTIONS, *_ADDRESS_OPTIONS, "confirm", "keep", "clean")
_ALLOWED_OPTIONS = {
    "": frozenset(_OLD_SITE_OPTIONS),
    "check": frozenset((*_OLD_SITE_OPTIONS, *_ADDRESS_OPTIONS)),
    "rehearse": frozenset((*_OLD_SITE_OPTIONS, *_ADDRESS_OPTIONS, "keep", "clean")),
    "status": frozenset(),
    "undo": frozenset(("confirm",)),
    "finish": frozenset(("confirm",)),
}
_USERNAME_QUESTION = "请输入你的登录用户名（3 到 32 位小写字母、数字、下划线，以后不能改）："
_FINISH_CONSEQUENCE = "删除接管备份之后，不能再回到旧部署。以前撤回过的话，备份里留着的那段时间的新数据也会一起删掉。"
_STAGE_NAMES = {
    AdoptStage.STOPPING: "停止旧网站",
    AdoptStage.BACKING_UP: "备份",
    AdoptStage.MOVING: "移动目录",
    AdoptStage.CONFIGURING: "改设置",
    AdoptStage.INSTALLING: "安装新版本",
    AdoptStage.VERIFYING: "检查新网站",
    AdoptStage.DONE: "已经接管完成",
    AdoptStage.UNDOING: "正在撤回",
    AdoptStage.UNDONE: "已经撤回，旧部署在运行",
}


def add_adopt_parser(
    commands: "argparse._SubParsersAction[argparse.ArgumentParser]",
    version: Callable[[str], str],
    sequence: Callable[[str], int],
) -> None:
    """登记 ``adopt`` 的参数；后两个是版本号与序号的格式检查。"""
    parser = commands.add_parser("adopt", help="把这台服务器上原来的部署接管过来")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--check", action="store_true", help="只检查，不改动")
    modes.add_argument("--rehearse", action="store_true", help="用数据副本演练，网站照常运行")
    modes.add_argument("--status", action="store_true", help="显示接管走到了哪一步")
    modes.add_argument("--undo", action="store_true", help="撤回接管，回到旧部署；接管之后产生的数据会看不到")
    modes.add_argument("--finish", action="store_true", help="删除接管备份，之后不能再撤回")
    parser.add_argument("--from", dest="source_dir", metavar="<目录>", help="旧部署的目录，绝对路径")
    parser.add_argument("--domain", metavar="<域名>")
    parser.add_argument("--owner-username", metavar="<用户名>", help="你的登录用户名，以后不能改")
    parser.add_argument("--owner-email", metavar="<邮箱>")
    parser.add_argument("--version", type=version, help="要安装的版本，由安装脚本传入")
    parser.add_argument("--sequence", type=sequence, help="要安装的版本的序号，由安装脚本传入")
    parser.add_argument("--release-base-url", help="还没登记时的发布页地址，由安装脚本传入")
    parser.add_argument("--image-prefix", help="还没登记时的镜像前缀，由安装脚本传入")
    parser.add_argument("--hub-url", help="还没登记时的管理后台地址，由安装脚本传入")
    parser.add_argument("--confirm", metavar="<域名>", help="不在终端上询问，直接核对这个域名")
    parser.add_argument("--keep", action="store_true", default=None, help="演练结束后保留副本，供人工查看")
    parser.add_argument("--clean", action="store_true", default=None, help="删除演练留下的容器与副本")


def adopt_mode(arguments: argparse.Namespace) -> str:
    """返回是哪一种用法，正式接管为空串，并核对没有多余的参数。

    Raises:
        UsageError: 参数多余或不成对。
    """
    mode = next((name for name in _MODES if getattr(arguments, name)), "")
    given = {name for name in _OPTIONS if getattr(arguments, name) is not None}
    if extra := given - _ALLOWED_OPTIONS[mode]:
        raise UsageError(f"这种用法不需要：{'、'.join(sorted(_option_name(name) for name in extra))}")
    if arguments.clean and given != {"clean"}:
        raise UsageError("--clean 要单独使用")
    if (arguments.version is None) != (arguments.sequence is None):
        raise UsageError("--version 与 --sequence 要一起给")
    return mode


def require_settled(paths: NodePaths) -> AdoptRecord | None:
    """核对没有做到一半的接管，返回上次的记录。

    Raises:
        NodeError: 接管做到一半。
    """
    record = load_adoption(paths.adopt_file)
    if record is not None and record.stage not in SETTLED_STAGES:
        raise NodeError(f"上次接管停在「{_STAGE_NAMES[record.stage]}」，请先恢复旧部署：{_COMMAND} --undo")
    return record


def show_adoption(paths: NodePaths, say: Callable[[str], None]) -> None:
    """显示接管进度，不拿锁，不写任何文件。"""
    record = load_adoption(paths.adopt_file)
    if record is None:
        say("没有接管过旧部署")
        return
    say(f"进度：{_STAGE_NAMES[record.stage]}")
    say(f"域名：{record.domain}；版本：{record.version}；开始时间：{utc_stamp(record.started_at)}")
    if record.stage is AdoptStage.DONE:
        say(f"撤回：{_COMMAND} --undo；确认正常后删除备份：{_COMMAND} --finish")
        say(f"接管备份：{record.backup_dir}")
    elif record.stage not in SETTLED_STAGES:
        say(f"如果现在没有接管命令在运行，说明它中断了，请运行：{_COMMAND} --undo")
        say(f"接管备份：{record.backup_dir}，不要删除")


@dataclass
class AdoptCommand:
    """需要操作锁的几种用法。调用方必须持有操作锁。"""

    context: NodeContext
    host: AdoptHost
    site_checks: SiteChecks
    ask: Callable[[str], str]
    say: Callable[[str], None]
    lock_descriptor: int

    def run(self, mode: str, arguments: argparse.Namespace) -> None:
        """执行一种用法。

        Raises:
            NodeError: 没有完成；退出码见各个子类。
            OSError: 文件写不进去。
        """
        if mode == "undo":
            self._undo(arguments.confirm)
        elif mode == "finish":
            self._finish(arguments.confirm)
        elif mode == "check":
            self._check(arguments)
        elif mode == "rehearse":
            self._rehearse(arguments)
        else:
            self._adopt(arguments)

    # ---------- 接管 ----------

    def _adopt(self, arguments: argparse.Namespace) -> None:
        record = load_adoption(self.context.paths.adopt_file)
        if record is not None and record.stage is AdoptStage.DONE:
            self.say("已经接管完成")
            # 上次可能在写完进度、还没打开定时器时断电
            enable_node_units(self.host, self.say)
            return
        if record is not None and record.stage is not AdoptStage.UNDONE:
            self.say(f"上次接管停在「{_STAGE_NAMES[record.stage]}」，先恢复旧部署")
            self._restore(record)
            raise AdoptRestoredError("上次没做完的接管已经撤回，旧部署在运行。确认它正常之后，再运行一次接管")
        inputs = self._inputs(arguments, needs_owner=True)
        config = load_config(self.context.paths)
        if config is None:
            raise ConfigError("这台服务器还没有登记，请回网页生成安装命令并运行")
        if os.path.lexists(self.context.paths.rehearsal_dir):
            # 留着的演练占内存，副本里还有全部密钥；先删掉，内存检查才准
            clean_rehearsal(self.context.paths, self.host)
            self.say("已删掉上次演练留下的容器与副本")
        Adoption(self.context, self.host, self.site_checks, inputs, config, self.lock_descriptor, self.say).run()

    def _check(self, arguments: argparse.Namespace) -> None:
        self._require_not_adopted()
        inputs, config = self._inputs(arguments, needs_owner=False), self._config(arguments)
        require_passed(AdoptChecks(self.context, self.host, self.site_checks, inputs, config), self.say)
        self.say("全部通过，可以接管")

    def _rehearse(self, arguments: argparse.Namespace) -> None:
        if arguments.clean:
            clean_rehearsal(self.context.paths, self.host)
            self.say("完成：演练留下的容器与副本都删掉了")
            return
        self._require_not_adopted()
        inputs, config = self._inputs(arguments, needs_owner=True), self._config(arguments)
        with guarded_signals():
            Rehearsal(self.context, self.host, self.site_checks, inputs, config, quiet_say(self.say)).run(
                is_kept=bool(arguments.keep)
            )

    def _require_not_adopted(self) -> None:
        record = require_settled(self.context.paths)
        if record is not None and record.stage is AdoptStage.DONE:
            raise NodeError("这台服务器已经接管完成")

    # ---------- 撤回与收尾 ----------

    def _undo(self, confirmation: str | None) -> None:
        record = self._require_record()
        if record.stage is AdoptStage.UNDONE:
            self.say("已经撤回过了，旧部署在运行")
            return
        self._confirm(record, "撤回之后，接管以来产生的数据在旧版本里看不到。", confirmation)
        self._restore(record)
        self.say("完成：旧部署已恢复运行。QQ 可能要在旧看板里重新扫码")

    def _restore(self, record: AdoptRecord) -> None:
        with guarded_signals():
            ignore_signals()
            AdoptUndo(self.context, self.host, record, quiet_say(self.say)).run()

    def _finish(self, confirmation: str | None) -> None:
        record = self._require_record()
        if record.stage is not AdoptStage.DONE:
            raise NodeError("只有接管完成之后才能删除接管备份")
        self._confirm(record, _FINISH_CONSEQUENCE, confirmation)
        paths = self.context.paths
        files = create_files(paths, self.host)
        files.remove(paths.adopt_backup_root)
        self.host.remove_image_tag(f"{ADOPT_IMAGE_REPOSITORY}:{record.old_tag}")
        # 进度文件最后删：中途断电时还能再运行一次
        files.remove(paths.adopt_file)
        self.say("完成：接管备份已删除")

    def _require_record(self) -> AdoptRecord:
        record = load_adoption(self.context.paths.adopt_file)
        if record is None:
            raise NodeError("没有接管过旧部署")
        return record

    def _confirm(self, record: AdoptRecord, consequence: str, confirmation: str | None) -> None:
        answer = confirmation
        if answer is None:
            self.say(consequence)
            answer = self._answer(f"确定的话，请输入域名 {record.domain}：", "--confirm")
        if answer.strip().lower() != record.domain:
            raise NodeError("域名不一致，没有改动任何东西")

    # ---------- 参数 ----------

    def _inputs(self, arguments: argparse.Namespace, *, needs_owner: bool) -> AdoptInputs:
        """补齐参数；格式由预检统一检查，免得一次只报一个。"""
        if arguments.source_dir is None:
            raise UsageError("缺少 --from")
        target = None
        if arguments.version is not None:
            target = ReleaseTarget(arguments.version, arguments.sequence)
        elif needs_owner:
            raise UsageError("缺少 --version 与 --sequence")
        domain = self._value(arguments.domain, "请输入网站的域名，例如 note.example.com：", "--domain")
        username, email = arguments.owner_username or "", arguments.owner_email or ""
        if needs_owner:
            username = self._value(username, _USERNAME_QUESTION, "--owner-username")
            email = self._value(email, "请输入你的邮箱：", "--owner-email")
        return AdoptInputs(_trimmed(arguments.source_dir), domain.lower(), username, email.lower(), target)

    def _value(self, given: str | None, question: str, option: str) -> str:
        value = (given or self._answer(question, option)).strip()
        if not value:
            raise UsageError(f"缺少 {option}")
        return value

    def _answer(self, question: str, option: str) -> str:
        try:
            return self.ask(question)
        except NoTerminalError as error:
            raise UsageError(f"没有终端可以询问，请加上 {option}") from error

    def _config(self, arguments: argparse.Namespace) -> NodeConfig:
        """已登记的用登记时的地址，否则用命令行给出的。"""
        config = load_config(self.context.paths)
        if config is not None:
            return config
        if arguments.release_base_url is None or arguments.image_prefix is None:
            raise UsageError("还没有登记，要加上 --release-base-url 与 --image-prefix")
        try:
            return NodeConfig(
                hub_url=normalize_base_url(arguments.hub_url) if arguments.hub_url else "",
                node_token="",
                image_prefix=require_image_prefix(arguments.image_prefix),
                release_base_url=normalize_base_url(arguments.release_base_url),
            )
        except ConfigError as error:
            raise UsageError(str(error)) from error


def _option_name(name: str) -> str:
    return "--from" if name == "source_dir" else f"--{name.replace('_', '-')}"


def _trimmed(path: str) -> str:
    """只去掉末尾的斜杠：补全目录名时常会带上。"""
    return str(Path(path)) if path.rstrip("/") == str(Path(path)) else path
