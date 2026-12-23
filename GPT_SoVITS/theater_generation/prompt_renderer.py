"""单次渲染，角色描述及历史台词始终作为数据。"""
from __future__ import annotations

from pathlib import Path

from jinja2 import Environment, FileSystemLoader, StrictUndefined

from .context import GenerationContext
from .directions import Directions
from .speaker_resolver import NormalizedScript
from .types import ContinueScriptRequest, CreateScriptRequest, RewriteSegmentRequest

WRITER_MODES = {CreateScriptRequest: "create", ContinueScriptRequest: "continue",
                RewriteSegmentRequest: "rewrite"}


class PromptRenderer:
    """将各阶段的数据渲染为可交给大模型的消息列表，不发起网络请求。"""

    def __init__(self, directions: Directions | None = None):
        """加载创作方向与模板目录，缺失必需变量时直接报错，避免默默丢掉上下文。"""
        self.directions = directions or Directions()
        self.env = Environment(loader=FileSystemLoader(Path(__file__).resolve().parent / "prompts"),
                               undefined=StrictUndefined, autoescape=False)

    def _pair(self, system: str, user: str, inputs: dict, **rules) -> list[dict[str, str]]:
        """把稳定规则放入系统消息，把本次剧本数据放入用户消息。两份模板各渲染一次。"""
        return [
            {"role": "system", "content": self.env.get_template(system + ".j2").render(**rules)},
            {"role": "user", "content": self.env.get_template(user + ".j2").render(**inputs)},
        ]

    def writer(self, context: GenerationContext, *, submission=False) -> list[dict[str, str]]:
        """选择对应模式的编剧模板，并在三人及以上时加入群像节奏引导。"""
        req = context.request
        direction = self.directions.by_id.get(req.direction_id, self.directions.by_id["free"])
        mode = WRITER_MODES[type(req)]
        return self._pair("writer_system", f"writer_{mode}_user", dict(context.writer_input, submission=submission),
                          submission=submission,
                          direction_prompt=direction["prompt"], is_ensemble=len(req.roles) >= 3)

    def director(self, context: GenerationContext, script: NormalizedScript, assets: dict) -> list[dict[str, str]]:
        """提供本段开始前的舞台状态、完整参演名单和可选素材，供导演安排句前变化。"""
        # 开场可能来自手动选择的素材；模型只能看到本轮已校验的候选名。
        stage = context.initial_stage.as_dict()
        if stage["background"] not in assets["backgrounds"]:
            stage["background"] = None
        if stage["bgm"].get("file") and stage["bgm"]["file"] not in assets["bgm"]:
            stage["bgm"] = None
        return self._pair("director_system", "director_user", dict(
            cast_roster={role.character_id: role.display_name for role in script.roles},
            initial_stage_state=stage, is_script_start=context.is_script_start,
            available_backgrounds=assets["backgrounds"], available_bgm=assets["bgm"], lines=script.lines))

    def performance(self, script: NormalizedScript, batch_roles: list[dict]) -> list[dict[str, str]]:
        """提供本段全部台词和当前批次的动作目录，保留跨批次共用的台词序号。"""
        return self._pair("performance_system", "performance_user",
                          dict(lines=script.lines, batch_roles=batch_roles))
