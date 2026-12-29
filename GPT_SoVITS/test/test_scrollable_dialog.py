from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from queue import Queue
from typing import cast
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PyQt5.QtCore import QPoint, QRect, Qt
from PyQt5.QtGui import QScreen
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QMenu, QPushButton, QScrollArea, QWidget

from qtUI import ChatGUI, MoreFunctionWindow, SettingWindow
from ui_qt.custom_widgets.scrollable_dialog import ScrollableDialog
from ui_qt.theme import derive_theme_palette


class SettingsParent(QWidget):
    """仅提供设置窗口实际使用的宿主接口，避免启动聊天和音频服务。"""

    def __init__(self) -> None:
        """记录设置操作并模拟角色资源状态。"""
        super().__init__()
        self.current_character = Mock(live2d_json="model.json")
        self.current_character.has_valid_voice_model.return_value = False
        self.is_display_text_value = Mock(value=True)
        self.is_ch = False
        self.current_chat_id = "chat"
        self.qt2dp_queue = Queue()
        self.change_char_queue = Queue()
        self.QT_message_queue = Queue()
        self.is_chat_busy = Mock(return_value=False)
        self.talk_speed_reset = Mock()
        self.pause_second_reset = Mock()
        self.commands: list[tuple[str, str]] = []

    def run_input_command_text(self, command: str, source: str) -> None:
        """记录按钮触发的原有业务命令。"""
        self.commands.append((command, source))

    def toggle_live2d_text_display(self) -> None:
        """提供不启动渲染器的文本显隐接口。"""
        self.is_display_text_value.value = not self.is_display_text_value.value

    get_current_l2d_fps = ChatGUI.get_current_l2d_fps
    set_l2d_fps = ChatGUI.set_l2d_fps
    set_reply_language = ChatGUI.set_reply_language

    def _create_sakiko_mask_menu(self) -> QMenu:
        """提供真实的原生菜单供按钮挂接。"""
        return QMenu(self)


