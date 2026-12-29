"""普通聊天工具执行、语音排队和演出回执的跨线程集成测试。"""
from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from queue import Queue
from threading import Event, Lock
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from chat.chat import Chat, Message, StaticPromptGenerator
from chat.tool_calling import ToolCallingAgentRuntime, ToolRegistry
from dp_local2 import DSLocalAndVoiceGen
from emotion_enum import EmotionEnum
from llm.errors import LLMError
from llm.types import LLMResult
from runtime.conversation import ConversationRuntime
from runtime.single_character_performance import SingleCharacterPerformance


class PlaybackCase:
    """使用实际桌面回调与工具循环，替换供应商、外部操作和音频设备。"""

    def __init__(self):
        """创建会话和两个独立队列，旧标志预置成功以检测误放行。"""
        self.chat = Chat(prompt_generator=StaticPromptGenerator("角色设定"))
        self.engine = DSLocalAndVoiceGen.__new__(DSLocalAndVoiceGen)
        engine = self.engine
        engine.chat_manager = Mock()
        engine.chat_manager.get_chat_by_id.return_value = self.chat
        engine.current_chat_id = self.chat.chat_id
        engine._session_tool_call_records = []
        engine._cancelled_turns = set()
        engine._cancelled_turns_lock = Lock()
        engine.get_current_character = lambda: SimpleNamespace(character_name="爱音")
        engine.if_generate_audio = True
        engine.sakiko_state = False
        engine.audio_language_choice = "中文"
        self.text, self.audio, self.flags, self.presentation = (Queue() for _ in range(4))
        self.audio.put("yes")
        self.voice = Mock()
        self.voice.generate_audio_for_character_sync.return_value = "voice.wav"
        self.rt = ConversationRuntime(engine, self.voice, [engine.get_current_character()],
                                      Queue(), Queue(), self.presentation)
        self.tid = self.rt.submit(self.chat.chat_id, "试试")
        self.chat.add_message(Message("User", "试试", "", EmotionEnum.HAPPINESS, ""))
        self.chat.turns[-1]["id"] = self.tid
        self.presentation.get_nowait()
        self.executed = []
        self.first = Event()
        self.worker = ThreadPoolExecutor(max_workers=1)
        self.tools = ToolCallingAgentRuntime(self.complete, ToolRegistry(), debug=False,
                                            on_tool_result=self.chat.record_tool_result)

    def complete(self, **kwargs):
        """模拟响应并按正式流程先写入存档。"""
        result = next(self.replies)
        self.chat.record_model_response(result)
        return result

    def start(self, names, texts=("选好了",), *, sink=None):
        """串起桌面工具循环并保留每项实际执行的顺序。"""
        calls, blocks = [], []
        for i, name in enumerate(names):
            def run(arguments, tool=name):
                """记录外部副作用发生时刻。"""
                self.executed.append(tool)
                self.first.set()
                return {"ok": True}

            self.tools.tool_registry.register_tool(name, "操作", {"type": "object"}, run)
            calls.append(dict(id=str(i), type="function", function=dict(name=name, arguments="{}")))
            blocks.append(dict(type="tool-call", toolCallId=str(i), toolName=name, input={}))
        text = json.dumps([dict(text=t, translation=t, emotion="happiness") for t in texts]) if texts else ""
        self.replies = iter([LLMResult(text=text, tool_calls=calls, content=blocks), LLMResult(text="完成")])
        if sink is None:
            sink = self.rt.event_sink
        callback = self.engine._build_interim_message_callback(
            self.text, self.audio, self.flags, sink, self.chat.chat_id, self.tid)
        return self.worker.submit(self.tools.run, "test", [], on_interim_message=callback,
            on_tool_executing=lambda call: self.engine._before_visible_tool(sink, self.chat.chat_id, self.tid, call),
            on_tool_completed=lambda row: self.engine._record_tool_call_completed(sink, row))

    def play(self):
        """模拟主线程将同一批次交给公共运行时，不发送旧的合成回执。"""
        payload = self.text.get(timeout=3)
        assert payload["wait_for_playback"]
        self.rt.process_response(payload)
        return [self.presentation.get(timeout=2) for _ in payload["segments"]]

    def close(self):
        """即使用例提前失败也中止等待并回收线程。"""
        self.rt.close()
        self.worker.shutdown()
        self.tools._executor.shutdown()


