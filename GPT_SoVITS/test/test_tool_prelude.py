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


def test_live_tool_order_and_redraw():
    """工具先完成时不抢占流式台词，同一行多次更新，重绘后不再出现旧状态。"""
    from PyQt5.QtWidgets import QApplication
    from ui_qt.components.chat_display import ChatDisplay
    from ui_qt.theme import derive_theme_palette
    app = QApplication.instance() or QApplication([])
    display = ChatDisplay(derive_theme_palette("#5588aa"))
    chat = Chat(prompt_generator=StaticPromptGenerator("角色设定"))
    chat.add_message(_message("天气", "User"))
    display.render_chat(chat)
    _round(chat, ["a", "b"], ["第一句", "第二句"])
    a = dict(tool_call_id="a", tool_name="get_weather", status="running", message_index=2)
    b = dict(a, tool_call_id="b")
    display.show_tool_record(a)
    display.show_tool_record(b)
    display.append_message(chat.message_list[1], 1, stream=True)
    display.append_message(chat.message_list[2], 2, stream=True)
    display.show_tool_record(dict(b, status="completed", duration_sec=2))
    assert display.is_streaming() and "查询天气" not in display.toPlainText()
    display.finish_stream_now()
    for _ in range(2):
        display.show_tool_record(dict(a, status="completed", duration_sec=1))
    text = display.toPlainText()
    assert text.index("第二句") < text.index("1.00 秒") < text.index("2.00 秒")
    assert text.count("查询天气") == 2
    display.render_chat(Chat.from_dict(chat.to_dict()))
    text = display.toPlainText()
    assert text.count("查询天气") == 2 and text.index("第二句") < text.index("查询天气")
    display.deleteLater()


def test_interruption_keeps_completed_cards():
    """有结果的保留成功，未确认的显示中断，读档不重跑。"""
    from chat.chat_meta import ToolCallRecordMeta
    chat = Chat(prompt_generator=StaticPromptGenerator("角色设定"))
    chat.add_message(_message("天气", "User"))
    _round(chat, ["a"])
    chat.record_model_response(LLMResult(content=[
        dict(type="tool-call", toolCallId="b", toolName="get_weather", input={})]))
    chat.append_tool_call_record(ToolCallRecordMeta(turn_id=chat.turns[-1]["id"], tool_call_id="b"))
    chat._timeline.finish_turn("cancelled")
    for view in (chat, Chat.from_dict(chat.to_dict())):
        assert [entry.tool["status"] for entry in view.display_entries() if entry.tool] == [
            "completed", "interrupted"]


def test_legacy_and_multi_turn_display():
    """无节点的旧记录回退到索引，两个轮次复用同一调用编号时仍各自保留。"""
    from chat.chat_meta import ToolCallRecordMeta
    chat = Chat(prompt_generator=StaticPromptGenerator("角色设定"))
    chat.add_message(_message("第一轮", "User"))
    _round(chat, ["a"])
    chat.add_message(_message("第二轮", "User"))
    _round(chat, ["a"])
    chat.append_tool_call_record(ToolCallRecordMeta(tool_call_id="old", message_index=0))
    assert _order(chat) == ["第一轮", "old", "a", "第二轮", "a"]
    from ui_qt.components.chat_display import tool_link_id
    assert len({tool_link_id(e.tool) for e in chat.display_entries() if e.tool}) == 3
    chat = Chat.from_dict(chat.to_dict())
    chat.delete_turn_at(0)
    assert _order(chat) == ["第二轮", "a"]
    assert len(chat.get_tool_call_records()) == 1