class ScrollableDialogTests(unittest.TestCase):
    """通过真实 Qt 布局验证小屏可达性、宽度重排和屏幕边界。"""

    @classmethod
    def setUpClass(cls) -> None:
        """创建共用 Qt 应用。"""
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        """统一使用有足够宽度的逻辑工作区，隔离测试机屏幕配置。"""
        screen_patch = patch.object(QScreen, "availableGeometry", return_value=QRect(0, 0, 1280, 960))
        screen_patch.start()
        self.addCleanup(screen_patch.stop)

    def show_dialog(self, dialog: ScrollableDialog, width: int = 420, height: int = 360) -> None:
        """显示并缩小弹窗，让延迟布局和滚动范围完成更新。"""
        self.addCleanup(dialog.close)
        dialog.show()
        dialog.resize(width, height)
        QTest.qWait(30)

    def make_more_dialog(self) -> MoreFunctionWindow:
        """启用所有可选入口，覆盖内容最多的情况。"""
        return MoreFunctionWindow(
            derive_theme_palette("#7799CC"),
            check_update_fun=lambda: None, check_repair_fun=lambda: None,
            feedback_fun=lambda: None, feedback_history_fun=lambda: None,
            feedback_admin_fun=lambda: None, toggle_pet_fun=lambda: None,
        )

    def assert_buttons_reachable(self, dialog: ScrollableDialog) -> None:
        """逐个滚动到按钮并确认其完整位于视口内且没有挤压文字。"""
        scroll = dialog.scroll_area
        self.assertIs(type(scroll), QScrollArea)
        self.assertGreater(scroll.verticalScrollBar().maximum(), 0)
        self.assertEqual(scroll.horizontalScrollBar().maximum(), 0)
        for button in dialog.content_widget.findChildren(QPushButton):
            with self.subTest(button=button.text()):
                scroll.ensureWidgetVisible(button)
                self.app.processEvents()
                rect = QRect(button.mapTo(scroll.viewport(), QPoint()), button.size())
                self.assertTrue(scroll.viewport().rect().contains(rect), (rect, scroll.viewport().rect()))
                self.assertGreaterEqual(button.width(), button.minimumSizeHint().width())
                self.assertGreaterEqual(button.height(), button.minimumSizeHint().height())

    def test_default_height_uses_half_screen_width(self) -> None:
        """两种窗口按完整屏宽确定初始高度，超宽屏仍为任务栏和边框留出空间。"""
        parent = SettingsParent()
        self.addCleanup(parent.close)
        for width in (1600, 3440):
            area = QRect(0, 0, width, 1000)
            with patch.object(QScreen, "geometry", return_value=QRect(0, 0, width, 1080)), \
                    patch.object(QScreen, "availableGeometry", return_value=area):
                for dialog in (self.make_more_dialog(), SettingWindow(cast(ChatGUI, parent), "#7799CC", Mock())):
                    self.addCleanup(dialog.close)
                    dialog.show()
                    QTest.qWait(30)
                    self.assertEqual(dialog.height(), min(width // 2, dialog.maximumHeight()))
                    self.assertTrue(area.contains(dialog.frameGeometry()))
                    dialog.close()

    def test_more_functions_scroll_without_exit(self) -> None:
        """全部功能可以滚动访问，退出入口已移至主工具栏。"""
        dialog = self.make_more_dialog()
        self.show_dialog(dialog)
        self.assert_buttons_reachable(dialog)
        self.assertFalse(any(btn.text() == "退出程序" for btn in dialog.findChildren(QPushButton)))

    def test_settings_scroll_and_existing_actions(self) -> None:
        """设置项可达且角色状态切换和资源禁用状态不受布局影响。"""
        parent = SettingsParent()
        setattr(parent, "screen", QRect(0, 0, 1920, 1080))
        self.addCleanup(parent.close)
        dialog = SettingWindow(cast(ChatGUI, parent), "#7799CC", Mock())
        self.show_dialog(dialog)
        self.assert_buttons_reachable(dialog)
        self.assertFalse(dialog.change_reference_audio_btn.isEnabled())
        self.assertFalse(dialog.voice_modes.isEnabled())
        self.assertTrue(dialog.voice_modes.buttons[False].isChecked())
        dialog.scroll_area.ensureWidgetVisible(dialog.convert_sakiko_state_btn)
        QTest.mouseClick(dialog.convert_sakiko_state_btn, Qt.LeftButton)
        self.assertEqual(parent.commands, [("conv", "setting_button")])

    def test_language_fps_and_clear_order(self) -> None:
        """语言和帧率可直接点选，忙碌时回退，清空记录仍走原确认命令。"""
        parent = SettingsParent()
        self.addCleanup(parent.close)
        dialog = SettingWindow(cast(ChatGUI, parent), "#7799CC", Mock())
        self.show_dialog(dialog)
        rows = [*dialog.mode_bars, dialog.clear_history_btn]
        for first, second in zip(rows, rows[1:]):
            self.assertLess(first.geometry().bottom(), second.y())
        self.assertEqual(len({bar.width() for bar in dialog.mode_bars}), 1)
        for index, bar in enumerate(dialog.mode_bars):
            group = bar.parentWidget()
            label = group.layout().itemAt(index).layout().itemAt(0).widget()
            self.assertLess(label.geometry().bottom(), bar.y())
            self.assertLessEqual(abs(bar.geometry().center().x() - group.rect().center().x()), 1)
            self.assertEqual(bar.highlight.geometry(), bar.group.checkedButton().geometry())
        language = dialog.language_modes
        self.assertEqual(language.group.checkedButton().text(), "日文+翻译")
        language.buttons[True].click()
        self.assertEqual(parent.qt2dp_queue.get_nowait(), {"type": "toggle_language", "chat_id": "chat"})
        language.buttons[True].click()
        parent.is_chat_busy.return_value = True
        language.buttons[False].click()
        self.assertTrue(language.buttons[True].isChecked())
        self.assertTrue(parent.qt2dp_queue.empty())
        parent.talk_speed_reset.assert_called_once()
        parent.pause_second_reset.assert_called_once()
        fps = dialog.fps_modes
        self.assertTrue(fps.buttons[60].isChecked())
        for value in (30, 120):
            fps.buttons[value].click()
            fps.buttons[value].click()
            self.assertEqual(parent.change_char_queue.get_nowait(), {"type": "switch_l2d_fps", "fps": value})
            self.assertTrue(parent.change_char_queue.empty())
        ChatGUI.switch_l2d_fps(parent)
        self.assertEqual(parent.get_current_l2d_fps(), 30)
        dialog.clear_history_btn.click()
        self.assertEqual(parent.commands, [("clr", "setting_button")])

    def test_voice_and_subtitle_switches(self) -> None:
        """两项开关共用字幕滑块样式，独立更新，不反转重复选择。"""
        parent = SettingsParent()
        self.addCleanup(parent.close)
        parent.current_character.has_valid_voice_model.return_value = True
        with patch("qtUI.d_sakiko_config") as config:
            config.voice_output_enabled.value = True
            config.live2d_subtitle_mode.value = "translation"
            config.set.side_effect = lambda item, value: setattr(item, "value", value)
            dialog = SettingWindow(cast(ChatGUI, parent), "#7799CC", Mock())
            self.show_dialog(dialog)
            voice, display = dialog.voice_modes, dialog.display_modes
            self.assertLess(voice.y(), dialog.fps_modes.y())
            self.assertLess(dialog.fps_modes.y(), display.y())
            self.assertLess(display.y(), dialog.subtitle_modes.y())
            for bar in (voice, display):
                self.assertEqual(bar.styleSheet(), dialog.subtitle_modes.styleSheet())
                self.assertTrue(bar.buttons[True].isChecked())
                bar.buttons[True].click()
                bar.buttons[False].click()
                bar.buttons[False].click()
                self.assertEqual(bar.animation.endValue(), bar.buttons[False].geometry())
            config.set.assert_called_once_with(config.voice_output_enabled, False)
            self.assertFalse(parent.is_display_text_value.value)
            self.assertTrue(dialog.subtitle_modes.buttons["translation"].isChecked())
            display.buttons[True].click()
            self.assertTrue(parent.is_display_text_value.value)
            config.voice_output_enabled.value = True
            config.voice_output_enabled.valueChanged.connect.call_args.args[0]()
            self.assertTrue(voice.buttons[True].isChecked())

    def test_live2d_subtitle_mode_is_saved_and_sent_only_on_change(self) -> None:
        parent = SettingsParent()
        self.addCleanup(parent.close)
        parent.change_char_queue = Mock()
        with patch("qtUI.d_sakiko_config") as config:
            config.live2d_subtitle_mode.value = "both"
            dialog = SettingWindow(cast(ChatGUI, parent), "#7799CC", Mock())
            self.show_dialog(dialog)
            bar = dialog.subtitle_modes
            self.assertEqual(bar.group.checkedButton().text(), "原文与翻译")
            self.assertEqual([button.text() for button in bar.buttons.values()],
                             ["仅原文", "仅翻译", "原文与翻译"])
            self.assertGreater(bar.y(), dialog.fps_modes.geometry().bottom())
            self.assertEqual(bar.highlight.geometry(), bar.buttons["both"].geometry())
            highlight = bar.highlight.grab().toImage()
            self.assertEqual(highlight.pixelColor(highlight.rect().center()).name(), "#ffffff")
            parent.set_character_theme_seed = Mock()
            dialog.parent_window_set_theme_color("#FF8899")
            palette = derive_theme_palette("#FF8899")
            self.assertIn(palette.text_accent, bar.styleSheet())
            self.assertIn(palette.surface_selected, bar.styleSheet())
            self.assertIn(palette.border_subtle, bar.highlight.styleSheet())
            self.assertEqual(bar.group.checkedButton().text(), "原文与翻译")
            config.set.assert_not_called()
            bar.buttons["translation"].click()
            self.assertEqual(bar.animation.endValue(), bar.buttons["translation"].geometry())
            config.set.assert_called_once_with(config.live2d_subtitle_mode, "translation")
            parent.change_char_queue.put.assert_called_once_with(
                {"type": "set_subtitle_mode", "mode": "translation"})
            config.live2d_subtitle_mode.value = "translation"
            reopened = SettingWindow(cast(ChatGUI, parent), "#7799CC", Mock())
            self.assertEqual(reopened.subtitle_modes.group.checkedButton().text(), "仅翻译")
            self.assertEqual(parent.change_char_queue.put.call_count, 1)

    def test_legacy_subtitle_queue_preserves_multiline_fields(self) -> None:
        self.assertEqual(ChatGUI._format_live2d_display_text("（微笑）第一行\n第二行", "译文"),
                         ("第一行\n第二行", "译文"))

    def test_feedback_reflows_and_keeps_focus_and_callback(self) -> None:
        """较长按钮在缩窄后竖排，恢复宽度后横排，原控件与连接保持有效。"""
        calls: list[str] = []
        dialog = MoreFunctionWindow(
            derive_theme_palette("#7799CC"),
            feedback_fun=lambda: calls.append("feedback"), feedback_history_fun=lambda: None,
        )
        buttons = {button.text(): button for button in dialog.findChildren(QPushButton)}
        first, second = buttons["反馈建议"], buttons["已提交反馈"]
        first.setText("提交使用过程中的反馈建议")
        second.setText("查看此前已经提交的反馈")
        self.show_dialog(dialog, 800, 800)
        self.assertEqual(first.y(), second.y())
        first.setFocus()
        dialog.resize(360, 360)
        QTest.qWait(30)
        self.assertGreater(second.y(), first.geometry().bottom())
        self.assertIs(dialog.focusWidget(), first)
        self.assert_buttons_reachable(dialog)
        dialog.resize(800, 800)
        QTest.qWait(30)
        self.assertEqual(first.y(), second.y())
        QTest.mouseClick(first, Qt.LeftButton)
        self.assertEqual(calls, ["feedback"])

    def test_window_fits_work_area_and_reacts_to_screen_changes(self) -> None:
        """窗口完整边框位于工作区内，负坐标副屏和工作区缩小同样适用。"""
        for height in (600, 720, 960, 1200):
            with self.subTest(height=height):
                area = QRect(-1280, 30, 1280, height)
                with patch.object(QScreen, "availableGeometry", return_value=area):
                    dialog = self.make_more_dialog()
                    self.show_dialog(dialog, 420, 1500)
                    self.assertTrue(area.contains(dialog.frameGeometry()))
                    smaller = QRect(-1280, 30, 1280, 480)
                    with patch.object(QScreen, "availableGeometry", return_value=smaller):
                        screen = dialog.screen()
                        screen.availableGeometryChanged.emit(smaller)
                        QTest.qWait(30)
                        self.assertTrue(smaller.contains(dialog.frameGeometry()))
                        self.assert_buttons_reachable(dialog)
                    dialog.close()

    def test_reopening_dialog_does_not_accumulate_screen_connections(self) -> None:
        """弹窗重复显示关闭后仍能正常响应屏幕变化。"""
        dialog = self.make_more_dialog()
        self.show_dialog(dialog)
        dialog.close()
        self.show_dialog(dialog)
        dialog.windowHandle().screenChanged.emit(dialog.screen())
        self.app.processEvents()
        self.assert_buttons_reachable(dialog)


if __name__ == "__main__":
    unittest.main()
