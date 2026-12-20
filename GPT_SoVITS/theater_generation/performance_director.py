"""仅为实际发言且有可用 V3 目录的角色准备分批请求。"""
from __future__ import annotations

from live2d_support.performance_catalog import load_performance_catalog
from .json_parse import parse_response


def collect_batches(script, warnings: list[str]) -> list[list[dict]]:
    """合并两到三人一批。四人拆成两对，避免单独为最后一人再开请求。"""
    speakers = {line["speaker_id"] for line in script.lines if line["speaker_id"]}
    targets = []
    for role in script.roles:
        if role.character_id not in speakers or not role.model_json_path:
            continue
        try:
            catalog = load_performance_catalog(role.model_json_path)
            if catalog.version != "v3":
                continue
            projection = catalog.prompt_projection()
        except (OSError, ValueError, TypeError, KeyError, RuntimeError):
            warnings.append(f"无法读取「{role.display_name}」的动作目录，沿用情绪匹配")
            continue
        if not projection["motions"] and not projection["expressions"]:
            continue
        targets.append(dict(character_id=role.character_id, display_name=role.display_name,
                            catalog=projection))

    batches = []
    while targets:
        size = 2 if len(targets) == 4 else 3
        batches.append(targets[:size])
        targets = targets[size:]
    return batches


def direct_batch(session, script, batch: list[dict], client) -> dict:
    """提供完整台词上下文，同时只暴露本批次的逻辑资源目录。"""
    messages = session.renderer.performance(script, batch)
    result = client.call("performance_director", messages)
    return parse_response(result.text, dict)
