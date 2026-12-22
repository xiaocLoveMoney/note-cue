"""QQ 接入：经 LLBot 完成 Auth Token 录入、扫码登录、快速登录与退出，并汇总成看板可展示的状态。

QQ 号与 Auth Token 都不写进配置文件：Auth Token 由 ``QqTokenService`` 按账号加密保存并下发，登录会话由 LLBot 持久化。
"""

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace

from note_cue.consts.llbot_consts import (
    MAX_QRCODE_DATA_URL_LENGTH,
    MAX_QUICK_LOGIN_ACCOUNTS,
    QQ_UIN_PATTERN,
    QRCODE_DATA_URL_PATTERN,
    AuthTokenValidation,
    QqLoginStage,
    WebuiPasswordSource,
)
from note_cue.consts.qq_device_consts import (
    DEVICE_HIDDEN_STAGES,
    QRCODE_MIN_EXPIRE_SECONDS,
    QRCODE_RETRY_BASE_SECONDS,
    QRCODE_RETRY_MAX_SECONDS,
    QRCODE_STALE_MESSAGE,
    SIGN_REJECTED_HINT_FAILURES,
)
from note_cue.consts.qq_wizard_consts import MANAGED_WHILE_ONLINE_STEPS, QqStepStatus, QqWizardStep
from note_cue.manager.llbot_client import (
    LlbotClient,
    LlbotError,
    LlbotLockedError,
    LlbotPasswordRejectedError,
    LlbotPasswordRequiredError,
    LlbotRequestError,
    LlbotUnreachableError,
    WebuiPasswordStatus,
)
from note_cue.service.errors import InvalidInputError
from note_cue.service.qq_device_service import QqDeviceView
from note_cue.service.sanitizer import mask_text

logger = logging.getLogger(__name__)

TOKEN_STAGES = frozenset({QqLoginStage.NEED_AUTH_TOKEN, QqLoginStage.CHECKING_AUTH_TOKEN})
WIZARD_STEPS = tuple(QqWizardStep)
TOKEN_REJECTED_VALIDATIONS = frozenset({AuthTokenValidation.INVALID, AuthTokenValidation.ERROR})
MAX_LLBOT_MESSAGE_LENGTH = 200
"""LLBot 返回的提示在页面上最多显示这么多字符。"""


def _clean_message(message: str) -> str:
    """LLBot 的提示会显示在页面上：登录错误里可能带着 QQ 号，先打码再截断，免得截断后的号码漏过去。"""
    return mask_text(message)[:MAX_LLBOT_MESSAGE_LENGTH]


class ReplaceConfirmationRequiredError(InvalidInputError):
    """已登录时更换 Auth Token 需要先勾选确认。"""


@dataclass(frozen=True, slots=True)
class QuickLoginAccount:
    """登录过、可免扫码登录的账号。``uin`` 只在服务端使用，页面上打码展示。"""

    uin: str
    nick: str


@dataclass(frozen=True, slots=True)
class QqLoginView:
    """QQ 接入页的展示数据。

    Attributes:
        stage: 当前阶段。
        uin: 在线账号的 QQ 号（页面上打码展示）。
        nick: 在线账号的昵称。
        message: LLBot 给出的提示（Token 校验失败原因、登录错误等），已限长、号码已打码。
        locked_minutes: 管理接口被 LLBot 锁定时的剩余分钟数；没锁定为 0。
        password: 管理口令的来源与状态（「LLBot 管理口令」卡片）。
        has_auth_token: LLBot 里已有 Auth Token（连得上 LLBot 时才有意义）。
        token_validation: LLBot 对 Auth Token 的校验状态；取不到时为空串。
        qrcode: 登录二维码的 PNG data URL；取不到时为空串。
        qrcode_expire_seconds: 二维码剩余有效秒数。
        quick_accounts: 登录过的账号。
        qrcode_error: 最近一次取码失败时 LLBot 给出的原因。
        is_sign_rejected_suspected: Auth Token 校验通过却连续取不到码，可能是签名服务拒绝。
        is_password_device: 当前设备类型走账号密码登录，不取二维码。
        is_llbot_responding: 阶段是「连不上」时，LLBot 是否其实有回应（只是接口报错，例如实例正在启动）。
    """

    stage: QqLoginStage
    uin: str = ""
    nick: str = ""
    message: str = ""
    locked_minutes: int = 0
    password: WebuiPasswordStatus = field(default_factory=lambda: WebuiPasswordStatus(WebuiPasswordSource.UNSET))
    has_auth_token: bool = False
    token_validation: str = ""
    qrcode: str = ""
    qrcode_expire_seconds: int = 0
    quick_accounts: tuple[QuickLoginAccount, ...] = field(default_factory=tuple)
    qrcode_error: str = ""
    is_sign_rejected_suspected: bool = False
    is_password_device: bool = False
    is_llbot_responding: bool = False


