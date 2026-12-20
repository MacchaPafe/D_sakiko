"""从同一份快照计算编剧输入、舞台入口及原后文的继承状态。"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass

from live2d_support.multi_char_scene import resolve_bgm, resolve_casts, resolve_scene
from .speaker_resolver import history_line, name_index
from .types import (ContinueScriptRequest, CreateScriptRequest, LENGTH_RANGES,
                    RewriteSegmentRequest, ScriptRequest, StageState)


def project_stage(messages: list[dict], opening: StageState, legacy_ids: dict[str, str]) -> StageState:
    """沿用播放器的继承规则，计算给定台词播放结束时的左右阵容、背景和音乐。"""
    if not messages:
        return opening
    index = len(messages) - 1
    cast = resolve_casts(messages, opening.cast, legacy_ids)[-1]
    background = resolve_scene(messages, index, (), opening.background)["background"]
    bgm = resolve_bgm(messages, index)
    # 找不到历史指令表示沿用开场音乐。只有明确的 stop 才能让原本有音乐的场景变成静默。
    music = opening.music
    if bgm:
        music = bgm.get("file") if bgm["action"] == "play" else None
    return StageState(cast, background, music)


@dataclass
class GenerationContext:
    """保存一次生成的输入快照和舞台起点，用于编剧、导演以及重写后的状态恢复。"""

    request: ScriptRequest
    writer_input: dict
    initial_stage: StageState
    is_script_start: bool

    def exit_anchor(self, replacement: list[dict]) -> dict | None:
        """让原后文首句在新旧两条路径下达到同一状态，保留显式指令。"""
        req = self.request
        if not isinstance(req, RewriteSegmentRequest):
            return None
        history = req.existing_messages
        next_index = req.end_index + 1
        if next_index == len(history):
            return None
        following = history[next_index]
        names = name_index(req)
        # 把后文首句自身的指令也算进去。例如它已经切换了背景，前一段的背景差异就无需补偿。
        expected = project_stage(history[:next_index + 1], req.opening, names)
        # 从原开场投影，避免旧 visible_characters 错用重写后的槽位作基准。
        updated = history[:req.start_index] + replacement + [following]
        actual = project_stage(updated, req.opening, names)
        patch = {}
        # 黑场和胶囊只播放一次，不参与继承。合并时仍保留后文首句自己设置的转场。
        if actual.cast != expected.cast:
            patch["cast"] = list(expected.cast)
        if actual.background != expected.background:
            if not expected.background:
                raise ValueError("无法恢复原背景，请提供开场的实际背景文件名")
            patch["background"] = expected.background
        if actual.music != expected.music:
            patch["bgm"] = expected.as_dict()["bgm"]
        if not patch:
            return None
        original = following.get("scene_before")
        return {**deepcopy(original if isinstance(original, dict) else {}), **patch}


def prepare_context(request: ScriptRequest) -> GenerationContext:
    """从请求快照组装编剧输入，并用待生成区间之前的历史计算舞台起点。"""
    if not isinstance(request, (CreateScriptRequest, ContinueScriptRequest, RewriteSegmentRequest)):
        raise TypeError("未知剧本生成模式")
    # 后续模型调用和重试必须看到相同的角色名单、台词及舞台指令。
    req = deepcopy(request)
    ids = [role.character_id for role in req.roles]
    if len(ids) < 2 or len(set(ids)) != len(ids) or not all(ids):
        raise ValueError("参演名单至少需要两位不同的有效角色")
    if tuple(ids[:2]) != req.opening.cast:
        raise ValueError("开场双槽与存档开场角色不一致")
    inputs = dict(roles=req.roles, sakiko_form=req.sakiko_form)
    names = name_index(req)
    history = [] if isinstance(req, CreateScriptRequest) else req.existing_messages
    lines = [history_line(msg, names) for msg in history]
    # 续写从全文之后开始，新建没有历史所以从 0 开始。局部改戏再改用选区起点。
    start = len(lines)
    if isinstance(req, RewriteSegmentRequest):
        start, end = req.start_index, req.end_index
        if not 0 <= start <= end < len(lines):
            raise ValueError("请选择有效的连续台词区间")
        inputs.update(before_lines=lines[:start], target_lines=lines[start:end + 1],
                      after_lines=lines[end + 1:], instruction=req.instruction)
    else:
        if req.length not in LENGTH_RANGES:
            raise ValueError("未知剧本篇幅")
        low, high = LENGTH_RANGES[req.length]
        inputs.update(idea=req.idea, target_min=low, target_max=high)
        if isinstance(req, ContinueScriptRequest):
            inputs["messages"] = lines
            inputs["original_idea"] = req.original_idea
    return GenerationContext(req, inputs, project_stage(history[:start], req.opening, names), start == 0)
