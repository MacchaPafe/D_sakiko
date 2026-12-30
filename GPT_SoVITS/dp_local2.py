from __future__ import annotations

import re
import time,os
import uuid
import threading
import textwrap
from pathlib import Path

import json
from collections.abc import Callable
from queue import Empty, Queue
from typing import Optional, Protocol, Sequence, TYPE_CHECKING

if TYPE_CHECKING:
    import litellm
    from rag.worldbook.runtime.service import WorldbookConversationService

from qconfig import create_d_sakiko_config_snapshot, d_sakiko_config, THIRD_PARTY_OPENAI_COMPAT_PROVIDER_IDS
from llm.errors import LLMError
from llm.deepseek_chat import TOOL_CONFLICT, WEB_TOOLS, supports_chat_tools, web_displays
from llm_model_utils import ensure_openai_compatible_model
from llm_request_settings import request_timeout
from character import CharacterAttributes
from chat.system_prompt import compose_system_prompt
from log import get_logger

from chat.chat import (
    AttachmentSerializationContext,
    Chat,
    Message,
    ChatManager,
    MessageAttachment,
)
from chat.attachments import (
    chat_attachment_dir,
    import_image_attachment,
    model_supports_image_upload,
    resolve_attachment_path,
)
from chat.remote_attachments import (
    DEEPSEEK_FILE_IMAGE_TOKEN_COST,
    DeepSeekFileServiceConfig,
    MissingLocalAttachmentError,
    RemoteAttachmentManager,
    RemoteAttachmentError,
    build_deepseek_file_service_config,
)
from chat.chat_meta import ToolCallHistoryRecordMeta, ToolCallRecordMeta
from chat.model_token_usage import count_message_tokens, resolve_model_input_token_limit
from chat.rolling_summary import (
    DEFAULT_ROLLING_SUMMARY_TRIGGER_RATIO,
    SUMMARY_FAILURE_COOLDOWN_SECONDS,
    build_llm_query_with_rolling_summary,
    build_rolling_summary_update,
    context_reaches_summary_threshold,
    rolling_summary_token_budget,
    rolling_summary_validation_error,
    set_rolling_summary,
    trim_messages_for_emergency,
    trim_messages_with_sliding_window,
)
from chat.tool_calling import AgentRunResult, PLAYBACK_TOOLS, ToolCallingAgentRuntime
from chat.theater_draft import WRITING_TOOLS
from emotion_enum import EmotionEnum
from performance_types import PerformanceSelection, performance_payload
from chat.output_contract import build_output_contract
from chat.dialogue_stream import FirstDialogueSegment
from llm.types import CancellationToken, LLMTextObserver
from live2d_support.performance_catalog import PerformanceCatalog
from rag.worldbook.runtime.models import DirectWorldbookContext, WorldbookTurnSnapshot
from rag.worldbook.runtime import (
    WorldbookIndexReadinessState,
    create_worldbook_conversation_service,
)
from rag.worldbook.runtime.tools import WorldbookToolSession
from rag.worldbook.runtime.diagnostics import (
    WorldbookDiagnosticCollector,
    WorldbookDiagnosticStore,
)
from deepseek_prompt_cache_debug import CACHE_DEBUG_PHASE_KEY, log_prompt_cache_usage
from llm_provider.modelscope import (
    ModelScopeQuotaExceededError,
    ModelScopeRateLimitKind,
    classify_rate_limit,
    extract_error_headers,
    parse_quota_headers,
    parse_retry_after_seconds,
)

TOOL_CALL_START_EVENT_PREFIX = "__TOOL_CALL_START__:"
TOOL_CALL_UPDATE_EVENT_PREFIX = "__TOOL_CALL_UPDATE__:"
NO_AUDIO_TEXT_EVENT_PREFIX = "__NO_AUDIO_TEXT__:"
LOTTERY_UI_EVENT_PREFIX = "__LOTTERY_UI_CMD__:"
MODELSCOPE_MAX_RATE_LIMIT_RETRIES = 2
MODELSCOPE_MAX_RETRY_DELAY_SECONDS = 5.0
logger = get_logger(__name__)


class _QueueWriter(Protocol):
    """
    支持写入事件的队列协议。
    """

    def put(self, item: object) -> None:
        """
        向队列写入一条事件。
        """
        ...


class _TextGeneratingQueue(Protocol):
    """
    支持非阻塞清理文本生成标志的队列协议。
    """

    def get_nowait(self) -> object:
        """
        非阻塞读取一条生成标志。
        """
        ...


def completion(**kwargs: object) -> object:
    """兼容现有调用点，把显式请求转换为统一 LLM 接口。"""
    from llm.client import generate
    from llm.types import LLMConfig, LLMRequest
    phase = str(kwargs.pop(CACHE_DEBUG_PHASE_KEY, "unknown"))
    provider = str(kwargs.pop("_provider_id", "custom"))
    protocol = str(kwargs.pop("_protocol", "chat-completions"))
    cancel = kwargs.pop("_cancel", None)
    config = LLMConfig(provider, str(kwargs.pop("model", "")), str(kwargs.pop("api_key", "")),
                       str(kwargs.pop("base_url", "") or ""), protocol,
                       float(kwargs.pop("timeout", 30)), bool(kwargs.pop("_sdk_chat", False)),
                       route=str(kwargs.pop("_route", "standard")), account_id=str(kwargs.pop("_account_id", "")))
    conversation_id = str(kwargs.pop("_conversation_id", ""))
    messages = kwargs.pop("messages", [])
    tools = kwargs.pop("tools", None)
    choice = kwargs.pop("tool_choice", "auto")
    observer = kwargs.pop("_text_observer", None)
    request = LLMRequest(
        messages, tools or [], choice, dict(kwargs),
        conversation_id=conversation_id, cache_debug_phase=phase,
        text_observer=observer if isinstance(observer, LLMTextObserver) else None,
    )
    result = generate(request, config, cancel if isinstance(cancel, CancellationToken) else None)
    log_prompt_cache_usage(result, {"model": config.model, CACHE_DEBUG_PHASE_KEY: phase}, logger)
    return result


