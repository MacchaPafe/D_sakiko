from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import MethodType, SimpleNamespace
from typing import Callable
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from PyQt5.QtCore import QEvent, QMimeData, QPoint, QPointF, Qt, QUrl
from PyQt5.QtGui import (
    QDragEnterEvent,
    QDragMoveEvent,
    QDropEvent,
    QInputMethodEvent,
    QKeyEvent,
    QTextCursor,
    QImage,
)
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QToolButton, QWidget

from chat.chat import Chat, Message
from emotion_enum import EmotionEnum
from input_commands import InputCommandMatcher, InputCommandPalette, build_default_input_command_specs
import qtUI
from qtUI import ChatGUI, MessageEditDialog
from ui_qt.components.message_input import MessageInput, trim_surrounding_blank_lines
from ui_qt.theme import derive_theme_palette


TEST_THEME_PALETTE = derive_theme_palette("#7799CC")
class _FakeConfigSignal:
    """记录配置信号连接并允许测试主动发送。"""

    def __init__(self) -> None:
        """初始化回调列表。"""
        self.callbacks: list[Callable[[object], None]] = []

    def connect(self, callback: Callable[[object], None]) -> None:
        """记录一个配置变化回调。"""
        self.callbacks.append(callback)


class _FakeConfigItem:
    """提供测试所需的 valueChanged 信号。"""

    def __init__(self) -> None:
        """初始化伪配置信号。"""
        self.valueChanged = _FakeConfigSignal()


class MainToolbarTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_background_next_to_costume_uses_existing_command_and_theme(self):
        host = mock.Mock(_theme_palette=TEST_THEME_PALETTE)
        host.screen.height.return_value = 1080
        host.input_command_matcher = InputCommandMatcher(build_default_input_command_specs())
        host.run_input_command_text = MethodType(ChatGUI.run_input_command_text, host)
        bar = ChatGUI._create_main_toolbar(host)
        self.assertEqual(bar.count(), 9)
        self.assertIs(bar.itemAt(0).widget(), host.setting_btn)
        self.assertIs(bar.itemAt(1).widget(), host.more_function_button)
        self.assertIs(bar.itemAt(2).widget(), host.close_program_button)
        self.assertIs(bar.itemAt(3).widget(), host._toolbar_separator)
        self.assertIs(bar.itemAt(4).widget(), host.change_l2d_model_btn)
        self.assertIs(bar.itemAt(6).widget(), host.save_dialog_btn)
        self.assertIsNotNone(bar.itemAt(7).spacerItem())
        self.assertIs(bar.itemAt(8).widget(), host.change_character_button)
        background = bar.itemAt(5).widget()
        self.assertIs(background, host.change_l2d_background_btn)
        self.assertEqual(background.size(), host.change_l2d_model_btn.size())
        ChatGUI._rebuild_toolbar_icons(host, "#cc5522")
        self.assertFalse(background.icon().isNull())
        self.assertFalse(host.close_program_button.icon().isNull())
        background.click()
        host._execute_input_command.assert_called_once()
        self.assertEqual(host._execute_input_command.call_args.args[0].command, "change_l2d_background")

    def test_toolbar_exit_quits_directly_but_typed_command_still_confirms(self):
        host = mock.Mock()
        host.screen.height.return_value = 1080
        host.input_command_matcher = InputCommandMatcher(build_default_input_command_specs())
        for name in ("close_program", "run_input_command_text", "_execute_input_command",
                     "_should_skip_command_confirm", "_execute_confirmed_input_command"):
            setattr(host, name, MethodType(getattr(ChatGUI, name), host))
        bar = ChatGUI._create_main_toolbar(host)
        bar.itemAt(2).widget().click()
        host._confirm_dangerous_command.assert_not_called()
        host.desktop_controller.quit.assert_called_once()
        host.run_input_command_text("/bye", "input")
        host._confirm_dangerous_command.assert_called_once()
        host.desktop_controller.quit.assert_called_once()


class ImageUploadButtonConfigSignalTestCase(unittest.TestCase):
    """验证模型配置变化会立即刷新图片按钮。"""

    @classmethod
    def setUpClass(cls) -> None:
        """创建供 ChatGUI 测试使用的 Qt 应用。"""
        cls.app = QApplication.instance() or QApplication([])

    def test_all_model_identity_changes_refresh_image_button(self) -> None:
        """提供商、模型和自定义模式变化都应立即刷新。"""
        config_items = [_FakeConfigItem() for _index in range(5)]
        fake_config = SimpleNamespace(
            use_default_deepseek_api=config_items[0],
            enable_custom_llm_api_provider=config_items[1],
            custom_llm_api_model=config_items[2],
            llm_api_provider=config_items[3],
            llm_api_model=config_items[4],
        )
        subject = ChatGUI.__new__(ChatGUI)
        refresh = mock.Mock()
        subject._refresh_add_image_button_state = refresh

        with mock.patch.object(qtUI, "d_sakiko_config", fake_config):
            subject._connect_image_upload_config_signals()

        for config_item in config_items:
            self.assertEqual(len(config_item.valueChanged.callbacks), 1)
            config_item.valueChanged.callbacks[0]("changed")
        self.assertEqual(refresh.call_count, len(config_items))


