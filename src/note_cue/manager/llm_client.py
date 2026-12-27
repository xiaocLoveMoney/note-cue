"""DeepSeek 模型调用封装（OpenAI SDK 兼容接口）。

多用户：``CompleterFactory.for_user(user_id)`` 给出该用户的客户端。生产环境用 ``UserLlmClients``：
每次调用前现取该用户的模型配置，接口地址过 ``EgressPolicy``，HTTP 客户端从 ``UserHttpClients`` 取
（配了代理就只走代理，代理不通直接失败，不回落直连）。
"""

from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Protocol

import httpx
import openai
from openai import AsyncOpenAI

from note_cue.consts.egress_consts import MAX_USER_HTTP_CLIENTS
from note_cue.consts.llm_consts import (
    JSON_RESPONSE_FORMAT,
    MAX_OUTPUT_TOKENS,
    REQUEST_TIMEOUT_SECONDS,
    SDK_MAX_RETRIES,
    TEMPERATURE,
    THINKING_DISABLED_BODY,
)
from note_cue.manager.egress import EgressError, EgressPolicy


class LlmError(Exception):
    """模型调用失败（网络、鉴权、限流、服务端错误）。"""


class LlmNotConfiguredError(LlmError):
    """没有配置 API Key，未发起调用。"""


class LlmEgressDeniedError(LlmError):
    """模型接口地址或该用户的出口代理不被允许（指向内网等），未发起调用。"""


@dataclass(frozen=True, slots=True)
class LlmConfig:
    """模型连接参数。``api_key`` 不参与 repr，打印对象不会泄露。"""

    api_key: str = field(repr=False)
    base_url: str
    model: str


UserLlmConfigProvider = Callable[[int], Awaitable[LlmConfig]]
"""``user_id -> 该用户当前的模型配置``，通常是 ``UserSettingsService.get_llm_config``。"""
HttpClientProvider = Callable[[int], Awaitable[httpx.AsyncClient]]
"""``user_id -> 该用户出口对应的 HTTP 客户端``，通常是 ``UserHttpClients.for_user``；调用方不关闭它。"""
TrustProvider = Callable[[int], Awaitable[bool]]
"""``user_id -> 是否 owner``（owner 的地址不受内网限制），通常是 ``UserSettingsService.is_trusted``。"""


@dataclass(frozen=True, slots=True)
class LlmCompletion:
    """一次调用的返回内容与用量。"""

    content: str
    model: str
    cache_hit_tokens: int
    cache_miss_tokens: int
    completion_tokens: int


class JsonCompleter(Protocol):
    """JSON 模式补全接口，便于测试替换。"""

    model: str

    async def complete_json(self, system_prompt: str, user_prompt: str) -> LlmCompletion:
        """发送一轮对话并要求返回 JSON 对象。"""
        ...


class CompleterFactory(Protocol):
    """按用户给出模型客户端。"""

    def for_user(self, user_id: int) -> JsonCompleter:
        """该用户的模型客户端；配置在每次调用时现取，返回的对象可以长期持有。"""
        ...


class SharedCompleterFactory:
    """所有用户共用同一个客户端：测试里的假客户端、评测脚本。"""

    def __init__(self, completer: JsonCompleter) -> None:
        """
        Args:
            completer: 共用的模型客户端。
        """
        self._completer = completer

    def for_user(self, user_id: int) -> JsonCompleter:
        """不论哪个用户都返回同一个客户端。"""
        return self._completer


class LlmClient:
    """DeepSeek JSON 模式客户端：关闭 thinking、温度 0、限制输出长度。"""

    def __init__(self, api_key: str, base_url: str, model: str, http_client: httpx.AsyncClient | None = None) -> None:
        """
        Args:
            api_key: DeepSeek API Key。
            base_url: API 地址。
            model: 模型名，如 ``deepseek-flash``。
            http_client: 外部管理的 HTTP 客户端（按用户的代理）；为 None 时由 SDK 自建。
                外部传入的客户端不由本对象关闭。
        """
        self.model = model
        self._owns_http_client = http_client is None
        self._client = AsyncOpenAI(
            api_key=api_key,
            base_url=base_url,
            timeout=REQUEST_TIMEOUT_SECONDS,
            max_retries=SDK_MAX_RETRIES,
            http_client=http_client,
        )

    async def complete_json(self, system_prompt: str, user_prompt: str) -> LlmCompletion:
        """调用模型。

        Returns:
            返回内容（可能为空白，由调用方重试）与用量。

        Raises:
            LlmError: 调用失败。
        """
        try:
            response = await self._client.chat.completions.create(
                model=self.model,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                response_format=JSON_RESPONSE_FORMAT,
                max_tokens=MAX_OUTPUT_TOKENS,
                temperature=TEMPERATURE,
                extra_body=THINKING_DISABLED_BODY,
            )
        except openai.APIError as e:
            raise LlmError(f"deepseek request failed: {type(e).__name__}") from e
        content = response.choices[0].message.content if response.choices else ""
        usage = response.usage
        prompt_tokens = usage.prompt_tokens if usage else 0
        # DeepSeek 在 usage 中额外返回 prompt_cache_hit_tokens / prompt_cache_miss_tokens
        cache_hit = int(getattr(usage, "prompt_cache_hit_tokens", 0) or 0)
        cache_miss = int(getattr(usage, "prompt_cache_miss_tokens", prompt_tokens - cache_hit) or 0)
        return LlmCompletion(
            content=content or "",
            model=response.model or self.model,
            cache_hit_tokens=cache_hit,
            cache_miss_tokens=cache_miss,
            completion_tokens=usage.completion_tokens if usage else 0,
        )

    async def close(self) -> None:
        """关闭底层 HTTP 连接；外部传入的 HTTP 客户端留给它的管理者关闭。"""
        if self._owns_http_client:
            await self._client.close()


