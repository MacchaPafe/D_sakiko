"""生成请求和结果。角色使用目录 ID，区间使用从零开始的闭区间。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Callable, Literal, Optional

if TYPE_CHECKING:
    from .pipeline import DirectorState

Slots = tuple[Optional[str], Optional[str]]
LengthTier = Literal["short", "standard", "long"]
LENGTH_RANGES = {"short": (13, 17), "standard": (18, 23), "long": (28, 35)}


@dataclass(frozen=True)
class CreationDraft:
    """主聊天的表单预填值。新建提供候选名单，续写只提供希望追加的角色。"""

    mode: Literal["create", "continue"]
    characters: tuple[str, ...] = ()
    title: str = ""
    idea: str = ""
    direction_id: str = ""
    length: Optional[LengthTier] = None
    sakiko_form: Optional[Literal["white", "black"]] = None


@dataclass(frozen=True)
class RoleSpec:
    """保存单个角色在本次生成中的人设、互动要求、模型路径和语音可用性。"""

    character_id: str
    display_name: str
    description: str
    talk_style: str = ""
    interaction_details: str = ""
    model_json_path: Optional[str] = None
    has_voice_model: bool = False


@dataclass(frozen=True)
class StageState:
    """持续状态。音乐用文件名表示，None 表示已停播。"""
    cast: Slots
    background: str
    music: Optional[str]

    def as_dict(self) -> dict:
        """将左右槽位和当前音乐转换为导演模板使用的结构，显式区分停播与播放。"""
        bgm = {"action": "play", "file": self.music} if self.music else {"action": "stop"}
        return {"cast": list(self.cast), "background": self.background, "bgm": bgm}


@dataclass
class ScriptRequest:
    """保存各生成模式共用的角色和开场设置。roles 是本剧名单，installed_roles 用于匹配临时加入的角色。"""

    roles: list[RoleSpec]
    installed_roles: dict[str, RoleSpec]
    opening: StageState
    direction_id: str = "free"
    enable_v3_performance: bool = True
    sakiko_form: Optional[Literal["white", "black"]] = None
    legacy_ids: dict[str, str] = field(default_factory=dict)
    # 仅在提交时写入副本。未提供标题的旧调用方继续沿用存档标题。
    title: str = ""


@dataclass
class CreateScriptRequest(ScriptRequest):
    """根据灵感和目标篇幅创作整份剧本，供新建与完全重写共用。"""

    idea: str = ""
    length: LengthTier = "standard"


@dataclass
class ContinueScriptRequest(ScriptRequest):
    """携带完整历史和续写要求，篇幅仅约束本次追加的台词。"""

    existing_messages: list[dict] = field(default_factory=list)
    idea: str = ""
    length: LengthTier = "short"
    # 来自创作时的存档快照，仅用作参考。idea 单独承载用户本次的续写要求。
    original_idea: str = ""


@dataclass
class RewriteSegmentRequest(ScriptRequest):
    """在完整剧本中指定要替换的连续区间，起止下标均从零开始且包含端点。"""

    existing_messages: list[dict] = field(default_factory=list)
    start_index: int = 0
    end_index: int = 0
    instruction: str = ""


@dataclass(frozen=True)
class StageProgressEvent:
    """向调用方报告阶段状态和提示文字，有明确工作量的任务还可报告进度。"""

    stage_id: Literal["writer", "normalize", "scene_director", "performance_director", "validator", "tts"]
    status: Literal["pending", "running", "done", "degraded", "skipped", "failed"]
    message: str
    current: int = 0
    total: int = 0


ProgressCallback = Callable[[StageProgressEvent], None]


@dataclass
class GenerationOutcome:
    """汇总本次生成的台词、名单增量、后文场景补偿及诊断信息，供保存前检查。"""

    ok: bool
    messages: list[dict] = field(default_factory=list)
    added_character_ids: list[str] = field(default_factory=list)
    next_anchor_scene_before: Optional[dict] = None
    warnings: list[str] = field(default_factory=list)
    error: str = ""
    llm_results: list[object] = field(default_factory=list)
    cancelled: bool = False
    # 只在进度页存活。这里没有模型凭据，也不应随台词进入 Archive。
    retry_state: DirectorState | None = field(default=None, repr=False)

    @property
    def retryable_stages(self) -> tuple[str, ...]:
        """列出仍有失败任务的导演节点，供进度页按需显示重试按钮。"""
        if self.retry_state is None:
            return ()
        # 固定按进度页节点顺序返回，两个请求可能以任意顺序完成。
        failed = {key[0] for key in self.retry_state.failures}
        return tuple(stage for stage in ("scene_director", "performance_director") if stage in failed)


@dataclass
class DirectOutcome:
    """仅重新安排舞台的结果。场景键为本段原始下标，不带台词或音频。"""

    ok: bool
    scenes: dict[int, dict] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    error: str = ""
    cancelled: bool = False
    llm_results: list[object] = field(default_factory=list)
