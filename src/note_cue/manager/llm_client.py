"""DeepSeek 模型调用封装（OpenAI SDK 兼容接口）。"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Protocol

import openai
from openai import AsyncOpenAI

from note_cue.consts.llm_consts import (
    JSON_RESPONSE_FORMAT,
    MAX_OUTPUT_TOKENS,
    REQUEST_TIMEOUT_SECONDS,
    SDK_MAX_RETRIES,
    TEMPERATURE,
    THINKING_DISABLED_BODY,
)


class LlmError(Exception):
    """模型调用失败（网络、鉴权、限流、服务端错误）。"""


class LlmNotConfiguredError(LlmError):
    """没有配置 API Key，未发起调用。"""


@dataclass(frozen=True, slots=True)
class LlmConfig:
    """模型连接参数。``api_key`` 不参与 repr，打印对象不会泄露。"""

    api_key: str = field(repr=False)
    base_url: str
    model: str


LlmConfigProvider = Callable[[], Awaitable[LlmConfig]]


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


class LlmClient:
    """DeepSeek JSON 模式客户端：关闭 thinking、温度 0、限制输出长度。"""

    def __init__(self, api_key: str, base_url: str, model: str) -> None:
        """
        Args:
            api_key: DeepSeek API Key（来自环境变量）。
            base_url: API 地址。
            model: 模型名，如 ``deepseek-flash``。
        """
        self.model = model
        self._client = AsyncOpenAI(
            api_key=api_key, base_url=base_url, timeout=REQUEST_TIMEOUT_SECONDS, max_retries=SDK_MAX_RETRIES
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
        """关闭底层 HTTP 连接。"""
        await self._client.close()


class ReloadingLlmClient:
    """每次调用前读取当前配置；看板上改了 Key、地址或模型后，下一次调用自动换用新客户端。"""

    def __init__(self, provider: LlmConfigProvider) -> None:
        """
        Args:
            provider: 返回当前模型配置。
        """
        self._provider = provider
        self._config: LlmConfig | None = None
        self._client: LlmClient | None = None
        self.model = ""

    async def complete_json(self, system_prompt: str, user_prompt: str) -> LlmCompletion:
        """按当前配置调用模型。

        Raises:
            LlmNotConfiguredError: 没有配置 API Key。
            LlmError: 调用失败。
        """
        client = await self._current_client()
        return await client.complete_json(system_prompt, user_prompt)

    async def _current_client(self) -> LlmClient:
        config = await self._provider()
        if not config.api_key:
            raise LlmNotConfiguredError("llm api key is not configured")
        if self._client is not None and config == self._config:
            return self._client
        if self._client is not None:
            await self._client.close()
        self._client = LlmClient(config.api_key, config.base_url, config.model)
        self._config = config
        self.model = config.model
        return self._client

    async def close(self) -> None:
        """关闭当前客户端。"""
        if self._client is not None:
            await self._client.close()
            self._client = None
