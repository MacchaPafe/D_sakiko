"""舞台导演只接收本段台词、入口状态和本地可用素材。"""
from __future__ import annotations

from .json_parse import parse_response


def direct_scenes(session, script, catalog, client, entries=None) -> tuple[dict, dict]:
    """以台词和舞台备注筛选素材，连同本次实际提供的候选一起交给校验器。"""
    text = "\n".join(" ".join((row["text"], row["translation"], row.get("stage_note", "")))
                     for row in script.lines)
    assets = catalog.candidates(text) if entries is None else catalog.candidates(text, entries)
    messages = session.renderer.director(session.context, script, assets)
    result = client.call("scene_director", messages)
    return parse_response(result.text, dict), catalog.available(assets)
