"""DeepSeek 模型调用封装（OpenAI SDK 兼容接口）。"""

from dataclasses import dataclass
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