class QqLoginService:
    """QQ 接入服务。"""

    def __init__(self, client: LlbotClient, clock: Callable[[], float] = time.monotonic) -> None:
        """
        Args:
            client: LLBot WebUI 客户端。
            clock: 单调时钟，用于取码失败退避，便于测试注入。
        """
        self._client = client
        self._clock = clock
        self._qrcode_failures = 0
        self._qrcode_retry_at = 0.0
        self._qrcode_error = ""

    async def current_stage(self) -> QqLoginStage:
        """只取阶段，供页面轮询；不拉二维码。"""
        return (await self._stage_view(should_load_qrcode=False)).stage

    async def view(self, should_load_qrcode: bool = True, is_password_device: bool = False) -> QqLoginView:
        """汇总当前状态并附上管理口令卡片的数据；处于待扫码阶段时附带二维码与登录过的账号。

        Args:
            should_load_qrcode: 是否加载二维码与登录过的账号（页面轮询只要阶段，传 False）。
            is_password_device: 当前设备类型走账号密码登录：不取二维码，只加载登录过的账号。
        """
        stage_view = await self._stage_view(should_load_qrcode, is_password_device)
        return replace(stage_view, password=await self._client.password_status())

    async def _stage_view(self, should_load_qrcode: bool, is_password_device: bool = False) -> QqLoginView:
        try:
            status = await self._client.get_auth_token_status()
        except LlbotUnreachableError:
            return QqLoginView(QqLoginStage.UNREACHABLE)
        except LlbotLockedError as e:
            return QqLoginView(QqLoginStage.WEBUI_LOCKED, locked_minutes=e.remaining_minutes)
        except LlbotPasswordRequiredError:
            return QqLoginView(QqLoginStage.WEBUI_PASSWORD_REQUIRED)
        except LlbotPasswordRejectedError:
            return QqLoginView(QqLoginStage.WEBUI_PASSWORD_REJECTED)
        except LlbotRequestError as e:
            logger.warning("llbot auth token status failed, status=%d", e.status_code)
            return QqLoginView(QqLoginStage.UNREACHABLE, message=_clean_message(e.message), is_llbot_responding=True)
        message = _clean_message(str(status.get("loginError") or status.get("message") or ""))
        validation = str(status.get("validation") or "")
        token = {"has_auth_token": bool(status.get("hasToken")), "token_validation": validation}
        if status.get("online"):
            return replace(await self._online_view(), **token)
        if not status.get("hasToken") or validation in TOKEN_REJECTED_VALIDATIONS:
            return QqLoginView(QqLoginStage.NEED_AUTH_TOKEN, message=message, **token)
        if validation != AuthTokenValidation.VALID:
            return QqLoginView(QqLoginStage.CHECKING_AUTH_TOKEN, message=message, **token)
        if not should_load_qrcode:
            return QqLoginView(QqLoginStage.NEED_SCAN, message=message, **token)
        if is_password_device:
            return QqLoginView(
                QqLoginStage.NEED_SCAN,
                message=message,
                quick_accounts=await self._load_quick_accounts(),
                is_password_device=True,
                **token,
            )
        qrcode, expire_seconds = await self._load_qrcode_with_backoff()
        return QqLoginView(
            QqLoginStage.NEED_SCAN,
            message=message,
            qrcode=qrcode,
            qrcode_expire_seconds=expire_seconds,
            quick_accounts=await self._load_quick_accounts(),
            qrcode_error="" if qrcode else self._qrcode_error,
            is_sign_rejected_suspected=not qrcode and self._qrcode_failures >= SIGN_REJECTED_HINT_FAILURES,
            **token,
        )

    async def submit_auth_token(self, token: str, is_replace_confirmed: bool = False) -> None:
        """把 Auth Token 直接交给这一个 LLBot，不经 note-cue 保存。

        页面走 ``QqTokenService.save``（按账号加密保存，再下发到全部槽位），不调用这里。
        LLBot 收到后保存并重新校验；已登录时不会断开当前登录，新 Token 在下次登录或断线重连时才用上。
        为防误操作，已登录时必须勾选确认。

        Args:
            token: Auth Token，不记日志。
            is_replace_confirmed: 用户已勾选「确认更换」。

        Raises:
            ReplaceConfirmationRequiredError: 已登录而没有勾选确认。
            LlbotError: LLBot 不可达或拒绝。
        """
        if not is_replace_confirmed:
            status = await self._client.get_auth_token_status()
            if status.get("online"):
                raise ReplaceConfirmationRequiredError("auth token replacement while online needs confirmation")
        await self._client.set_auth_token(token)
        logger.info("llbot auth token submitted")

    async def refresh_qrcode(self) -> None:
        """要求 LLBot 换一张新的登录二维码（用户手动触发，不受失败退避限制）。

        Raises:
            LlbotError: LLBot 不可达或拉码失败。
        """
        try:
            await self._client.get_login_qrcode(should_refresh=True)
        except LlbotError as e:
            self._record_qrcode_failure(e)
            raise
        self._record_qrcode_success()

    async def quick_login(self, index: int) -> None:
        """用第 ``index`` 个登录过的账号免扫码登录。

        Raises:
            InvalidInputError: 序号超出范围。
            LlbotError: LLBot 不可达或登录失败。
        """
        accounts = await self._load_quick_accounts()
        if not 0 <= index < len(accounts):
            raise InvalidInputError(f"quick login index out of range: {index}")
        await self._client.quick_login(accounts[index].uin)
        logger.info("llbot quick login requested, index=%d", index)

    async def logout(self) -> None:
        """退出当前账号，之后可以扫码登录其他账号。

        Raises:
            LlbotError: LLBot 不可达或退出失败。
        """
        await self._client.logout()
        logger.info("llbot logout requested")

    async def _online_view(self) -> QqLoginView:
        try:
            info = await self._client.get_login_info()
        except LlbotError as e:
            logger.warning("llbot login info failed: %s", type(e).__name__)
            return QqLoginView(QqLoginStage.ONLINE)
        uin = str(info.get("uin") or "")
        return QqLoginView(
            QqLoginStage.ONLINE, uin=uin if QQ_UIN_PATTERN.fullmatch(uin) else "", nick=str(info.get("nick") or "")
        )

    async def _load_qrcode_with_backoff(self) -> tuple[str, int]:
        """页面加载时取码；上次失败后的退避期内不再请求 LLBot，避免失败时被反复重载放大成高频请求。"""
        if self._clock() < self._qrcode_retry_at:
            return "", 0
        try:
            data = await self._client.get_login_qrcode(False)
        except LlbotError as e:
            self._record_qrcode_failure(e)
            return "", 0
        image = str(data.get("pngBase64QrcodeData") or "")
        is_valid = len(image) <= MAX_QRCODE_DATA_URL_LENGTH and QRCODE_DATA_URL_PATTERN.fullmatch(image) is not None
        if not is_valid:
            logger.warning("llbot returned an unexpected qrcode payload, length=%d", len(image))
            return "", 0
        expire = data.get("expireTime")
        expire_seconds = expire if isinstance(expire, int) and not isinstance(expire, bool) and expire > 0 else 0
        if 0 < expire_seconds < QRCODE_MIN_EXPIRE_SECONDS:
            self._record_qrcode_failure(None)
            return "", 0
        self._record_qrcode_success()
        return image, expire_seconds

    def _record_qrcode_failure(self, error: LlbotError | None) -> None:
        self._qrcode_failures += 1
        backoff = QRCODE_RETRY_BASE_SECONDS * 2 ** (self._qrcode_failures - 1)
        self._qrcode_retry_at = self._clock() + min(backoff, QRCODE_RETRY_MAX_SECONDS)
        if error is None:
            self._qrcode_error = QRCODE_STALE_MESSAGE
        else:
            message = error.message if isinstance(error, LlbotRequestError) else ""
            self._qrcode_error = _clean_message(message)
        logger.warning(
            "llbot login qrcode unavailable: %s, failures=%d",
            type(error).__name__ if error else "stale",
            self._qrcode_failures,
        )

    def _record_qrcode_success(self) -> None:
        self._qrcode_failures = 0
        self._qrcode_retry_at = 0.0
        self._qrcode_error = ""

    async def _load_quick_accounts(self) -> tuple[QuickLoginAccount, ...]:
        try:
            data = await self._client.get_quick_login_list()
        except LlbotError as e:
            logger.info("llbot quick login list unavailable: %s", type(e).__name__)
            return ()
        raw = data.get("LocalLoginInfoList")
        if not isinstance(raw, list):
            return ()
        accounts = [
            QuickLoginAccount(str(entry.get("uin")), str(entry.get("nickName") or ""))
            for entry in raw[:MAX_QUICK_LOGIN_ACCOUNTS]
            if isinstance(entry, dict) and QQ_UIN_PATTERN.fullmatch(str(entry.get("uin") or ""))
        ]
        return tuple(accounts)


