"""生成设定窗口与旧剧本保护的回归测试，不请求 LLM 或写入存档。"""
import copy
import os
import sys
from pathlib import Path
from queue import Queue
from types import MethodType, SimpleNamespace
from unittest.mock import Mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest
from PyQt5.QtWidgets import QApplication
from chat.chat import Chat, Message
from multi_char_main import NewTheaterChatDialog, ViewerGUI, WaitUntilAudioGenModuleSynthesisComplete


@pytest.fixture(scope="module")
def app():
    """复用离屏 Qt 应用。"""
    return QApplication.instance() or QApplication([])


def test_empty_chat_form_keeps_only_title_and_initial_pair(app):
    """手写建档可留空标题，旧场景设定不再出现在表单和返回值里。"""
    dialog = NewTheaterChatDialog([SimpleNamespace(character_name=name) for name in ("甲", "乙")])
    assert not hasattr(dialog, "scene_edit")
    assert dialog.get_payload() == {"name": "甲与乙的对话", "characters": ["甲", "乙"]}
    dialog.chat_name_edit.setText("  雨夜  ")
    assert dialog.get_payload()["name"] == "雨夜"
    dialog.close()


@pytest.fixture
def gui():
    """构造绑定真实生成方法的轻量主界面，保留一条旧编排消息。"""
    message = Message.from_dict({"character_name": "A", "text": "旧剧本", "audio_path": "old.wav",
                                 "performance_timeline": {"characters": {}}})
    chat = Chat(message_list=[message])
    chat.update_theater_meta({"situation": "旧设定"})
    host = SimpleNamespace(
        current_chat=chat, chat_manager=SimpleNamespace(chat_list=[chat]),
        current_char_index=[0, 1], character_list=[SimpleNamespace(character_name=name) for name in ("A", "B")],
        sakiko_state=False,
        _generation_context=None,
        generate_btn=Mock(), messages_box=Mock(), display_timer=Mock(), audio_gen_module=SimpleNamespace(),
        _save_chat=Mock(return_value=True),
        _build_active_slots_payload=Mock(return_value={"slots": []}),
        refresh_chat_list=Mock(), refresh_chat_display=Mock(), display_live2d_message=Mock(),
        load_playback_script=Mock(), set_playback_block=Mock(), playback_available=Mock(return_value=True),
        _message_from_turn_dict=Message.from_dict,
    )
    return host


@pytest.mark.parametrize("options", [None, {"speed_factor": 0.9, "fragment_interval": 0.3}])
def test_synthesis_thread_snapshots_options_without_changing_defaults(app, options):
    """任务创建时复制参数，后续调整不影响已开始任务，未设置仍走默认值。"""
    module = SimpleNamespace(generate_audio_for_character_sync=Mock(return_value="test.wav"))
    expected = dict(options or {})
    worker = WaitUntilAudioGenModuleSynthesisComplete(module, ["一", "二"], object(), False,
                                                    "日英混合", generation_options=options)
    if options:
        options["speed_factor"] = 1.4
    worker.synthesize()
    assert module.generate_audio_for_character_sync.call_count == 2
    for call in module.generate_audio_for_character_sync.call_args_list:
        assert call.kwargs["generation_options"] == expected
    worker.deleteLater()


def test_main_generate_only_opens_dialog(gui, monkeypatch):
    """默认入口打开新版配置，取消时不保存或发送请求。"""
    from ui_small_theater import generation

    factory = Mock()
    monkeypatch.setattr(generation, "GenerationDialog", factory)
    gui.theater_cast = Mock()
    ViewerGUI.start_generation(gui)
    gui.theater_cast.assert_called_once_with(gui.current_chat)
    assert factory.call_args.args == (gui, gui.theater_cast.return_value)
    factory.return_value.exec_.assert_called_once()
    gui._save_chat.assert_not_called()
    assert gui._generation_context is None


