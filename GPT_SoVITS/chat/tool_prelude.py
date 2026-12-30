"""主聊天可见工具的过渡台词。原始调用留给模型，展示和执行使用各自的副本。"""
from __future__ import annotations

import copy
import json
import re
from typing import Iterable


PRELUDE_PROMPT = """### 工具使用期间的角色表现
当你使用工具时，你仍然是正在与用户交流的角色。你可以通过 prelude 在工具执行前说一句自然的台词，也可以填写 null 保持沉默。
当你准备为用户做一件事情、需要让用户稍等、即将展示某个有趣的操作，或者在调查过程中发现了值得分享的信息时，可以自然地说出你的反应。
当你只是顺手查看时间、简单核对信息，或紧接着做一次补充查询时，默认填写 null。不要为了说一句话而复述或反问用户刚说的内容。
你在 prelude 中说的话，用户已经听到了。拿到工具结果后，直接接着刚才的话说。最终回复应提供新的信息或反应，不要换个说法重复刚才的开场、问题或承诺。
如果一件事需要多轮查阅、分析或尝试，用户也在等你。即使一直在做同一件事，也请在过程中适时与用户交流，不必等到得出最终结论才开口。
如果已经连续几轮没有说话，想想这段时间里有什么值得分享：刚发现的有趣细节、和预想不同的地方、遇到的困难，或接下来想验证的猜想。用自己的口吻简短地说给用户听，还不确定的地方要说清楚。
留意自己刚才已经说过什么。没有新的内容时可以继续保持沉默，不必每轮都说话。
让台词符合你的性格和当前情绪。避免机械地播报操作步骤，避免反复要求用户等待，不必向用户解释工具名称或技术细节。
你只能依据已经知道的信息说话，不要提前描述尚未执行的操作结果。
即使保持沉默，也应正常完成需要执行的操作。
当你准备展示某个操作，例如换装、抽签时，可以结合刚刚获得的信息表达自己的偏好、期待或有趣的反应，让用户感受到你正在参与其中。
同时调用多个工具时，如果它们服务于同一个目的，通常只需要为这组行动说一句话。"""




def add_prelude_parameter(function: dict) -> None:
    """只扩展本次请求中的函数定义，避免改动注册表及后续请求的业务参数。"""
    OUTFIT_HINT = (
        "如果填写 prelude，请用符合角色性格特点的口吻，说出刚选好服装、还没开始换装时的反应，"
        "例如“就这件吧！”“找到了，就穿这件吧！”原文和翻译都要符合这个时刻。"
        "不要提前说已经换好，也不要提前询问换装后的效果。"
    )
    params = copy.deepcopy(function["parameters"])
    params.setdefault("type", "object")
    params.setdefault("properties", {})["prelude"] = {
        "description": "执行前的角色台词，沉默时填 null。",
        "anyOf": [
            {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "角色原文"},
                    "translation": {"type": "string", "description": "简体中文翻译"},
                    "emotion": {"type": "string", "description": "与普通回复相同的情绪标签"},
                },
                "required": ["text", "translation", "emotion"],
                "additionalProperties": False,
            },
            {"type": "null"},
        ],
    }
    params.setdefault("required", []).append("prelude")
    function["parameters"] = params
    if function["name"] == "change_character_live2d":
        function["description"] += "\n" + OUTFIT_HINT
    elif function["name"] == "get_current_datetime":
        function["description"] += "\n顺手核对日期或时间时，请将 prelude 填为 null，直接查询。"


def with_prelude_prompt(messages: list[dict]) -> list[dict]:
    """仅给当前模型请求加引导，避免写入会话或在多轮调用中逐次累加。"""
    if messages and messages[0].get("role") == "system" and isinstance(messages[0].get("content"), str):
        return [dict(messages[0], content=messages[0]["content"] + "\n\n" + PRELUDE_PROMPT), *messages[1:]]
    return [{"role": "system", "content": PRELUDE_PROMPT}, *messages]


def business_arguments(arguments: dict) -> dict:
    """剥离框架字段，保留业务参数原值，不修改原始协议数据。"""
    return {key: value for key, value in arguments.items() if key != "prelude"}


def _native_dialogue(text: str) -> str:
    """接受普通台词和结构化多句正文，不朗读残缺 JSON 或空数组。"""
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.IGNORECASE).strip()
    if not text:
        return ""
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return "" if text.startswith(("[", "{")) else text
    if isinstance(payload, str):
        return payload.strip()
    lines = payload if isinstance(payload, list) else [payload]
    valid = [line for line in lines if isinstance(line, dict)
             and isinstance(line.get("text"), str) and line["text"].strip()
             and all(isinstance(line.get(key, ""), str) for key in ("translation", "emotion"))]
    return json.dumps(valid, ensure_ascii=False) if valid else ""


def choose_interim_text(native: str, candidates: Iterable[object]) -> str:
    """同一响应优先保留原生正文，否则只取按声明顺序出现的第一份有效台词。"""
    dialogue = _native_dialogue(native)
    if dialogue:
        return dialogue
    fields = ("text", "translation", "emotion")
    for candidate in candidates:
        if isinstance(candidate, dict) and all(
            isinstance(candidate.get(key), str) and candidate[key].strip() for key in fields
        ):
            return json.dumps([{key: candidate[key] for key in fields}], ensure_ascii=False)
    return ""
