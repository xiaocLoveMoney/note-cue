"""DeepSeek 调用相关常量（参数已于 2026-12-11 对照 api-docs.deepseek.com 核对）。"""

from decimal import Decimal

DEFAULT_LLM_BASE_URL = "https://api.deepseek.com"
DEFAULT_LLM_MODEL = "deepseek-flash"
JSON_RESPONSE_FORMAT = {"type": "json_object"}
THINKING_DISABLED_BODY = {"thinking": {"type": "disabled"}}
"""分类任务关闭 thinking 以省钱提速；OpenAI SDK 需经 extra_body 传入。"""

MAX_OUTPUT_TOKENS = 800
MAX_CLASSIFY_ATTEMPTS = 3
"""空白内容或校验失败时的总尝试次数（DeepSeek 文档提示 JSON 模式偶发返回空白）。"""
REQUEST_TIMEOUT_SECONDS = 30.0
SDK_MAX_RETRIES = 2
FEW_SHOT_LIMIT = 6
TEMPERATURE = 0.0

TOKENS_PER_PRICE_UNIT = 1_000_000
# 按高峰价估算，宁可高估；单位：美元 / 百万 token
PRICE_INPUT_CACHE_HIT_USD = Decimal("0.006")
PRICE_INPUT_CACHE_MISS_USD = Decimal("0.3")
PRICE_OUTPUT_USD = Decimal("1.2")
MICRO_USD_PER_USD = 1_000_000
DEFAULT_DAILY_BUDGET_USD = Decimal("1.0")