def test_main_views_saved_segment(gui, monkeypatch):
    """主入口用保存结果的稳定 ID 定位，重新绑定实例并解除舞台占用。"""
    from ui_small_theater import generation

    gui.theater_cast = Mock()
    gui.switch_chat = Mock()
    gui._playback_highlight = Mock()
    target = Chat(message_list=[Message.from_dict({"text": text}) for text in ("旧句", "新句", "后文")])
    dialog = Mock()
    dialog.exec_.return_value = generation.QDialog.Accepted
    dialog.saved = SimpleNamespace(chat=target, new_message_ids=(target.message_list[1].id,))
    monkeypatch.setattr(generation, "GenerationDialog", Mock(return_value=dialog))
    ViewerGUI.start_generation(gui)
    gui.switch_chat.assert_called_once_with(target, start_index=1)
    assert gui._playback_highlight.index == 1
    gui._playback_highlight.apply.assert_called_once_with(scroll=True)
    assert [call.args for call in gui.set_playback_block.call_args_list] == [
        ("generation", True), ("generation", False)]
    assert gui._generation_context is None


@pytest.mark.parametrize("valid_audio,save_ok", [(False, True), (True, False), (True, True)])
def test_regeneration_callback_preserves_old_audio_on_failure(gui, tmp_path, valid_audio, save_ok):
    """重生成失败与写盘失败都释放编辑器锁，成功才替换并裁剪保存的编排。"""
    import soundfile as sf
    message = gui.current_chat.message_list[0]
    original_path = message.audio_path
    message.performance_timeline = {"characters": {"A": {"motions": [
        {"at_ms": 500, "resource": {"file_name": "test"}}], "expressions": []}}}
    original_timeline = copy.deepcopy(message.performance_timeline)
    context = (gui.current_chat, message, message.text, original_path, object())
    gui._audio_regeneration = context
    callback = Mock()
    gui._audio_regeneration_callback = callback
    gui.message_queue = Queue()
    gui.performance_editor = object()
    gui.finish_audio_regeneration = MethodType(ViewerGUI.finish_audio_regeneration, gui)
    gui._save_chat.return_value = save_ok
    path = tmp_path / "new.wav"
    if valid_audio:
        sf.write(str(path), [0.0] * 4000, 8000)
    ViewerGUI.replace_audio_path(gui, [str(path)], context)
    callback.assert_called_once()
    assert callback.call_args.args[0] == (valid_audio and save_ok)
    assert gui._audio_regeneration is None
    if valid_audio and save_ok:
        assert message.audio_path == str(path)
        assert message.performance_timeline["characters"]["A"]["motions"] == []
    else:
        assert message.audio_path == original_path
        assert message.performance_timeline == original_timeline


@pytest.mark.parametrize("route", ["default", "custom", "provider_url", "provider"])
@pytest.mark.parametrize("finish_reason, content", [
    ("length", '[{"text":"半句'),
    ("length", None),
    ("stop", '[{"text":"完整台词"}]'),
])
def test_generation_output_budget_and_truncation(monkeypatch, route, finish_reason, content):
    """各接口分支传入统一预算，截断响应通知失败而不交付残缺剧本。"""
    from llm.errors import LLMError
    from llm.types import LLMResult
    from theater_generation.service import GenerationService
    from theater_generation.model_client import ModelClient

    config = SimpleNamespace(reload_from_disk=Mock())
    values = {
        "use_default_deepseek_api": route == "default",
        "enable_custom_llm_api_provider": route == "custom",
        "custom_llm_api_model": "test-model",
        "custom_llm_api_key": "test-key",
        "custom_llm_api_url": "https://example.invalid/v1",
        "llm_api_provider": "openai",
        "llm_api_model": {"openai": "test-model"},
        "llm_api_key": {"openai": "test-key"},
        "llm_api_base_url": {"openai": "https://example.invalid/v1"} if route == "provider_url" else {},
        "llm_temperature": 1,
        "llm_top_p": 1,
    }
    for name, value in values.items():
        setattr(config, name, SimpleNamespace(value=value))
    service = GenerationService.from_settings(config, "test-key")

    async def transport(request, connection):
        """验证新的统一请求同样使用完整输出预算。"""
        assert request.options["max_tokens"] == 16384
        return LLMResult(text=content, finish_reason=finish_reason)

    client = ModelClient(service.config, transport, None, service.options)
    messages = [{"role": "user", "content": "剧本生成"}]
    if finish_reason == "length":
        with pytest.raises(LLMError, match="截断"):
            client.call("writer", messages)
    else:
        assert client.call("writer", messages).text == content
