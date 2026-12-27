"""首次安装：登记、填域名、装前台、显示开通码。每一步都可以重来。"""

import hashlib
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass

from note_cue_node.config import (
    NodeConfig,
    NodePaths,
    load_config,
    normalize_base_url,
    require_image_prefix,
    save_config,
)
from note_cue_node.consts import (
    DEFAULT_IMAGE_PREFIX,
    DEFAULT_RELEASE_BASE_URL,
    DNS_POLL_SECONDS,
    DNS_WAIT_SECONDS,
    PRIVATE_DIR_MODE,
    PROGRAM_NAME,
    SETUP_CODE_BYTES,
    SITE_POLL_SECONDS,
    SITE_WAIT_SECONDS,
    UpdateErrorCode,
    UpdateResult,
)
from note_cue_node.context import NodeContext
from note_cue_node.env_file import read_env_value, set_env_values
from note_cue_node.errors import ConfigError, InstallCodeError, NodeError
from note_cue_node.patterns import TOKEN_PATTERN
from note_cue_node.runner import Runner
from note_cue_node.site import (
    detect_public_ip,
    normalize_domain,
    normalize_public_ip,
    resolve_domain,
    site_problem,
)
from note_cue_node.state import NodeState, ReleaseTarget, UpdateRecord, require_installed
from note_cue_release.consts import ARCHITECTURES

DOMAIN_VARIABLE = "NOTE_CUE_DOMAIN"
SETUP_CODE_VARIABLE = "SETUP_CODE_HASH"
EXTERNAL_PROXY_VARIABLE = "DEPLOY_EXTERNAL_PROXY"
"""为 ``true`` 时，节点前面是本机已有的反向代理。"""
ENABLED_VALUE = "true"
_SITE_HINT = "网站还打不开。请在安全组放行 80 和 443 端口；国内服务器请确认已经备案"

ERROR_MESSAGES = {
    UpdateErrorCode.SIGNATURE_INVALID: "收到的文件核对不通过，已经停止安装，请联系管理员",
    UpdateErrorCode.MANIFEST_INVALID: "收到的文件核对不通过，已经停止安装，请联系管理员",
    UpdateErrorCode.BUNDLE_INVALID: "收到的文件核对不通过，已经停止安装，请联系管理员",
    UpdateErrorCode.DOWNGRADE_REFUSED: "这个版本不比装过的新，不能安装",
    UpdateErrorCode.VERSION_TOO_OLD: "当前版本太旧，不能直接装这一版，要先装管理后台推荐的中间版本",
    UpdateErrorCode.ARCH_UNSUPPORTED: "不支持这台服务器的 CPU，只支持 amd64 和 arm64",
    UpdateErrorCode.DOWNLOAD_FAILED: "下载没有完成，多半是网络不稳定，请再运行一次",
    UpdateErrorCode.PULL_FAILED: "下载没有完成，多半是网络不稳定，请再运行一次",
    UpdateErrorCode.DISK_FULL: "服务器硬盘不够了，请清理出至少 10 GB",
    UpdateErrorCode.BACKUP_FAILED: "数据备份没有成功，请看硬盘是否已满，仍不行就联系管理员",
    UpdateErrorCode.MIGRATE_FAILED: "数据升级没有成功，请联系管理员",
    UpdateErrorCode.START_FAILED: "没能正常启动，请再运行一次，仍不行就联系管理员",
    UpdateErrorCode.HEALTH_FAILED: "没能正常启动，请再运行一次，仍不行就联系管理员",
    UpdateErrorCode.RESTORE_FAILED: "更新失败，旧版本也没能恢复，网站现在打不开，请联系管理员",
    UpdateErrorCode.INTERRUPTED: "上次操作中途断开了，请再运行一次",
    UpdateErrorCode.INTERNAL: "出了意外的问题，请再运行一次，仍不行就联系管理员",
}


def describe_failure(record: UpdateRecord) -> str:
    """把失败的结果写成一句话。"""
    message = ERROR_MESSAGES[UpdateErrorCode(record.error_code)]
    if record.result is UpdateResult.ROLLED_BACK:
        return f"{message}（已自动恢复到原来的版本）"
    return message


