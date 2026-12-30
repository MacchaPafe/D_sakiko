"""主聊天交稿的临时草稿。只在本轮确认后使用，不写入聊天存档。"""
from __future__ import annotations

from collections import Counter

SUBMIT = "submit_theater_script"
CORRECT = "correct_theater_script"
WRITING_TOOLS = (SUBMIT, CORRECT)
LINE_FIELDS = ("speaker_id", "text", "translation", "emotion", "muted", "stage_note")


def _clean_line(raw: object, number: int, repairs: Counter[str]) -> dict:
    """规范化台词，只记录字段名和已知枚举，避免将模型生成的任意文本写入日志。"""
    from emotion_enum import EMOTION_LABELS_ZH, EmotionEnum

    if not isinstance(raw, dict):
        raw = {}
    line = {key: raw[key] for key in LINE_FIELDS if key in raw}
    if len(raw) > len(line):
        repairs[f"第 {number} 句忽略额外字段"] += len(raw) - len(line)
    emotion = line.get("emotion")
    value = emotion.strip() if isinstance(emotion, str) else ""
    normalized = EmotionEnum.from_string(value)
    line["emotion"] = normalized.as_string()
    if emotion != line["emotion"]:
        key = value.lower()
        known = key in EMOTION_LABELS_ZH or key in ("idle", "neutral", "normal")
        known = known or key == normalized.as_label().lower()
        before = value if known else ("缺失" if "emotion" not in raw else "未知值")
        if known and value != emotion:
            before += "（含首尾空白）"
        repairs[f"第 {number} 句 emotion: {before} -> {line['emotion']}"] += 1
    if line.get("speaker_id") == "":
        if line.get("muted") is not True:
            before = "false" if line.get("muted") is False else ("缺失" if "muted" not in line else "无效值")
            repairs[f"第 {number} 句 muted: {before} -> true"] += 1
        line["muted"] = True
    return line


class TheaterDraft:
    """冻结句子数量和顺序，只接受对未通过校验的字段进行局部修复。"""

    def __init__(self, lines: list, summary: object, roles):
        """复制交稿内容并按用户确认的阵容核对说话人。"""
        self.repairs: Counter[str] = Counter()
        self.lines = [_clean_line(line, number, self.repairs) for number, line in enumerate(lines, 1)]
        self.summary = summary
        self.speakers = {role.character_id for role in roles}
        self.errors = self._errors()

    @property
    def needs_summary(self) -> bool:
        """缺少摘要时允许单独补交，不要求重新发送台词。"""
        return not isinstance(self.summary, str) or not self.summary.strip()

    def _errors(self) -> dict[int, list[str]]:
        """一次找出所有待补字段，台词编号与编剧原稿一致，从 1 开始。"""
        errors = {}
        for number, line in enumerate(self.lines, 1):
            missing = []
            speaker = line.get("speaker_id")
            if not isinstance(speaker, str) or (speaker and speaker not in self.speakers):
                missing.append("speaker_id")
            for field in ("text", "translation"):
                if not isinstance(line.get(field), str) or not line[field].strip():
                    missing.append(field)
            if not isinstance(line.get("muted"), bool):
                missing.append("muted")
            if not isinstance(line.get("stage_note", ""), str):
                missing.append("stage_note")
            if missing:
                errors[number] = missing
        return errors

    def correct(self, args: dict) -> None:
        """先核对整批修改范围，再合并并重新检查。拒绝重复、越界或改写正常字段。"""
        self.repairs.clear()
        changes = args.get("corrections", [])
        if not isinstance(changes, list) or set(args) - {"corrections", "summary"}:
            raise ValueError("请仅提交 corrections 数组及需要补交的 summary")
        if "summary" in args and not self.needs_summary:
            raise ValueError("原摘要已有效，无需重写")
        updates = {}
        for change in changes:
            number = change.get("line_number") if isinstance(change, dict) else None
            if type(number) is not int or number not in self.errors or number in updates:
                raise ValueError("请使用待修列表中的整数行号，每句只提交一次")
            fields = set(change) - {"line_number"}
            if not fields or fields.difference(self.errors[number]):
                raise ValueError(f"第 {number} 句只能修正列出的问题字段")
            updates[number] = {**self.lines[number - 1], **{key: change[key] for key in fields}}
        for number, line in updates.items():
            self.lines[number - 1] = _clean_line(line, number, self.repairs)
        self.summary = args.get("summary", self.summary)
        self.errors = self._errors()
