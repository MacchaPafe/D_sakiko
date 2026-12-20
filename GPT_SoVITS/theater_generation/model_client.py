"""生成阶段共用的模型连接、取消与用量记录。"""
from __future__ import annotations

from threading import Lock
from time import monotonic

from llm.client import generate
from llm.errors import LLMError
from llm.types import CancellationToken, LLMConfig, LLMRequest, LLMResult


class ModelClient:
    """每轮生成或重试独享一个客户端，导演任务只共享取消信号和本轮用量。"""

    def __init__(self, config: LLMConfig, transport, cancel: CancellationToken | None, options: dict):
        """保存显式传入的连接快照，避免在后台线程读取 Qt 全局配置。"""
        self.config = config
        self.transport = transport
        self.cancel = cancel or CancellationToken()
        self.options = dict(options)
        self.results: list[LLMResult] = []
        self.lock = Lock()
        self.on_request = None

    def check(self) -> None:
        """用户取消优先于超时降级，防止取消后的迟到结果被当成可保存剧本。"""
        if self.cancel.cancelled:
            raise LLMError("cancelled", "生成已取消")

    def call(self, stage: str, messages: list[dict]) -> LLMResult:
        """调用统一 LLM 客户端，给每次请求独立计时，保留有用量的格式错误响应。"""
        self.check()
        request = LLMRequest(messages, options=dict(self.options), cache_debug_phase=stage)
        # 传输层的读超时可能随流式分片刷新，额外限制整次调用的等待时间。
        deadline = monotonic() + self.config.timeout
        token = CancellationToken(lambda: self.cancel.cancelled or monotonic() >= deadline)
        # 以独立标识追踪同一导演的并发批次，排队时间不计入慢请求提示。
        ticket = object()
        if self.on_request:
            self.on_request(ticket, stage)
        try:
            result = generate(request, self.config, token, transport=self.transport)
        except LLMError as error:
            self.check()
            if error.code == "cancelled" and monotonic() >= deadline:
                raise LLMError("timeout", "模型请求超时") from error
            raise
        finally:
            if self.on_request:
                self.on_request(ticket, None)
        with self.lock:
            self.results.append(result)
        self.check()
        if monotonic() >= deadline:
            raise LLMError("timeout", "模型请求超时")
        if result.finish_reason not in ("stop", "completed") or result.tool_calls:
            raise LLMError("incomplete", "模型响应未完成或被截断，请调整篇幅后重试")
        return result


def error_message(exc: Exception) -> str:
    """为用户提供可操作的错误说明，不展示原始服务端报文或凭据。"""
    if isinstance(exc, LLMError):
        if exc.code in ("context_too_long", "request_too_large"):
            return "剧本全文超出当前模型的输入限制，请更换支持更长上下文的模型"
        if exc.code == "timeout":
            return "模型请求超时"
        if exc.code == "rate_limit":
            return "模型请求被限流，请稍后重试"
    return str(exc) or type(exc).__name__