@dataclass(frozen=True, slots=True)
class QqWizardStepView:
    """步骤条上的一步。

    Attributes:
        step: 哪一步。
        number: 从 1 开始的序号。
        status: 已完成、当前或锁定。
        is_expanded: 页面上是否展开这一步的内容。
    """

    step: QqWizardStep
    number: int
    status: QqStepStatus
    is_expanded: bool


@dataclass(frozen=True, slots=True)
class QqWizardView:
    """「QQ 接入」页的步骤引导。

    Attributes:
        current: 按 LLBot 当前状态应该做的一步。
        expanded: 页面上展开的一步：通常是 ``current``，用户回看已完成的步骤时是那一步。
        steps: 全部步骤，按页面顺序。
        is_manage_open: 已登录时「管理」区域是否默认展开（用户要更换 Token 或查看设备类型）。
    """

    current: QqWizardStep
    expanded: QqWizardStep
    steps: tuple[QqWizardStepView, ...]
    is_manage_open: bool = False


def current_wizard_step(login: QqLoginView, device: QqDeviceView | None) -> QqWizardStep:
    """按 LLBot 的当前状态算出该做哪一步。

    设备类型默认沿用 LLBot 当前的类型：只有类型未知、或当前 Auth Token 不支持它时才停在「选择登录设备」，
    否则直接进入「登录」，用户可以回看这一步换类型。

    Args:
        login: 登录状态。
        device: 设备类型；LLBot 不可用时为 None。

    Returns:
        当前步骤。
    """
    if login.stage in DEVICE_HIDDEN_STAGES:
        return QqWizardStep.CONNECT
    if login.stage in TOKEN_STAGES:
        return QqWizardStep.TOKEN
    if login.stage == QqLoginStage.ONLINE:
        return QqWizardStep.DONE
    if device is not None and device.needs_choice:
        return QqWizardStep.DEVICE
    return QqWizardStep.LOGIN