def test_redraw_preserves_silent_tools_before_unplayed_lines():
    """生成阶段重绘只显示已开始的前缀，保留静默工具且不提前透露下一次调用。"""
    from types import SimpleNamespace
    from threading import RLock
    from runtime.conversation import ConversationRuntime
    chat = Chat(prompt_generator=StaticPromptGenerator("角色设定"))
    chat.add_message(_message("天气", "User"))
    _round(chat, ["a"])
    _round(chat, ["b"], ["第一句", "第二句"])
    _round(chat, ["c"])
    runtime = SimpleNamespace(active=(chat.chat_id, "t"), _display_start=1,
                              _displayed_indices=set(), _lock=RLock())
    assert _order(ConversationRuntime.visible_chat(runtime, chat)) == ["天气", "a"]
    runtime._displayed_indices.add(1)
    assert _order(ConversationRuntime.visible_chat(runtime, chat)) == ["天气", "a", "第一句"]
    runtime._displayed_indices.add(2)
    assert _order(ConversationRuntime.visible_chat(runtime, chat)) == _order(chat)


@pytest.mark.parametrize("failures,title", [
    (0, "已完成3次天气查询"), (1, "已完成3次天气查询，不过有失败项"), (3, "3次天气查询均失败"),
])
def test_group_after_final_and_toggle(failures, title):
    """首句前保持展开，首句后可反复切换且失败项详情仍可点击。"""
    from PyQt5.QtCore import QUrl
    from PyQt5.QtWidgets import QApplication
    from ui_qt.components.chat_display import ChatDisplay, tool_link_id
    from ui_qt.theme import derive_theme_palette
    app = QApplication.instance() or QApplication([])
    display = ChatDisplay(derive_theme_palette("#5588aa"))
    chat = Chat(prompt_generator=StaticPromptGenerator("角色设定"))
    chat.add_message(_message("天气", "User"))
    _round(chat, ["a", "b"])
    _round(chat, ["c"])
    chat = Chat.from_dict(chat.to_dict())
    for row in chat.get_tool_call_records()[:failures]:
        row.ok = False
    display.render_chat(chat)
    assert display.toHtml().count("toolcall:") == 3
    tid = chat.turns[-1]["id"]
    display.begin_activity(tid, "爱音")
    _round(chat, [], ["结束"])
    display.begin_final_reply(chat, tid)
    display.append_message(chat.message_list[-1], 1, stream=True)
    assert title in display.toPlainText() and not display.activity.name
    key = tool_link_id(chat.get_tool_call_record_dicts()[0])
    display.anchorClicked.emit(QUrl("toolgroup:" + key))
    assert display.toHtml().count("toolcall:") == 3
    assert display.toPlainText().count("› ") == 3
    details = []
    display.toolCallClicked.connect(details.append)
    display.anchorClicked.emit(QUrl("toolcall:" + key))
    assert details == [key]
    display.anchorClicked.emit(QUrl("toolgroup:" + key))
    display.finish_stream_now()
    assert not display._expanded and "结束" in display.toPlainText()
    assert "toolcall:" not in display.toHtml()
    display.deleteLater()


def test_group_boundaries_and_interrupted_history():
    """真实台词、不同工具及轮次都会断组，删除台词后重算，未完成轮次保持展开。"""
    from PyQt5.QtWidgets import QApplication
    from ui_qt.components.chat_display import ChatDisplay
    from ui_qt.theme import derive_theme_palette
    app = QApplication.instance() or QApplication([])
    display = ChatDisplay(derive_theme_palette("#5588aa"))
    chat = Chat(prompt_generator=StaticPromptGenerator("角色设定"))
    chat.add_message(_message("第一轮", "User"))
    _round(chat, ["a"])
    _round(chat, ["b", "c", "d"], ["再看看"])
    _round(chat, [], ["结果"])
    chat.add_message(_message("第二轮", "User"))
    _round(chat, ["e", "f"])
    chat = Chat.from_dict(chat.to_dict())
    chat.get_tool_call_records()[2].tool_name = "web_search"
    display.render_chat(chat)
    assert not display._groups
    chat.delete_message_at(1)
    display.render_chat(chat)
    assert len(display._groups) == 1 and display.toHtml().count("toolcall:") == 4
    display.deleteLater()


