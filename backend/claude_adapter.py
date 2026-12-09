"""
Claude 适配器：官方 anthropic Python SDK，Messages API + 流式输出，API Key 来自环境变量 ANTHROPIC_API_KEY。
绝不使用 Claude 个人订阅账号。以后要换成 claude-agent-sdk，只需另写一个实现同样 stream() 接口的类。
"""
import os

# 客户可选的模型白名单（2026-12 Anthropic 文档：不带日期的 ID 本身即固定版本）。价格在 ledger.PRICES。
# 三个模型默认都开自适应思考，请求里不传 thinking / budget_tokens / 采样参数 / tool_choice，三者都兼容。
MODELS = {
    "claude-opus-5-5": {"name": "Claude Opus 5.5", "tag": "最强", "desc": "推理最深，适合复杂想法和多轮细调"},
    "claude-sonnet-5-5": {"name": "Claude Sonnet 5.5", "tag": "均衡", "desc": "效果和价格兼顾，日常首选"},
    "claude-haiku-5-5": {"name": "Claude Haiku 5.5", "tag": "最快最省", "desc": "响应最快、最便宜，适合简单改参数"},
}
DEFAULT_MODEL = "claude-sonnet-5-5"


class ClaudeNotConfigured(RuntimeError):
    pass


class ClaudeAdapter:
    def __init__(self, model: str = DEFAULT_MODEL):
        if model not in MODELS:
            raise ValueError(f"不支持的模型：{model}")
        key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
        if not key:
            raise ClaudeNotConfigured("服务器未配置 ANTHROPIC_API_KEY，AI 功能暂不可用")
        try:
            import anthropic
        except ImportError:
            raise ClaudeNotConfigured("后端缺少 anthropic 依赖包，AI 功能暂不可用")
        self._client = anthropic.AsyncAnthropic(api_key=key, max_retries=2, timeout=180.0)
        self.model = model

    @staticmethod
    def _system(text: str):
        return [{"type": "text", "text": text, "cache_control": {"type": "ephemeral"}}]

    async def count_input_tokens(self, system: str, messages: list):
        try:
            r = await self._client.messages.count_tokens(model=self.model, system=self._system(system), messages=messages)
            return int(r.input_tokens)
        except Exception:
            return None

    async def stream(self, *, system: str, messages: list, max_tokens: int, json_schema: dict | None = None):
        """依次 yield ("delta", 文本片段) ……，最后 yield ("final", {text, stop_reason, usage, request_id})。"""
        kwargs = dict(model=self.model, max_tokens=max_tokens, system=self._system(system), messages=messages)
        if json_schema is not None:
            kwargs["extra_body"] = {"output_config": {"format": {"type": "json_schema", "schema": json_schema}}}
        async with self._client.messages.stream(**kwargs) as s:
            async for ev in s:
                if getattr(ev, "type", "") == "text":
                    yield ("delta", ev.text)
            final = await s.get_final_message()
        u = final.usage
        yield ("final", {
            "text": "".join(b.text for b in final.content if getattr(b, "type", "") == "text"),
            "stop_reason": final.stop_reason,
            "request_id": getattr(final, "_request_id", None),
            "usage": {
                "input_tokens": u.input_tokens or 0,
                "output_tokens": u.output_tokens or 0,
                "cache_creation_input_tokens": getattr(u, "cache_creation_input_tokens", 0) or 0,
                "cache_read_input_tokens": getattr(u, "cache_read_input_tokens", 0) or 0,
            },
        })


def get_adapter(model: str = DEFAULT_MODEL) -> ClaudeAdapter:
    return ClaudeAdapter(model)
