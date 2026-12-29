"""WebUI 的工具进度仅在当前轮次内有效。"""
import unittest
from unittest.mock import Mock

from dsakiko_webui.backend.runtime import HeadlessRuntime


class ToolActivityTest(unittest.TestCase):
    def setUp(self):
        self.runtime = runtime = HeadlessRuntime(assets=Mock(), uploads=Mock())
        runtime.active_chat_id = "c"
        runtime.active_turn_id = "t"
        runtime.phase = "thinking"
        runtime.dp_chat = Mock()
        runtime.chat_manager = Mock()
        runtime.live2d_presentations = Mock()
        chat = runtime.dp_chat.current_chat
        chat.chat_id = "c"
        chat.message_list = []
        chat.get_character_name.return_value = "爱音"
        runtime.character_by_name = {"爱音": Mock(character_folder_name="anon")}
        runtime.character_entities = {"anon": {}}
        self.start = dict(type="tool_call_started", chat_id="c", turn_id="t", tool_call_id="a",
                          tool_name="web_search", status="running", arguments={"query": "private"})

    def test_progress_snapshot_and_cleanup(self):
        runtime = self.runtime
        runtime._forward_tool_event(self.start)
        first = runtime.events.get_nowait()
        self.assertEqual(first["data"], dict(tool_call_id="a", tool_name="web_search", status="running"))
        runtime._forward_tool_event(dict(self.start, tool_call_id="b"))
        runtime._forward_tool_event(dict(self.start, type="tool_call_updated", status="completed",
                                         duration_sec=1.5, ok=False, result_content="private"))
        runtime._forward_tool_event(self.start)
        self.assertEqual(runtime.state_snapshot()["tool_calls"], [
            dict(first["data"], status="failed"), dict(first["data"], tool_call_id="b"),
        ])
        self.assertEqual(self.start["arguments"], {"query": "private"})
        runtime._finish_turn("c", "t")
        runtime._forward_tool_event(self.start)
        self.assertEqual(runtime.state_snapshot()["tool_calls"], [])

    def test_other_turns_and_unconfirmed_results(self):
        runtime = self.runtime
        runtime._forward_tool_event(dict(self.start, turn_id="old"))
        runtime._forward_tool_event(dict(self.start, chat_id="other"))
        self.assertTrue(runtime.events.empty())
        runtime._forward_tool_event(dict(self.start, type="tool_call_updated", status="interrupted"))
        self.assertEqual(runtime.events.get_nowait()["data"]["status"], "interrupted")
