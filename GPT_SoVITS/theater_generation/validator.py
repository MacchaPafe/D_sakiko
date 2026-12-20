"""把不可信的导演响应投影为播放器可消费的字段，绝不改动原台词。"""
from __future__ import annotations

from math import isfinite

from live2d_support.multi_char_scene import arrange_cast, transition_from_total
from .speaker_resolver import NormalizedScript
from .types import Slots


def _millis(value, default: int, low: int, high: int) -> int:
    """拒绝布尔值和无穷大，并将有效的毫秒数限制在控件允许的范围。"""
    if type(value) not in (float, int) or (type(value) is float and not isfinite(value)):
        return default
    return round(max(low, min(value, high)))


def _music(value: dict, assets: dict) -> dict | None:
    """停播无需文件；播放只能引用本次提供的曲目，丢弃模型附加的路径或参数。"""
    fade_out = _millis(value.get("fade_out_ms"), 500, 0, 3000)
    if value.get("action") == "stop":
        return dict(action="stop", fade_out_ms=fade_out)
    filename = value.get("file")
    if value.get("action") == "play" and isinstance(filename, str) and filename in assets["bgm"]:
        return dict(action="play", file=filename, fade_out_ms=fade_out,
                    fade_in_ms=_millis(value.get("fade_in_ms"), 500, 0, 3000))
    return None


def _scene_fields(raw: dict, assets: dict, first: bool) -> dict:
    """只接收允许的场景字段。首句规则以全剧位置判断，续写起点可以黑场。"""
    scene = {}
    background = raw.get("background")
    if isinstance(background, str) and background in assets["backgrounds"]:
        scene["background"] = background
    if isinstance(raw.get("bgm"), dict):
        music = _music(raw["bgm"], assets)
        if music:
            scene["bgm"] = music

    transition = raw.get("transition")
    if not first and isinstance(transition, dict) and transition.get("type") == "black":
        # 播放器和编排器使用相同的总时长拆分方式，不接受负时长抵消其他阶段。
        total = sum(_millis(transition.get(key), default, 0, 4000)
                    for key, default in (("fade_out_ms", 600), ("hold_ms", 800), ("fade_in_ms", 600)))
        scene["transition"] = transition_from_total(total)
    capsule = raw.get("capsule")
    if isinstance(capsule, dict) and capsule.get("enabled") is True:
        title = capsule.get("text")
        if isinstance(title, str) and title.strip():
            scene["capsule"] = dict(enabled=True, text=title.strip(),
                                    hold_ms=_millis(capsule.get("hold_ms"), 2500, 500, 5000))
    return scene


def _valid_cast(value, allowed: set[str]) -> bool:
    """允许单人和空镜，禁止越界角色、左右重名和长度错误。"""
    return (isinstance(value, list) and len(value) == 2
            and all(item is None or isinstance(item, str) and item in allowed for item in value)
            and (value[0] is None or value[0] != value[1]))


def _seat_speaker(slots: Slots, speaker: str, future: dict[str, int]) -> Slots:
    """发言者缺席时优先填空槽，满员时保留下次更早发言的角色。"""
    if not speaker or speaker in slots:
        return slots
    staying = [role for role in slots if role]
    if len(staying) == 2:
        staying = [min(staying, key=lambda role: future.get(role, float("inf")))]
    return arrange_cast(slots, staying + [speaker])


def validate_scenes(script: NormalizedScript, initial: Slots, is_start: bool,
                    raw: dict, assets: dict, warnings: list[str]) -> dict[int, dict]:
    """逐句继承舞台，保留稀疏指令。导演完全失败时传入空对象也能完成出场调度。"""
    allowed = {role.character_id for role in script.roles}
    # 反向建立同一角色下一次发言的位置，避免每次换人都重新扫描剩余全文。
    future = {}
    following = {}
    for line in reversed(script.lines):
        speaker = line["speaker_id"]
        if speaker:
            following[line["idx"]] = future.get(speaker)
            future[speaker] = line["idx"]

    scenes = {}
    previous = initial
    for line in script.lines:
        idx = line["idx"]
        speaker = line["speaker_id"]
        if speaker:
            if following[idx] is None:
                future.pop(speaker)
            else:
                future[speaker] = following[idx]
        entry = raw.get(str(idx), {})
        if not isinstance(entry, dict):
            warnings.append(f"已忽略第 {idx + 1} 句格式错误的舞台配置")
            entry = {}
        scene = _scene_fields(entry, assets, first=is_start and idx == 0)
        slots = previous
        if _valid_cast(entry.get("cast"), allowed):
            slots = tuple(entry["cast"])
        elif "cast" in entry:
            warnings.append(f"第 {idx + 1} 句阵容无效，已按在场角色修复")
        slots = _seat_speaker(slots, speaker, future)
        if slots != previous:
            scene["cast"] = list(slots)
        previous = slots
        if scene:
            scenes[idx] = scene
    return scenes


def validate_batch(script: NormalizedScript, batch: list[dict], raw: dict,
                   warnings: list[str]) -> dict[int, dict]:
    """按实际说话人的目录分别验证动作和表情，其他批次的序号不参与合并。"""
    catalogs = {role["character_id"]: role["catalog"] for role in batch}
    selections = {}
    usable = False
    repaired = 0
    for line in script.lines:
        catalog = catalogs.get(line["speaker_id"])
        if catalog is None:
            continue
        idx = line["idx"]
        entry = raw.get(str(idx))
        if not isinstance(entry, dict):
            entry = {}
        selection = {}
        for key, group in (("motion", "motions"), ("expression", "expressions")):
            value = entry.get(key)
            if isinstance(value, str) and (value == "auto" or value in catalog[group]):
                selection[key] = value
                usable = True
            else:
                selection[key] = "auto"
                repaired += 1
        selections[idx] = selection
    if not usable:
        raise ValueError("本批次没有可用的动作或表情选择")
    if repaired:
        warnings.append(f"本批次有 {repaired} 项动作或表情缺失或无效，已改用自动匹配")
    return selections