@dataclass
class SiteChecks:
    """与域名、网站有关的检查，测试时替换。"""

    detect_public_ip: Callable[[], str] = detect_public_ip
    resolve_domain: Callable[[str], tuple[str, ...]] = resolve_domain
    site_problem: Callable[[str], str] = site_problem


def enroll(
    context: NodeContext, hub_url: str, install_code: str, release_base_url: str | None, image_prefix: str | None
) -> NodeConfig:
    """用安装码登记，写好本机配置。登记成功之前不改动原有配置。

    Args:
        context: 外部依赖。
        hub_url: 管理后台地址。
        install_code: 安装码。
        release_base_url: 发布页地址；空值表示沿用原有配置或默认值。
        image_prefix: 镜像前缀；空值同上。

    Raises:
        ConfigError: 参数不合法。
        InstallCodeError: 安装码不对。
        HubError: 管理后台不可用。
        OSError: 配置写不进去。
    """
    if context.arch not in ARCHITECTURES:
        raise NodeError(ERROR_MESSAGES[UpdateErrorCode.ARCH_UNSUPPORTED])
    existing = _existing_config(context.paths)
    config_hub_url = normalize_base_url(hub_url)
    base_url = release_base_url or (existing.release_base_url if existing else DEFAULT_RELEASE_BASE_URL)
    prefix = image_prefix or (existing.image_prefix if existing else DEFAULT_IMAGE_PREFIX)
    config_base_url, config_prefix = normalize_base_url(base_url), require_image_prefix(prefix)
    code = install_code.strip()
    if TOKEN_PATTERN.fullmatch(code) is None:
        raise InstallCodeError("安装码格式不对，请回网页完整复制后再试")
    # 安装码只能用一次，先确认配置目录建得出来
    context.paths.config_dir.mkdir(mode=PRIVATE_DIR_MODE, parents=True, exist_ok=True)
    node_token = context.create_hub_client(config_hub_url).register(code, context.arch)
    config = NodeConfig(
        hub_url=config_hub_url, node_token=node_token, image_prefix=config_prefix, release_base_url=config_base_url
    )
    save_config(context.paths, config)
    return config


def _existing_config(paths: NodePaths) -> NodeConfig | None:
    try:
        return load_config(paths)
    except ConfigError:
        # 重新登记正是修复损坏配置的办法
        return None


