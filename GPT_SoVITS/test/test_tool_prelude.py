"""主聊天工具调用的过渡台词、参数隔离和回传测试。"""
from __future__ import annotations

import copy
import json

import pytest

from chat.chat import Chat, Message, StaticPromptGenerator
from chat.tool_calling import ToolCallingAgentRuntime, ToolRegistry
from chat.tool_prelude import PRELUDE_PROMPT, choose_interim_text
from emotion_enum import EmotionEnum
from llm.adapters.responses import prepare_body
from llm.adapters.chat_completions import build_messages
from llm.types import LLMConfig, LLMRequest, LLMResult


LINE = {"text": "調べるね！", "translation": "我去查查！", "emotion": "happiness"}


@pytest.mark.parametrize("native", ["", "  ", "[]", "{}", '{"text":42}', "[broken", "null"])
def test_first_valid_prelude(native):
    """无效正文和无效参数都不阻止后续工具提供过渡语。"""
    invalid = [None, {}, 1, "等待", dict(LINE, text="  "), dict(LINE, emotion=None), {"text": "缺字段"}]
    assert choose_interim_text(native, invalid) == ""
    assert json.loads(choose_interim_text(native, invalid + [LINE, dict(LINE, text="另一句")])) == [LINE]


def test_native_text_takes_priority():
    """保留原生多句、代码围栏内的 JSON 和普通文本。"""
    lines = [dict(LINE, text="第一句"), dict(LINE, text="第二句")]
    assert json.loads(choose_interim_text("```json\n" + json.dumps(lines) + "\n```", [LINE])) == lines
    assert choose_interim_text("原生文本", [LINE]) == "原生文本"