def test_activity_scroll_and_execution_state():
    """上翻、隐藏和结束停止动画，工具状态随实际执行变化，过期事件不影响新任务。"""
    from PyQt5.QtTest import QTest
    from PyQt5.QtWidgets import QApplication
    from ui_qt.components.chat_display import ChatDisplay
    from ui_qt.theme import derive_theme_palette
    app = QApplication.instance() or QApplication([])
    display = ChatDisplay(derive_theme_palette("#5588aa"))
    chat = Chat(prompt_generator=StaticPromptGenerator("角色设定"))
    chat.add_message(_message("历史消息\n" * 45, "User"))
    display.resize(380, 180)
    display.show()
    display.render_chat(chat)
    QTest.qWait(40)
    display.begin_activity("t", "爱音")
    indicator = display.activity
    assert indicator.timer.isActive() and indicator.accessibleName() == "爱音正在思考"
    row = dict(turn_id="t", tool_call_id="b", tool_name="get_weather", status="completed")
    display.tool_executing(row)
    display.tool_executing(dict(row, turn_id="old", tool_name="web_search"))
    assert indicator.accessibleName() == "爱音正在使用工具：查询天气"
    display.show_tool_record(row)
    assert indicator.accessibleName() == "爱音正在思考"
    bar = display.verticalScrollBar()
    bar.setValue(0)
    display.append_message(_message("继续"), 1, stream=True)
    display.finish_stream_now()
    assert bar.value() == 0 and not indicator.timer.isActive()
    display.resize(300, 160)
    bar.setValue(bar.maximum())
    assert indicator.timer.isActive()
    display.hide()
    assert not indicator.timer.isActive()
    display.show()
    assert indicator.timer.isActive()
    display.end_activity()
    assert not indicator.timer.isActive() and "思考" not in display.toPlainText()
    display.close()
    display.deleteLater()


def test_band_logo_activity():
    """覆盖十二支乐队、配角、同名自定义角色的徽章匹配与呼吸/扫光动效。"""
    from PyQt5.QtWidgets import QApplication
    from live2d_download.hosted.catalog import BANDS
    from ui_qt.components.chat_activity import BAND_BY_MEMBER, activity_motion
    from ui_qt.components.chat_display import ChatDisplay
    from ui_qt.theme import derive_theme_palette

    app = QApplication.instance() or QApplication([])
    display = ChatDisplay(derive_theme_palette("#5588aa"))
    display.show()
    indicator = display.activity
    assert len(set(BAND_BY_MEMBER.values())) == 12
    for band, _, members in BANDS:
        for member in members:
            display.begin_activity("t", "角色", member)
            assert indicator.logo.isNull() == (band == "others")
            assert indicator.timer.isActive()
    display.begin_activity("t", "祥子", "custom")
    display.tool_executing(dict(turn_id="t", tool_call_id="a", tool_name="get_weather"))
    assert indicator.accessibleName() == "祥子正在使用工具：查询天气"
    assert indicator.logo.isNull() and indicator.timer.isActive()
    display.begin_activity("t", "祥子", "sakiko")
    assert BAND_BY_MEMBER["sakiko"] == "avemujica" and indicator.timer.isActive()
    idle_early = activity_motion(0.2, False)
    idle_mid = activity_motion(1.2, False)
    assert idle_early["ring_angle"] is None and idle_mid["scale"] > idle_early["scale"]
    assert idle_early["shimmer"] is not None
    work_early = activity_motion(0.1, True)
    work_next = activity_motion(0.2, True)
    assert work_early["ring_angle"] is not None and work_next["ring_angle"] > work_early["ring_angle"]
    display.end_activity()
    assert not indicator.timer.isActive()
    display.close()
    display.deleteLater()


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


def test_activity_font_resize_and_status_prefix():
    """不同字号实时更新动画尺寸，状态重复更新仍只有一个前缀。"""
    from PyQt5.QtWidgets import QApplication
    from ui_qt.components.chat_display import ChatDisplay
    from ui_qt.theme import derive_theme_palette
    app = QApplication.instance() or QApplication([])
    display = ChatDisplay(derive_theme_palette("#5588aa"))
    display.show()
    display.append_tool_status_line("a", "查询中")
    display.append_tool_status_line("a", "查询完成")
    assert display.toPlainText() == "› 查询完成"
    display.begin_activity("t", "爱音", "anon")
    indicator = display.activity
    widths = []
    for pixels in (16, 24, 32):
        font = display.font()
        font.setPixelSize(pixels)
        display.setFont(font)
        app.processEvents()
        widths.append(indicator.logo_size())
        assert indicator.icon_width() > indicator.logo_size() * 1.41
        doc = display.document()
        assert doc.rootFrame().frameFormat().bottomMargin() == doc.documentMargin() + indicator.row_height()
    assert widths[0] < widths[1] < widths[2]
    display.begin_activity("t", "自定义", "custom")
    assert indicator.icon_width() == 0
    display.close()
    display.deleteLater()