@pytest.fixture
def case():
    """保证测试退出时等待线程已经结束。"""
    state = PlaybackCase()
    try:
        yield state
    finally:
        state.close()


@pytest.mark.parametrize("webui", [True, False])
def test_lottery_requires_desktop_ui(case, webui):
    """只在能接收抽签弹窗事件的桌面端注册抽签工具，换装两端均可用。"""
    case.engine.tool_runtime = case.tools
    case.engine._handle_non_message_command = Mock(return_value=True)
    case.engine._close_worldbook_service = Mock()
    commands = Queue()
    commands.put("bye")
    options = {"enable_lottery_ui": False} if webui else {}
    case.engine.text_generator(case.text, case.audio, case.flags, Queue(), commands,
                               Queue(), Queue(), Queue(), case.voice, **options)
    assert case.tools.tool_registry.has_tool("start_lottery") is not webui
    assert case.tools.tool_registry.has_tool("change_character_live2d")


@pytest.mark.parametrize("name,mode", [
    ("change_character_live2d", "audio"), ("export_document", "no_audio"),
    ("change_character_live2d", "silent"), ("export_document", "tts_error"),
])
def test_webui_interim_uses_one_tts_ack_without_desktop_playback(case, name, mode):
    """WebUI 的普通事件队列只等待整批过渡语投递，静默工具不消耗回执。"""
    from dsakiko_webui.backend.runtime import HeadlessRuntime

    web = HeadlessRuntime(assets=Mock(), uploads=Mock())
    web.dp_chat = case.engine
    web.chat_manager = case.engine.chat_manager
    web.character_by_name = {"爱音": case.engine.get_current_character()}
    web.audio_gen = case.voice
    web.is_audio_play_complete = case.audio
    case.audio.get_nowait()  # 移除桌面测试预置的旧回执。
    case.engine.if_generate_audio = mode != "no_audio"
    if mode == "tts_error":
        case.voice.generate_audio_for_character_sync.side_effect = RuntimeError("合成失败")
    lines = [] if mode == "silent" else ["选好了", "现在就试试"]
    result = case.start([name], lines, sink=Queue())
    try:
        if lines:
            payload = case.text.get(timeout=2)
            assert not case.executed and not payload["turn_complete"]
            web._process_model_response(payload)
        assert result.result(timeout=2).final_content == "完成"
        assert case.executed == [name] and case.audio.empty() and case.text.empty()
        events = [web.events.get_nowait() for _ in range(web.events.qsize())]
        assert [e["type"] for e in events] == (
            ["assistant_turn_phase", "assistant_segment_ready", "assistant_segment_ready"] if lines else [])
    finally:
        case.audio.put("yes")  # 断言失败时也能释放等待线程。


@pytest.mark.parametrize("name", ["change_character_live2d", "start_lottery", "create_theater_script",
                                  "continue_theater_script", "export_document"])
def test_all_actions_wait_for_every_line(case, name):
    """前置查询并行，后续操作有序，单独的字幕、过期及重复回执均不放行。"""
    names = ["fetch_all_live2d_models", name, "get_weather"]
    result = case.start(names, ["找到了", "就这件吧"])
    assert case.first.wait(2)
    a, b = case.play()
    assert case.executed == names[:1]
    case.rt.playback_event(dict(a, type="playback_started"))
    case.rt.text_display_finished(a)
    case.rt.playback_event(dict(a, type="playback_complete"))
    case.rt.playback_event(dict(a, type="playback_complete", line_id=b["line_id"]))
    case.rt.playback_event(dict(b, type="playback_complete", turn_id="old"))
    case.rt.playback_event(dict(b, type="playback_complete", segment_id=500))
    assert case.rt._interim_lines == {b["line_id"]}
    assert not result.done() and case.executed == names[:1]
    case.rt.playback_event(dict(b, type="playback_complete"))
    assert result.result(2).final_content == "完成"
    assert case.executed == names and case.audio.qsize() == 1


