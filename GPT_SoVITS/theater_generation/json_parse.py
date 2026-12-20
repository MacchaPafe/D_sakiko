"""仅接受一份完整的 JSON。允许外层说明或围栏，不从截断数组中抢救单句。"""
from __future__ import annotations

import json
import re


def _unique_fields(pairs: list[tuple]) -> dict:
    """检测重复序号和重复字段，避免后一个值静默覆盖前一个值。"""
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("模型返回的 JSON 含重复字段或台词序号")
    return data


def _invalid_number(value: str) -> None:
    """拒绝 JSON 标准以外的 NaN、Infinity 等常量。"""
    raise ValueError(f"模型返回了非法数值 {value}")


def parse_response(text: str, expected: type) -> list | dict:
    """从首个容器起完整解码，按编剧数组或导演对象检查顶层结构。"""
    if not isinstance(text, str) or not text.strip():
        raise ValueError("模型返回了空内容")
    start = re.search(r"[\[{]", text)
    if not start:
        raise ValueError("未找到剧本 JSON")
    decoder = json.JSONDecoder(object_pairs_hook=_unique_fields, parse_constant=_invalid_number)
    try:
        data, end = decoder.raw_decode(text, start.start())
    except (json.JSONDecodeError, RecursionError) as exc:
        raise ValueError("模型返回的 JSON 不完整或格式错误") from exc
    if not isinstance(data, expected):
        raise ValueError("编剧应返回台词数组" if expected is list else "导演应返回以台词序号为键的对象")
    if re.search(r"[\[\]{}]", text[end:]):
        raise ValueError("模型返回了多份或未闭合的 JSON")
    return data