class SetupWizard:
    """填域名、装前台、显示开通码。"""

    def __init__(
        self,
        context: NodeContext,
        state: NodeState,
        runner: Runner,
        ask: Callable[[str], str],
        say: Callable[[str], None],
        checks: SiteChecks | None = None,
    ) -> None:
        """
        Args:
            context: 外部依赖。
            state: 当前状态。
            runner: 执行安装与上报。
            ask: 提一个问题并返回一行回答。
            say: 显示一行文字。
            checks: 域名与网站检查。
        """
        self._context = context
        self._state = state
        self._runner = runner
        self._ask = ask
        self._say = say
        self._checks = checks if checks is not None else SiteChecks()

    def run(self, target: ReleaseTarget | None) -> None:
        """走完剩下的安装步骤。

        Args:
            target: 要装的版本；空值表示用上次记下的。

        Raises:
            NodeError: 没装成，或没填完。
            OSError: 文件写不进去。
        """
        self._runner.recover()
        env_file = self._context.paths.env_file
        if self._state.current is not None:
            self._say(f"已经装好了：https://{read_env_value(env_file, DOMAIN_VARIABLE)}")
            self._say(f"忘了开通码就运行：sudo {PROGRAM_NAME} setup-code")
            self._runner.report()
            return
        if read_env_value(env_file, EXTERNAL_PROXY_VARIABLE) == ENABLED_VALUE:
            raise NodeError(
                f"这台服务器用的是外部入口，不能从头安装。要接管原来的部署，运行：sudo {PROGRAM_NAME} adopt"
            )
        if target is not None:
            self._state.install_target = target
            self._context.save_state(self._state)
        active_target = self._state.install_target
        if active_target is None:
            raise NodeError("还不知道要装哪个版本，请重新运行网页上的安装命令")

        domain = self._ask_domain(read_env_value(env_file, DOMAIN_VARIABLE))
        self._wait_for_domain(domain, self._find_public_ip(domain))
        code = new_setup_code()
        set_env_values(
            env_file,
            {
                DOMAIN_VARIABLE: domain,
                "PUBLIC_BASE_URL": f"https://{domain}",
                "DEPLOY_PUBLIC": "true",
                SETUP_CODE_VARIABLE: hash_setup_code(code),
            },
        )
        self._say(f"正在安装 {active_target.version}，通常要几分钟……")
        record = self._runner.install(active_target)
        if record.result is not UpdateResult.SUCCEEDED:
            # 说明里已写怎么办；安装目标还记着，直接再运行 setup 即可
            raise NodeError(f"{describe_failure(record)}。再试一次：sudo {PROGRAM_NAME} setup")
        self._say("完成：网站已安装")
        self._wait_for_site(domain)
        self._say("")
        self._say(f"打开网址：https://{domain}/setup")
        self._say(f"开通码：{code}")
        self._say("开通码只显示这一次。用它创建你自己的账号，不要告诉别人")

    def _ask_domain(self, current: str) -> str:
        while True:
            hint = f"（直接回车用 {current}）" if current else ""
            answer = self._ask(f"请输入域名，例如 note.example.com{hint}：").strip()
            try:
                return normalize_domain(answer or current)
            except ConfigError as error:
                self._say(str(error))

    def _find_public_ip(self, domain: str) -> str:
        detected = self._checks.detect_public_ip()
        while not detected:
            answer = self._ask("请输入这台服务器的公网 IP（在云服务商的控制台里能看到）：")
            try:
                detected = normalize_public_ip(answer)
            except ConfigError as error:
                self._say(str(error))
        self._say("请到买域名的地方添加一条解析记录：")
        self._say(f"  类型 A，域名 {domain}，记录值 {detected}")
        return detected

    def _wait_for_domain(self, domain: str, public_ip: str) -> None:
        """等解析生效；同样的提示只显示一次，免得刷屏。"""
        deadline = time.monotonic() + DNS_WAIT_SECONDS
        last_message = ""
        while (addresses := self._checks.resolve_domain(domain)) != (public_ip,):
            if addresses:
                message = f"域名现在指向 {'、'.join(addresses)}，不是这台服务器（{public_ip}）。开了 CDN 或加速的先关掉"
            else:
                message = "还没有查到这个域名的记录。刚加的话通常要等几分钟，会自动重查"
            if message != last_message:
                self._say(message)
                last_message = message
            if time.monotonic() >= deadline:
                raise NodeError(f"等了太久，域名还没有生效。记录加好之后运行：sudo {PROGRAM_NAME} setup")
            self._context.sleep(DNS_POLL_SECONDS)
        self._say("完成：域名已经指向这台服务器")

    def _wait_for_site(self, domain: str) -> None:
        """等证书办好；到时间仍打不开只提醒，不算安装失败。"""
        self._say("正在申请证书……")
        deadline = time.monotonic() + SITE_WAIT_SECONDS
        while self._checks.site_problem(domain):
            if time.monotonic() >= deadline:
                self._say(_SITE_HINT)
                return
            self._context.sleep(SITE_POLL_SECONDS)
        self._say("完成：网站可以打开了")


def new_setup_code() -> str:
    """生成开通码。"""
    return secrets.token_urlsafe(SETUP_CODE_BYTES)


def hash_setup_code(code: str) -> str:
    """开通码的 SHA-256 十六进制，只有它会写进文件。"""
    return hashlib.sha256(code.encode()).hexdigest()


def reset_setup_code(context: NodeContext, state: NodeState) -> str:
    """换一个新的开通码并让它生效，返回明文。

    Raises:
        NodeError: 还没装好，或前台没能重启。
        ConfigError: ``.env`` 改不了。
    """
    require_installed(state)
    code = new_setup_code()
    set_env_values(context.paths.env_file, {SETUP_CODE_VARIABLE: hash_setup_code(code)})
    if not context.deployment.recreate_app() or not context.deployment.wait_until_healthy():
        raise NodeError(f"网站没能重启，请运行 sudo {PROGRAM_NAME} doctor 看看哪里不对")
    return code