class DeepSeekVisionShortcutTestCase(unittest.TestCase):
    """验证 DeepSeek Vision 快捷切换的严格配置边界。"""

    class _MutableConfig:
        """提供快捷切换测试所需的最小配置事务接口。"""

        def __init__(self) -> None:
            """初始化 DeepSeek 文本模型配置。"""
            self.use_default_deepseek_api = SimpleNamespace(value=False)
            self.llm_api_provider = SimpleNamespace(value="deepseek")
            self.llm_api_model = SimpleNamespace(value={"deepseek": "deepseek-v4-flash"})
            self.llm_api_key = SimpleNamespace(value={"deepseek": "sk-real"})

        def __enter__(self) -> "DeepSeekVisionShortcutTestCase._MutableConfig":
            """进入配置事务。"""
            return self

        def __exit__(self, *_args: object) -> None:
            """退出配置事务。"""

        def set(self, item: SimpleNamespace, value: object) -> None:
            """更新伪配置项的值。"""
            item.value = value

    def test_shortcut_requires_official_provider_and_real_api_key(self) -> None:
        """只有官方 DeepSeek provider 和有效 API Key 才允许快捷切换。"""
        subject = ChatGUI.__new__(ChatGUI)
        config = SimpleNamespace(
            use_default_deepseek_api=SimpleNamespace(value=False),
            llm_api_provider=SimpleNamespace(value="deepseek"),
            llm_api_model=SimpleNamespace(value={"deepseek": "deepseek-v4-flash"}),
            llm_api_key=SimpleNamespace(value={"deepseek": "sk-real"}),
        )

        with mock.patch.object(qtUI, "d_sakiko_config", config):
            self.assertTrue(subject._deepseek_vision_switch_available())

            config.use_default_deepseek_api.value = True
            self.assertFalse(subject._deepseek_vision_switch_available())
            config.use_default_deepseek_api.value = False

            config.llm_api_provider.value = "modelscope"
            self.assertFalse(subject._deepseek_vision_switch_available())
            config.llm_api_provider.value = "deepseek"

            config.llm_api_key.value["deepseek"] = "sk-xxx...xxx"
            self.assertFalse(subject._deepseek_vision_switch_available())

    def test_switch_button_signal_is_emitted(self) -> None:
        """点击错误条中的视觉切换按钮应发出专用信号。"""
        app = QApplication.instance() or QApplication([])
        input_widget = MessageInput(TEST_THEME_PALETTE)
        requested: list[bool] = []
        input_widget.visionSwitchRequested.connect(lambda: requested.append(True))
        input_widget.show_error(
            "当前模型不支持图片输入。",
            show_switch_to_vision=True,
        )
        input_widget.switch_to_vision_button.click()
        app.processEvents()
        self.assertEqual(requested, [True])
        input_widget.close()
        input_widget.deleteLater()

    def test_switch_updates_only_deepseek_model_after_reload(self) -> None:
        """配置重载成功后应只替换 DeepSeek 模型名称。"""
        subject = ChatGUI.__new__(ChatGUI)
        config = self._MutableConfig()
        subject._refresh_add_image_button_state = mock.Mock()
        subject.schedule_context_usage_refresh = mock.Mock()
        subject._set_message_box_text = mock.Mock()

        with (
            mock.patch.object(qtUI, "d_sakiko_config", config),
            mock.patch.object(qtUI, "notify_config_reload", return_value=True),
        ):
            self.assertTrue(subject._switch_to_deepseek_vision_model())

        self.assertEqual(
            config.llm_api_model.value,
            {"deepseek": "deepseek-flash"},
        )
        subject._refresh_add_image_button_state.assert_called_once()
        subject.schedule_context_usage_refresh.assert_called_once()

    def test_switch_rolls_back_when_reload_fails(self) -> None:
        """主程序重载失败时应恢复原始 DeepSeek 模型。"""
        subject = ChatGUI.__new__(ChatGUI)
        config = self._MutableConfig()
        subject._refresh_add_image_button_state = mock.Mock()
        subject._set_message_box_text = mock.Mock()

        with (
            mock.patch.object(qtUI, "d_sakiko_config", config),
            mock.patch.object(qtUI, "notify_config_reload", return_value=False),
        ):
            self.assertFalse(subject._switch_to_deepseek_vision_model())

        self.assertEqual(
            config.llm_api_model.value,
            {"deepseek": "deepseek-v4-flash"},
        )
        subject._set_message_box_text.assert_called_once()


class ContextUsageSnapshotTestCase(unittest.TestCase):
    """验证上下文用量快照通过聊天运行时统一估算入口获取 token。"""

    def test_snapshot_delegates_token_estimation_to_chat_runtime(self) -> None:
        """Qt UI 不应绕过运行时自行调用 LiteLLM token counter。"""
        subject = ChatGUI.__new__(ChatGUI)
        estimator = mock.Mock(return_value=393)
        subject.dp_chat = SimpleNamespace(
            estimate_current_context_tokens=estimator,
        )
        with mock.patch.object(
            ChatGUI,
            "current_character",
            new_callable=mock.PropertyMock,
            return_value=SimpleNamespace(character_name="角色"),
        ):
            snapshot = subject._build_context_usage_snapshot(1000)

        self.assertEqual(snapshot.used_tokens, 393)
        self.assertEqual(snapshot.token_limit, 1000)
        estimator.assert_called_once_with("角色")