def _call(identifier, name, arguments):
    """构造带原始调用参数的模型响应片段。"""
    return {"id": identifier, "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)}}


def test_visible_schema_and_multiround_execution():
    """混合工具、多轮和同一响应多次调用时，模型、界面与业务分别获得正确的参数。"""
    registry = ToolRegistry()
    executed, requests, displayed = [], [], []

    def execute(args):
        """严格拒绝任何额外的过渡语参数。"""
        assert set(args) == {"city"}
        executed.append(args["city"])
        return {"ok": True}

    params = {"type": "object", "properties": {"city": {"type": "string"}},
              "required": ["city"], "additionalProperties": False}
    registry.register_tool("get_weather", "天气", params, execute)
    registry.register_tool("change_character_live2d", "换装", {}, execute)
    registry.register_tool("search_worldbook_lore", "隐藏", {}, execute, channel="worldbook-hidden")
    original = copy.deepcopy(registry.build_tools_schema())
    messages = [{"role": "system", "content": "角色设定"}, {"role": "user", "content": "查询天气"}]
    responses = [
        LLMResult(tool_calls=[_call("a", "get_weather", dict(city="东京", prelude=None)),
                              _call("b", "get_weather", dict(city="大阪", prelude=LINE)),
                              _call("c", "get_weather", dict(city="京都", prelude=dict(LINE, text="重复")))]),
        LLMResult(text="已有原生台词", tool_calls=[_call("d", "get_weather", dict(city="横滨", prelude=LINE))]),
        LLMResult(text="完成"),
    ]
    unchanged = copy.deepcopy(responses)

    def complete(**kwargs):
        """冻结每次实际发给模型的请求，检查下一轮回传内容。"""
        requests.append(copy.deepcopy(kwargs))
        return responses[len(requests) - 1]

    def callback(text, calls, silent, response):
        """模拟桌面回调，记录真正用于展示的工具参数。"""
        assert not silent
        displayed.append((text, [c.arguments for c in calls]))

    runtime = ToolCallingAgentRuntime(complete, registry, debug=False)
    try:
        result = runtime.run("model", messages, on_interim_message=callback)
    finally:
        runtime._executor.shutdown()
    assert executed == ["东京", "大阪", "京都", "横滨"]
    assert responses == unchanged and registry.build_tools_schema() == original
    assert messages[0]["content"] == "角色设定"
    assert json.loads(displayed[0][0]) == [LINE] and displayed[1][0] == "已有原生台词"
    assert all("prelude" not in a for _, args in displayed for a in args)
    assert all("prelude" not in r["arguments"] for r in result.tool_execution_records)
    assert json.loads(requests[1]["messages"][2]["tool_calls"][1]["function"]["arguments"])["prelude"] == LINE
    for request in requests:
        assert request["messages"][0]["content"].count(PRELUDE_PROMPT) == 1
        weather, outfit, hidden = [item["function"] for item in request["tools"]]
        assert weather["parameters"]["required"] == ["city", "prelude"]
        assert "符合角色性格特点" in outfit["description"]
        assert "prelude" not in str(hidden)
        body, _ = prepare_body(LLMRequest(request["messages"], request["tools"]),
                               LLMConfig("chatgpt", "test", protocol="responses", route="chatgpt-subscription"))
        schema = body["tools"][0]["tools"][0]["parameters"]["properties"]["prelude"]
        assert [branch["type"] for branch in schema["anyOf"]] == ["object", "null"]


@pytest.mark.parametrize("candidate", [None, {"text": "只有原文"}, "错误格式"])
def test_invalid_prelude_does_not_block_tool(candidate):
    """无台词或格式错误时也要正常执行，业务函数不接收框架参数。"""
    registry = ToolRegistry()
    executed = []

    def handler(arguments):
        """收集无参数工具的真实入参。"""
        executed.append(arguments)
        return {"ok": True}

    registry.register_tool("get_api_usage", "查询", {"type": "object", "properties": {}}, handler)
    replies = iter([LLMResult(tool_calls=[_call("a", "get_api_usage", {"prelude": candidate})]),
                    LLMResult(text="查询完毕")])
    runtime = ToolCallingAgentRuntime(lambda **kwargs: next(replies), registry, debug=False)
    spoken = []

    def callback(text, calls, silent, response):
        """静默响应仍登记工具，但没有占位台词。"""
        assert silent and text == "" and [c.tool_call_id for c in calls] == ["a"]
        if text:
            spoken.append(text)

    try:
        result = runtime.run("model", [], on_interim_message=callback)
    finally:
        runtime._executor.shutdown()
    assert executed == [{}] and spoken == [] and result.final_content == "查询完毕"


def test_prelude_history_and_edit():
    """重新打开会话后过渡语只回传一次，修改后不再送出原来的台词。"""
    chat = Chat(prompt_generator=StaticPromptGenerator("角色设定"))
    chat.add_message(Message("User", "天气", "", EmotionEnum.HAPPINESS, ""))
    args = dict(city="东京", prelude=LINE)
    chat.record_model_response(LLMResult(
        content=[dict(type="tool-call", toolCallId="a", toolName="get_weather", input=args)],
        protocol={"content": [], "origin": {}}))
    chat.add_message(Message("角色", LINE["text"], LINE["translation"], EmotionEnum.HAPPINESS, "NO_AUDIO"))
    chat.record_tool_result({"tool_call_id": "a", "content": "晴", "ok": True})
    restored = Chat.from_dict(chat.to_dict())
    assert restored.get_tool_call_records()[0].arguments == {"city": "东京"}
    item = restored.build_llm_query("角色")[-2]
    assert item["content"] == ""
    assert json.loads(item["tool_calls"][0]["function"]["arguments"]) == args
    for provider in ("deepseek", "gemini"):
        history = build_messages(LLMRequest([item]), LLMConfig(provider, "test"))
        assert not history[0].get("content")
        assert json.loads(history[0]["tool_calls"][0]["function"]["arguments"]) == args
    restored.message_list[1].text = "新台词"
    item = restored.build_llm_query("角色")[-2]
    assert "新台词" in item["content"]
    assert json.loads(item["tool_calls"][0]["function"]["arguments"]) == dict(city="东京", prelude=None)


def _message(text, name="爱音"):
    """创建无音频测试消息。"""
    return Message(name, text, "", EmotionEnum.HAPPINESS, "NO_AUDIO")


def _round(chat, ids, lines=()):
    """模拟一次真实响应，故意逆序写入结果。"""
    response = LLMResult(content=[
        dict(type="tool-call", toolCallId=i, toolName="get_weather", input={"city": i})
        for i in ids
    ])
    chat.record_model_response(response)
    for line in lines:
        chat.add_message(_message(line))
    for i in reversed(ids):
        chat.record_tool_result(dict(tool_call_id=i, ok=True, content=i))


def _order(chat):
    """将展示序列简写为台词正文与调用编号，检查两种位置互不混淆。"""
    return [row.tool["tool_call_id"] if row.tool else chat.message_list[row.message_index].text
            for row in chat.display_entries()]


def test_display_order_and_delete():
    """静默、原生多句、主动省略号、逆序结果及删除后重开均按模型声明排序。"""
    chat = Chat(prompt_generator=StaticPromptGenerator("角色设定"))
    chat.add_message(_message("天气", "User"))
    _round(chat, ["a", "b"])
    _round(chat, ["c", "d"], ["...", "再查查"])
    _round(chat, ["e"])
    assert _order(chat) == ["天气", "a", "b", "...", "再查查", "c", "d", "e"]
    chat = Chat.from_dict(chat.to_dict())
    for row in chat.get_tool_call_records():
        row.message_index = 0
    chat.delete_message_at(2)
    chat.delete_message_at(1)
    assert _order(chat) == ["天气", "a", "b", "c", "d", "e"]
    chat = Chat.from_dict(chat.to_dict())
    assert len(chat.get_tool_call_records()) == 5
    chat.delete_message_range(1, 1, regenerate=True)
    assert _order(chat) == ["天气"] and not chat.get_tool_call_records()
    _round(chat, ["f"])
    chat.delete_turn_at(0)
    assert not chat.display_entries() and not chat.turns


def test_silent_desktop_round():
    """两次静默调用各自立即完成，生成标记、语音任务和播放消费数均为零。"""
    from queue import Queue
    from unittest.mock import Mock
    from dp_local2 import DSLocalAndVoiceGen

    chat = Chat(prompt_generator=StaticPromptGenerator("角色设定"))
    chat.add_message(_message("天气", "User"))
    engine = DSLocalAndVoiceGen.__new__(DSLocalAndVoiceGen)
    engine.chat_manager = Mock()
    engine.chat_manager.get_chat_by_id.return_value = chat
    engine.current_chat_id = chat.chat_id
    engine.is_turn_cancelled = lambda *_: False
    engine._session_tool_call_records = []
    text, audio, flags, events = [Queue() for _ in range(4)]
    audio.put("ready")
    callback = engine._build_interim_message_callback(text, audio, flags, events, chat.chat_id, "turn")
    registry = ToolRegistry()
    registry.register_tool("get_weather", "天气", {"type": "object"}, lambda args: {"ok": True})
    ids = iter(["a", "b", None])

    def complete(**kwargs):
        """每次请求前检查上一个工具已经完成。"""
        i = next(ids)
        assert events.qsize() == {"a": 0, "b": 2, None: 4}[i]
        if not i:
            return LLMResult(text="晴天")
        result = LLMResult(tool_calls=[_call(i, "get_weather", {"prelude": None})], content=[
            dict(type="tool-call", toolCallId=i, toolName="get_weather", input={"prelude": None})])
        chat.record_model_response(result)
        return result

    runtime = ToolCallingAgentRuntime(complete, registry, debug=False, on_tool_result=chat.record_tool_result)
    try:
        runtime.run("test", [], on_interim_message=callback,
                    on_tool_completed=lambda row: engine._record_tool_call_completed(events, row))
    finally:
        runtime._executor.shutdown()
    assert text.empty() and flags.empty() and audio.qsize() == 1
    assert [events.get_nowait()["status"] for _ in range(4)] == ["running", "completed"] * 2
    restored = Chat.from_dict(chat.to_dict())
    assert _order(restored) == ["天气", "a", "b"]
    assert all(row.duration_sec is not None for row in restored.get_tool_call_records())


def test_clock_prelude_guidance():
    """查时使用专属静默说明，通用提示覆盖最终回答的语义衔接。"""
    from chat.tool_prelude import add_prelude_parameter
    clock = dict(name="get_current_datetime", parameters={}, description="获取时间")
    add_prelude_parameter(clock)
    assert "prelude 填为 null" in clock["description"]
    assert "用户已经听到了" in PRELUDE_PROMPT and "不要换个说法重复" in PRELUDE_PROMPT


def test_retry_excludes_reordered_draft_from_history():
    """工具循环重排字段后被拒绝的候选不能混进下一轮历史。"""
    from types import SimpleNamespace
    from dp_local2 import DSLocalAndVoiceGen
    chat = Chat(prompt_generator=StaticPromptGenerator("角色设定"))
    chat.add_message(_message("公演", "User"))
    _round(chat, ["clock"])
    original = json.dumps([{"text": "草稿", "emotion": "serious", "translation": "草稿"}])
    chat.record_model_response(LLMResult(text=original))
    candidate = ToolCallingAgentRuntime._parse_content_json(original)["final_content"]
    assert original != candidate
    DSLocalAndVoiceGen._reject_current_dialogue(SimpleNamespace(current_chat=chat), candidate)
    restored = Chat.from_dict(chat.to_dict())
    history = restored.build_llm_query("爱音")
    assert all("草稿" not in str(item.get("content")) for item in history)
    assert _order(restored) == ["公演", "clock"]
