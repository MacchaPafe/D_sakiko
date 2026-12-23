"""生成管线的本地边界。阶段产物保留在内存中，存档只接收校验后的台词。"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass

from llm.configuration import resolve_config, setting
from llm.types import CancellationToken, LLMConfig

from .assets import AssetCatalog
from .context import GenerationContext, prepare_context
from .model_client import ModelClient
from .pipeline import DirectorState, Pipeline, SCENE
from .prompt_renderer import PromptRenderer
from .speaker_resolver import NormalizedScript, history_line, name_index, normalize_speakers
from .types import (ContinueScriptRequest, CreateScriptRequest, DirectOutcome, GenerationOutcome,
                    ProgressCallback, RewriteSegmentRequest, RoleSpec, ScriptRequest, StageState)


@dataclass
class GenerationSession:
    """为一次生成及其导演重试共用同一份上下文和模板渲染器。"""

    context: GenerationContext
    renderer: PromptRenderer

    @classmethod
    def prepare(cls, request: ScriptRequest, renderer: PromptRenderer | None = None) -> GenerationSession:
        """复制并校验请求，准备舞台起点，可复用调用方提供的渲染器。"""
        return cls(prepare_context(request), renderer or PromptRenderer())

    def writer_messages(self) -> list[dict[str, str]]:
        """按新建、续写或局部重写模式生成编剧的系统消息和用户消息。"""
        return self.renderer.writer(self.context)

    def normalize(self, lines: list[dict], *, confirmed_cast: bool = False) -> NormalizedScript:
        """用本次请求的角色名单解析原始台词，供舞台与动作导演共用。"""
        return normalize_speakers(lines, self.context.request, confirmed_cast=confirmed_cast)

    def finalize(self, script: NormalizedScript, scenes: dict[int, dict],
                 performances: dict[int, dict]) -> GenerationOutcome:
        """合并已通过导演校验的结果。idx 和 stage_note 仅供本次请求与重试。"""
        messages = []
        for line in script.lines:
            idx = line["idx"]
            # 只拷贝正式台词字段，保留内存中的原始备注供单独重试导演时使用。
            row = {key: line[key] for key in ("speaker_id", "character_name", "text",
                                              "translation", "emotion", "muted")}
            if scenes.get(idx):
                row["scene_before"] = deepcopy(scenes[idx])
            # 旁白允许切换场景，但没有可绑定动作和表情的说话人。
            if row["speaker_id"] and performances.get(idx):
                row["performance"] = deepcopy(performances[idx])
            messages.append(row)
        return GenerationOutcome(ok=True, messages=messages, added_character_ids=list(script.added_character_ids),
                                 next_anchor_scene_before=self.context.exit_anchor(messages),
                                 warnings=list(script.warnings))


class GenerationService:
    """小剧场与聊天工具共用的无界面服务。每次调用独立记录进度、用量和取消状态。"""

    def __init__(self, config: LLMConfig, *, catalog=None, renderer=None, transport=None, options=None):
        """允许离线测试注入模型传输和素材源，默认复用项目连接及本地清单。"""
        self.config = config
        self.catalog = catalog if catalog is not None else AssetCatalog()
        self.renderer = renderer or PromptRenderer()
        self.transport = transport
        self.options = {"max_tokens": 16384, **(options or {})}

    @classmethod
    def from_settings(cls, settings, default_key: str = "", **kwargs) -> GenerationService:
        """在调用端冻结小剧场模型、超时与采样参数，后台无需读取设置对象。"""
        config = resolve_config(settings, default_key, theater=True)
        options = {}
        for key in ("temperature", "top_p"):
            value = setting(settings, "llm_" + key)
            if value is not None:
                options[key] = value
        return cls(config, options=options, **kwargs)

    def _pipeline(self, cancel: CancellationToken | None, progress: ProgressCallback | None) -> Pipeline:
        """一轮任务共享一个取消信号，避免上次取消影响下一次生成。"""
        client = ModelClient(self.config, self.transport, cancel, self.options)
        return Pipeline(client, self.catalog, progress)

    def _generate(self, request: ScriptRequest, *, cancel=None, on_progress=None,
                  on_preview=None, on_request=None, submitted_lines=None) -> GenerationOutcome:
        """从请求快照启动管线，错误统一返回不可提交的结果。"""
        pipeline = self._pipeline(cancel, on_progress)
        pipeline.client.on_request = on_request
        try:
            pipeline.client.check()
            session = GenerationSession.prepare(request, self.renderer)
            return pipeline.run(session, on_preview, submitted_lines=submitted_lines)
        except Exception as exc:
            return pipeline.failure(exc)

    def direct_submitted_script(self, request: CreateScriptRequest | ContinueScriptRequest,
                                lines: list[dict], **kwargs) -> GenerationOutcome:
        """主聊天仅交本次新增台词。空交稿也必须走校验，不能回退到独立编剧。"""
        if not isinstance(request, (CreateScriptRequest, ContinueScriptRequest)):
            return GenerationOutcome(False, error="主聊天交稿仅支持新建或续写")
        return self._generate(request, submitted_lines=lines if lines is not None else [], **kwargs)

    def create_script(self, request: CreateScriptRequest, **kwargs) -> GenerationOutcome:
        """全新生成或完全重写，返回整份新剧本，不直接覆盖存档。"""
        return self._generate(request, **kwargs)

    def continue_script(self, request: ContinueScriptRequest, **kwargs) -> GenerationOutcome:
        """根据完整历史续写，仅返回新增台词及其演出。"""
        return self._generate(request, **kwargs)

    def rewrite_segment(self, request: RewriteSegmentRequest, **kwargs) -> GenerationOutcome:
        """生成指定区间的替换台词和必要的后文场景修复。"""
        return self._generate(request, **kwargs)

    def retry(self, previous: GenerationOutcome, stage: str, *, cancel=None, on_progress=None,
              on_request=None) -> GenerationOutcome:
        """仅重试选中节点的失败任务，原结果保持可用。用量仅含这次重试。"""
        if stage not in previous.retryable_stages:
            raise ValueError("该阶段没有可重试的失败任务")
        state = previous.retry_state.for_retry()
        pipeline = self._pipeline(cancel, on_progress)
        pipeline.client.on_request = on_request
        try:
            pipeline.direct(state, [job for job in state.failures if job[0] == stage])
            return pipeline.finish(state)
        except Exception as exc:
            return pipeline.failure(exc)

    def direct_existing_script(self, messages: list[dict], cast_ids: list[str], assets=None, *,
                               initial: StageState | None = None, is_script_start: bool = True,
                               names: dict[str, str] | None = None, cancel=None, on_progress=None) -> DirectOutcome:
        """只为既有台词计算舞台变化，不请求编剧和动作导演，也不写回任何消息。"""
        pipeline = self._pipeline(cancel, on_progress)
        pipeline.stage = SCENE
        try:
            if len(cast_ids) < 2 or not messages:
                raise ValueError("需要开场双人和非空剧本")
            roles = [RoleSpec(key, (names or {}).get(key, key), "") for key in cast_ids]
            opening = StageState((cast_ids[0], cast_ids[1]), "", None)
            request = CreateScriptRequest(roles, {r.character_id: r for r in roles}, opening)
            session = GenerationSession.prepare(request, self.renderer)
            session.context.initial_stage = initial or opening
            session.context.is_script_start = is_script_start
            aliases = name_index(request)
            lines = []
            for idx, message in enumerate(messages):
                line = history_line(message, aliases)
                if line["speaker_id"] and line["speaker_id"] not in cast_ids:
                    raise ValueError(f"第 {idx + 1} 句说话人不在参演名单内")
                line.update(idx=idx, muted=not line["speaker_id"] or bool(message.get("muted")),
                            stage_note=message.get("stage_note", ""))
                lines.append(line)
            state = DirectorState(session, NormalizedScript(lines, roles, [], []), [], asset_entries=assets)
            pipeline.direct(state, [(SCENE, 0)])
            return DirectOutcome(True, state.scenes, state.warnings(), llm_results=pipeline.client.results)
        except Exception as exc:
            failure = pipeline.failure(exc)
            return DirectOutcome(False, error=failure.error, cancelled=failure.cancelled,
                                 llm_results=failure.llm_results)