class SendImageCapabilityTestCase(unittest.TestCase):
    """模型切换后，新增与历史图片在提交前使用同一个确认入口。"""

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        image_path = os.path.join(self.folder.name, "history.png")
        image = QImage(2, 2, QImage.Format_RGB32)
        image.fill(Qt.white)
        self.assertTrue(image.save(image_path))
        self.chat = Chat(message_list=[Message.from_dict({
            "character_name": "User", "text": "看这张图片",
            "attachments": [{"type": "image", "path": image_path, "mime_type": "image/png"}],
        })])
        self.view = mock.Mock()
        self.view.toPlainText.return_value = "继续"
        self.view.prepared_message.return_value = "继续"
        self.view.pending_image_source_paths.return_value = []
        self.view.validate_pending_images.return_value = []
        self.view.optimistic_image_attachments.return_value = []
        self.view.pending_draft_payloads.return_value = []
        self.host = SimpleNamespace(
            current_chat=self.chat, current_character=SimpleNamespace(character_name="AI"),
            _current_model_supports_vision=mock.Mock(return_value=False),
            _current_model_can_force_image_upload=mock.Mock(return_value=True),
            _current_litellm_model_name=lambda: "openai/custom-vision",
            _force_allow_current_model_image_upload=mock.Mock(return_value=True),
            setWindowTitle=mock.Mock(), is_chat_busy=lambda: False,
            _handle_command_before_send=mock.Mock(return_value=False),
            _prepare_draft_uploads_for_send=mock.Mock(return_value=True),
            _confirm_and_mark_unrecoverable_attachments=mock.Mock(return_value=True),
            _send_user_message_payload=mock.Mock(), chat_display=mock.Mock(),
        )
        self.host._confirm_image_input_before_send = MethodType(
            ChatGUI._confirm_image_input_before_send, self.host)
        self.config = SimpleNamespace(enable_rolling_summary=SimpleNamespace(value=False))
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(qtUI, "d_sakiko_config", self.config).start()
        dialog = mock.patch.object(qtUI, "QMessageBox").start()
        self.dialog = dialog.return_value
        self.send_button = object()
        self.dialog.addButton.side_effect = [self.send_button, object()]
        self.dialog.clickedButton.return_value = self.send_button

    def test_history_image_confirmation_continues_same_send(self):
        ChatGUI.handle_user_input(self.host, self.view)
        self.dialog.exec_.assert_called_once()
        self.host._force_allow_current_model_image_upload.assert_called_once_with("openai/custom-vision")
        self.host._send_user_message_payload.assert_called_once_with("继续", draft_attachments=[])

    def test_cancel_preserves_draft_and_history_without_starting_send(self):
        self.dialog.clickedButton.return_value = None
        ChatGUI.handle_user_input(self.host, self.view)
        self.host._send_user_message_payload.assert_not_called()
        self.host._prepare_draft_uploads_for_send.assert_not_called()
        self.view.clear_after_send.assert_not_called()
        self.host._force_allow_current_model_image_upload.assert_not_called()
        self.assertEqual(len(self.chat.message_list), 1)

    def test_existing_draft_image_is_confirmed_after_model_switch(self):
        self.chat.clear_message_list()
        self.view.pending_image_source_paths.return_value = ["draft.png"]
        ChatGUI.handle_user_input(self.host, self.view)
        self.dialog.exec_.assert_called_once()
        self.host._prepare_draft_uploads_for_send.assert_called_once()
        self.host._send_user_message_payload.assert_called_once()

    def test_whitelist_save_failure_does_not_send_or_clear(self):
        self.host._force_allow_current_model_image_upload.return_value = False
        ChatGUI.handle_user_input(self.host, self.view)
        self.host._send_user_message_payload.assert_not_called()
        self.view.clear_after_send.assert_not_called()
        self.view.show_error.assert_called_once()

    def test_blocked_model_cannot_be_overridden(self):
        self.host._current_model_can_force_image_upload.return_value = False
        ChatGUI.handle_user_input(self.host, self.view)
        self.dialog.exec_.assert_not_called()
        self.host._force_allow_current_model_image_upload.assert_not_called()
        self.host._send_user_message_payload.assert_not_called()

    def test_recognized_model_and_text_only_history_do_not_prompt(self):
        self.host._current_model_supports_vision.return_value = True
        self.assertTrue(self.host._confirm_image_input_before_send(self.view, []))
        self.host._current_model_supports_vision.return_value = False
        self.chat.clear_message_list()
        self.chat.add_message(Message.from_dict({"character_name": "User", "text": "文字"}))
        self.assertTrue(self.host._confirm_image_input_before_send(self.view, []))
        self.dialog.exec_.assert_not_called()

    def test_summarized_and_unavailable_images_do_not_prompt(self):
        from chat.rolling_summary import set_rolling_summary
        set_rolling_summary(self.chat, text="用户发送过图片", summary_until_message_index=0, model="test")
        self.chat.add_message(Message.from_dict({"character_name": "User", "text": "最近文字"}))
        self.config.enable_rolling_summary.value = True
        self.assertTrue(self.host._confirm_image_input_before_send(self.view, []))
        self.config.enable_rolling_summary.value = False
        self.chat.message_list[0].attachments[0].availability = "unavailable"
        self.assertTrue(self.host._confirm_image_input_before_send(self.view, []))
        self.dialog.exec_.assert_not_called()

    def test_local_commands_are_not_blocked_by_image_history(self):
        self.host._handle_command_before_send.return_value = True
        ChatGUI.handle_user_input(self.host, self.view)
        self.dialog.exec_.assert_not_called()
        self.host._send_user_message_payload.assert_not_called()

    def test_confirmation_persists_allowlist_and_backend_recognizes_it(self):
        from chat import attachments
        model = "openai/custom-vision"
        mock.patch.object(attachments, "_MODEL_ATTACHMENT_CAPABILITIES_PATH",
                          Path(self.folder.name) / "capabilities.json").start()
        mock.patch.object(attachments, "_litellm_supports_vision", return_value=False).start()
        self.host._current_model_supports_vision.side_effect = lambda: attachments.model_supports_image_upload(model)
        self.host._force_allow_current_model_image_upload = MethodType(
            ChatGUI._force_allow_current_model_image_upload, self.host)
        self.assertFalse(attachments.model_supports_image_upload(model))
        self.assertTrue(self.host._confirm_image_input_before_send(self.view, []))
        self.assertTrue(attachments.model_supports_image_upload(model))
        self.assertTrue(self.host._confirm_image_input_before_send(self.view, []))
        self.dialog.exec_.assert_called_once()


