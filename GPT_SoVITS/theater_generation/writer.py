"""编剧只产出台词，身份与演出交给后续阶段。"""
from __future__ import annotations

from .json_parse import parse_response


def write_lines(session, client) -> list[dict]:
    """一次请求获取本次片段。空数组和格式错误不能触发原剧本替换。"""
    result = client.call("writer", session.writer_messages())
    lines = parse_response(result.text, list)
    if not lines:
        raise ValueError("编剧返回了空剧本，请修改设定后重试")
    return lines