@dataclass(slots=True)
class _CachedLlmClient:
    config: LlmConfig
    http_client: httpx.AsyncClient
    client: LlmClient


class _UserCompleter:
    """``UserLlmClients.for_user`` 的返回值：绑定一个用户，每次调用现取配置。"""

    def __init__(self, clients: "UserLlmClients", user_id: int) -> None:
        self._clients = clients
        self._user_id = user_id
        self.model = ""

    async def complete_json(self, system_prompt: str, user_prompt: str) -> LlmCompletion:
        """按该用户当前的配置调用模型。

        Raises:
            LlmNotConfiguredError: 该用户没有配置 API Key。
            LlmEgressDeniedError: 接口地址或代理不被允许。
            LlmError: 调用失败（含代理连不上）。
        """
        completion = await self._clients.complete(self._user_id, system_prompt, user_prompt)
        self.model = completion.model
        return completion


class UserLlmClients:
    """按用户的模型客户端（实现 ``CompleterFactory``）。

    每次调用前现取该用户的模型配置；非 owner 的接口地址每次使用前都过 ``EgressPolicy``；
    HTTP 客户端从 ``UserHttpClients`` 取，配了代理的用户只走代理。SDK 客户端按用户缓存，
    配置或 HTTP 客户端变了就换新的；总数有上限，按最近使用淘汰（SDK 客户端不持有连接，丢弃即可）。
    """

    def __init__(
        self,
        config_provider: UserLlmConfigProvider,
        http_clients: HttpClientProvider,
        policy: EgressPolicy,
        trust_provider: TrustProvider,
        *,
        capacity: int = MAX_USER_HTTP_CLIENTS,
    ) -> None:
        """
        Args:
            config_provider: ``user_id -> LlmConfig``。
            http_clients: ``user_id -> HTTP 客户端``（按该用户的代理）。
            policy: 出站地址校验。
            trust_provider: ``user_id -> 是否 owner``。
            capacity: 缓存的 SDK 客户端上限。
        """
        self._config_provider = config_provider
        self._http_clients = http_clients
        self._policy = policy
        self._trust_provider = trust_provider
        self._capacity = capacity
        self._cache: OrderedDict[int, _CachedLlmClient] = OrderedDict()

    def for_user(self, user_id: int) -> JsonCompleter:
        """该用户的模型客户端。"""
        return _UserCompleter(self, user_id)

    async def complete(self, user_id: int, system_prompt: str, user_prompt: str) -> LlmCompletion:
        """以该用户的配置与出口调用模型。

        Raises:
            LlmNotConfiguredError: 该用户没有配置 API Key。
            LlmEgressDeniedError: 接口地址或代理不被允许（指向内网、代理地址无法解析等）。
            LlmError: 调用失败（含代理连不上）。
        """
        config = await self._config_provider(user_id)
        if not config.api_key:
            raise LlmNotConfiguredError("llm api key is not configured")
        is_trusted = await self._trust_provider(user_id)
        try:
            await self._policy.check_url(config.base_url, is_trusted=is_trusted)
            http_client = await self._http_clients(user_id)
        except EgressError as e:
            raise LlmEgressDeniedError(f"llm egress denied: {type(e).__name__}") from e
        client = self._client_for(user_id, config, http_client)
        return await client.complete_json(system_prompt, user_prompt)

    def _client_for(self, user_id: int, config: LlmConfig, http_client: httpx.AsyncClient) -> LlmClient:
        cached = self._cache.get(user_id)
        if cached is not None and cached.config == config and cached.http_client is http_client:
            self._cache.move_to_end(user_id)
            return cached.client
        client = LlmClient(config.api_key, config.base_url, config.model, http_client)
        self._cache[user_id] = _CachedLlmClient(config, http_client, client)
        self._cache.move_to_end(user_id)
        while len(self._cache) > self._capacity:
            self._cache.popitem(last=False)
        return client

    async def close(self) -> None:
        """丢弃缓存的 SDK 客户端；HTTP 客户端由 ``UserHttpClients`` 关闭。"""
        self._cache.clear()