class MessageInputTestCase(unittest.TestCase):
    """验证多行消息输入框的编辑、发送与布局行为。"""

    app: QApplication

    @classmethod
    def setUpClass(cls) -> None:
        """创建测试用 Qt 应用实例。"""
        existing_application = QApplication.instance()
        cls.app = (
            existing_application
            if isinstance(existing_application, QApplication)
            else QApplication([])
        )

    def setUp(self) -> None:
        """创建并展示固定宽度的消息输入框。"""
        self.temp_paths: list[str] = []
        self.input = MessageInput(TEST_THEME_PALETTE)
        self.input.resize(240, self.input.height())
        self.input.show()
        self.app.processEvents()

    def tearDown(self) -> None:
        """销毁当前测试创建的输入框。"""
        self.input.close()
        self.input.deleteLater()
        for path in self.temp_paths:
            try:
                os.remove(path)
            except FileNotFoundError:
                pass
        self.app.processEvents()

    def test_trim_surrounding_blank_lines_preserves_body(self) -> None:
        """首尾空白行应被移除，正文缩进和内部空行应原样保留。"""
        text = "\n \t\n  first  \n\n\tsecond\t\n \n"

        self.assertEqual(
            trim_surrounding_blank_lines(text),
            "  first  \n\n\tsecond\t",
        )
        self.assertEqual(trim_surrounding_blank_lines(" \n\t"), "")

    def test_plain_enter_sends_without_inserting_newline(self) -> None:
        """普通 Enter 应发送且不修改输入内容。"""
        send_count = 0

        def record_send() -> None:
            """记录发送信号触发次数。"""
            nonlocal send_count
            send_count += 1

        self.input.setPlainText("hello")
        self.input.sendRequested.connect(record_send)

        QTest.keyClick(self.input.text_edit, Qt.Key_Return)

        self.assertEqual(send_count, 1)
        self.assertEqual(self.input.toPlainText(), "hello")

    def test_modified_enter_inserts_newline(self) -> None:
        """功能修饰键配合 Enter 时均应换行而不是发送。"""
        send_count = 0

        def record_send() -> None:
            """记录发送信号触发次数。"""
            nonlocal send_count
            send_count += 1

        self.input.sendRequested.connect(record_send)
        modifier_cases = (
            Qt.ShiftModifier,
            Qt.ControlModifier,
            Qt.AltModifier,
            Qt.MetaModifier,
        )

        for modifier in modifier_cases:
            self.input.setPlainText("hello")
            self.input.moveCursor(QTextCursor.End)
            QTest.keyClick(self.input.text_edit, Qt.Key_Return, modifier)
            self.assertEqual(self.input.toPlainText(), "hello\n")

        self.assertEqual(send_count, 0)

    def test_keypad_enter_sends(self) -> None:
        """数字小键盘 Enter 应被视为发送键。"""
        send_count = 0

        def record_send() -> None:
            """记录发送信号触发次数。"""
            nonlocal send_count
            send_count += 1

        self.input.sendRequested.connect(record_send)

        QTest.keyClick(self.input.text_edit, Qt.Key_Enter, Qt.KeypadModifier)

        self.assertEqual(send_count, 1)

    def test_auto_repeat_enter_is_ignored(self) -> None:
        """长按产生的自动重复 Enter 不应发送或插入换行。"""
        send_count = 0

        def record_send() -> None:
            """记录发送信号触发次数。"""
            nonlocal send_count
            send_count += 1

        self.input.setPlainText("hello")
        self.input.sendRequested.connect(record_send)
        event = QKeyEvent(
            QEvent.KeyPress,
            Qt.Key_Return,
            Qt.NoModifier,
            "",
            True,
            2,
        )

        QApplication.sendEvent(self.input.text_edit, event)

        self.assertEqual(send_count, 0)
        self.assertEqual(self.input.toPlainText(), "hello")

    def test_input_method_preedit_blocks_send(self) -> None:
        """输入法存在预编辑文本时，Enter 不应触发发送。"""
        send_count = 0

        def record_send() -> None:
            """记录发送信号触发次数。"""
            nonlocal send_count
            send_count += 1

        self.input.sendRequested.connect(record_send)
        QApplication.sendEvent(self.input.text_edit, QInputMethodEvent("拼", []))

        QTest.keyClick(self.input.text_edit, Qt.Key_Return)

        self.assertEqual(send_count, 0)

        QApplication.sendEvent(self.input.text_edit, QInputMethodEvent("", []))
        QTest.keyClick(self.input.text_edit, Qt.Key_Return)
        self.assertEqual(send_count, 1)

    def test_height_grows_and_stops_at_six_lines(self) -> None:
        """输入框应按视觉行增高，并在六行后改用内部滚动。"""
        minimum_height = self.input.height()

        self.input.setPlainText("one\ntwo\nthree")
        self.app.processEvents()
        three_line_height = self.input.height()

        self.input.setPlainText("\n".join(str(index) for index in range(7)))
        self.app.processEvents()
        seven_line_height = self.input.height()

        self.input.setPlainText("\n".join(str(index) for index in range(20)))
        self.app.processEvents()

        self.assertGreater(three_line_height, minimum_height)
        self.assertGreater(seven_line_height, three_line_height)
        self.assertEqual(self.input.height(), seven_line_height)
        self.assertGreater(self.input.verticalScrollBar().maximum(), 0)

    def test_wrapped_text_contributes_to_height(self) -> None:
        """没有手动换行的长文本也应按视觉折行增加高度。"""
        minimum_height = self.input.height()

        self.input.setPlainText("wrapped text " * 20)
        self.app.processEvents()

        self.assertGreater(self.input.height(), minimum_height)

    def test_clear_after_send_resets_content_height_and_undo(self) -> None:
        """成功发送后的清理应恢复最小高度并清除撤销历史。"""
        minimum_height = self.input.height()
        self.input.insertPlainText("one\ntwo\nthree")
        self.app.processEvents()
        self.assertTrue(self.input.document().isUndoAvailable())

        self.input.clear_after_send()

        self.assertEqual(self.input.toPlainText(), "")
        self.assertEqual(self.input.height(), minimum_height)
        self.assertFalse(self.input.document().isUndoAvailable())

    def test_replace_draft_replaces_content_and_moves_cursor_to_end(self) -> None:
        """替换草稿时应清空旧内容、撤销历史，并把光标放到末尾。"""
        self.input.setPlainText("旧草稿")
        self.input.moveCursor(QTextCursor.End)
        self.input.insertPlainText("x")
        self.assertTrue(self.input.document().isUndoAvailable())

        self.input.replace_draft("新的消息")
        self.app.processEvents()

        self.assertEqual(self.input.toPlainText(), "新的消息")
        self.assertEqual(self.input.textCursor().position(), len("新的消息"))
        self.assertFalse(self.input.document().isUndoAvailable())
        self.assertTrue(self.input.hasFocus())

    def test_message_edit_dialog_rejects_empty_text_without_closing(self) -> None:
        """编辑消息时正文为空应展示提示，并保持对话框打开。"""
        message = Message(
            character_name="User",
            text="原消息",
            translation="",
            emotion=EmotionEnum.HAPPINESS,
            audio_path="",
        )
        dialog = MessageEditDialog(message)
        dialog.show()
        self.app.processEvents()

        dialog.text_edit.setPlainText("  \n")
        dialog._accept_if_valid()

        self.assertTrue(dialog.isVisible())
        self.assertEqual(dialog.validation_label.text(), "正文不能为空。")
        dialog.close()
        dialog.deleteLater()

    def test_message_edit_dialog_returns_role_text_and_translation(self) -> None:
        """角色消息编辑框应返回正文和可为空的翻译。"""
        message = Message(
            character_name="祥子",
            text="原回复",
            translation="原翻译",
            emotion=EmotionEnum.HAPPINESS,
            audio_path="NO_AUDIO",
        )
        dialog = MessageEditDialog(message)

        dialog.text_edit.setPlainText(" 新回复 ")
        self.assertIsNotNone(dialog.translation_edit)
        assert dialog.translation_edit is not None
        dialog.translation_edit.setPlainText(" 新翻译 ")

        self.assertEqual(dialog.edited_text(), "新回复")
        self.assertEqual(dialog.edited_translation(), "新翻译")
        dialog.deleteLater()

    def test_file_paths_replace_selection_at_cursor(self) -> None:
        """文件路径应在当前选区插入，并与相邻文字保留间隔。"""
        self.input.setPlainText("before TARGET after")
        cursor = self.input.textCursor()
        cursor.setPosition(len("before "))
        cursor.setPosition(len("before TARGET"), QTextCursor.KeepAnchor)
        self.input.setTextCursor(cursor)

        self.input.insert_file_paths(("/tmp/first file.txt", "/tmp/second.txt"))

        self.assertEqual(
            self.input.toPlainText(),
            f'before "{os.path.normpath("/tmp/first file.txt")}" "{os.path.normpath("/tmp/second.txt")}" after',
        )

    def test_file_drop_does_not_leave_stale_visual_cursor(self) -> None:
        """完成文件拖放后不应在投放位置残留静止的视觉光标。"""
        self.input.resize(520, self.input.height())
        self.input.setStyleSheet("QPlainTextEdit { background: white; color: black; }")
        self.input.setPlainText("alpha beta gamma delta")
        self.input.moveCursor(QTextCursor.End)
        self.app.processEvents()

        mime_data = QMimeData()
        mime_data.setUrls([QUrl.fromLocalFile("/tmp/example.txt")])
        drop_position = QPoint(90, 20)
        drag_enter_event = QDragEnterEvent(
            drop_position,
            Qt.CopyAction,
            mime_data,
            Qt.LeftButton,
            Qt.NoModifier,
        )
        drag_move_event = QDragMoveEvent(
            drop_position,
            Qt.CopyAction,
            mime_data,
            Qt.LeftButton,
            Qt.NoModifier,
        )
        drop_event = QDropEvent(
            QPointF(drop_position),
            Qt.CopyAction,
            mime_data,
            Qt.LeftButton,
            Qt.NoModifier,
        )

        QApplication.sendEvent(self.input.text_edit.viewport(), drag_enter_event)
        QApplication.sendEvent(self.input.text_edit.viewport(), drag_move_event)
        QApplication.sendEvent(self.input.text_edit.viewport(), drop_event)
        QTest.mouseClick(
            self.input.text_edit.viewport(),
            Qt.LeftButton,
            Qt.NoModifier,
            QPoint(8, 16),
        )
        self.app.processEvents()

        dropped_image = self.input.grab().toImage()
        reference_input = MessageInput(TEST_THEME_PALETTE)
        try:
            reference_input.resize(520, reference_input.height())
            reference_input.setStyleSheet(
                "QPlainTextEdit { background: white; color: black; }"
            )
            reference_input.setPlainText(self.input.toPlainText())
            reference_input.show()
            reference_input.setFocus()
            self.app.processEvents()
            QTest.mouseClick(
                reference_input.text_edit.viewport(),
                Qt.LeftButton,
                Qt.NoModifier,
                QPoint(8, 16),
            )
            self.app.processEvents()
            reference_image = reference_input.grab().toImage()

            differing_pixels = [
                (x, y)
                for x in range(drop_position.x() - 4, drop_position.x() + 5)
                for y in range(2, 28)
                if dropped_image.pixelColor(x, y) != reference_image.pixelColor(x, y)
            ]

            self.assertEqual(differing_pixels, [])
            self.assertLess(self.input.cursorRect().x(), 30)
        finally:
            reference_input.close()
            reference_input.deleteLater()

    def test_modelscope_vision_models_work_in_composer_and_runtime(self) -> None:
        from dp_local2 import DSLocalAndVoiceGen
        from chat import attachments

        models = {}
        config = SimpleNamespace(
            use_default_deepseek_api=SimpleNamespace(value=False),
            enable_custom_llm_api_provider=SimpleNamespace(value=False),
            llm_api_provider=SimpleNamespace(value="modelscope"),
            llm_api_model=SimpleNamespace(value=models),
            llm_api_base_url=SimpleNamespace(value={"modelscope": "https://api-inference.modelscope.cn/v1"}),
            llm_api_key=SimpleNamespace(value={"modelscope": "test"}),
        )
        gui = ChatGUI.__new__(ChatGUI)
        runtime = DSLocalAndVoiceGen.__new__(DSLocalAndVoiceGen)
        runtime.d_sakiko_config = config
        self.input.set_vision_support_checker(gui._current_model_supports_vision)
        with mock.patch.object(qtUI, "d_sakiko_config", config), mock.patch.object(
            attachments, "_litellm_supports_vision", return_value=False
        ), mock.patch.object(attachments, "model_image_upload_is_force_allowed", return_value=False):
            for model in ("Qwen/Qwen2.5-VL-72B-Instruct", "Qwen/Qwen3-VL-30B-A3B-Instruct",
                          "deepseek-ai/deepseek-flash"):
                with self.subTest(model=model):
                    models["modelscope"] = model
                    self.assertEqual(gui._current_litellm_model_name(), "openai/" + model)
                    self.assertIsNone(gui._current_deepseek_file_service())
                    self.assertTrue(runtime._current_model_supports_vision())
                    path = self._create_temp_png()
                    self._drop_paths([path])
                    self.assertIn(path, self.input.pending_image_source_paths())
            config.enable_custom_llm_api_provider.value = True
            config.custom_llm_api_model = SimpleNamespace(value=models["modelscope"])
            self.assertFalse(gui._current_model_supports_vision())
            config.enable_custom_llm_api_provider.value = False
            models["modelscope"] = "deepseek-ai/DeepSeek-V4-Flash"
            self.assertFalse(gui._current_model_supports_vision())
            self.assertTrue(gui._current_model_can_force_image_upload())
            models["modelscope"] = "deepseek-ai/DeepSeek-V4-Pro"
            self.assertFalse(gui._current_model_supports_vision())
            self.assertFalse(gui._current_model_can_force_image_upload())

    def test_picker_uses_drop_confirmation_for_unknown_but_not_blocked_models(self) -> None:
        path = self._create_temp_png()
        host = mock.Mock(user_input=self.input)
        host.is_chat_busy.return_value = False
        host._current_model_supports_vision.return_value = False
        host._current_model_can_force_image_upload.return_value = True
        host._choose_image_files = MethodType(ChatGUI._choose_image_files, host)
        self.input.set_vision_support_checker(lambda: False)
        self.input.set_image_upload_override_handlers(lambda: "openai/custom", lambda: True, lambda _: True)
        with mock.patch.object(qtUI.QFileDialog, "getOpenFileNames", return_value=([path], "")) as picker:
            ChatGUI._handle_add_image_button_clicked(host)
            self.assertTrue(self.input.force_send_button.isVisible())
            self.assertFalse(self.input.pending_image_source_paths())
            host._current_model_can_force_image_upload.return_value = False
            ChatGUI._handle_add_image_button_clicked(host)
            picker.assert_called_once()
            host._prompt_image_upload_unavailable.assert_called_once()

    def test_image_drop_adds_preview_without_inserting_path(self) -> None:
        """视觉模型可用时，拖入图片应添加草稿附件而不是插入路径。"""
        image_path = self._create_temp_png()
        self.input.set_vision_support_checker(lambda: True)

        self._drop_paths([image_path])

        self.assertEqual(self.input.toPlainText(), "")
        self.assertEqual(self.input.pending_image_source_paths(), [image_path])
        self.assertTrue(self.input.preview_area.isVisible())

    def test_image_drop_without_vision_inserts_path_and_shows_error(self) -> None:
        """视觉模型不可用时，可手动把图片退化为普通路径插入。"""
        image_path = self._create_temp_png()
        self.input.set_vision_support_checker(lambda: False)
        self.input.set_image_upload_override_handlers(
            lambda: "dashscope/qwen3.6-plus",
            lambda: True,
            lambda model: True,
        )

        self._drop_paths([image_path])

        self.assertEqual(self.input.pending_image_source_paths(), [])
        self.assertEqual(self.input.toPlainText(), "")
        self.assertTrue(self.input.error_label.isVisible())
        self.assertTrue(self.input.force_send_button.isVisible())
        self.assertTrue(self.input.insert_filename_button.isVisible())

        self.input.insert_filename_button.click()

        self.assertIn(f'"{image_path}"', self.input.toPlainText())
        self.assertFalse(self.input.error_bar.isVisible())

    def test_image_drop_without_force_option_only_shows_insert_filename(self) -> None:
        """不能强制开启图片上传时，不应显示仍然发送按钮。"""
        image_path = self._create_temp_png()
        self.input.set_vision_support_checker(lambda: False)
        self.input.set_image_upload_override_handlers(
            lambda: "deepseek/deepseek-v4-flash",
            lambda: False,
            lambda model: True,
        )

        self._drop_paths([image_path])

        self.assertTrue(self.input.error_label.isVisible())
        self.assertFalse(self.input.force_send_button.isVisible())
        self.assertTrue(self.input.insert_filename_button.isVisible())

    def test_force_image_upload_confirmation_adds_preview(self) -> None:
        """确认强制图片上传后，应保存模型并把暂存图片加入预览。"""
        image_path = self._create_temp_png()
        allowed_models: list[str] = []
        self.input.set_vision_support_checker(lambda: False)
        self.input.set_image_upload_override_handlers(
            lambda: "dashscope/qwen3.6-plus",
            lambda: True,
            lambda model: not allowed_models.append(model),
        )

        self._drop_paths([image_path])

        with mock.patch.object(
            self.input,
            "_confirm_force_image_upload",
            return_value=True,
        ):
            self.input.force_send_button.click()

        self.assertEqual(allowed_models, ["dashscope/qwen3.6-plus"])
        self.assertEqual(self.input.pending_image_source_paths(), [image_path])
        self.assertEqual(self.input.toPlainText(), "")
        self.assertTrue(self.input.preview_area.isVisible())

    def test_backspace_dismisses_pending_unsupported_image_when_empty(self) -> None:
        """输入框为空时，Backspace 应取消待选择的不支持模型图片。"""
        image_path = self._create_temp_png()
        self.input.set_vision_support_checker(lambda: False)
        self.input.set_image_upload_override_handlers(
            lambda: "dashscope/qwen3.6-plus",
            lambda: True,
            lambda model: True,
        )
        self._drop_paths([image_path])

        QTest.keyClick(self.input.text_edit, Qt.Key_Backspace)

        self.assertEqual(self.input.toPlainText(), "")
        self.assertEqual(self.input.pending_image_source_paths(), [])
        self.assertFalse(self.input.error_bar.isVisible())
        self.assertEqual(self.input._pending_unsupported_image_paths, [])

    def test_backspace_keeps_pending_unsupported_image_when_text_not_empty(self) -> None:
        """输入框不是空字符串时，Backspace 应保持普通删除行为。"""
        image_path = self._create_temp_png()
        self.input.set_vision_support_checker(lambda: False)
        self.input.set_image_upload_override_handlers(
            lambda: "dashscope/qwen3.6-plus",
            lambda: True,
            lambda model: True,
        )
        self.input.setPlainText("\n")
        self.input.moveCursor(QTextCursor.End)
        self._drop_paths([image_path])
        self.assertTrue(self.input.error_bar.isVisible())

        QTest.keyClick(self.input.text_edit, Qt.Key_Backspace)

        self.assertEqual(self.input.toPlainText(), "")
        self.assertEqual(self.input.pending_image_source_paths(), [])

    def test_managed_mode_emits_add_request_before_showing_preview(self) -> None:
        """管理模式应先把源路径交给外部控制器，而不是直接持有用户原图。"""
        image_path = self._create_temp_png()
        requested_paths: list[str] = []
        self.input.set_managed_attachment_mode(True)
        self.input.imageAddRequested.connect(requested_paths.append)

        self.assertTrue(self.input.request_add_draft_image_path(image_path))

        self.assertEqual(requested_paths, [image_path])
        self.assertEqual(self.input.pending_image_source_paths(), [])

    def test_failed_managed_draft_shows_clickable_retry_overlay(self) -> None:
        """失败草稿应阻止发送，并通过整图遮罩发出重试请求。"""
        image_path = self._create_temp_png()
        retried_ids: list[str] = []
        self.input.set_managed_attachment_mode(True)
        self.input.imageRetryRequested.connect(retried_ids.append)
        self.input.add_managed_draft({
            "draft_attachment_id": "draft-one",
            "staging_path": image_path,
            "mime_type": "image/png",
            "original_name": "tiny.png",
            "upload_state": "failed",
            "error_message": "network",
        })
        self.app.processEvents()

        self.assertFalse(self.input.draft_images_ready())
        self.assertIn("上传失败", self.input.draft_upload_block_reason())
        overlay = self.input.findChild(QToolButton, "draftImageStatusOverlay")
        self.assertIsNotNone(overlay)
        assert overlay is not None
        overlay.click()

        self.assertEqual(retried_ids, ["draft-one"])

    def test_commit_clear_does_not_cancel_remote_draft(self) -> None:
        """后端确认提交后的 UI 清理不得再次发出远端取消信号。"""
        image_path = self._create_temp_png()
        removed_ids: list[str] = []
        self.input.set_managed_attachment_mode(True)
        self.input.imageRemoveRequested.connect(removed_ids.append)
        self.input.add_managed_draft({
            "draft_attachment_id": "draft-one",
            "staging_path": image_path,
            "mime_type": "image/png",
            "original_name": "tiny.png",
            "upload_state": "ready",
        })

        self.input.clear_after_commit()

        self.assertEqual(removed_ids, [])
        self.assertEqual(self.input.pending_draft_payloads(), [])

    def _create_temp_png(self) -> str:
        """创建测试用 PNG 图片并返回路径。"""
        fd, path = tempfile.mkstemp(suffix=".png")
        os.close(fd)
        image = QImage(16, 16, QImage.Format_RGB32)
        image.fill(Qt.red)
        image.save(path)
        self.temp_paths.append(path)
        return path

    def _drop_paths(self, paths: list[str]) -> None:
        """向输入框模拟拖入一组本地路径。"""
        mime_data = QMimeData()
        mime_data.setUrls([QUrl.fromLocalFile(path) for path in paths])
        drop_position = QPoint(20, 20)
        drag_enter_event = QDragEnterEvent(
            drop_position,
            Qt.CopyAction,
            mime_data,
            Qt.LeftButton,
            Qt.NoModifier,
        )
        drop_event = QDropEvent(
            QPointF(drop_position),
            Qt.CopyAction,
            mime_data,
            Qt.LeftButton,
            Qt.NoModifier,
        )

        QApplication.sendEvent(self.input.text_edit.viewport(), drag_enter_event)
        QApplication.sendEvent(self.input.text_edit.viewport(), drop_event)
        self.app.processEvents()