def test_tool_spacing_live_and_history():
    """正文与工具区隔开，连续调用靠近，后续台词不继承工具边距。"""
    from PyQt5.QtWidgets import QApplication
    from ui_qt.components.chat_display import ChatDisplay
    from ui_qt.theme import derive_theme_palette
    app = QApplication.instance() or QApplication([])
    display = ChatDisplay(derive_theme_palette("#5588aa"))
    chat = Chat(prompt_generator=StaticPromptGenerator("角色设定"))
    chat.add_message(_message("时间", "User"))
    _round(chat, ["a", "b"])
    _round(chat, [], ["结束"])
    chat = Chat.from_dict(chat.to_dict())
    chat.get_tool_call_records()[0].tool_name = "get_current_datetime"
    for entry in chat.display_entries():
        if entry.tool:
            display.show_tool_record(entry.tool)
        else:
            display.append_message(chat.message_list[entry.message_index], entry.message_index, stream=True)
            display.finish_stream_now()
    for mode in ("live", "history"):
        if mode == "history":
            display.render_chat(chat)
        first = display.document().firstBlock().next()
        second = first.next()
        assert first.text().startswith("› 查询时间")
        assert first.blockFormat().topMargin() > second.blockFormat().topMargin() > 0
        assert first.blockFormat().bottomMargin() == 0
        assert second.blockFormat().bottomMargin() == first.blockFormat().topMargin()
        assert second.next().blockFormat().topMargin() == second.next().blockFormat().bottomMargin() == 0
        assert first.blockFormat().leftMargin() == second.blockFormat().leftMargin() > 0
        assert second.next().blockFormat().leftMargin() == second.next().blockFormat().textIndent() == 0
    display.deleteLater()


def test_tool_panel_preserves_theme_and_links():
    """折叠标题和明细使用各自的主题色，更新工具状态时灰底保持连续。"""
    from PyQt5.QtCore import QUrl
    from PyQt5.QtGui import QColor
    from PyQt5.QtWidgets import QApplication
    from ui_qt.components.chat_display import ChatDisplay
    from ui_qt.theme import derive_theme_palette

    app = QApplication.instance() or QApplication([])
    palette = derive_theme_palette("#cb4669")
    display = ChatDisplay(palette)
    display.resize(450, 360)
    display.show()
    rows = [dict(tool_call_id=k, tool_name="read_url", status="completed", ok=True) for k in ("a", "b")]
    for row in rows:
        display.append_tool_status_line(row["tool_call_id"], "读取网页完成")
    display.append_tool_status_line("out", "导出文档中")
    display._groups["a"] = rows
    assert display._replace_group("a", rows, initial=True)
    assert display.replace_tool_status("out", "导出文档完成")
    for expanded in (False, True, False):
        app.processEvents()
        first = display.document().firstBlock()
        last = display.document().lastBlock()
        assert display.document().blockCount() == (4 if expanded else 2)
        for block, color in ((first, palette.text_accent), (last, palette.text_secondary)):
            fmt = block.begin().fragment().charFormat()
            assert fmt.foreground().color() == QColor(color)
        image = display.viewport().grab().toImage()
        layout = display.document().documentLayout()
        x = int(display.viewport().width() * .9 * image.devicePixelRatio())
        for block in (first, last):
            y = int(layout.blockBoundingRect(block).center().y() * image.devicePixelRatio())
            assert image.pixelColor(x, y) == QColor("#F3F4F6")
        display.anchorClicked.emit(QUrl("toolgroup:a"))
    display.close()
    display.deleteLater()
