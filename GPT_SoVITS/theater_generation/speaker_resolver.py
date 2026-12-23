"""旧台词只做读取投影。新台词仅接收编剧可写的字段。"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass

from emotion_enum import EMOTION_LABELS_ZH, EmotionEnum
from .types import RoleSpec, ScriptRequest


def name_index(request: ScriptRequest) -> dict[str, str]:
    """建立显示名到角色 ID 的映射，跳过同名歧义并优先采用旧存档已知的对应关系。"""
    ids = defaultdict(set)
    for role in [*request.installed_roles.values(), *request.roles]:
        ids[role.display_name].add(role.character_id)
    result = {name: next(iter(keys)) for name, keys in ids.items() if len(keys) == 1}
    result.update(request.legacy_ids)
    return result


def history_line(message: dict, names: dict[str, str]) -> dict:
    """从旧消息中提取编剧需要的四个字段，保留无说话人台词的空身份。"""
    name = message.get("character_name") or ""
    # 旧版按显示名存储。无法消歧时保留原名供编剧理解，不冒认某位演员。
    speaker = message.get("speaker_id") or (names.get(name, name) if name else "")
    return dict(speaker_id=speaker, text=message.get("text", ""),
                translation=message.get("translation", ""), emotion=message.get("emotion", "happiness"))


@dataclass
class NormalizedScript:
    """保存按原顺序编号的台词、补全后的参演名单及角色匹配警告。"""

    lines: list[dict]
    roles: list[RoleSpec]
    added_character_ids: list[str]
    warnings: list[str]


def validate_submitted_line(item: dict, number: int, roles: dict[str, RoleSpec]) -> None:
    """主聊天交稿沿用编剧字段协议，校验发生在任何宽松修复或名单补全之前。"""
    if set(item) - {"speaker_id", "text", "translation", "emotion", "muted", "stage_note"}:
        raise ValueError(f"第 {number} 句包含交稿规范以外的字段")
    speaker = item.get("speaker_id")
    if not isinstance(speaker, str):
        raise ValueError(f"第 {number} 句需要明确的 speaker_id，旁白请用空字符串")
    if speaker and speaker not in roles:
        raise ValueError(f"第 {number} 句的说话人「{speaker}」不在确认的参演名单中")
    emotion = item.get("emotion")
    if not isinstance(emotion, str) or emotion not in EMOTION_LABELS_ZH:
        raise ValueError(f"第 {number} 句缺少有效的情绪")
    if not isinstance(item.get("muted"), bool) or (not speaker and not item["muted"]):
        raise ValueError(f"第 {number} 句静音设置无效，旁白必须静音")
    if not isinstance(item.get("stage_note", ""), str):
        raise ValueError(f"第 {number} 句的演出备注必须是文本")


def normalize_speakers(raw: list[dict], request: ScriptRequest, *, confirmed_cast: bool = False) -> NormalizedScript:
    """解析编剧输出，补入已安装的发言角色，并将无法匹配的角色转成带姓名的静音旁白。"""
    if not isinstance(raw, list) or not raw:
        raise ValueError("编剧没有返回有效台词")
    roles = {role.character_id: role for role in request.roles}
    available = {**request.installed_roles, **roles}
    names = name_index(request)
    warnings, added, lines = [], [], []
    for idx, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError(f"第 {idx + 1} 句格式错误")
        if confirmed_cast:
            validate_submitted_line(item, idx + 1, roles)
        # 空字符串是编剧主动指定的旁白。只有键确实缺失时才尝试备用字段。
        if "speaker_id" in item:
            raw_id = item["speaker_id"]
        else:
            raw_id = item.get("speaker") or item.get("character_name")
            if not isinstance(raw_id, str) or not raw_id.strip():
                raise ValueError(f"第 {idx + 1} 句缺少 speaker_id，无法确定说话人")
            warnings.append(f"第 {idx + 1} 句已从备用字段恢复说话人")
        if raw_id is not None and not isinstance(raw_id, str):
            raise ValueError(f"第 {idx + 1} 句说话人格式错误")
        key = (raw_id or "").strip()
        prefix = ""
        speaker = ""
        if key and key != "narrator":
            # 先匹配目录 ID，再尝试显示名。只看发言者字段，正文提及其他人不会扩大参演名单。
            role = available.get(key) or available.get(names.get(key))
            if role is None:
                prefix = f"【{key}】"
                warnings.append(f"第 {idx + 1} 句无法匹配「{key}」，已转为静音旁白")
            else:
                speaker = role.character_id
                if speaker not in roles:
                    roles[speaker] = role
                    added.append(speaker)
                    warnings.append(f"已将「{role.display_name}」加入参演名单")
        if not all(isinstance(item.get(k), str) and item[k].strip() for k in ("text", "translation")):
            raise ValueError(f"第 {idx + 1} 句缺少原文或译文")
        # 两个导演共用原始序号。按角色分批时即使序号不连续，也能把动作写回正确台词。
        line = dict(idx=idx, speaker_id=speaker, character_name=roles[speaker].display_name if speaker else "",
                    text=prefix + item["text"].strip(), translation=prefix + item["translation"].strip(),
                    emotion=EmotionEnum.from_string(str(item.get("emotion", "happiness"))).as_string(),
                    muted=not speaker or item.get("muted") is True)
        note = item.get("stage_note")
        if isinstance(note, str) and note.strip():
            line["stage_note"] = note.strip()
        lines.append(line)
    return NormalizedScript(lines, list(roles.values()), added, warnings)