class InputCommandPaletteMultilineTestCase(unittest.TestCase):
    """验证命令候选栏与多行输入框的协同行为。"""

    app: QApplication

    @classmethod
    def setUpClass(cls) -> None:
        """复用或创建测试所需的 Qt 应用实例。"""
        existing_application = QApplication.instance()
        cls.app = (
            existing_application
            if isinstance(existing_application, QApplication)
            else QApplication([])
        )

    def setUp(self) -> None:
        """创建输入框、锚点和命令候选栏。"""
        self.window = QWidget()
        self.window.resize(360, 240)
        self.input = MessageInput(TEST_THEME_PALETTE, self.window)
        self.input.setGeometry(10, 180, 340, 52)
        matcher = InputCommandMatcher(build_default_input_command_specs())
        self.palette = InputCommandPalette(matcher, TEST_THEME_PALETTE, self.window)
        self.palette.attach_to_input(self.input.text_edit, self.input)
        self.window.show()
        self.input.setFocus()
        self.app.processEvents()

    def tearDown(self) -> None:
        """销毁命令候选栏测试窗口。"""
        self.window.close()
        self.window.deleteLater()
        self.app.processEvents()

    def test_modified_enter_closes_palette_and_inserts_newline(self) -> None:
        """命令栏显示时，修饰键 Enter 应关闭命令栏并输入换行。"""
        self.input.setPlainText("/save")
        self.input.moveCursor(QTextCursor.End)
        self.app.processEvents()
        self.assertTrue(self.palette.isVisible())

        QTest.keyClick(self.input.text_edit, Qt.Key_Return, Qt.ControlModifier)
        self.app.processEvents()

        self.assertFalse(self.palette.isVisible())
        self.assertEqual(self.input.toPlainText(), "/save\n")

    def test_multiline_text_never_shows_palette(self) -> None:
        """原始输入包含换行时不应显示命令候选栏。"""
        self.input.setPlainText("/save\n")
        self.app.processEvents()

        self.assertFalse(self.palette.isVisible())

    def test_plain_enter_confirms_selected_command(self) -> None:
        """命令栏显示时，普通 Enter 应确认命令而不是发送输入框。"""
        selected_commands: list[str] = []
        send_count = 0

        def record_selection(spec: object) -> None:
            """记录命令候选栏选中的命令。"""
            command = getattr(spec, "command", None)
            if isinstance(command, str):
                selected_commands.append(command)

        def record_send() -> None:
            """记录输入框发送信号触发次数。"""
            nonlocal send_count
            send_count += 1

        self.palette.commandSelected.connect(record_selection)
        self.input.sendRequested.connect(record_send)
        self.input.setPlainText("/save")
        self.app.processEvents()

        QTest.keyClick(self.input.text_edit, Qt.Key_Return)

        self.assertEqual(selected_commands, ["save"])
        self.assertEqual(send_count, 0)


if __name__ == "__main__":
    unittest.main()