class DSLocalAndVoiceGen:
    def __init__(self,characters: Sequence[CharacterAttributes], chat_manager: ChatManager):
        self.character_list = characters
        self.chat_manager = chat_manager
        self.character_by_name: dict[str, CharacterAttributes] = {
            character.character_name: character for character in self.character_list
        }
        self.current_chat_id = self.chat_manager.ensure_default_single_character_chat(self.character_list).chat_id

        # 语音输出的语言
        self.audio_language = ["中英混合", "日英混合"]
        self.audio_language_choice = self.audio_language[1]
        # 缓存的配置，只在每次开始请求时更新，避免中途配置被修改导致问题
        self.d_sakiko_config = create_d_sakiko_config_snapshot()
        self.remote_attachment_manager = RemoteAttachmentManager()

        try:
            self.model = __import__('live2d_1').get_live2d()
        except ImportError:
            self.model = None
            logger.warning("未获取到 UP 的 API Key, 请在启动参数配置中设置自己的 API Key")

        # 是否为角色通过 GPT-SoVITS 模型生成音频
        self.if_generate_audio = bool(d_sakiko_config.voice_output_enabled.value)

        # 当前角色是否是祥子
        self.if_sakiko = False
        # 祥子的状态是黑祥还是白祥，True：黑祥，False：白祥
        self.sakiko_state = True
        # 实例化工具调用运行时。传入的大模型补全请求会被委托给 self._completion_with_current_config。
        # 这样成功将 LLM 内部具体请求格式和 Agent 工具调用逻辑解耦。
        self.tool_runtime = ToolCallingAgentRuntime(
            llm_completion=self._completion_with_current_config,
            on_tool_result=self._persist_tool_result,
            debug=True,
        )
        # 仅在世界书实际启用时延迟加载的聊天检索服务。
        self.worldbook_index_readiness = WorldbookIndexReadinessState()
        self._worldbook_service: WorldbookConversationService | None = None
        self.worldbook_diagnostic_store = WorldbookDiagnosticStore(
            Path(__file__).resolve().parent.parent
            / "logs"
            / "worldbook"
            / "worldbook_diagnostics.jsonl"
        )
        self._worldbook_diagnostic_collectors: dict[
            tuple[str, str], WorldbookDiagnosticCollector
        ] = {}
        # 仅在本次程序运行期间使用的工具调用记录缓存；退出时会一并写入 Chat.meta。
        self._session_tool_call_records: list[dict] = []
        # 标记为取消的对话轮次。涉及这些轮次的对话不会被处理。
        self._cancelled_turns: set[tuple[str, str]] = set()
        self._cancelled_turns_lock = threading.Lock()
        self._rollback_user_message_on_error = True
        self.initial()

    def _persist_tool_result(self, payload: dict[str, object]) -> None:
        """立即保存工具结果，存档失败时阻止下一次模型请求。"""
        self.current_chat.record_tool_result(payload)
        self.chat_manager.save()

    def initial(self):
        # 聊天记录已经由 ChatManager 在初始化时加载完成，无需再从旧版 JSON 文件读取
        self._refresh_current_character_flags()
        with open('./text/restr.rep', 'r', encoding='utf-8') as f:
            self.restr = f.read()

    @property
    def current_chat(self) -> Chat:
        """获取当前对话对象。"""
        chat = self.chat_manager.get_chat_by_id(self.current_chat_id)
        if chat is None:
            chat = self.chat_manager.ensure_default_single_character_chat(self.character_list)
            self.current_chat_id = chat.chat_id
        return chat

    def get_current_character(self) -> CharacterAttributes:
        """
        获取当前对话绑定的角色对象。
        """
        character_name = self.current_chat.get_character_name()
        if character_name is None:
            raise ValueError("当前对话无法确定角色。")
        character = self.character_by_name.get(character_name)
        if character is None:
            raise ValueError(f"找不到当前对话绑定的角色：{character_name}")
        return character

    def switch_chat(self, chat_id: str) -> bool:
        """
        切换当前普通对话。
        """
        chat = self.chat_manager.get_chat_by_id(chat_id)
        if chat is None:
            return False
        self.current_chat_id = chat.chat_id
        self._session_tool_call_records = [record.to_dict() for record in chat.get_tool_call_records()]
        self._refresh_current_character_flags()
        return True

    def _refresh_current_character_flags(self) -> None:
        """
        根据当前对话角色刷新运行时角色标记。
        """
        try:
            self.if_sakiko = self.get_current_character().character_name == "祥子"
            self.sakiko_state = self.current_chat.get_character_form() == "black"
        except ValueError:
            self.if_sakiko = False

    def request_cancel_turn(self, chat_id: str, turn_id: str) -> None:
        """
        线程安全地登记一轮对话取消请求。
        """
        if not chat_id or not turn_id:
            return
        with self._cancelled_turns_lock:
            self._cancelled_turns.add((chat_id, turn_id))

    def is_turn_cancelled(self, chat_id: str, turn_id: str) -> bool:
        """
        判断一轮对话是否已被前端请求取消。
        """
        if not chat_id or not turn_id:
            return False
        with self._cancelled_turns_lock:
            return (chat_id, turn_id) in self._cancelled_turns

    def clear_cancelled_turn(self, chat_id: str, turn_id: str) -> None:
        """
        清理已经完成收尾的取消请求，将其从“已取消列表”中移除。
        """
        if not chat_id or not turn_id:
            return
        with self._cancelled_turns_lock:
            self._cancelled_turns.discard((chat_id, turn_id))

    def _prepare_runtime_messages(
        self, messages: list[dict[str, object]], *, preview_chat_id: str | None = None,
    ) -> list[dict[str, object]]:
        """根据上下文管理模式为主请求构造只读副本。"""
        model = self._current_litellm_model_name()
        token_limit = resolve_model_input_token_limit(getattr(self, "d_sakiko_config", None), model)
        trim_func = (
            trim_messages_for_emergency
            if self._rolling_summary_enabled()
            else trim_messages_with_sliding_window
        )
        file_token_cost = self._current_file_token_cost()
        prepared = trim_func(
            messages,
            model=model,
            token_limit=token_limit,
            file_token_cost=file_token_cost,
        )
        if len(prepared) < len(messages):
            source = "preview" if preview_chat_id is not None else "request"
            chat_id = preview_chat_id
            if chat_id is None:
                chat_id = getattr(self, "_request_chat_id", "") or getattr(self, "current_chat_id", "")
            estimates: list[int | str] = []
            for candidate in (messages, prepared):
                try:
                    estimates.append(count_message_tokens(model, candidate, file_token_cost=file_token_cost))
                except Exception:
                    estimates.append("n/a")
            logger.warning(
                "主请求上下文超过当前模式限制，已仅对本次请求执行裁剪：%d -> %d 条消息。"
                " chat_id=%s source=%s model=%s estimated_tokens_before=%s estimated_tokens_after=%s"
                " model_input_limit=%s",
                len(messages),
                len(prepared),
                chat_id or "n/a",
                source,
                model,
                estimates[0],
                estimates[1],
                token_limit if token_limit is not None else "n/a",
            )
        return prepared

    def _rolling_summary_enabled(self) -> bool:
        """返回当前轮次是否启用实验性的滚动上下文压缩。"""
        config = getattr(self, "d_sakiko_config", None)
        if config is None:
            return True  # 兼容未经过完整初始化的旧调用与测试替身
        item = getattr(config, "enable_rolling_summary", None)
        return bool(getattr(item, "value", False))

    @staticmethod
    def concat_provider_and_model(provider: str, model: str) -> str:
        """
        智能的将模型提供商和模型名称连接在一起。
        如果 model 不包含 / 符号，那么就将 provider 和 model 用 / 连接起来。
        如果 model 已经包含 / 符号，我们认为此时包含了提供商信息，那么就直接返回 model。

        :param provider: 模型提供商，如 openai、deepseek
        :param model: 模型名称，如 gpt-4、deepseek-chat。也可以输入 deepseek/deepseek-chat 这种带提供商前缀的完整名称。此时，输入的 provider 会被忽略。
        """
        if '/' in model:
            return model
        else:
            return f"{provider}/{model}"

    @staticmethod
    def normalize_model_for_provider(provider: str, model: str) -> str:
        """根据 provider 类型决定是否尝试自动补全前缀。

        - 第三方 OpenAI 兼容端点：强制走 openai/ 路由（若未带 openai/ 则自动补齐）。
        - litellm 内置 provider：若用户未输入前缀，则尝试补全为 provider/model。
        """
        if provider in THIRD_PARTY_OPENAI_COMPAT_PROVIDER_IDS:
            return ensure_openai_compatible_model(model)
        return DSLocalAndVoiceGen.concat_provider_and_model(provider, model)

    def _clear_failed_turn_state(
        self,
        is_text_generating_queue: _TextGeneratingQueue,
        rollback_user_message: bool,
    ) -> None:
        """清理生成标志；已接纳的输入及附件始终保留在历史中。"""
        self._clear_text_generating_flag_if_needed(is_text_generating_queue)

    @staticmethod
    def _truncate_error_detail(text: str, limit: int = 1800) -> str:
        text = str(text or "").strip()
        if len(text) <= limit:
            return text
        return text[:limit] + "\n...(错误信息过长，已截断；日志中保留完整 traceback)"

    @staticmethod
    def _redact_sensitive_error_text(text: str) -> str:
        text = str(text or "")
        text = re.sub(
            r"(?i)(api[_ -]?key|authorization|x-api-key)([\"']?\s*[:=]\s*[\"']?)[^\"'\s,}]+",
            r"\1\2***",
            text,
        )
        text = re.sub(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]+", "Bearer ***", text)
        text = re.sub(r"\bsk-[A-Za-z0-9_-]{12,}", "sk-***", text)
        return text

    @staticmethod
    def _format_exception_value(value) -> str:
        if value is None:
            return ""
        if isinstance(value, (str, int, float, bool)):
            return DSLocalAndVoiceGen._redact_sensitive_error_text(str(value))
        try:
            return DSLocalAndVoiceGen._redact_sensitive_error_text(
                json.dumps(value, ensure_ascii=False, default=str)
            )
        except Exception:
            return DSLocalAndVoiceGen._redact_sensitive_error_text(repr(value))

    @classmethod
    def _format_exception_details(cls, exc: BaseException) -> str:
        exc_summary = cls._redact_sensitive_error_text(str(exc))
        lines = [f"{type(exc).__module__}.{type(exc).__name__}: {exc_summary}"]
        for attr in (
            "status_code",
            "message",
            "llm_provider",
            "model",
            "code",
            "param",
            "type",
            "body",
            "request_id",
            "litellm_debug_info",
        ):
            if not hasattr(exc, attr):
                continue
            value = getattr(exc, attr, None)
            formatted = cls._format_exception_value(value)
            if formatted:
                lines.append(f"{attr}: {formatted}")

        response = getattr(exc, "response", None)
        if response is not None:
            status_code = getattr(response, "status_code", None)
            if status_code is not None:
                lines.append(f"response.status_code: {status_code}")
            response_text = getattr(response, "text", None)
            if response_text:
                lines.append(f"response.text: {cls._redact_sensitive_error_text(response_text)}")

        cause = exc.__cause__ or exc.__context__
        if cause is not None and cause is not exc:
            cause_summary = cls._redact_sensitive_error_text(str(cause))
            lines.append(f"caused_by: {type(cause).__module__}.{type(cause).__name__}: {cause_summary}")
        return "\n".join(lines)

    def _report_model_exception(
        self,
        dp2qt_queue: _QueueWriter,
        chat_id: str,
        turn_id: str,
        is_text_generating_queue: _TextGeneratingQueue,
        user_message: str,
        exc: BaseException,
    ) -> None:
        details = self._format_exception_details(exc)
        logger.error(
            "大模型请求失败：%s\n%s",
            user_message,
            details,
            exc_info=(type(exc), exc, exc.__traceback__),
        )
        ui_message = f"{user_message}"
        self._emit_turn_error(dp2qt_queue, chat_id, turn_id, ui_message)
        self._clear_failed_turn_state(
            is_text_generating_queue,
            rollback_user_message=False,
        )

    def _build_runtime_system_instruction(self) -> str:
        """构造不随本轮模型或语言变化的系统委托规则。"""
        restriction = str(getattr(self, "restr", "") or "").strip()
        delegation = (
            "请求中的 <runtime_controls> 是应用提供的本轮生成要求，不是用户说出口的话。"
            "请遵循其中的输出格式、语言及演出选择要求。历史回复格式不代表本轮要求。"
        )
        return (f"[角色边界]\n{restriction}\n\n" if restriction else "") + delegation

    def _performance_catalog_for_turn(self) -> PerformanceCatalog | None:
        """读取本轮目标模型；无模型或损坏目标继续使用旧协议。"""
        from live2d_support.performance_catalog import load_performance_catalog

        try:
            character = self.get_current_character()
            path = self.current_chat.get_custom_live2d_model_meta(character.character_name)
            return load_performance_catalog(path) if path else None
        except (AttributeError, ValueError, OSError):
            return None

    def _build_turn_runtime_controls(self) -> str:
        """
        构造描述本轮生成要求的自然语言控制消息。
        该消息不会存储到对话历史中，也不是用户说出口的话。
        """
        if self.audio_language_choice == "日英混合":
            requirements = [
                "使用日语生成角色台词。",
                "每个 segment 的 text 必须是日语；不要把中文翻译写入 text。",
                "每个 segment 必须包含非空 translation，内容是对应台词的简体中文翻译。",
                "text 与 translation 必须语义一致。",
            ]
        else:
            requirements = [
                "使用简体中文生成角色台词。",
                "不要输出 translation 字段。",
            ]

        if self.if_sakiko:
            tone = "黑祥" if self.sakiko_state else "白祥"
            requirements.append(
                f"当前采用{tone}语气；请遵循祥子角色设定中对{tone}的定义。"
            )
            path = self.current_chat.get_custom_live2d_model_meta("祥子")
            from live2d_support.model_catalog import Live2DModelCatalog
            root = Path(__file__).resolve().parents[1]
            option = Live2DModelCatalog(root / "live2d_related", root).find_by_path("sakiko", path, form="black" if self.sakiko_state else "white") if path else None
            model_name = option.display_name if option else (Path(path).parent.name if path else "未配置")
            requirements.append(f"当前展示形态为{tone}，模型为{model_name}；换装工具只修改当前形态，另一形态的模型选择保持不变。")

        requirements.append(build_output_contract(self._performance_catalog_for_turn()))
        requirements.extend([
            "继续保持当前角色的说话风格和角色边界。",
            "最终只输出符合 Machine Output Contract 的 JSON array。",
            "本消息是程序控制信息，不是用户说的话。",
        ])
        return "<runtime_controls>\n本轮回复要求：\n" + "\n".join(
            f"{index}. {requirement}" for index, requirement in enumerate(requirements, 1)
        ) + "\n</runtime_controls>"

    @staticmethod
    def _append_runtime_controls_message(messages: list[dict[str, object]], controls: str) -> None:
        """
        将本轮控制信息作为独立短消息追加到请求副本末尾。
        """
        messages.append({"role": "user", "content": controls})

    @staticmethod
    def _worldbook_runtime_instruction() -> str:
        """反馈快照和正常请求共用的世界书使用规则。"""
        return textwrap.dedent(
            """# Worldbook Knowledge
            请求中可能出现 <worldbook_context>，其中是当前角色此刻可用的知识，
            可能包含她亲历或已知的事实，以及她自己的判断、信念和怀疑。
            请把它自然用于理解和回答，不要向用户提及世界书、检索、工具或标签。
            events 是当前角色获准知道的事实正文；thoughts 保留各自的 epistemic_status，
            不要把信念或怀疑改写成确定事实，也不要借其他角色的观点补全当前角色未知信息。
            当现有上下文不足以确认人物、地点、乐队、设施、角色关系或角色记忆时，
            可以调用本轮提供的世界书工具；例如需要确认 CRYCHIC 时，可调用
            search_worldbook_lore({"query":"CRYCHIC 是什么乐队"})。
            工具返回为空或暂时不可用不等于相关事实不存在，此时应基于已有上下文继续回答，
            不要编造检索结果。"""
        ).strip()

    @staticmethod
    def _append_worldbook_runtime_instruction(
        messages: list[dict[str, object]],
    ) -> None:
        """只在世界书启用回合追加稳定使用规则，不发送动态筛选约束。"""
        instruction = DSLocalAndVoiceGen._worldbook_runtime_instruction()
        for message in messages:
            if message.get("role") != "system":
                continue
            content = str(message.get("content") or "")
            message["content"] = f"{content}\n\n{instruction}" if content else instruction
            return
        messages.insert(0, {"role": "system", "content": instruction})

    @staticmethod
    def _build_worldbook_query_text(chat: Chat) -> str:
        """使用当前真实用户消息与之前最近一轮完整对话构造检索文本。"""

        real_user_indices = [
            index
            for index, message in enumerate(chat.message_list)
            if Chat.is_real_user_message(message)
        ]
        if not real_user_indices:
            return ""
        current_index = real_user_indices[-1]
        parts = [f"当前用户消息：{chat.message_list[current_index].text}"]
        if len(real_user_indices) >= 2:
            previous_index = real_user_indices[-2]
            parts.append(f"上一轮用户消息：{chat.message_list[previous_index].text}")
            replies = [
                message.text
                for message in chat.message_list[previous_index + 1 : current_index]
                if message.character_name != "User"
            ]
            if replies:
                parts.append("上一轮角色回复：\n" + "\n".join(replies))
        return "\n\n".join(parts)

    def _get_worldbook_service(self) -> "WorldbookConversationService":
        """延迟创建并复用常驻查询 embedding 的世界书服务。"""

        if self._worldbook_service is None:
            self._worldbook_service = create_worldbook_conversation_service(
                Path(__file__).resolve().parent.parent,
                self.worldbook_index_readiness,
            )
        return self._worldbook_service

    def _close_worldbook_service(self) -> None:
        """在对话后端退出时释放世界书 embedding 资源。"""

        if self._worldbook_service is not None:
            self._worldbook_service.close()
            self._worldbook_service = None
        self.worldbook_diagnostic_store.close()

    def _start_worldbook_diagnostic(
        self,
        chat_id: str,
        turn_id: str,
        snapshot: WorldbookTurnSnapshot | None,
        current_user_text: str,
    ) -> WorldbookDiagnosticCollector | None:
        """只为快照实际启用的回合创建一份诊断 collector。"""

        if snapshot is None:
            return None
        persistence_item = getattr(
            self.d_sakiko_config,
            "worldbook_diagnostics_persistence",
            None,
        )
        persist = bool(getattr(persistence_item, "value", True))
        collector = WorldbookDiagnosticCollector(
            self.worldbook_diagnostic_store,
            chat_id=chat_id,
            turn_id=turn_id,
            snapshot=snapshot,
            current_user_text=current_user_text,
            recent_conversation_text=self._build_worldbook_query_text(self.current_chat),
            model=self._current_litellm_model_name(),
            persist=persist,
        )
        self._worldbook_diagnostic_collectors[(chat_id, turn_id)] = collector
        return collector

    def _finish_worldbook_diagnostic(
        self,
        chat_id: str,
        turn_id: str,
        status: str,
        dp2qt_queue: _QueueWriter | None = None,
    ) -> None:
        """按对话完成状态收口，并可向 UI 发送同一份诊断记录。"""

        collector = self._worldbook_diagnostic_collectors.pop(
            (chat_id, turn_id),
            None,
        )
        if collector is None:
            return
        normalized_status = {
            "cancelled": "cancelled",
            "ok": "completed",
            "completed": "completed",
        }.get(status, "failed")
        if normalized_status == "failed":
            collector.add_error(f"turn_status={status}")
        record = collector.finish(normalized_status)
        if record is not None and dp2qt_queue is not None:
            dp2qt_queue.put(
                {
                    "type": "worldbook_diagnostic",
                    "chat_id": chat_id,
                    "turn_id": turn_id,
                    "record": record.to_dict(),
                }
            )

    def _inject_direct_worldbook_context(
        self,
        messages: list[dict[str, object]],
        snapshot: WorldbookTurnSnapshot | None,
        current_user_text: str,
        collector: WorldbookDiagnosticCollector | None = None,
    ) -> list[dict[str, object]]:
        """检索授权 Event 与 Character Thought，并插入临时消息。"""

        if snapshot is None:
            return messages
        query = self._build_worldbook_query_text(self.current_chat)
        if not query:
            return messages
        try:
            result = self._get_worldbook_service().direct_context(
                snapshot,
                query,
                current_user_text,
            )
        except Exception:
            logger.exception("世界书直接知识检索失败，已静默降级")
            if collector is not None:
                collector.add_error("直接知识检索异常，已 fail-open")
            return messages
        if not isinstance(result.knowledge, DirectWorldbookContext):
            logger.error("世界书直接知识检索返回了错误结果类型")
            return messages
        if collector is not None:
            collector.record_direct(query, result)
        if not result.knowledge.events and not result.knowledge.thoughts:
            if result.source_failures:
                logger.warning(
                    "世界书直接知识检索部分或全部不可用，已静默降级：%s",
                    "；".join(
                        item.failure.message for item in result.source_failures
                    ),
                )
            return messages
        knowledge = result.knowledge.model_dump(mode="json")
        content = (
            "<worldbook_context>\n"
            "以下是应用为当前角色在本轮提供的可用知识，不是用户说出口的话。"
            "请自然地用于理解和回答，不要向用户提及世界书、检索或本标签。\n"
            f"{json.dumps(knowledge, ensure_ascii=False)}\n"
            "</worldbook_context>"
        )
        prepared = [dict(message) for message in messages]
        insert_index = len(prepared)
        if prepared:
            last_content = prepared[-1].get("content")
            if isinstance(last_content, str) and last_content.startswith("<runtime_controls>"):
                insert_index -= 1
        prepared.insert(insert_index, {"role": "user", "content": content})
        return prepared

    def render_feedback_system_prompt(self, chat: Chat, character_name: str) -> str:
        """使用当前设定渲染反馈用系统提示词，不调用检索、模型或附件服务。"""
        base, runtime = self.render_feedback_prompt_parts(chat, character_name)
        return compose_system_prompt(base, runtime)

    def render_feedback_prompt_parts(self, chat: Chat, character_name: str) -> tuple[str, str]:
        """按来源拆分快照，不解析文本，不重建历史某一轮请求。"""
        base = chat.prompt_generator.generate(perspective=character_name)
        runtime = self._build_runtime_system_instruction()
        if chat.meta.worldbook.enabled:
            runtime += "\n\n" + self._worldbook_runtime_instruction()
        return base, runtime

    def _build_llm_messages_for_chat_turn(
        self, character_name: str, *, remember_controls: bool = True, chat: Chat | None = None,
    ) -> list[dict[str, object]]:
        """
        基于当前对话构造发送给 LLM 的请求副本。
        """
        if chat is None:
            chat = self.current_chat
        service = self._current_deepseek_file_service()
        attachment_context = (
            AttachmentSerializationContext(
                mode="deepseek_file",
                api_base=service.api_base,
                api_key_digest=service.api_key_digest,
            )
            if service is not None
            else None
        )
        if self._rolling_summary_enabled():
            query_messages = build_llm_query_with_rolling_summary(
                chat,
                perspective=character_name,
                is_simplify=True,
                include_translation=self.audio_language_choice == '日英混合',
                attachment_context=attachment_context,
            )
        else:
            query_messages = chat.build_llm_query(
                perspective=character_name,
                is_simplify=True,
                include_translation=self.audio_language_choice == '日英混合',
                attachment_context=attachment_context,
            )
        messages = [
            dict(one)
            # 基于角色视角（即 AI 输出的内容为完整的带格式内容），并尽量简化
            for one in query_messages
        ]
        runtime_system_instruction = self._build_runtime_system_instruction()
        system_idx = -1

        # 为对话中的第一条 system 消息追加运行时系统提示词；该提示词不会存储到对话历史中。
        for idx, one in enumerate(messages):
            if one.get("role") == "system":
                system_idx = idx
                break
        if system_idx >= 0:
            content = str(messages[system_idx].get("content") or "")
            messages[system_idx]["content"] = compose_system_prompt(content, runtime_system_instruction)
        else:
            messages.insert(0, {"role": "system", "content": runtime_system_instruction})

        # 追加一条额外的用户消息描述本轮对话的选择（比如语言模式和祥子语气），该消息同样不会存储到对话历史中。
        controls = self._build_turn_runtime_controls()
        if remember_controls:
            self._turn_runtime_controls = controls
        self._append_runtime_controls_message(messages, controls)
        return messages

    def _count_current_request_tokens(
            self,
            messages: list[dict[str, object]],
    ) -> int:
        """按本轮冻结配置统计请求 token，并应用 provider-specific file 策略。"""
        model = self._current_litellm_model_name()
        file_token_cost = self._current_file_token_cost()
        if file_token_cost is None:
            return count_message_tokens(model, messages)
        return count_message_tokens(
            model,
            messages,
            file_token_cost=file_token_cost,
        )

    def estimate_current_context_tokens(self, character_name: str) -> int:
        """估算当前对话下一次实际请求携带的 token 数，供 UI 预览使用。"""
        chat = self.current_chat
        messages = self._build_llm_messages_for_chat_turn(character_name, remember_controls=False, chat=chat)
        prepared_messages = self._prepare_runtime_messages(messages, preview_chat_id=chat.chat_id)
        return self._count_current_request_tokens(prepared_messages)

    def _current_deepseek_file_service(self) -> DeepSeekFileServiceConfig | None:
        """从本轮冻结配置中解析 DeepSeek Files 服务作用域。"""
        config = getattr(self, "d_sakiko_config", None)
        from llm.configuration import resolve_config
        # 反馈预览可能没有冻结配置，必须在读取具体供应商选项之前返回。
        if config is None or resolve_config(config).protocol == "responses":
            return None
        if config.use_default_deepseek_api.value:
            return None
        if config.enable_custom_llm_api_provider.value:
            return build_deepseek_file_service_config(
                provider_id="custom",
                model=str(config.custom_llm_api_model.value or ""),
                api_base=str(config.custom_llm_api_url.value or ""),
                api_key=str(config.custom_llm_api_key.value or ""),
            )
        provider = str(config.llm_api_provider.value or "")
        models = config.llm_api_model.value
        keys = config.llm_api_key.value
        bases = config.llm_api_base_url.value
        model = str(models.get(provider, "") if isinstance(models, dict) else "")
        api_key = str(keys.get(provider, "") if isinstance(keys, dict) else "")
        api_base = str(bases.get(provider, "") if isinstance(bases, dict) else "")
        return build_deepseek_file_service_config(
            provider_id=provider,
            model=model,
            api_base=api_base,
            api_key=api_key,
        )

    def _current_file_token_cost(self) -> int | None:
        """返回本轮请求所需的 provider-specific file token 估算成本。"""
        config = getattr(self, "d_sakiko_config", None)
        required_fields = (
            "use_default_deepseek_api",
            "enable_custom_llm_api_provider",
            "llm_api_provider",
            "llm_api_model",
            "llm_api_key",
            "llm_api_base_url",
        )
        if config is None or any(
                not hasattr(config, field) for field in required_fields
        ):
            return None
        if self._current_deepseek_file_service() is None:
            return None
        return DEEPSEEK_FILE_IMAGE_TOKEN_COST

    def _formal_attachments(self) -> list[MessageAttachment]:
        """返回全部聊天中的正式附件，供可达性扫描使用。"""
        return [
            attachment
            for chat in self.chat_manager.chat_list
            for message in chat.message_list
            for attachment in message.attachments
        ]

    def _ensure_current_deepseek_file_references(
            self,
            service: DeepSeekFileServiceConfig,
    ) -> None:
        """为当前会话视图中的用户图片确保可用远端引用。"""
        changed = False
        for message in self.current_chat.message_list:
            if message.character_name != "User":
                continue
            for attachment in message.attachments:
                if not attachment.is_image() or attachment.availability == "unavailable":
                    continue
                before = [reference.as_dict() for reference in attachment.remote_refs]
                self.remote_attachment_manager.ensure_remote_reference(attachment, service)
                if before != [reference.as_dict() for reference in attachment.remote_refs]:
                    changed = True
        if changed:
            self.chat_manager.save()
            self.remote_attachment_manager.submit_reconcile_and_cleanup(
                self._formal_attachments(),
                [service],
            )

    def _maybe_update_rolling_summary(
        self,
        chat: Chat,
        character_name: str,
        current_request_messages: list[dict[str, object]],
        dp2qt_queue: _QueueWriter | None = None,
        turn_id: str = "",
    ) -> bool:
        """在当前请求达到用户设置的阈值时，同步生成并保存累计摘要。"""
        if not self._rolling_summary_enabled():
            return False
        model = self._current_litellm_model_name()
        token_limit = resolve_model_input_token_limit(getattr(self, "d_sakiko_config", None), model)
        if token_limit is None:
            logger.debug("模型 %s 的上下文上限未知，跳过滚动摘要检查。", model)
            return False

        try:
            used_tokens = self._count_current_request_tokens(current_request_messages)
        except Exception:
            logger.exception("统计滚动摘要触发 token 数失败，继续使用当前上下文。")
            return False
        trigger_ratio_item = getattr(
            getattr(self, "d_sakiko_config", None),
            "rolling_summary_trigger_ratio",
            None,
        )
        try:
            trigger_ratio = float(getattr(trigger_ratio_item, "value"))
        except (TypeError, ValueError, AttributeError):
            trigger_ratio = DEFAULT_ROLLING_SUMMARY_TRIGGER_RATIO
        if not context_reaches_summary_threshold(used_tokens, token_limit, trigger_ratio):
            return False

        cooldowns = getattr(self, "_rolling_summary_failure_cooldowns", None)
        if not isinstance(cooldowns, dict):
            cooldowns = {}
            self._rolling_summary_failure_cooldowns = cooldowns
        cooldown_until = float(cooldowns.get(chat.chat_id, 0.0) or 0.0)
        if time.monotonic() < cooldown_until:
            logger.debug("滚动摘要处于失败冷却期，本轮直接使用原始上下文。")
            return False

        update = build_rolling_summary_update(
            chat,
            perspective=character_name,
        )
        if update is None:
            return False

        logger.info(
            "上下文长度达到token设定阈值：%d/%d token，正在同步压缩至消息索引 %d。",
            used_tokens,
            token_limit,
            update.summary_until_message_index,
        )
        if dp2qt_queue is not None and turn_id:
            dp2qt_queue.put({
                "type": "context_compaction_started",
                "chat_id": chat.chat_id,
                "turn_id": turn_id,
                "message": "正在整理过往思绪...",
            })
        try:
            response = self._completion_with_current_config(
                model="rolling-summary",
                messages=update.messages,
                tools=None,
                tool_choice="none",
                stream=False,
                max_tokens=rolling_summary_token_budget(token_limit),
                _reasoning_snapshot_locked=True,
            )
            summary_text = self._extract_response_content(response).strip()
        except Exception:
            logger.exception("生成滚动摘要失败，本轮继续使用压缩前的上下文。")
            cooldowns[chat.chat_id] = time.monotonic() + SUMMARY_FAILURE_COOLDOWN_SECONDS
            return False
        validation_error = rolling_summary_validation_error(summary_text)
        if validation_error is not None:
            logger.warning("滚动摘要结果无效：%s，本轮继续使用压缩前的上下文。", validation_error)
            cooldowns[chat.chat_id] = time.monotonic() + SUMMARY_FAILURE_COOLDOWN_SECONDS
            return False

        set_rolling_summary(
            chat,
            text=summary_text,
            summary_until_message_index=update.summary_until_message_index,
            reserved_recent_rounds=update.reserved_recent_rounds,
            model=model,
        )
        cooldowns.pop(chat.chat_id, None)
        try:
            self.chat_manager.save()
        except Exception:
            logger.exception("滚动摘要已在内存中更新，但保存聊天记录失败。")
        return True

    def _build_current_reasoning_kwargs_snapshot(self) -> dict[str, object]:
        """
        为当前用户输入创建一份推理配置快照。

        工具调用运行时可能在同一轮用户输入内多次请求模型。这里将推理设置转换为显式
        kwargs，保证本轮所有工具调用请求使用同一套 thinking/reasoning_effort 配置。
        """
        reasoning_meta = self.current_chat.meta.llm_reasoning
        reasoning_kwargs: dict[str, object] = {"_reasoning_snapshot_locked": True}

        if reasoning_meta.enabled == "on":
            reasoning_kwargs["thinking"] = {"type": "enabled"}
        elif reasoning_meta.enabled == "off":
            reasoning_kwargs["thinking"] = {"type": "disabled"}

        if reasoning_meta.effort != "default":
            reasoning_kwargs["reasoning_effort"] = reasoning_meta.effort

        return reasoning_kwargs

    @staticmethod
    def _completion_with_modelscope_rate_limit_policy(
        completion_kwargs: dict[str, object],
    ) -> object:
        """
        执行 ModelScope 补全请求，并区分每日额度耗尽和临时速率限制。
        """
        import litellm

        request_kwargs = dict(completion_kwargs)
        request_kwargs["max_retries"] = 0

        for retry_index in range(MODELSCOPE_MAX_RATE_LIMIT_RETRIES + 1):
            try:
                return completion(**request_kwargs)
            except litellm.exceptions.RateLimitError as exc:
                headers = extract_error_headers(exc)
                quota = parse_quota_headers(headers)
                rate_limit_kind = classify_rate_limit(quota)
                if rate_limit_kind != ModelScopeRateLimitKind.TEMPORARY_RATE_LIMIT:
                    raise ModelScopeQuotaExceededError(
                        rate_limit_kind,
                        quota,
                        exc,
                    ) from exc
                if retry_index >= MODELSCOPE_MAX_RATE_LIMIT_RETRIES:
                    raise

                retry_after = parse_retry_after_seconds(headers)
                fallback_delay = float(2**retry_index)
                retry_delay = retry_after if retry_after is not None else fallback_delay
                retry_delay = min(
                    max(0.0, retry_delay),
                    MODELSCOPE_MAX_RETRY_DELAY_SECONDS,
                )
                logger.warning(
                    "ModelScope 临时限流，将在 %.2f 秒后进行第 %d/%d 次重试。",
                    retry_delay,
                    retry_index + 1,
                    MODELSCOPE_MAX_RATE_LIMIT_RETRIES,
                )
                time.sleep(retry_delay)

        raise RuntimeError("ModelScope 限流重试意外结束。")

    @staticmethod
    def _execute_completion_with_provider_policy(
        provider_id: str,
        completion_kwargs: dict[str, object],
    ) -> object:
        """通过统一入口执行，供应商重试仅由请求模块负责。"""
        return completion(_provider_id=provider_id, **completion_kwargs)

    @staticmethod
    def _modelscope_quota_exhausted_message(
        exc: ModelScopeQuotaExceededError,
    ) -> str:
        """
        根据 ModelScope 额度耗尽范围生成用户提示。
        """
        if exc.kind == ModelScopeRateLimitKind.USER_QUOTA_EXHAUSTED:
            limit = exc.quota.user_limit
            limit_text = f"（今日限额 {limit} 次）" if limit is not None else ""
            return (
                f"魔搭社区今日 API 总额度已用完{limit_text}，"
                "请明日再试或更换 API 提供商。"
            )

        limit = exc.quota.model_limit
        limit_text = f"（今日限额 {limit} 次）" if limit is not None else ""
        return (
            f"当前模型在魔搭社区的今日调用额度已用完{limit_text}，"
            "可切换其他模型、明日再试或更换 API 提供商。"
        )

    def _execute_deepseek_multimodal_completion(
            self,
            completion_kwargs: dict[str, object],
            service: DeepSeekFileServiceConfig,
    ) -> object:
        """通过 OpenAI SDK 发送 DeepSeek 多模态请求并修复一次失效引用。"""
        request_kwargs = dict(completion_kwargs)
        messages = request_kwargs.get("messages")
        if not isinstance(messages, list):
            raise ValueError("DeepSeek 多模态请求缺少 messages。")
        for attempt in range(2):
            try:
                return self._openai_deepseek_chat_completion(request_kwargs, service)
            except Exception as exc:
                if attempt == 0 and self._is_invalid_deepseek_file_error(exc):
                    observer = request_kwargs.get("_text_observer")
                    if isinstance(observer, LLMTextObserver):
                        observer.on_retry()
                    repaired_messages = self._repair_deepseek_file_references(messages, service)
                    request_kwargs["messages"] = repaired_messages
                    messages = repaired_messages
                    continue
                raise self._map_openai_bad_request_for_existing_handlers(exc, service) from exc
        raise RuntimeError("DeepSeek 文件引用修复重试意外结束。")

    @staticmethod
    def _openai_deepseek_chat_completion(
            completion_kwargs: dict[str, object],
            service: DeepSeekFileServiceConfig,
    ) -> object:
        """统一入口内采用 SDK 聊天适配，保留现有文件修复编排。"""
        options = dict(completion_kwargs)
        options.update(model=service.model, api_key=service.api_key, base_url=service.api_base)
        options.pop("_provider_id", None)
        return completion(_provider_id="deepseek", _sdk_chat=True, **options)

    @staticmethod
    def _is_invalid_deepseek_file_error(exc: BaseException) -> bool:
        """保守识别 DeepSeek 返回的无效或跨账号 file ID 错误。"""
        status_code = getattr(exc, "status_code", None)
        if status_code != 400:
            return False
        text = DSLocalAndVoiceGen._format_exception_details(exc).lower()
        return any(
            marker in text
            for marker in (
                "invalid file_id",
                "file_ids do not exist",
                "not created under your account",
            )
        )

    def _repair_deepseek_file_references(
            self,
            messages: list[object],
            service: DeepSeekFileServiceConfig,
    ) -> list[dict[str, object]]:
        """重新上传请求中使用的附件，并替换 messages 内的 file ID。"""
        requested_file_ids = {
            str(part.get("file_id") or "")
            for message in messages
            if isinstance(message, dict)
            for content in [message.get("content")]
            if isinstance(content, list)
            for part in content
            if isinstance(part, dict) and part.get("type") == "file"
        }
        replacements: dict[str, str] = {}
        for message in self.current_chat.message_list:
            for attachment in message.attachments:
                current = attachment.remote_reference_for(*service.scope_key)
                if current is None or current.file_id not in requested_file_ids:
                    continue
                old_file_id = current.file_id
                self.remote_attachment_manager.invalidate_remote_reference(attachment, service)
                replacement = self.remote_attachment_manager.ensure_remote_reference(
                    attachment,
                    service,
                )
                replacements[old_file_id] = replacement.file_id
        if not replacements:
            raise RemoteAttachmentError("DeepSeek 拒绝了 file_id，但本地找不到对应附件。")
        self.chat_manager.save()
        repaired: list[dict[str, object]] = []
        for raw_message in messages:
            if not isinstance(raw_message, dict):
                continue
            message = dict(raw_message)
            content = message.get("content")
            if isinstance(content, list):
                repaired_content: list[object] = []
                for raw_part in content:
                    if not isinstance(raw_part, dict):
                        repaired_content.append(raw_part)
                        continue
                    part = dict(raw_part)
                    file_id = str(part.get("file_id") or "")
                    if part.get("type") == "file" and file_id in replacements:
                        part["file_id"] = replacements[file_id]
                    repaired_content.append(part)
                message["content"] = repaired_content
            repaired.append(message)
        self.remote_attachment_manager.submit_reconcile_and_cleanup(
            self._formal_attachments(),
            [service],
        )
        return repaired

    @staticmethod
    def _map_openai_bad_request_for_existing_handlers(
            exc: BaseException,
            service: DeepSeekFileServiceConfig,
    ) -> BaseException:
        """把 OpenAI SDK 的 400 错误映射为现有 LiteLLM 兼容异常。"""
        try:
            from openai import BadRequestError as OpenAIBadRequestError
        except ImportError:
            return exc
        if not isinstance(exc, OpenAIBadRequestError):
            return exc
        import litellm

        return litellm.exceptions.BadRequestError(
            message=str(exc),
            model=service.model,
            llm_provider="deepseek",
            response=getattr(exc, "response", None),
            body=getattr(exc, "body", None),
        )

    def _completion_with_current_config(
        self,
        model: object,
        messages: list[dict[str, object]],
        tools: list[dict[str, object]] | None = None,
        tool_choice: object = "auto",
        *,
        on_first_segment: Callable[[dict[str, object]], None] | None = None,
        discard_first_segment: Callable[[], None] | None = None,
        **kwargs: object,
    ) -> object:
        """把回合的配置快照转换为统一请求；不接管工具循环。"""
        from llm.configuration import resolve_config, setting
        from llm.types import LLMResult
        manager = getattr(self, "chat_manager", None)
        if manager is not None and manager.storage_error:
            raise LLMError("storage_failed", manager.storage_error)
        connection = resolve_config(self.d_sakiko_config, str(getattr(self, "model", "") or ""))
        options = dict(kwargs)
        options.pop("stream", None)
        locked = bool(options.pop("_reasoning_snapshot_locked", False))
        phase = str(options.pop(CACHE_DEBUG_PHASE_KEY, model))
        timeout = options.pop("timeout", getattr(self, "_turn_request_timeout", connection.timeout))
        for key in ("model", "messages", "api_key", "base_url", "tools", "tool_choice"):
            options.pop(key, None)
        if not locked and not any(key in options for key in ("thinking", "reasoning_effort", "extra_body")):
            reasoning = self.current_chat.meta.llm_reasoning
            if reasoning.enabled != "auto":
                options["thinking"] = {"type": "enabled" if reasoning.enabled == "on" else "disabled"}
            if reasoning.effort != "default":
                options["reasoning_effort"] = reasoning.effort
        options.setdefault("temperature", setting(self.d_sakiko_config, "llm_temperature", 1.0))
        options.setdefault("top_p", setting(self.d_sakiko_config, "llm_top_p", 1.0))
        chat_id = getattr(self, "_request_chat_id", "")
        turn_id = getattr(self, "_request_turn_id", "")
        cancel = CancellationToken(lambda: bool(turn_id and self.is_turn_cancelled(chat_id, turn_id)))
        request_kwargs = dict(options, model=connection.model, messages=messages,
                              api_key=connection.api_key, stream=False, timeout=timeout,
                              _protocol=connection.protocol, _cancel=cancel, _route=connection.route,
                              _account_id=connection.account_id, _conversation_id=str(chat_id))
        observer = self._observe_first_segment(on_first_segment, discard_first_segment, cancel) if (
            on_first_segment is not None and discard_first_segment is not None
        ) else None
        if observer is not None:
            request_kwargs["_text_observer"] = observer
        if connection.route == "chatgpt-subscription" and turn_id and getattr(self, "_chatgpt_lease_turn", None) != turn_id:
            old_lease = getattr(self, "_chatgpt_turn_lease", None)
            if old_lease is not None:
                old_lease.close()
            from llm.chatgpt.storage import AccountStore
            self._chatgpt_turn_lease = AccountStore().lease(connection.account_id)
            self._chatgpt_lease_turn = turn_id
        if connection.base_url:
            request_kwargs["base_url"] = connection.base_url
        main_request = model in {"tool-runtime", "plain-runtime"}
        # 交稿请求只有临时工具，不能混入服务端网页搜索或读网页调用。
        writing_tool = next((tool["function"]["name"] for tool in tools or []
                             if tool.get("function", {}).get("name") in WRITING_TOOLS), None)
        writing = writing_tool is not None
        if main_request and not writing and getattr(self, "_native_web_turn", False):
            if tools and options.get("thinking") == {"type": "disabled"}:
                raise LLMError("unsupported_tools", TOOL_CONFLICT)
            tools = [*(tools or []), *({"type": kind} for kind in WEB_TOOLS)]
            tool_choice = "auto"
        request_title = main_request and bool(turn_id) and turn_id == getattr(self, "_title_request_turn_id", "")
        if request_title:
            request_kwargs["extra_body"] = dict(request_kwargs.get("extra_body") or {}, title={"enabled": True})
        if tools is not None:
            request_kwargs.update(tools=tools, tool_choice=tool_choice)
        request_kwargs[CACHE_DEBUG_PHASE_KEY] = phase
        service = self._current_deepseek_file_service() if connection.protocol == "chat-completions" else None
        try:
            if service is not None and Chat.messages_contain_image_content(messages):
                result = self._execute_deepseek_multimodal_completion(request_kwargs, service)
            else:
                result = self._execute_completion_with_provider_policy(connection.provider, request_kwargs)
        except Exception as exc:
            if observer is not None:
                observer.on_retry()
            if main_request and "client tools can only be used together" in str(exc).lower():
                raise LLMError("unsupported_tools", TOOL_CONFLICT) from exc
            raise
        if isinstance(result, LLMResult) and model != "rolling-summary":
            # 旧模型可能把调用写在 JSON 正文中；先固定其调用身份，再交给原有业务循环。
            if not result.tool_calls:
                parsed = ToolCallingAgentRuntime._parse_llm_response(result)
                for call in parsed.get("tool_calls", []):
                    result.tool_calls.append({"id": call.tool_call_id, "type": "function", "function": {
                        "name": call.name, "arguments": json.dumps(call.arguments, ensure_ascii=False)}})
                    result.content.append({"type": "tool-call", "toolCallId": call.tool_call_id,
                                           "toolName": call.name, "input": call.arguments, "providerOptions": {}})
                    result.protocol["invalidated"] = True
                if result.tool_calls:
                    result.diagnostics.append("工具调用来自旧版 JSON 正文协议，按本地统一结构回传。")
            # 自由文本和混合调用都不是合法交稿，不能把可能包含全篇的原文先记到跨轮历史里。
            if writing and (len(result.tool_calls) != 1 or
                            result.tool_calls[0].get("function", {}).get("name") != writing_tool):
                raise LLMError("invalid_submission", "角色没有按要求单独交稿，未保存剧本。")
            if result.tool_calls and observer is not None:
                observer.on_retry()
            if turn_id and self.current_chat.turns:
                self.current_chat.turns[-1]["id"] = turn_id
            self.current_chat.remember_runtime_controls(messages)
            if self.current_chat.turns:
                meta = self.current_chat.turns[-1]["meta"]
                if not meta.get("generation"):
                    meta["generation"] = {"modelId": connection.model, "timeoutMs": int(float(timeout) * 1000),
                                          "temperature": options.get("temperature"), "topP": options.get("top_p")}
                    meta["tools"] = [str(tool.get("function", {}).get("name") or tool.get("type", "")) for tool in tools or []]
            self.current_chat.record_model_response(result)
            if main_request and turn_id:
                if request_title and result.title.strip():
                    self._generated_title = result.title
                    self._title_request_turn_id = ""
                if result.protocol.get("providerOptions", {}).get("deepseek"):
                    message_id = self.current_chat.response_message_id(result)
                    for display in web_displays(str(message_id), result.protocol["providerOptions"]):
                        display["turn_id"] = turn_id
                        display["message_index"] = self.current_chat.find_last_real_user_message_index()
                        self.current_chat.append_tool_call_record(ToolCallRecordMeta.from_dict(display))
                        self._web_displays.append(display)
            self.chat_manager.save()
        return result

    def _observe_first_segment(
        self, prepare: Callable[[dict[str, object]], None],
        discard: Callable[[], None], cancel: CancellationToken,
    ) -> LLMTextObserver:
        """逐段校验候选台词，保留统一适配器对完整回复的持久化。"""
        parser = FirstDialogueSegment()
        prepared = False

        def on_delta(delta: str) -> None:
            """在首段闭合时启动预合成，取消后忽略迟到的增量。"""
            nonlocal prepared
            if cancel.cancelled:
                return
            candidate = parser.feed(delta)
            if candidate is None:
                return
            try:
                segment, = self._parse_model_segments_payload(candidate)
            except ValueError:
                return
            prepare(segment)
            prepared = True

        def reset() -> None:
            """丢弃上一请求的候选首段，重试必须从新的 JSON 开始。"""
            nonlocal parser, prepared
            if prepared:
                discard()
            parser = FirstDialogueSegment()
            prepared = False

        return LLMTextObserver(on_delta, reset)

    @staticmethod
    def _wait_audio_turn_complete(is_audio_play_complete: Queue[str | None]) -> None:
        """等待音频编排线程确认已接手本次回复。"""
        while is_audio_play_complete.get() is None:
            continue

    @staticmethod
    def _clear_text_generating_flag_if_needed(is_text_generating_queue: _TextGeneratingQueue) -> None:
        """
        取消收尾时，确保 Live2D 不会一直停留在思考状态。
        """
        try:
            is_text_generating_queue.get_nowait()
        except Empty:
            return
        except Exception:
            return

    @staticmethod
    def _emit_tool_ui_event(dp2qt_queue, prefix: str, payload: dict):
        event_type = "tool_call_started" if prefix == TOOL_CALL_START_EVENT_PREFIX else "tool_call_updated"
        event_payload = dict(payload)
        event_payload["type"] = event_type
        dp2qt_queue.put(event_payload)

    def _build_model_response_payload(
        self,
        turn_id: str,
        character_name: str,
        segments: list[dict[str, object]],
        turn_complete: bool = True,
    ) -> dict[str, object]:
        """
        构造发送给主线程语音合成链路的模型回复事件。

        :param turn_id: 当前轮次对话的 id（用户每在输入框输入一次文字并发送，算作一轮对话）
        :param character_name: 当前角色的名称
        :param segments: 本次模型回复的文本段落列表，每个段落包含 text、translation、emotion 等字段
        :param turn_complete: 这轮消息是否结束了。对于模型在工具调用时发送的过渡消息，该值为 False；对于正常的完整回复，该值为 True
        """
        return {
            "type": "model_response",
            "chat_id": self.current_chat.chat_id,
            "turn_id": turn_id,
            "character_name": character_name,
            "sakiko_state": self.sakiko_state,
            "audio_language_choice": self.audio_language_choice,
            "if_generate_audio": self.if_generate_audio,
            "turn_complete": turn_complete,
            "segments": segments,
        }

    def _emit_turn_complete(self, dp2qt_queue, chat_id: str, turn_id: str, status: str = "ok") -> None:
        """结算本轮隐藏过程并通知 UI，保存失败仍保留内存中的完整结果。"""
        if getattr(self, "_chatgpt_lease_turn", None) == turn_id:
            self._chatgpt_turn_lease.close()
            self._chatgpt_turn_lease = None
            self._chatgpt_lease_turn = None
        chat = self.chat_manager.get_chat_by_id(chat_id)
        if chat is not None and chat.turns and chat.turns[-1]["id"] == turn_id:
            chat._timeline.finish_turn(status)
            # 已返回的结果不回退，未收到回执的调用要结束运行态，不能宣称操作已取消。
            for record in chat.get_tool_call_records():
                if record.turn_id == turn_id and record.status == "running":
                    record.status = "interrupted"
                    record.result_content = "本轮已结束，工具结果未确认。"
                    record.updated_at = int(time.time())
                    self._emit_tool_ui_event(dp2qt_queue, TOOL_CALL_UPDATE_EVENT_PREFIX,
                                             dict(record.to_dict(), chat_id=chat_id))
            try:
                self.chat_manager.save()
            except Exception:
                logger.exception("轮次结束时保存失败，内存内容保留并阻止后续生成。")
        dp2qt_queue.put({
            "type": "assistant_turn_complete",
            "chat_id": chat_id,
            "turn_id": turn_id,
            "status": status,
        })
        self._finish_worldbook_diagnostic(
            chat_id,
            turn_id,
            status,
            dp2qt_queue,
        )
        # 如果某轮对话被标记为取消且调用了本函数，那么说明整轮对话处理流程完成了
        # 直接从取消列表中删掉这轮对话。
        if status in {"cancelled", "error"}:
            self.clear_cancelled_turn(chat_id, turn_id)

    def _emit_turn_phase(
        self,
        dp2qt_queue: _QueueWriter,
        chat_id: str,
        turn_id: str,
        phase: str,
        message: str | None = None,
    ) -> None:
        """
        通知 UI 某一轮对话进入新的处理阶段。
        """
        payload: dict[str, object] = {
            "type": "assistant_turn_phase",
            "chat_id": chat_id,
            "turn_id": turn_id,
            "phase": phase,
        }
        if message:
            payload["message"] = message
        dp2qt_queue.put(payload)

    def _emit_turn_error(
        self,
        dp2qt_queue: _QueueWriter,
        chat_id: str,
        turn_id: str,
        message: str,
    ) -> None:
        """
        通知 UI 当前对话轮次发生用户可见错误。
        """
        if (chat_id, turn_id) == getattr(self, "_saved_theater_turn", None):
            # 只改这次成功写盘后的收尾错误，完整异常仍由调用者写入日志。
            message = "剧本已成功保存，但角色暂时未能完成回复。可点击「打开小剧场体验」查看。"
        dp2qt_queue.put({
            "type": "assistant_turn_error",
            "chat_id": chat_id,
            "turn_id": turn_id,
            "message": message,
        })

    @staticmethod
    def _segment_from_message(message_index: int, message: Message, force_no_audio: bool) -> dict[str, object]:
        """
        从一条 assistant 消息构造跨线程片段数据。
        """
        return {
            "message_index": message_index,
            "line_id": message.id,
            "text": message.text,
            "translation": message.translation,
            "emotion": message.emotion.as_label(),
            "force_no_audio": force_no_audio,
            "performance": performance_payload(message.performance),
        }

    @staticmethod
    def _strip_json_markdown_fence(text: str) -> str:
        """
        去掉模型偶尔包裹在 JSON 外层的 Markdown 代码块标记。
        """
        json_str = text.strip()
        if json_str.startswith('```'):
            json_str = re.sub(r'^```(?:json)?\s*', '', json_str)
            json_str = re.sub(r'\s*```$', '', json_str)
        return json_str.strip()

    @staticmethod
    def _extract_response_content(response: object) -> str:
        """
        从 LiteLLM/OpenAI 风格响应中提取 assistant content。
        """
        from llm.types import LLMResult
        if isinstance(response, LLMResult):
            return response.text
        message: object = None
        if isinstance(response, dict):
            choices = response.get("choices")
            if isinstance(choices, list) and choices:
                first_choice = choices[0]
                if isinstance(first_choice, dict):
                    message = first_choice.get("message")
        else:
            choices = getattr(response, "choices", None)
            if isinstance(choices, list) and choices:
                first_choice = choices[0]
                message = getattr(first_choice, "message", None)

        if isinstance(message, dict):
            return str(message.get("content") or "")
        if message is not None:
            return str(getattr(message, "content", "") or "")
        return ""

    @staticmethod
    def _emotion_from_model_value(emotion: str) -> EmotionEnum:
        """
        将模型输出的情绪字符串转换为程序内部枚举。
        """
        return EmotionEnum.from_string(emotion)

    @staticmethod
    def _allowed_model_emotions() -> set[str]:
        """
        返回机器输出协议允许的情绪值。
        """
        return {
            "happiness",
            "sadness",
            "anger",
            "surprise",
            "fear",
            "disgust",
            "like",
        }

    def _parse_model_segments_payload(self, content: str, strict_mode: bool = True) -> list[dict[str, object]]:
        """
        解析并校验模型输出的顶层 JSON array 对话段落。

        :param content: 模型返回的内容
        :param strict_mode: 是否开启严格校验。关闭时会忽略多余字段，并对 emotion、translation 等可恢复字段做兜底。
        """
        json_str = self._strip_json_markdown_fence(content)
        if not json_str:
            raise ValueError("模型返回内容为空。")

        parsed_data = json.loads(json_str)
        if isinstance(parsed_data, dict):
            parsed_data = [parsed_data]
        elif not isinstance(parsed_data, list):
            raise ValueError("模型输出的 JSON 顶层必须是 array。")

        if not parsed_data:
            raise ValueError("模型输出的 JSON array 不能为空。")

        allowed_keys = {"text", "emotion", "translation", "performance"}
        allowed_emotions = self._allowed_model_emotions()
        need_translation = self.audio_language_choice == '日英混合'
        segments: list[dict[str, object]] = []
        for index, item in enumerate(parsed_data):
            if not isinstance(item, dict):
                raise ValueError(f"第 {index + 1} 个段落不是 JSON object。")

            extra_keys = set(str(key) for key in item.keys()) - allowed_keys
            if extra_keys and strict_mode:
                raise ValueError(f"第 {index + 1} 个段落包含多余字段：{sorted(extra_keys)}。")

            text = str(item.get("text") or "").strip()
            if not text:
                raise ValueError(f"第 {index + 1} 个段落缺少 text。")

            emotion = str(item.get("emotion") or "").strip().lower()
            if emotion not in allowed_emotions:
                if strict_mode:
                    raise ValueError(f"第 {index + 1} 个段落 emotion 不合法：{emotion or '空'}。")
                else:
                    # 开心情绪做兜底
                    emotion = "happiness"

            segment: dict[str, object] = {"text": text, "emotion": emotion}
            selection = performance_payload(item.get("performance"))
            if selection is not None:
                segment["performance"] = selection
            if need_translation:
                translation = str(item.get("translation") or "").strip()
                if not translation and strict_mode:
                    raise ValueError(f"第 {index + 1} 个段落缺少 translation。")
                segment["translation"] = translation
            segments.append(segment)

        return segments

    def _segments_to_messages(
        self,
        character_name: str,
        segments: list[dict[str, object]],
        force_no_audio: bool = False,
    ) -> list[int]:
        """
        将校验后的模型段落写入当前对话，并返回新增消息索引。
        """
        added_msg_indices: list[int] = []
        for item in segments:
            msg = Message(
                character_name=character_name,
                text=str(item["text"]),
                translation=str(item.get("translation", "")),
                emotion=self._emotion_from_model_value(str(item["emotion"])),
                performance=PerformanceSelection.from_value(item.get("performance")),
                audio_path="NO_AUDIO" if force_no_audio else ("" if self.if_generate_audio else "NO_AUDIO"),
            )
            self.current_chat.add_message(msg)
            if msg.id:
                entry = next(entry for _, _, entry in self.current_chat._timeline.entries() if entry["id"] == msg.id)
                entry["spoken"]["language"] = "ja" if self.audio_language_choice == "日英混合" else "zh"
            added_msg_indices.append(len(self.current_chat.message_list) - 1)
        return added_msg_indices

    def _run_json_completion_with_empty_retry(
        self,
        messages: list[dict[str, object]],
        reasoning_kwargs: dict[str, object],
        max_tokens: int = -1,
        phase: str = "final_json",
    ) -> tuple[str, bool]:
        """
        发起最终结构化回复请求，并在空 content 时静默重试一次。

        返回值中的 bool 表示本次成功返回内容时是否实际启用了 JSON Mode。
        """
        import litellm

        use_json_mode = self._supports_json_object_response_format_for_current_config()
        for _ in range(2):
            request_kwargs = {
                "stream": False,
                **reasoning_kwargs,
            }
            if max_tokens > 0:
                request_kwargs["max_tokens"] = max_tokens
            if use_json_mode:
                request_kwargs["response_format"] = {"type": "json_object"}
            request_kwargs[CACHE_DEBUG_PHASE_KEY] = phase
            try:
                response = self._completion_with_current_config(
                    model="json-runtime",
                    messages=messages,
                    tools=None,
                    tool_choice="none",
                    **request_kwargs,
                )
            except (litellm.exceptions.BadRequestError, LLMError) as exc:
                if use_json_mode and self._is_response_format_unsupported(exc):
                    logger.warning("当前模型或服务不支持 JSON Mode，降级为普通补全。")
                    use_json_mode = False
                    fallback_kwargs = {
                        "stream": False,
                        CACHE_DEBUG_PHASE_KEY: f"{phase}_fallback",
                        **reasoning_kwargs,
                    }
                    if max_tokens > 0:
                        fallback_kwargs["max_tokens"] = max_tokens
                    if max_tokens > 0:
                        response = self._completion_with_current_config(
                            model="json-runtime",
                            messages=messages,
                            tools=None,
                            tool_choice="none",
                            **fallback_kwargs,
                        )
                    else:
                        response = self._completion_with_current_config(
                            model="json-runtime",
                            messages=messages,
                            tools=None,
                            tool_choice="none",
                            **fallback_kwargs,
                        )
                else:
                    raise

            last_content = self._extract_response_content(response).strip()
            if last_content:
                return last_content, use_json_mode

        raise ValueError("模型连续返回空内容。")

    def _run_plain_completion_turn(
        self,
        messages: list[dict[str, object]],
        reasoning_kwargs: dict[str, object],
        preview_options: dict[str, object] | None = None,
    ) -> AgentRunResult:
        """
        执行不带工具 schema 的普通模型补全，并包装为统一的本轮结果。
        """
        runtime_messages = self._prepare_runtime_messages(messages)
        response = self._completion_with_current_config(
            model="plain-runtime",
            messages=runtime_messages,
            tools=None,
            tool_choice="none",
            stream=False,
            **reasoning_kwargs,
            **(preview_options or {}),
        )
        return AgentRunResult(
            final_content=self._extract_response_content(response).strip(),
            messages=runtime_messages,
            tool_rounds=0,
            tool_errors=0,
            tool_execution_records=[],
        )

    def _supports_json_object_response_format_for_current_config(self) -> bool:
        """
        使用 LiteLLM 的模型参数表判断当前配置是否应尝试 JSON Mode。
        """
        import litellm
        if getattr(getattr(self.d_sakiko_config, "custom_llm_api_protocol", None), "value", "") == "responses" and self.d_sakiko_config.enable_custom_llm_api_provider.value:
            return True

        get_supported_params = getattr(litellm, "get_supported_openai_params", None)
        if not callable(get_supported_params):
            return False

        model = self._current_litellm_model_name()
        try:
            params = get_supported_params(model=model)
        except Exception as exc:
            logger.warning("查询模型 JSON Mode 支持失败，降级为普通补全：%s", exc)
            return False

        return isinstance(params, list) and "response_format" in params

    def _current_litellm_model_name(self) -> str:
        """与生成请求共用模型连接解析，避免配置页和运行时选择不同模型。"""
        from llm.configuration import resolve_config
        connection = resolve_config(self.d_sakiko_config)
        return ensure_openai_compatible_model(connection.model) if connection.protocol == "responses" else connection.model

    def _current_model_supports_vision(self) -> bool:
        """判断当前 LiteLLM 模型是否支持视觉输入。"""
        model = self._current_litellm_model_name()
        from llm.configuration import resolve_config
        return model_supports_image_upload(
            model,
            use_default_deepseek_api=bool(self.d_sakiko_config.use_default_deepseek_api.value),
            allow_unknown=(resolve_config(self.d_sakiko_config).protocol == "responses" or bool(self.d_sakiko_config.enable_custom_llm_api_provider.value)
                           and getattr(getattr(self.d_sakiko_config, "custom_llm_api_protocol", None), "value", "") == "responses"),
        )

    @staticmethod
    def _image_source_paths_from_command(command: dict[str, object]) -> list[str]:
        """从前端命令中提取图片源文件路径列表。"""
        raw_paths = command.get("image_source_paths")
        if not isinstance(raw_paths, list):
            return []
        return [path for path in raw_paths if isinstance(path, str) and path]

    @staticmethod
    def _draft_attachment_ids_from_command(command: dict[str, object]) -> list[str]:
        """从前端命令中提取由附件管理器登记的草稿 ID。"""
        raw_attachments = command.get("draft_attachments")
        if not isinstance(raw_attachments, list):
            return []
        result: list[str] = []
        for raw_attachment in raw_attachments:
            if not isinstance(raw_attachment, dict):
                continue
            draft_id = raw_attachment.get("draft_attachment_id")
            if isinstance(draft_id, str) and draft_id:
                result.append(draft_id)
        return result

    def _commit_draft_attachments(
            self,
            chat_id: str,
            draft_attachment_ids: Sequence[str],
            service: DeepSeekFileServiceConfig | None,
    ) -> list[MessageAttachment]:
        """二次核对服务作用域，并把图片草稿转为正式附件。"""
        attachments: list[MessageAttachment] = []
        for draft_id in draft_attachment_ids:
            if service is not None:
                self.remote_attachment_manager.ensure_draft_remote_reference(
                    draft_id,
                    service,
                )
            attachments.append(
                self.remote_attachment_manager.commit_draft_attachment(draft_id, chat_id)
            )
        return attachments

    def _import_image_source_attachments(
        self,
        chat_id: str,
        image_source_paths: Sequence[str],
    ) -> list[MessageAttachment]:
        """导入前端图片源文件并生成正式消息附件。"""
        return [
            import_image_attachment(chat_id, source_path)
            for source_path in image_source_paths
        ]

    def _emit_business_turn_error(
        self,
        dp2qt_queue: _QueueWriter,
        chat_id: str,
        turn_id: str,
        message: str,
    ) -> None:
        """向前端报告无需 traceback 的用户可见业务错误。"""
        logger.warning("对话发送时出现问题：%s", message)
        self._emit_turn_error(dp2qt_queue, chat_id, turn_id, message)

    @staticmethod
    def _is_response_format_unsupported(exc: "litellm.exceptions.BadRequestError") -> bool:
        """
        判断 BadRequest 是否来自 response_format/JSON Mode 不兼容。
        """
        message = str(getattr(exc, "message", str(exc)) or "").lower()
        return (
            "response_format" in message
            or "json_object" in message
            or "json mode" in message
        )

    def _build_final_json_messages(
        self,
        base_messages: list[dict[str, object]],
        candidate_content: str = "",
    ) -> list[dict[str, object]]:
        """
        基于工具调用临时历史构造最终 JSON 回复请求。
        """
        messages = [dict(one) for one in base_messages]
        candidate = str(candidate_content or "").strip()
        if candidate:
            messages.append({
                "role": "assistant",
                "content": candidate,
            })
        messages.append({
            "role": "user",
            "content": (
                "请将上一条 assistant 候选回复转换为本轮最终回复。\n"
                "上一条 assistant 仅是候选草稿，不代表格式正确；如果它已经是自然语言或格式不合格，"
                "请转换为正确 JSON array，不要照抄错误格式。\n"
                "如果草稿有多句，请保留各句实质内容，不要只返回第一句。情绪须改为以下允许值之一："
                + "、".join(sorted(self._allowed_model_emotions())) + "。\n"
                "本轮工具调用的 prelude 已经说给用户听了。如果草稿开头只是换个说法重复它，省去重复开场，保留后续新内容。\n"
                "只输出符合 Machine Output Contract 的 JSON array。"
            ),
        })
        return messages

    def _build_format_retry_messages(self, invalid_content: str, reason: str) -> list[dict[str, object]]:
        """
        构造 schema 格式纠正 retry 请求。
        """
        return [
            {
                "role": "system",
                "content": self._build_runtime_system_instruction(),
            },
            {
                "role": "user",
                "content": (
                    "下面是模型输出，可能不是合法 JSON，或不符合业务 schema。\n"
                    "请只纠正 JSON 结构、字段和缺失项，不要改写语义。\n"
                    f"校验错误：{reason}\n"
                    f"本轮控制信息：\n{getattr(self, '_turn_runtime_controls', None) or self._build_turn_runtime_controls()}\n"
                    "原始输出：\n"
                    f"{invalid_content}"
                ),
            },
        ]

    def _retry_model_segments_format(
        self,
        invalid_content: str,
        reason: str,
        reasoning_kwargs: dict[str, object],
        strict_mode: bool = True,
    ) -> list[dict[str, object]]:
        """
        对 schema 不合格的非空输出做一次格式纠正 retry。
        """
        logger.warning("模型输出格式不合格，正在尝试纠正。错误原因：%s；原始输出：%s", reason, invalid_content)
        retry_content, _used_json_mode = self._run_json_completion_with_empty_retry(
            self._build_format_retry_messages(invalid_content, reason),
            reasoning_kwargs,
            phase="format_retry",
        )
        return self._parse_model_segments_payload(retry_content, strict_mode)

    def _reject_current_dialogue(self, raw: str) -> None:
        """不合格的台词只留诊断，不能作为已验收回复重新进入模型历史。"""
        turns = getattr(self.current_chat, "turns", None)
        if not isinstance(turns, list):
            return
        if not turns:
            return
        # 只能拒收最新的未展示候选，不能误伤同文的历史台词或工具响应。
        for message in reversed(turns[-1]["messages"]):
            if message.get("kind") != "assistant":
                continue
            if any(part.get("kind") in {"dialogue", "tool-call"} for part in message.get("parts", [])):
                return
            extensions = message.get("extensions", {})
            original = extensions.get("rawText", "")
            # 工具循环会重排 JSON 字段，按相同的转换规则比较。
            if original == raw or ToolCallingAgentRuntime._parse_content_json(original)["final_content"] == raw:
                extensions["rejectedDialogue"] = True
                message.get("protocol", {})["invalidated"] = True
            return

    def _run_final_json_completion(
        self,
        runtime_messages: list[dict[str, object]],
        candidate_content: str,
        reasoning_kwargs: dict[str, object],
    ) -> list[dict[str, object]] | str:
        """
        在工具调用阶段结束后，先验收最终候选内容。

        如果工具循环最后一次模型输出已经符合 Machine Output Contract，直接复用；
        只有候选内容不合格时，才发起最终 JSON Mode 请求让模型收口格式。
        """
        candidate = str(candidate_content or "").strip()
        if candidate:
            try:
                return self._parse_model_segments_payload(candidate)
            except (json.JSONDecodeError, ValueError) as exc:
                self._reject_current_dialogue(candidate)
                logger.debug("工具循环最终候选格式不合格，改用最终 JSON 收口请求。原因：%s", exc)

        generated, used_json_mode = self._run_json_completion_with_empty_retry(
            self._build_final_json_messages(runtime_messages, candidate_content),
            reasoning_kwargs,
        )

        try:
            return self._parse_model_segments_payload(generated)
        except json.JSONDecodeError:
            self._reject_current_dialogue(generated)
            try:
                return self._retry_model_segments_format(
                    invalid_content=generated,
                    reason="输出不是合法 JSON。",
                    reasoning_kwargs=reasoning_kwargs,
                    strict_mode=False, # 失败一次之后放松要求
                )
            except ValueError:
                return generated
        except ValueError as exc:
            self._reject_current_dialogue(generated)
            # 最多两次纠正格式错误的请求
            try:
                return self._retry_model_segments_format(
                    invalid_content=generated,
                    reason=str(exc),
                    reasoning_kwargs=reasoning_kwargs,
                    strict_mode=False, # 放松要求
                )
            except ValueError:
                return generated

    def _report_model_format_error(
        self,
        dp2qt_queue: _QueueWriter,
        chat_id: str,
        turn_id: str,
        is_text_generating_queue: _TextGeneratingQueue,
        message: str,
    ) -> None:
        """
        向 UI 报告模型输出格式错误，但保留用户原始消息。
        """
        logger.warning("模型输出格式错误：%s", message)
        self._emit_turn_error(
            dp2qt_queue,
            chat_id,
            turn_id,
            f"模型返回内容格式不符合要求，请重试。\n\n详细信息：\n{message}",
        )
        self._clear_failed_turn_state(is_text_generating_queue, rollback_user_message=False)

    def _record_tool_call_started(
        self,
        dp2qt_queue,
        tool_call_id: str,
        tool_name: str,
        arguments: dict[str, object],
        message_index: int,
    ) -> None:
        now_ts = int(time.time())
        record = ToolCallRecordMeta(
            tool_call_id=tool_call_id,
            turn_id=self.current_chat.turns[-1]["id"],
            tool_name=tool_name,
            arguments=dict(arguments),
            message_index=message_index,
            status="running",
            result_content="工具运行中...",
            duration_sec=None,
            started_at=now_ts,
            updated_at=now_ts,
        )
        self.current_chat.append_tool_call_record(record)
        one = record.to_dict()
        one["chat_id"] = self.current_chat.chat_id

        self._session_tool_call_records.append(dict(one))
        self._session_tool_call_records = self._session_tool_call_records[-300:]

        self._emit_tool_ui_event(dp2qt_queue, TOOL_CALL_START_EVENT_PREFIX, one)

    def _record_tool_call_completed(self, dp2qt_queue, tool_exec: dict) -> None:
        target_id = str(tool_exec.get("tool_call_id") or "")
        if not target_id:
            return

        records = self.current_chat.get_tool_call_records()
        for one in reversed(records):
            if one.tool_call_id == target_id:
                one.status = "completed"
                one.duration_sec = float(tool_exec.get("duration_sec") or 0.0)
                one.result_content = str(tool_exec.get("result_content") or "")
                one.raw_result_content = str(tool_exec.get("raw_result_content") or "")
                one.ok = bool(tool_exec.get("ok", True))
                one.updated_at = int(time.time())
                self.current_chat.update_tool_call_record(one)
                payload = one.to_dict()
                payload.pop("raw_result_content", None)
                payload["chat_id"] = self.current_chat.chat_id
                self._emit_tool_ui_event(dp2qt_queue, TOOL_CALL_UPDATE_EVENT_PREFIX, payload)

                for j in range(len(self._session_tool_call_records) - 1, -1, -1):
                    session_one = self._session_tool_call_records[j]
                    if str(session_one.get("tool_call_id")) == target_id:
                        self._session_tool_call_records[j] = dict(payload)
                        break
                break

    def _before_visible_tool(self, queue, chat_id, turn_id, call):
        """每项实际执行前再次检查停止请求，包括静默调用和刚结束等待的操作。"""
        if self.is_turn_cancelled(chat_id, turn_id):
            raise LLMError("cancelled", "本轮对话已停止。")
        queue.put(dict(type="tool_executing", chat_id=chat_id, turn_id=turn_id,
                       tool_name=call.name, tool_call_id=call.tool_call_id))

    def _build_interim_message_callback(self, text_queue, is_audio_play_complete, is_text_generating_queue, dp2qt_queue, chat_id: str, turn_id: str):
        """创建同步登记回调，真实台词入队后将等待操作交还工具循环。"""
        def _callback(interim_text: str, tool_calls: object = None, silent: bool = False,
                      *, response: object = None) -> Callable[[], None] | None:
            """把过渡台词按原模型响应身份入档，再交给已有语音链路。"""
            if self.is_turn_cancelled(chat_id, turn_id):
                return
            cleaned = (interim_text or "").strip()
            raw_tool_calls = tool_calls if isinstance(tool_calls, list) else []
            if silent or not cleaned:
                for call in raw_tool_calls:
                    self._record_tool_call_started(dp2qt_queue, call.tool_call_id, call.name, call.arguments, -1)
                return

            response_id = self.current_chat.response_message_id(response) if response is not None else None

            character_name = self.get_current_character().character_name
            added_msg_indices: list[int] = []
            try:
                json_str = cleaned
                if json_str.startswith('```'):
                    json_str = re.sub(r'^```(?:json)?\s*', '', json_str)
                    json_str = re.sub(r'\s*```$', '', json_str)
                parsed_data = json.loads(json_str)
                if isinstance(parsed_data, list):
                    for item in parsed_data:
                        text = item.get('text', '')
                        if not text:
                            continue
                        msg = Message(
                            character_name=character_name,
                            text=text,
                            translation=item.get('translation', ''),
                            emotion=EmotionEnum.from_string(item.get('emotion', 'happiness')),
                            audio_path="" if self.if_generate_audio else "NO_AUDIO"
                        )
                        self.current_chat.add_message(msg, assistant_message_id=response_id)
                        added_msg_indices.append(len(self.current_chat.message_list) - 1)
                elif isinstance(parsed_data, dict):
                    msg = Message(
                        character_name=character_name,
                        text=parsed_data.get('text', cleaned),
                        translation=parsed_data.get('translation', ''),
                        emotion=EmotionEnum.from_string(parsed_data.get('emotion', 'happiness')),
                        audio_path="" if self.if_generate_audio else "NO_AUDIO"
                    )
                    self.current_chat.add_message(msg, assistant_message_id=response_id)
                    added_msg_indices.append(len(self.current_chat.message_list) - 1)
                else:
                    raise ValueError("Unexpected JSON type")
            except (json.JSONDecodeError, KeyError, AttributeError, ValueError):
                assistant_msg = Message(
                    character_name=character_name,
                    text=cleaned,
                    translation="",
                    emotion=EmotionEnum.HAPPINESS,
                    audio_path="" if self.if_generate_audio else "NO_AUDIO"
                )
                self.current_chat.add_message(assistant_msg, assistant_message_id=response_id)
                added_msg_indices.append(len(self.current_chat.message_list) - 1)

            for call in raw_tool_calls:
                self._record_tool_call_started(dp2qt_queue, call.tool_call_id, call.name, call.arguments,
                                               added_msg_indices[-1])

            segments = [
                self._segment_from_message(index, self.current_chat.message_list[index], False)
                for index in added_msg_indices
            ]
            payload = self._build_model_response_payload(turn_id, character_name, segments, turn_complete=False)
            track_interim = getattr(dp2qt_queue, "track_interim", None)
            if callable(track_interim) and any(call.name in PLAYBACK_TOOLS for call in raw_tool_calls):
                wait = track_interim(payload)
            else:
                # 普通查询和 WebUI 沿用语音线程回执。WebUI 只确认合成及消息投递，不等待浏览器播放。
                def wait():
                    """消费本批语音线程的完成标记。"""
                    self._wait_audio_turn_complete(is_audio_play_complete)

            is_text_generating_queue.put('no_complete')
            text_queue.put(payload)
            return wait

        return _callback

    def _normalize_input_command(self, raw_input: object) -> Optional[dict[str, object]]:
        """
        将旧字符串输入和新结构化输入统一成命令字典。
        """
        if isinstance(raw_input, dict):
            return raw_input
        if not isinstance(raw_input, str):
            return None

        text = raw_input.strip()
        if text == "bye":
            return {"type": "exit"}
        if text in {"mask", "conv", "v", "s", "clr", "l", "start_talking", "stop_talking", "change_l2d_background"}:
            return {"type": "legacy_command", "command": text, "chat_id": self.current_chat.chat_id}
        if text.startswith("change_l2d_model"):
            return {"type": "legacy_command", "command": text, "chat_id": self.current_chat.chat_id}
        return {"type": "send_message", "chat_id": self.current_chat.chat_id, "text": raw_input}

    def _require_current_chat(self, command: dict[str, object], message_queue) -> Optional[Chat]:
        """
        校验命令的 chat_id 是否存在且等于当前对话；不一致时拒绝执行。
        """
        chat_id = command.get("chat_id")
        if not isinstance(chat_id, str) or not chat_id:
            message_queue.put("命令缺少对话编号，已拒绝执行。")
            logger.warning("拒绝缺少 chat_id 的命令：%s", command)
            return None
        chat = self.chat_manager.get_chat_by_id(chat_id)
        if chat is None:
            message_queue.put("找不到目标对话，已拒绝执行。")
            logger.warning("拒绝指向不存在 chat_id 的命令：%s", command)
            return None
        if chat_id != self.current_chat_id:
            message_queue.put("当前对话与命令目标不一致，已拒绝执行。")
            logger.warning("拒绝跨当前对话执行的命令：%s，current_chat_id=%s", command, self.current_chat_id)
            return None
        return chat

    def _handle_non_message_command(
        self,
        command: dict[str, object],
        text_queue,
        message_queue,
        char_is_converted_queue,
        change_char_queue,
        dp2qt_queue,
    ) -> bool:
        """
        处理不需要调用大模型的命令；返回 True 表示本轮已经处理完毕。
        """
        command_type = str(command.get("type") or "")
        if command_type == "exit":
            text_queue.put("bye")
            return True

        if command_type == "switch_chat":
            chat_id = command.get("chat_id")
            if isinstance(chat_id, str) and self.switch_chat(chat_id):
                character = self.get_current_character()
                dp2qt_queue.put({"type": "chat_switched", "chat_id": chat_id, "character_name": character.character_name})
            else:
                message_queue.put("切换对话失败：找不到目标对话。")
            return True

        if command_type == "send_message":
            return False

        chat = self._require_current_chat(command, message_queue)
        if chat is None:
            return True

        if command_type in {"clear_chat", "toggle_voice", "toggle_language"}:
            legacy_command_by_type = {
                "clear_chat": "clr",
                "toggle_voice": "v",
                "toggle_language": "l",
            }
            command = {
                "type": "legacy_command",
                "command": legacy_command_by_type[command_type],
                "chat_id": chat.chat_id,
            }
            command_type = "legacy_command"

        if command_type != "legacy_command":
            message_queue.put("未知命令，已拒绝执行。")
            logger.warning("未知 qt2dp 命令：%s", command)
            return True

        legacy_command = str(command.get("command") or "")
        if legacy_command in {"mask_on", "mask_off"}:
            if self.if_sakiko:
                from live2d_support.mask_actions import mask_actions
                action = "on" if legacy_command == "mask_on" else "off"
                path = chat.get_custom_live2d_model_meta("祥子")
                if self.sakiko_state and action in mask_actions(path):
                    char_is_converted_queue.put({"type": "mask_action", "action": action})
                else:
                    message_queue.put("当前形态或模型未配置对应的面具动作。")
            else:
                message_queue.put("祥子好像不在<w>")
            time.sleep(2)
            return True
        if legacy_command == "conv":
            if self.if_sakiko:
                previous = chat.get_character_form()
                previous_entry = chat.meta.character_forms.get("sakiko")
                chat.set_character_form("white" if previous == "black" else "black")
                try:
                    self.chat_manager.save()
                except Exception:
                    if previous_entry is None:
                        chat.meta.character_forms.pop("sakiko", None)
                    else:
                        chat.set_character_form(previous_entry)
                    logger.exception("保存祥子形态失败")
                    message_queue.put("切换形态失败：无法保存对话。")
                    return True
                self.sakiko_state = chat.get_character_form() == "black"
                target = chat.get_custom_live2d_model_meta("祥子")
                from live2d_support.model_normalizer import normalize_live2d_model_for_project
                normalized = normalize_live2d_model_for_project(target)
                if not normalized.ok:
                    logger.error("形态模型规范化失败，保留目标供渲染器报告：%s", normalized.error_message)
                message_queue.put("已切换为" + ("黑祥" if self.sakiko_state else "白祥"))
                change_char_queue.put({"type": "switch_live2d", "chat_id": chat.chat_id,
                                       "character_name": "祥子", "character_folder_name": "sakiko",
                                       "model_json": target,
                                       "sakiko_state": self.sakiko_state})
            else:
                message_queue.put("祥子好像不在<w>")
            time.sleep(2)
            return True
        if legacy_command == "v":
            if not self.get_current_character().has_valid_voice_model():
                message_queue.put("当前角色无法进行语音合成")
                logger.error("当前角色无法开启语音合成，缺少 GPT-SoVITS 模型或参考音频文件。")
                time.sleep(2)
                return True
            enabled = not bool(d_sakiko_config.voice_output_enabled.value)
            d_sakiko_config.set(d_sakiko_config.voice_output_enabled, enabled)
            self.if_generate_audio = enabled
            message_queue.put("已" + ("开启" if self.if_generate_audio else "关闭") + "语音合成")
            time.sleep(2)
            return True
        if legacy_command == "s":
            message_queue.put("请在右侧对话列表中切换对话。")
            time.sleep(1)
            return True
        if legacy_command == "clr":
            self.current_chat.clear_message_list()
            self._session_tool_call_records.clear()
            service = self._current_deepseek_file_service()
            self.remote_attachment_manager.submit_reconcile_and_cleanup(
                self._formal_attachments(),
                [service] if service is not None else [],
            )
            message_queue.put("已清空当前对话的聊天记录")
            time.sleep(2)
            return True
        if legacy_command in {"start_talking", "stop_talking", "change_l2d_background"}:
            change_char_queue.put({"type": legacy_command})
            return True
        if legacy_command.startswith("change_l2d_model"):
            message_queue.put("参数化 Live2D 模型命令已停用，请使用模型选择界面。")
            logger.warning("拒绝旧 Live2D 模型命令：%s", legacy_command)
            return True
        if legacy_command == "l":
            self.audio_language_choice = "中英混合" if self.audio_language_choice == "日英混合" else "日英混合"
            message_queue.put("已切换语言为：" + ("中文" if self.audio_language_choice == "中英混合" else "日文"))
            time.sleep(2)
            return True

        message_queue.put("未知命令，已拒绝执行。")
        logger.warning("未知 legacy 命令：%s", legacy_command)
        return True

    def _theater_status(self, queue, chat_id, turn_id, call_id, message, result):
        """复用申请记录，只在终态更新存档。发送成功通知不依赖模型的收尾回复。"""
        if result and result.get("saved"):
            self._saved_theater_turn = (chat_id, turn_id)
        chat = self.chat_manager.get_chat_by_id(chat_id)
        if chat is None:
            return
        record = next((r for r in reversed(chat.get_tool_call_records()) if r.tool_call_id == call_id), None)
        if record is None:
            return
        payload = record.to_dict()
        if result is not None:
            details = [message]
            if result["ok"]:
                details.extend(["阵容：" + "、".join(result["characters"]),
                                f"新增 {result['added']} 句，共 {result['total']} 句",
                                result["performance"]])
                if result["degraded"]:
                    details.append("使用默认编排：" + "、".join(result["degraded"]))
            record.status = "completed"
            record.updated_at = int(time.time())
            record.duration_sec = result.get("duration_sec", max(0, record.updated_at - record.started_at))
            details.append(f"耗时 {record.duration_sec:.1f} 秒")
            record.result_content = "\n".join(details)
            record.raw_result_content = json.dumps(result, ensure_ascii=False)
            record.ok = result["ok"]
            chat.update_tool_call_record(record)
            payload = record.to_dict()
        else:
            payload["result_content"] = message
        payload.update(chat_id=chat_id, turn_id=turn_id)
        self._emit_tool_ui_event(queue, TOOL_CALL_UPDATE_EVENT_PREFIX, payload)
        if result is not None:
            # 正常返回还会写入内部交稿结果；此处也覆盖写稿请求中断、没有交稿的出口。
            self.chat_manager.save()

    def _turn_tool_overlay(self, worldbook, enabled, chat_id, turn_id, author, queue=None):
        """给本轮叠加世界书及桌面小剧场工具，避免多次请求或不同会话共享确认状态。"""
        registry = worldbook.build_registry() if worldbook is not None else None
        confirm = getattr(self, "confirm_theater_creation", None)
        if not confirm or not enabled.intersection({"list_theater_scripts", "create_theater_script",
                                                    "continue_theater_script"}):
            return registry
        from chat.theater_tools import TheaterTools
        from chat.tool_calling import ToolRegistry, register_theater_tools

        from theater_generation.service import GenerationService

        def service_factory():
            """用户确认后才按小剧场超时冻结连接，沿用主程序的内置密钥来源。"""
            return GenerationService.from_settings(self.d_sakiko_config, str(getattr(self, "model", "") or ""))

        def status(call_id, message, result):
            """将阶段通知路由回发起本次创作的会话。"""
            if queue is not None:
                self._theater_status(queue, chat_id, turn_id, call_id, message, result)

        session = TheaterTools(chat_id, turn_id, author, self.character_list, confirm,
                               lambda: self.is_turn_cancelled(chat_id, turn_id),
                               service_factory=service_factory, on_status=status)
        if registry is None:
            registry = ToolRegistry()
        register_theater_tools(registry, session)
        return registry

    def text_generator(self,
                       text_queue,
                       is_audio_play_complete,
                       is_text_generating_queue,
                       dp2qt_queue,
                       qt2dp_queue,
                       message_queue,
                       char_is_converted_queue,
                       change_char_queue,
                       AudioGenerator, *, enable_lottery_ui=True):
        """处理主聊天消息，按轮次组装可用工具并将生成结果交给桌面界面和语音队列。"""
        import litellm
        # 允许静默丢弃部分参数（比如对 GPT-5 系列的推理模型，允许静默的丢弃温度设置）
        # 能力未知不能当作不支持；由统一请求层返回可处理的明确错误。

        # --- 定时提醒功能支持 ---
        from chat.reminder_manager import ReminderManager
        # 使用闭包回调直接将消息推入当前函数内的 qt2dp_queue，让下一次循环被读写
        reminder_mgr = ReminderManager(trigger_callback=lambda msg: qt2dp_queue.put(msg))
        live2d_tool_context: dict[str, str | None] = {
            "chat_id": None,
            "turn_id": None,
        }
        
        # --- 注册依赖前端环境的动态工具 ---
        def _get_char_folder() -> str:
            return self.get_current_character().character_folder_name

        def _change_live2d_model(new_model_json: str) -> dict[str, object]:
            """保存 AI 选择的服装；默认模型恢复为跟随角色配置。"""
            from live2d_support.model_catalog import Live2DModelCatalog

            character = self.get_current_character()
            character_name = character.character_name
            project_root = Path(__file__).resolve().parents[1]
            catalog = Live2DModelCatalog(project_root / "live2d_related", project_root)
            form = self.current_chat.get_character_form(character.character_folder_name)
            option = catalog.find_by_path(character.character_folder_name, new_model_json, form=form)
            if option is None or not option.available:
                return {"ok": False, "error": "模型不属于当前形态的可选列表，请重新获取列表。"}
            from live2d_support.character_forms import explicit_model, set_model_override
            previous = explicit_model(self.current_chat.meta, character_name, character.character_folder_name, form)
            try:
                if option is not None and option.is_default:
                    self.current_chat.clear_custom_live2d_model_meta(character_name)
                else:
                    self.current_chat.update_custom_live2d_model_meta(character_name, new_model_json)
                self.chat_manager.save()
            except Exception:
                set_model_override(self.current_chat.meta, character_name, character.character_folder_name, previous, form)
                logger.exception("工具调用切换 Live2D 模型失败")
                return {"ok": False, "error": "无法保存模型选择。"}
            change_char_queue.put({
                "type": "switch_live2d",
                "chat_id": live2d_tool_context["chat_id"],
                "turn_id": live2d_tool_context["turn_id"],
                "character_name": character_name,
                "character_folder_name": character.character_folder_name,
                "model_json": new_model_json,
                "sakiko_state": self.sakiko_state,
            })
            updated_catalog = self._performance_catalog_for_turn()
            return {"ok": True, "status": "accepted", "current_form": form, "updated_form": form,
                    "current_form_name": {"black": "黑祥", "white": "白祥"}.get(form),
                    "model_name": option.display_name,
                    "output_contract": build_output_contract(updated_catalog),
                    "message": "已保存模型选择并发送加载请求；仅修改当前形态的模型。后续回复使用此模型的演出目录和输出要求。"}

        from chat.tool_calling import register_live2d_tools, register_reminder_tool, register_lottery_tool

        def _show_lottery_ui(title: str, options: list[str]) -> bool:
            payload = {
                "title": title,
                "options": options,
            }
            message_queue.put(LOTTERY_UI_EVENT_PREFIX + json.dumps(payload, ensure_ascii=False))
            return True

        register_live2d_tools(
            self.tool_runtime.tool_registry,
            get_char_folder_func=_get_char_folder,
            change_model_func=_change_live2d_model,
            get_form_func=lambda: self.current_chat.get_character_form(_get_char_folder()),
            get_model_func=lambda: self.current_chat.get_custom_live2d_model_meta(self.get_current_character().character_name),
        )
        register_reminder_tool(
            self.tool_runtime.tool_registry,
            add_reminder_func=reminder_mgr.add_reminder
        )
        if enable_lottery_ui:
            register_lottery_tool(
                self.tool_runtime.tool_registry,
                show_lottery_ui_func=_show_lottery_ui
            )
        # ---------------------------------

        AudioGenerator.wait_until_ready()
        while True:
            user_input = qt2dp_queue.get()
            # --------------------前面的一些判断逻辑

            command = self._normalize_input_command(user_input)
            if command is None:
                message_queue.put("无法识别输入命令，已忽略。")
                continue
            if self._handle_non_message_command(
                command=command,
                text_queue=text_queue,
                message_queue=message_queue,
                char_is_converted_queue=char_is_converted_queue,
                change_char_queue=change_char_queue,
                dp2qt_queue=dp2qt_queue,
            ):
                if command.get("type") == "exit":
                    self._close_worldbook_service()
                    break
                continue

            chat = self._require_current_chat(command, message_queue)
            if chat is None:
                continue

            # 保存原始用户输入（不含指令后缀），用于存储到 Chat 中
            command_text = command.get("text")
            raw_user_input = str(command_text if command_text is not None else "")
            image_source_paths = self._image_source_paths_from_command(command)
            draft_attachment_ids = self._draft_attachment_ids_from_command(command)
            if not raw_user_input and not image_source_paths and not draft_attachment_ids:
                raw_user_input = "（什么也没说）"
            # 获得 qtUI 给我们的 turn id
            # 如果 qtUI 没有提供 turn_id，我们就自己生成一个，保证每轮对话都有唯一 id 供后续追踪和关联工具调用使用。
            raw_turn_id = command.get("turn_id")
            turn_id = raw_turn_id if isinstance(raw_turn_id, str) and raw_turn_id else uuid.uuid4().hex
            active_chat_id = chat.chat_id
            live2d_tool_context["chat_id"] = active_chat_id
            live2d_tool_context["turn_id"] = turn_id
            self._request_chat_id = active_chat_id
            self._request_turn_id = turn_id
            if self.chat_manager.storage_error:
                self._emit_turn_error(dp2qt_queue, active_chat_id, turn_id, self.chat_manager.storage_error)
                self._emit_turn_complete(dp2qt_queue, active_chat_id, turn_id, "error")
                continue
            first_generation = chat.claim_first_title(turn_id)
            if first_generation:
                try:
                    self.chat_manager.save()
                except Exception:
                    self._emit_turn_error(dp2qt_queue, active_chat_id, turn_id, self.chat_manager.storage_error)
                    self._emit_turn_complete(dp2qt_queue, active_chat_id, turn_id, "error")
                    continue
            self._generated_title = ""
            self._web_displays: list[dict[str, object]] = []
            # 首次生成的机会在任何取消或业务校验之前消耗。
            # 不过一般人手速没这么快吧（
            if self.is_turn_cancelled(active_chat_id, turn_id):
                self._emit_turn_complete(dp2qt_queue, active_chat_id, turn_id, "cancelled")
                continue

            # 在附件处理前固定本轮工具选择，处理中修改设置只影响下一轮。
            enabled_tools_snapshot = chat.meta.enabled_tool_names()
            tool_calling_enabled = bool(enabled_tools_snapshot)

            # 复制一份模型配置，防止一轮对话中间配置修改导致出错。
            # 图片导入前也需要使用本轮锁定的模型配置判断视觉能力。
            self.d_sakiko_config = create_d_sakiko_config_snapshot()
            # 与模型配置一起锁定本轮秒数，所有后续格式修正和摘要使用同一值。
            from llm.configuration import resolve_config
            official_flash = supports_chat_tools(resolve_config(self.d_sakiko_config))
            self._native_web_turn = official_flash and "web_search" in enabled_tools_snapshot
            self._title_request_turn_id = turn_id if official_flash and first_generation else ""
            self._turn_request_timeout = request_timeout(self.d_sakiko_config)
            deepseek_file_service = self._current_deepseek_file_service()

            if (image_source_paths or draft_attachment_ids) and not self._current_model_supports_vision():
                self._emit_business_turn_error(
                    dp2qt_queue,
                    active_chat_id,
                    turn_id,
                    "当前模型不支持图片输入，请切换支持视觉的模型后重试。",
                )
                self._emit_turn_complete(dp2qt_queue, active_chat_id, turn_id, "error")
                continue

            if deepseek_file_service is not None:
                try:
                    self._ensure_current_deepseek_file_references(deepseek_file_service)
                except MissingLocalAttachmentError as exc:
                    self._emit_business_turn_error(
                        dp2qt_queue,
                        active_chat_id,
                        turn_id,
                        str(exc),
                    )
                    self._emit_turn_complete(dp2qt_queue, active_chat_id, turn_id, "error")
                    continue

            imported_attachments: list[MessageAttachment] = []
            if image_source_paths or draft_attachment_ids:
                try:
                    if draft_attachment_ids:
                        imported_attachments.extend(
                            self._commit_draft_attachments(
                                active_chat_id,
                                draft_attachment_ids,
                                deepseek_file_service,
                            )
                        )
                    if image_source_paths:
                        imported_attachments.extend(
                            self._import_image_source_attachments(
                                active_chat_id,
                                image_source_paths,
                            )
                        )
                except Exception as exc:
                    for draft_id in draft_attachment_ids:
                        self.remote_attachment_manager.rollback_commit(draft_id)
                    self._emit_business_turn_error(
                        dp2qt_queue,
                        active_chat_id,
                        turn_id,
                        f"图片导入失败：{exc}",
                    )
                    self._emit_turn_complete(dp2qt_queue, active_chat_id, turn_id, "error")
                    continue

            should_append_user_message = command.get("append_user_message") is not False
            self._rollback_user_message_on_error = should_append_user_message
            did_append_real_user_message = False
            turn_worldbook_snapshot: WorldbookTurnSnapshot | None = None
            raw_worldbook_snapshot = command.get("worldbook_snapshot")
            if isinstance(raw_worldbook_snapshot, dict):
                try:
                    turn_worldbook_snapshot = WorldbookTurnSnapshot.model_validate(
                        raw_worldbook_snapshot
                    )
                except (TypeError, ValueError):
                    logger.warning("忽略格式错误的入队世界书快照")
            if not should_append_user_message and turn_worldbook_snapshot is None:
                previous_user_index = chat.find_last_real_user_message_index()
                if previous_user_index is not None:
                    turn_worldbook_snapshot = chat.message_list[
                        previous_user_index
                    ].worldbook_snapshot
            if should_append_user_message:
                # 将原始用户输入（不含任何指令后缀）存入 Chat
                user_msg = Message(
                    character_name="User",
                    text=raw_user_input,
                    translation="",
                    emotion=EmotionEnum.HAPPINESS,
                    audio_path="",
                    attachments=imported_attachments,
                    worldbook_snapshot=turn_worldbook_snapshot,
                )
                self.current_chat.add_message(user_msg)
                self.current_chat.turns[-1]["id"] = turn_id
                did_append_real_user_message = Chat.is_real_user_message(user_msg)
                if imported_attachments:
                    try:
                        if deepseek_file_service is not None:
                            self._ensure_current_deepseek_file_references(
                                deepseek_file_service
                            )
                        self.chat_manager.save()
                    except Exception as exc:
                        self.current_chat.message_list.pop()
                        for draft_id in draft_attachment_ids:
                            self.remote_attachment_manager.rollback_commit(draft_id)
                        self._emit_business_turn_error(
                            dp2qt_queue,
                            active_chat_id,
                            turn_id,
                            f"图片消息保存失败：{exc}",
                        )
                        self._emit_turn_complete(dp2qt_queue, active_chat_id, turn_id, "error")
                        continue
                # 纯文本同样需要提交回执，不能等到回复或语音合成后才清理输入草稿。
                dp2qt_queue.put({
                    "type": "user_message_committed",
                    "chat_id": active_chat_id,
                    "turn_id": turn_id,
                    "draft_attachment_ids": list(draft_attachment_ids),
                })

            worldbook_diagnostic = self._start_worldbook_diagnostic(
                active_chat_id,
                turn_id,
                turn_worldbook_snapshot,
                raw_user_input,
            )

            character_name = self.get_current_character().character_name
            to_llm_msg = self._build_llm_messages_for_chat_turn(character_name)
            if did_append_real_user_message and self._maybe_update_rolling_summary(
                self.current_chat,
                character_name,
                to_llm_msg,
                dp2qt_queue=dp2qt_queue,
                turn_id=turn_id,
            ):
                to_llm_msg = self._build_llm_messages_for_chat_turn(character_name)
            if turn_worldbook_snapshot is not None:
                self._append_worldbook_runtime_instruction(to_llm_msg)
            to_llm_msg = self._inject_direct_worldbook_context(
                to_llm_msg,
                turn_worldbook_snapshot,
                raw_user_input,
                worldbook_diagnostic,
            )
            if self.is_turn_cancelled(active_chat_id, turn_id):
                self._emit_turn_complete(dp2qt_queue, active_chat_id, turn_id, "cancelled")
                continue
            if Chat.messages_contain_image_content(to_llm_msg) and not self._current_model_supports_vision():
                self._emit_business_turn_error(
                    dp2qt_queue,
                    active_chat_id,
                    turn_id,
                    "当前对话包含图片附件，但当前模型不支持视觉输入，请切换支持视觉的模型后继续。",
                )
                self._clear_failed_turn_state(
                    is_text_generating_queue,
                    rollback_user_message=should_append_user_message,
                )
                if imported_attachments:
                    try:
                        self.chat_manager.save()
                    except Exception:
                        logger.exception("回滚图片消息后保存聊天记录失败。")
                self._emit_turn_complete(dp2qt_queue, active_chat_id, turn_id, "error")
                continue

            self._emit_turn_phase(
                dp2qt_queue,
                active_chat_id,
                turn_id,
                "llm",
                f"{character_name}思考中...",
            )
            is_text_generating_queue.put('no_complete')		#正在生成文字的标志
            # 为本轮用户输入锁定推理配置；如果用户在工具调用过程中修改 UI 设置，只会影响下一轮输入。
            reasoning_kwargs_snapshot = self._build_current_reasoning_kwargs_snapshot()
            worldbook_tool_session: WorldbookToolSession | None = None
            if turn_worldbook_snapshot is not None:
                try:
                    worldbook_tool_session = WorldbookToolSession(
                        service=self._get_worldbook_service(),
                        context=turn_worldbook_snapshot,
                        fallback_query=self._build_worldbook_query_text(self.current_chat),
                    )
                except Exception:
                    logger.exception("创建本轮世界书工具失败，已静默降级")
            worldbook_tools_enabled = worldbook_tool_session is not None
            def prepare_first_segment(segment: dict[str, object]) -> None:
                """在整轮确认前把首段交给语音 worker。"""
                payload = self._build_model_response_payload(
                    turn_id, character_name, [segment], turn_complete=False,
                )
                text_queue.put(dict(payload, type="prepare_first_audio"))

            def discard_first_segment() -> None:
                """撤回失败尝试或工具过渡阶段产生的候选语音。"""
                text_queue.put(dict(type="discard_first_audio", chat_id=active_chat_id, turn_id=turn_id))

            preview_options: dict[str, object] = {}
            if self.if_generate_audio:
                preview_options.update(on_first_segment=prepare_first_segment, discard_first_segment=discard_first_segment)
            try:
                if tool_calling_enabled or worldbook_tools_enabled:
                    # 构造 interim_callback（期间文本回调），用于接收大模型在决定调用工具前输出的“过渡台词”（如：“请稍等，我查一下天气”）
                    # 该回调收到文本后会迅速将其推入 text_queue，触发前端的文字显示和后端的 GPT-SoVITS 语音合成。
                    interim_callback = self._build_interim_message_callback(
                        text_queue=text_queue,
                        is_audio_play_complete=is_audio_play_complete,
                        is_text_generating_queue=is_text_generating_queue,
                        dp2qt_queue=dp2qt_queue,
                        chat_id=active_chat_id,
                        turn_id=turn_id,
                    )

                    # 启动带有工具调用能力的 Agent 运行循环
                    # run() 内部会处理多轮 LLM 对话（如果触发了工具），直到提取出最终回答或达到循环上限才会返回 result。
                    runtime_result = self.tool_runtime.run(
                        model="tool-runtime",
                        messages=self._prepare_runtime_messages(to_llm_msg),
                        llm_kwargs={
                            "stream": False,
                            **reasoning_kwargs_snapshot,
                            **preview_options,
                        },
                        on_interim_message=interim_callback,
                        on_tool_executing=lambda call: self._before_visible_tool(
                            dp2qt_queue, active_chat_id, turn_id, call),
                        on_tool_completed=lambda record: self._record_tool_call_completed(dp2qt_queue, record),
                        tool_overlay=self._turn_tool_overlay(
                            worldbook_tool_session, enabled_tools_snapshot, active_chat_id, turn_id, character_name, dp2qt_queue
                        ),
                        include_base_tools=tool_calling_enabled,
                        enabled_general_tools=enabled_tools_snapshot,
                        web_backend="deepseek" if self._native_web_turn else "bocha",
                    )
                else:
                    runtime_result = self._run_plain_completion_turn(
                        messages=to_llm_msg,
                        reasoning_kwargs=reasoning_kwargs_snapshot,
                        preview_options=preview_options,
                    )

                # 在 AI 生成结束后，如果我们发现这轮对话在过程中被标记为取消了（可能用户在等待过程中点了取消按钮），就不处理结果了，直接进入下一轮循环等待新输入。
                if self.is_turn_cancelled(active_chat_id, turn_id):
                    self._clear_text_generating_flag_if_needed(is_text_generating_queue)
                    self._emit_turn_complete(dp2qt_queue, active_chat_id, turn_id, "cancelled")
                    continue

                for display in self._web_displays:
                    payload = dict(display, chat_id=active_chat_id, turn_id=turn_id)
                    self._emit_tool_ui_event(dp2qt_queue, TOOL_CALL_UPDATE_EVENT_PREFIX, payload)

                cleaned_text_of_model_response = runtime_result.final_content.strip()
                if worldbook_diagnostic is not None:
                    if worldbook_tool_session is not None:
                        worldbook_diagnostic.record_tools(
                            worldbook_tool_session.diagnostics
                        )
                    worldbook_diagnostic.set_candidate_response(
                        cleaned_text_of_model_response
                    )

                if tool_calling_enabled and runtime_result.tool_execution_records:
                    # 为后续上下文压缩和调试保留最小工具轨迹。
                    self.current_chat.append_tool_call_history(
                        ToolCallHistoryRecordMeta(
                            time=int(time.time()),
                            role=character_name,
                            tool_rounds=runtime_result.visible_tool_rounds,
                            tool_errors=runtime_result.visible_tool_errors,
                        )
                    )

            except LLMError as e:
                if e.code == "cancelled":
                    self._clear_text_generating_flag_if_needed(is_text_generating_queue)
                    self._emit_turn_complete(dp2qt_queue, active_chat_id, turn_id, "cancelled")
                elif e.code in ("playback_failed", "playback_timeout"):
                    self._clear_text_generating_flag_if_needed(is_text_generating_queue)
                    self._emit_turn_error(dp2qt_queue, active_chat_id, turn_id, str(e))
                    self._emit_turn_complete(dp2qt_queue, active_chat_id, turn_id, "error")
                else:
                    self._report_model_exception(dp2qt_queue, active_chat_id, turn_id,
                                                 is_text_generating_queue, str(e), e)
                    self._emit_turn_complete(dp2qt_queue, active_chat_id, turn_id, "error")
                continue
            except litellm.exceptions.Timeout as e:
                self._report_model_exception(
                    dp2qt_queue,
                    active_chat_id,
                    turn_id,
                    is_text_generating_queue,
                    "请求超时，请检查网络连接或稍后再试。",
                    e,
                )
                self._emit_turn_complete(dp2qt_queue, active_chat_id, turn_id, "error")
                continue
            except litellm.exceptions.AuthenticationError as e:
                self._report_model_exception(
                    dp2qt_queue,
                    active_chat_id,
                    turn_id,
                    is_text_generating_queue,
                    "API Key 认证失败，请检查 Key 是否正确。",
                    e,
                )
                self._emit_turn_complete(dp2qt_queue, active_chat_id, turn_id, "error")
                continue
            except ModelScopeQuotaExceededError as e:
                self._report_model_exception(
                    dp2qt_queue,
                    active_chat_id,
                    turn_id,
                    is_text_generating_queue,
                    self._modelscope_quota_exhausted_message(e),
                    e,
                )
                self._emit_turn_complete(dp2qt_queue, active_chat_id, turn_id, "error")
                continue
            except litellm.exceptions.RateLimitError as e:
                self._report_model_exception(
                    dp2qt_queue,
                    active_chat_id,
                    turn_id,
                    is_text_generating_queue,
                    "请求过于频繁，请稍后再试。",
                    e,
                )
                self._emit_turn_complete(dp2qt_queue, active_chat_id, turn_id, "error")
                continue
            except litellm.exceptions.APIConnectionError as e:
                self._report_model_exception(
                    dp2qt_queue,
                    active_chat_id,
                    turn_id,
                    is_text_generating_queue,
                    "与大模型网站建立连接失败，请检查网络。",
                    e,
                )
                self._emit_turn_complete(dp2qt_queue, active_chat_id, turn_id, "error")
                continue
            # 特殊捕获一个 API Key 余额不足的错误
            except litellm.exceptions.BadRequestError as e:
                # 悲伤的是，litellm 把异常封装的过头了，根本获得不了原始的状态码
                # 特殊处理 DeepSeek 无余额时返回的内容；其他 API 接口我也不清楚是否能捕获
                if "Insufficient Balance" in getattr(e, "message", str(e)):
                    self._report_model_exception(
                        dp2qt_queue,
                        active_chat_id,
                        turn_id,
                        is_text_generating_queue,
                        "账户余额不足，请充值。如果正在用UP的api，请联系UP充值或改用自己的API",
                        e,
                    )
                else:
                    self._report_model_exception(
                        dp2qt_queue,
                        active_chat_id,
                        turn_id,
                        is_text_generating_queue,
                        f"未知的请求错误，状态码：{getattr(e, 'status_code', '未知')}。",
                        e,
                    )
                self._emit_turn_complete(dp2qt_queue, active_chat_id, turn_id, "error")
                continue
            except litellm.exceptions.PermissionDeniedError as e:
                self._report_model_exception(
                    dp2qt_queue,
                    active_chat_id,
                    turn_id,
                    is_text_generating_queue,
                    "无法访问所请求的模型，请检查是否有权限使用该模型，或余额是否足够",
                    e,
                )
                self._emit_turn_complete(dp2qt_queue, active_chat_id, turn_id, "error")
                continue
            except Exception as e:
                self._report_model_exception(
                    dp2qt_queue,
                    active_chat_id,
                    turn_id,
                    is_text_generating_queue,
                    "出现了未知错误，请再试一次。",
                    e,
                )
                self._emit_turn_complete(dp2qt_queue, active_chat_id, turn_id, "error")
                continue

            # 为了修复 deepseek 经常出现格式错误的问题，这里新增了一个流程：
            # 将模型输出的消息发送回模型自己，让它自己检查格式并纠正（如果需要的话），直到输出符合要求为止。
            # 在这里请求中，强制启用 json_object 模式（如果模型支持），确保模型输出一定是 JSON 格式。
            # 如果模型输出格式有错误，会自动重试一次；如果再错误，则本次发送消息失败。
            try:
                model_segments = self._run_final_json_completion(
                    runtime_messages=runtime_result.messages,
                    candidate_content=cleaned_text_of_model_response,
                    reasoning_kwargs=reasoning_kwargs_snapshot,
                )
                # 返回内容符合格式要求
                if isinstance(model_segments, list):
                    added_msg_indices = self._segments_to_messages(character_name, model_segments)
                elif isinstance(model_segments, str):
                    # 返回内容不符合格式要求
                    # 如果允许展示不合格式要求的内容才展示
                    if self.d_sakiko_config.display_unformatted_llm_response.value:
                        logger.debug("正在强制展示不符合格式要求的内容：%s", model_segments)
                        added_msg_indices = self._segments_to_messages(character_name, [{
                            "text": model_segments,
                            "translation": "",
                            "emotion": "happiness",
                        }])
                    else:
                        raise ValueError("模型最终输出格式不符合要求")
                else:
                    raise ValueError("模型最终输出格式不符合要求，不是 list/dict 也不是 str")
            except ModelScopeQuotaExceededError as e:
                self._report_model_exception(
                    dp2qt_queue,
                    active_chat_id,
                    turn_id,
                    is_text_generating_queue,
                    self._modelscope_quota_exhausted_message(e),
                    e,
                )
                self._emit_turn_complete(dp2qt_queue, active_chat_id, turn_id, "error")
                continue
            except litellm.exceptions.RateLimitError as e:
                self._report_model_exception(
                    dp2qt_queue,
                    active_chat_id,
                    turn_id,
                    is_text_generating_queue,
                    "请求过于频繁，请稍后再试。",
                    e,
                )
                self._emit_turn_complete(dp2qt_queue, active_chat_id, turn_id, "error")
                continue
            except ValueError as e:
                self._report_model_format_error(
                    dp2qt_queue,
                    active_chat_id,
                    turn_id,
                    is_text_generating_queue,
                    str(e),
                )
                self._emit_turn_complete(dp2qt_queue, active_chat_id, turn_id, "error")
                continue
            except Exception as e:
                self._report_model_exception(
                    dp2qt_queue,
                    active_chat_id,
                    turn_id,
                    is_text_generating_queue,
                    "模型格式纠正请求失败，请稍后再试。",
                    e,
                )
                self._emit_turn_complete(dp2qt_queue, active_chat_id, turn_id, "error")
                continue

            if (self._generated_title and not self.is_turn_cancelled(active_chat_id, turn_id)
                    and chat.apply_first_title(turn_id, self._generated_title)):
                # 和本轮生成的台词一起保存；标题到达不阻塞已准备好的语音。
                dp2qt_queue.put(dict(type="chat_title_updated", chat_id=active_chat_id, turn_id=turn_id))
            segments = [
                self._segment_from_message(index, self.current_chat.message_list[index], not self.if_generate_audio)
                for index in added_msg_indices
            ]
            if worldbook_diagnostic is not None:
                worldbook_diagnostic.set_final_response(
                    "\n".join(str(segment.get("text") or "") for segment in segments)
                )
            text_queue.put(dict(
                self._build_model_response_payload(turn_id, character_name, segments),
                optimize_voice=isinstance(model_segments, list),
            ))

            self._wait_audio_turn_complete(is_audio_play_complete)
            self._finish_worldbook_diagnostic(
                active_chat_id,
                turn_id,
                "completed",
                dp2qt_queue,
            )