@pytest.mark.parametrize("mode", ["silent", "no_audio", "tts_error"])
def test_text_only_and_silent(case, mode):
    """无声表演依旧等待，彻底静默才直接执行。"""
    case.engine.if_generate_audio = mode != "no_audio"
    if mode == "tts_error":
        case.voice.generate_audio_for_character_sync.side_effect = RuntimeError("合成失败")
    result = case.start(["start_lottery", "change_character_live2d"], [] if mode == "silent" else ["开始吧"])
    if mode != "silent":
        segment, = case.play()
        assert segment["audio_path"] == "NO_AUDIO"
        assert not case.executed
        case.rt.playback_event(dict(segment, type="playback_complete"))
    else:
        assert case.flags.empty() and case.text.empty()
    assert result.result(2).final_content == "完成"
    assert case.executed == ["start_lottery", "change_character_live2d"]


@pytest.mark.parametrize("mode", ["cancel", "cancel_before_tts", "failed", "close"])
def test_abort_does_not_dispatch(case, mode):
    """用户停止、宿主退出和播放失败不能触发等待中的操作。"""
    result = case.start(["change_character_live2d"])
    if mode == "cancel_before_tts":
        payload = case.text.get(timeout=2)
        case.rt.cancel()
        case.rt.process_response(payload)
    else:
        segment, = case.play()
        if mode == "failed":
            case.rt.playback_event(dict(segment, type="playback_failed"))
        else:
            case.rt.close() if mode == "close" else case.rt.cancel()
            case.rt.playback_event(dict(segment, type="playback_complete"))
    with pytest.raises(LLMError) as error:
        result.result(2)
    assert error.value.code == ("playback_failed" if mode == "failed" else "cancelled")
    assert case.executed == []


def test_timeout_is_not_success(case, monkeypatch):
    """丢失回执时停止未执行操作，迟到的语音也不能再进入队列。"""
    monkeypatch.setattr("runtime.conversation.INTERIM_TIMEOUT_PER_LINE", 0)
    result = case.start(["export_document"])
    payload = case.text.get(timeout=2)
    with pytest.raises(LLMError) as error:
        result.result(2)
    assert error.value.code == "playback_timeout"
    case.rt.process_response(payload)
    assert not case.executed and not case.rt._pending
    assert [e["type"] for e in case.presentation.queue] == ["cancel_turn"]
    case.voice.generate_audio_for_character_sync.assert_not_called()


def test_cancel_after_query(case):
    """停止发生在同一响应的两个工具之间，尚未开始的静默操作也要跳过。"""
    record = case.engine._record_tool_call_completed

    def stop_after_query(sink, row):
        record(sink, row)
        case.rt.cancel()

    case.engine._record_tool_call_completed = stop_after_query
    result = case.start(["get_weather", "change_character_live2d"], [])
    with pytest.raises(LLMError) as error:
        result.result(2)
    assert error.value.code == "cancelled"
    assert case.executed == ["get_weather"]


def test_query_keeps_legacy_ack(case):
    """仅查询时无需等待演出，仍消费语音线程的普通处理回执。"""
    result = case.start(["get_weather"])
    assert result.result(2).final_content == "完成"
    assert not case.text.get_nowait().get("wait_for_playback")
    assert case.audio.empty() and not case.rt._interim_lines


def test_change_waits_for_live2d_after_audio_and_text(case):
    """用真实演出控制器接通回执，模拟音频与文字先结束、动作最后完成。"""
    player = SingleCharacterPerformance()
    player.on_event = case.rt.playback_event
    player.on_subtitle = Mock()
    player.audio_busy = Mock(return_value=True)
    player.onStartCallback_emotion_version = Mock()
    player._get_audio_duration_seconds = Mock(return_value=0.0)
    player.wavHandler.Update = Mock(return_value=False)
    model = Mock(version="v2")
    model.is_motion_finished.return_value = False
    model.StartRandomMotion.return_value = True
    result = case.start(["change_character_live2d"])
    segment, = case.play()
    player.command(segment, model)
    player.update_playback(model)
    start, finish = model.StartRandomMotion.call_args.args[2:4]
    start()
    player.audio_busy.return_value = False
    case.rt.text_display_finished(segment)
    player.command(case.presentation.get(timeout=2), model)
    player.update_playback(model)
    assert case.rt._interim_lines and not case.executed
    finish()
    player.update_playback(model)
    assert result.result(2).final_content == "完成"
    assert case.executed == ["change_character_live2d"]
