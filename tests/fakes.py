"""测试替身：可编排返回值的假模型客户端。"""

import json
from typing import Any

from note_cue.manager.llm_client import LlmCompletion, LlmError

DEFAULT_JUDGEMENT: dict[str, Any] = {
    "is_relevant": True,
    "confidence": 0.9,
    "category": "meeting",
    "title": "班会",
    "summary": "开班会",
    "start_time": None,
    "deadline": None,
    "location": None,
    "action_required": None,
    "reason": "测试",
}


def completion(content: str) -> LlmCompletion:
    return LlmCompletion(
        content=content, model="fake", cache_hit_tokens=100, cache_miss_tokens=200, completion_tokens=50
    )


class ScriptedCompleter:
    """按顺序返回预设内容；元素为 Exception 时抛出，耗尽后重复最后一个。"""

    model = "fake"

    def __init__(self, script: list[str | Exception]) -> None:
        self.script = script
        self.calls: list[tuple[str, str]] = []

    async def complete_json(self, system_prompt: str, user_prompt: str) -> LlmCompletion:
        self.calls.append((system_prompt, user_prompt))
        item = self.script[min(len(self.calls) - 1, len(self.script) - 1)]
        if isinstance(item, Exception):
            raise item
        return completion(item)


class RuleCompleter:
    """根据消息内容返回判断的假模型：用于端到端测试。"""

    model = "fake"

    def __init__(self, rules: dict[str, dict[str, Any]], default: dict[str, Any] | None = None) -> None:
        self.rules = rules
        self.default = default or {**DEFAULT_JUDGEMENT, "is_relevant": False, "confidence": 0.95, "title": "闲聊"}
        self.calls = 0

    async def complete_json(self, system_prompt: str, user_prompt: str) -> LlmCompletion:
        self.calls += 1
        text = json.loads(user_prompt)["消息内容"]
        for keyword, judgement in self.rules.items():
            if keyword in text:
                return completion(json.dumps(judgement, ensure_ascii=False))
        return completion(json.dumps(self.default, ensure_ascii=False))


__all__ = ["DEFAULT_JUDGEMENT", "LlmError", "RuleCompleter", "ScriptedCompleter", "completion"]