def build_wizard(
    login: QqLoginView, device: QqDeviceView | None, requested: QqWizardStep | None = None
) -> QqWizardView:
    """生成步骤引导：当前步骤之前的为已完成，之后的为锁定。

    Args:
        login: 登录状态。
        device: 设备类型；LLBot 不可用时为 None。
        requested: 用户想回看的步骤（查询参数，已按枚举白名单解析）；只有已完成的步骤可以回看，
            其余（当前步骤、锁定的步骤）忽略。已登录时 Token 与设备类型改为展开「管理」区域。

    Returns:
        步骤引导的展示数据。
    """
    current = current_wizard_step(login, device)
    current_index = WIZARD_STEPS.index(current)
    is_reviewable = requested is not None and WIZARD_STEPS.index(requested) < current_index
    is_manage_open = is_reviewable and current == QqWizardStep.DONE and requested in MANAGED_WHILE_ONLINE_STEPS
    expanded = requested if is_reviewable and not is_manage_open and requested is not None else current
    steps = tuple(
        QqWizardStepView(step, index + 1, _step_status(index, current_index), step == expanded)
        for index, step in enumerate(WIZARD_STEPS)
    )
    return QqWizardView(current, expanded, steps, is_manage_open)


def _step_status(index: int, current_index: int) -> QqStepStatus:
    if index < current_index:
        return QqStepStatus.DONE
    if index == current_index:
        return QqStepStatus.CURRENT
    return QqStepStatus.LOCKED
