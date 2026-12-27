"""验证桌宠交互、消息隔离和播放后的字幕生命周期。"""

from __future__ import annotations

import os
from pathlib import Path
from queue import Queue
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtCore import QEvent, QPoint, QPointF, QRect, Qt
from PyQt5.QtGui import QColor, QImage, QMouseEvent, QWheelEvent
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QWidget

from desktop_pet.window import PetWindow
from desktop_pet.controller import DesktopController
from desktop_pet.focus import PetFocus
from runtime.drafts import DraftStore, DraftBinding
from runtime.single_character_performance import SingleCharacterPerformance
from runtime.voice_input import VoiceInputService
from ui_qt.components.message_input import MessageInput
from ui_qt.theme import derive_theme_palette


class PetInteractionTests(TestCase):
    """验证真实 Qt 控件的缩放、菜单和消息显示行为。"""

    @classmethod
    def setUpClass(cls) -> None:
        """共享测试应用，使用离屏窗口避免干扰桌面。"""
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        """创建独立草稿、语音服务和桌宠视图。"""
        self.drafts = DraftStore()
        self.voice = VoiceInputService(self.drafts)
        self.voice._state("idle")
        self.host = Mock(
            current_chat_id="test", drafts=self.drafts, voice_input=self.voice
        )
        self.host._theme_palette = derive_theme_palette("#7799CC")
        self.host.is_response_active.return_value = False
        self.host.isVisible.return_value = False
        self.host._current_model_supports_vision.return_value = True
        self.host.desktop_controller = None
        # 通用交互用 100% 基准尺寸；Windows DPI 补偿在独立用例中验证。
        with patch.object(PetWindow, "_model_dpi_scale", return_value=1.0):
            self.pet = PetWindow(self.host, Queue(), Queue(), SimpleNamespace(value=True))
        self.pet.base_bounds = QRect(40, 35, 300, 430)
        self.pet.set_zoom(1.0)
        self.addCleanup(self.voice.close)
        self.addCleanup(self.pet.shutdown)

    def test_windows_dpi_scales_default_model_without_changing_zoom_limit(self) -> None:
        """100/150/200% 的角色基准随 DPI 变化，控件与 1.6 倍上限保持不变。"""
        for dpi in (96.0, 144.0, 192.0):
            with self.subTest(dpi=dpi):
                screen = Mock()
                screen.logicalDotsPerInch.return_value = dpi
                screen.availableGeometry.return_value = QRect(0, 0, 3840, 2160)
                with patch("desktop_pet.window.sys.platform", "win32"), patch.object(PetWindow, "screen", return_value=screen):
                    pet = PetWindow(self.host, Queue(), Queue(), SimpleNamespace(value=True))
                    try:
                        self.assertEqual(pet.zoom, 1.0)
                        self.assertEqual(pet.renderer.width(), round(380 * dpi / 96))
                        self.assertEqual(pet.renderer.height(), round(500 * dpi / 96))
                        self.assertEqual(pet.panel.width(), 360)
                        self.assertEqual(pet.tools.size(), self.pet.tools.size())
                        pet.set_zoom(10)
                        self.assertEqual(pet.zoom, 1.6)
                        pet.reset_zoom()
                        self.assertEqual(pet.zoom, 1.0)
                        self.assertEqual(pet.renderer.height(), round(500 * dpi / 96))
                    finally:
                        pet.shutdown()

    def test_qt_scaled_screen_does_not_double_scale_model(self) -> None:
        """Qt 已吸收 Windows 缩放时逻辑 DPI 为 96，不再重复放大基准尺寸。"""
        screen = Mock()
        screen.logicalDotsPerInch.return_value = 96.0
        screen.devicePixelRatio.return_value = 1.5
        with patch.object(self.pet, "screen", return_value=screen), patch("desktop_pet.window.sys.platform", "win32"):
            self.assertEqual(self.pet._model_dpi_scale(), 1.0)
        with patch("desktop_pet.window.sys.platform", "darwin"):
            self.assertEqual(self.pet._model_dpi_scale(), 1.0)

    def test_zoom_keeps_foot_and_input_size_and_does_not_recalibrate(self) -> None:
        """缩放保持脚底位置和输入字号，不重新抓帧标定模型。"""
        self.pet.move(100, 10)
        foot = self.pet.renderer.mapToGlobal(QPoint(self.pet.renderer.width() // 2, self.pet.anchor))
        font = self.pet.input.font()
        with patch.object(self.pet.renderer, "fit_and_bounds") as fit:
            self.pet.set_zoom(0.6)
            fit.assert_not_called()
        self.assertEqual(self.pet.renderer.size().width(), 228)
        self.assertEqual(
            self.pet.renderer.mapToGlobal(QPoint(self.pet.renderer.width() // 2, self.pet.anchor)), foot
        )
        self.assertEqual(self.pet.input.font(), font)
        self.pet.set_zoom(10.0)
        self.assertLessEqual(self.pet.zoom, 1.6)
        self.assertEqual(
            self.pet.renderer.mapToGlobal(QPoint(self.pet.renderer.width() // 2, self.pet.anchor)), foot
        )
        self.pet.reset_zoom()
        self.assertLessEqual(self.pet.zoom, 1.0)

    def test_drag_to_edge_is_not_clamped_by_release_input_zoom_or_tray(self) -> None:
        """拖动保留输入与草稿，跨越屏幕边缘后松手和恢复均不回弹。"""
        renderer = self.pet.renderer
        self.pet.move(30, 30)
        self.pet.expand()
        self.pet.input.text_edit.setPlainText("拖动后继续输入")
        center = renderer.hit_bounds.center()
        global_center = renderer.mapToGlobal(center)
        delta = QPoint(-140, -140)
        renderer.mousePressEvent(
            QMouseEvent(
                QEvent.MouseButtonPress,
                QPointF(center),
                QPointF(global_center),
                Qt.LeftButton,
                Qt.LeftButton,
                Qt.NoModifier,
            )
        )
        renderer.mouseMoveEvent(
            QMouseEvent(
                QEvent.MouseMove,
                QPointF(center + delta),
                QPointF(global_center + delta),
                Qt.NoButton,
                Qt.LeftButton,
                Qt.NoModifier,
            )
        )
        moved = self.pet.pos()
        self.assertTrue(self.pet.expanded)
        self.assertEqual(moved.x(), -110)
        self.assertEqual(moved.y(), -110)
        renderer.mouseReleaseEvent(
            QMouseEvent(
                QEvent.MouseButtonRelease,
                QPointF(center),
                QPointF(global_center + delta),
                Qt.LeftButton,
                Qt.NoButton,
                Qt.NoModifier,
            )
        )
        self.assertEqual(self.pet.pos(), moved)
        self.assertTrue(self.pet.expanded)
        self.assertEqual(self.pet.input.toPlainText(), "拖动后继续输入")
        self.assertFalse(renderer.interaction_requested)
        self.pet.expand()
        self.assertEqual(self.pet.pos(), moved)
        foot = self.pet.renderer.mapToGlobal(QPoint(self.pet.renderer.width() // 2, self.pet.anchor))
        self.pet.set_zoom(0.8)
        self.assertEqual(
            self.pet.renderer.mapToGlobal(QPoint(self.pet.renderer.width() // 2, self.pet.anchor)), foot
        )
        before_show = self.pet.pos()
        self.pet.hide()
        controller = Mock(pet_mode=True, pet=self.pet)
        DesktopController.show_pet(controller)
        self.assertEqual(self.pet.pos(), before_show)

    def test_released_voice_can_wake_and_preparing_can_cancel(self) -> None:
        """模型释放后按钮可用，准备录音期间离开角色仍保留取消入口。"""
        from qtUI import ChatGUI

        chat = Mock()
        for state in ("dormant", "unloading", "preparing"):
            self.voice._state(state)
            self.pet.hovered = False
            self.pet.refresh_state()
            self.assertTrue(self.pet.voice_button.isEnabled())
            self.assertTrue(self.pet.record_button.isEnabled())
            ChatGUI._voice_state_changed(chat, state)
            chat.voice_button.setEnabled.assert_called_with(True)
        self.assertFalse(self.pet.tools.isHidden())
        self.assertIn("取消", self.pet.record_button.toolTip())
        chat.voice_button.setText.assert_called_with("取消")

    def test_character_click_collapses_only_on_release_and_preserves_draft(
        self,
    ) -> None:
        """确认单击后收起输入、归还焦点并保留草稿，仍触发空闲动作。"""
        focus = Mock(spec=PetFocus, nonactivating=False)
        self.pet._focus = focus
        self.pet.expand()
        self.pet.input.text_edit.setPlainText("稍后继续输入")
        self.pet._subtitle("正在显示的回复")
        renderer = self.pet.renderer
        center = renderer.hit_bounds.center()
        QTest.mousePress(renderer, Qt.LeftButton, pos=center)
        self.assertTrue(self.pet.expanded)
        focus.release_input.assert_not_called()
        QTest.mouseRelease(renderer, Qt.LeftButton, pos=center)
        self.assertFalse(self.pet.expanded)
        self.assertTrue(self.pet.panel.isHidden())
        focus.release_input.assert_called_once()
        self.assertEqual(self.drafts.get("test").text, "稍后继续输入")
        self.assertFalse(self.pet.subtitle.isHidden())
        self.assertTrue(renderer.interaction_requested)
        self.pet.expand()
        self.assertEqual(self.pet.input.toPlainText(), "稍后继续输入")

    def test_collapse_finishes_layout_before_returning_native_focus(self) -> None:
        """原生焦点交接恢复窗口前完成缩窄，始终保持角色画布与缩放不变。"""
        focus = Mock(spec=PetFocus, nonactivating=False)
        self.pet._focus = focus
        renderer_geometry = self.pet.renderer.geometry()
        for subtitle in ("", "仍在显示的回复"):
            with self.subTest(subtitle=subtitle):
                self.pet._subtitle(subtitle)
                self.pet.expand()
                expanded_width = self.pet.width()
                widths_at_release: list[int] = []

                def observe_release() -> None:
                    """在原生窗口可能重新显示的边界检查实际布局。"""
                    self.assertFalse(self.pet.expanded)
                    self.assertTrue(self.pet.panel.isHidden())
                    self.assertEqual(self.pet.renderer.geometry(), renderer_geometry)
                    widths_at_release.append(self.pet.width())

                focus.release_input.side_effect = observe_release
                self.pet.collapse()
                self.assertEqual(widths_at_release, [self.pet.width()])
                if not subtitle:
                    self.assertLess(self.pet.width(), expanded_width)

    def test_character_click_while_busy_collapses_without_interrupting(
        self,
    ) -> None:
        """回复或录音期间单击仍收起输入，但不触发动作或中断当前任务。"""
        for responding, voice_state in (
            (True, "idle"),
            (False, "recording"),
            (False, "transcribing"),
            (False, "preparing"),
        ):
            with self.subTest(responding=responding, voice_state=voice_state):
                self.host.is_response_active.return_value = responding
                self.voice._state(voice_state)
                self.pet.expand()
                self.pet.input.text_edit.setPlainText("下一条草稿")
                QTest.mouseClick(
                    self.pet.renderer,
                    Qt.LeftButton,
                    pos=self.pet.renderer.hit_bounds.center(),
                )
                self.assertFalse(self.pet.expanded)
                self.assertEqual(self.drafts.get("test").text, "下一条草稿")
                self.assertEqual(self.voice.state, voice_state)
                self.assertFalse(self.pet.renderer.interaction_requested)
                self.host.cancel_active_turn.assert_not_called()
                self.host.handle_user_input.assert_not_called()

    def test_click_outside_character_keeps_input_open(self) -> None:
        """点击角色范围外的透明区域不收起输入，也不触发角色动作。"""
        self.pet.expand()
        self.pet.input.text_edit.setPlainText("保留输入")
        QTest.mouseClick(self.pet.renderer, Qt.LeftButton, pos=QPoint(1, 1))
        self.assertTrue(self.pet.expanded)
        self.assertEqual(self.pet.input.toPlainText(), "保留输入")
        self.assertFalse(self.pet.renderer.interaction_requested)

    def test_expand_does_not_treat_focus_handoff_as_focus_loss(self) -> None:
        """展开过程中同步重入状态刷新时，尚未完成的原生焦点请求不算失焦。"""
        focus = Mock(spec=PetFocus, nonactivating=True)
        focus.has_input_focus.return_value = False
        self.pet._focus = focus

        def acquire_focus() -> None:
            """模拟首次焦点请求完成前触发控件或语音状态刷新。"""
            self.pet.refresh_state()
            focus.has_input_focus.return_value = True

        focus.request_input.side_effect = acquire_focus
        self.pet.expand()
        self.assertTrue(self.pet.expanded)
        self.assertFalse(self.pet.panel.isHidden())
        focus.release_input.assert_not_called()
        focus.has_input_focus.return_value = False
        self.pet.refresh_state()
        self.assertFalse(self.pet.expanded)
        focus.release_input.assert_called_once()

    def test_native_focus_is_authoritative_over_qt_widget_focus(self) -> None:
        """非激活面板忽略 Qt 的过渡焦点通知，但真实原生失焦仍收起并保留草稿。"""
        other = QWidget()
        self.addCleanup(other.close)
        focus = Mock(spec=PetFocus, nonactivating=True)
        focus.has_input_focus.return_value = True
        self.pet._focus = focus
        self.pet.expand()
        self.pet.input.setPlainText("首次展开的草稿")
        self.pet.focus_changed(self.pet.input.text_edit, other)
        self.pet.refresh_state()
        self.assertTrue(self.pet.expanded)
        focus.release_input.assert_not_called()
        focus.has_input_focus.return_value = False
        self.pet.refresh_state()
        self.assertFalse(self.pet.expanded)
        self.assertEqual(self.pet.input.toPlainText(), "首次展开的草稿")
        focus.release_input.assert_called_once()

    def test_qt_focus_loss_still_collapses_on_ordinary_backends(self) -> None:
        """普通 Qt 后端继续响应其他窗口焦点，已收起时不重复交还焦点。"""
        other = QWidget()
        self.addCleanup(other.close)
        focus = Mock(spec=PetFocus, nonactivating=False)
        self.pet._focus = focus
        self.pet.expand()
        self.pet.focus_changed(self.pet.input.text_edit, other)
        self.assertFalse(self.pet.expanded)
        self.pet.focus_changed(None, other)
        focus.release_input.assert_called_once()

    def test_native_focus_loss_collapses_without_losing_draft(self) -> None:
        """原生非激活面板不调用应用激活，失去键盘焦点时保留草稿。"""
        focus = Mock(spec=PetFocus, nonactivating=True)
        focus.has_input_focus.return_value = True
        self.pet._focus = focus
        with patch.object(self.pet, "activateWindow") as activate:
            self.pet.expand()
            focus.request_input.assert_called_once()
            activate.assert_not_called()
        self.pet.input.text_edit.setPlainText("保留中文草稿")
        focus.has_input_focus.return_value = False
        self.pet.popup_open = True
        self.pet.refresh_state()
        self.assertTrue(self.pet.expanded)
        self.pet.popup_open = False
        self.pet.refresh_state()
        self.assertFalse(self.pet.expanded)
        focus.release_input.assert_called_once()
        self.assertEqual(self.drafts.get("test").text, "保留中文草稿")
        focus.has_input_focus.return_value = True
        self.pet.expand()
        self.assertEqual(self.pet.input.toPlainText(), "保留中文草稿")

    def test_wheel_and_click_only_apply_to_character_and_busy_click_is_ignored(
        self,
    ) -> None:
        """角色滚轮与单击生效，透明边缘和忙碌期间不会触发。"""
        renderer = self.pet.renderer
        center = renderer.hit_bounds.center()
        wheel = QWheelEvent(
            QPointF(center),
            QPointF(renderer.mapToGlobal(center)),
            QPoint(),
            QPoint(0, -120),
            Qt.NoButton,
            Qt.NoModifier,
            Qt.NoScrollPhase,
            False,
        )
        renderer.wheelEvent(wheel)
        self.assertLess(self.pet.zoom, 1.0)
        zoom = self.pet.zoom
        outside = QWheelEvent(
            QPointF(0, 0),
            QPointF(0, 0),
            QPoint(),
            QPoint(0, 120),
            Qt.NoButton,
            Qt.NoModifier,
            Qt.NoScrollPhase,
            False,
        )
        renderer.wheelEvent(outside)
        self.assertEqual(self.pet.zoom, zoom)
        QTest.mouseClick(renderer, Qt.LeftButton, pos=renderer.hit_bounds.center())
        self.assertTrue(renderer.interaction_requested)
        renderer.interaction_requested = False
        self.host.is_response_active.return_value = True
        QTest.mouseClick(renderer, Qt.LeftButton, pos=renderer.hit_bounds.center())
        self.assertFalse(renderer.interaction_requested)

    def test_notice_expires_without_overwriting_or_reviving_subtitle(self) -> None:
        """短通知与字幕互不覆盖，过期消息不会在收起面板后复活。"""
        self.pet._subtitle("角色回复")
        self.pet.show_status("请等待播放完成")
        self.pet.notice_timer.start(1)
        QTest.qWait(20)
        self.assertTrue(self.pet.notice.isHidden())
        self.assertEqual(self.pet.subtitle.text(), "角色回复")
        self.pet.expand()
        self.pet._subtitle("")
        self.pet.collapse()
        self.assertTrue(self.pet.subtitle.isHidden())
        self.assertTrue(self.pet.notice.isHidden())

    def test_subtitle_remains_visible_and_updates_below_expanded_input(self) -> None:
        """打开输入框后仍显示旧回复和新字幕，并与输入面板保持分离。"""
        self.pet._subtitle("已经显示的回复")
        self.pet.expand()
        self.assertFalse(self.pet.subtitle.isHidden())
        self.pet._subtitle("输入期间到达的新回复")
        self.assertFalse(self.pet.subtitle.isHidden())
        self.assertEqual(self.pet.subtitle.text(), "输入期间到达的新回复")
        self.assertLess(
            self.pet.panel.geometry().bottom(), self.pet.subtitle.geometry().top()
        )
        self.assertGreater(self.pet.panel.x(), self.pet.bounds.right() + self.pet.renderer.x())
        self.assertEqual(self.pet.panel.x(), self.pet.subtitle.x())
        self.assertEqual(self.pet.panel.width(), 360)
        self.assertEqual(self.pet.tools.width(), 84)
        self.pet.collapse()
        self.assertGreater(self.pet.subtitle.y(), self.pet.tools.geometry().bottom())
        self.assertLess(self.pet.subtitle.y(), self.pet.panel.geometry().bottom())

    def test_sidebar_releases_space_without_moving_character(self) -> None:
        """悬浮、输入和字幕逐步收起时回收窗口宽度，缩放后的角色位置保持不变。"""
        for zoom in (0.6, 1.0, 1.6):
            with self.subTest(zoom=zoom):
                self.pet.set_zoom(zoom)
                compact_size = self.pet.size()
                self.assertEqual(compact_size.width(), max(380, self.pet.renderer.width()))
                origin = self.pet.renderer.mapToGlobal(QPoint())
                render_size = self.pet.renderer.size()

                self.pet.enterEvent(QEvent(QEvent.Enter))
                tools_size = self.pet.size()
                self.assertFalse(self.pet.tools.isHidden())
                self.assertTrue(self.pet.rect().contains(self.pet.tools.geometry()))
                self.assertLess(tools_size.width(), self.pet.panel.geometry().right())

                self.pet.expand()
                self.pet.input.setPlainText("收起后保留草稿")
                self.pet._subtitle("仍然显示的回复")
                self.assertTrue(self.pet.rect().contains(self.pet.panel.geometry()))
                self.assertTrue(self.pet.rect().contains(self.pet.subtitle.geometry()))
                self.assertEqual(self.pet.renderer.mapToGlobal(QPoint()), origin)
                self.pet.collapse()
                self.assertFalse(self.pet.subtitle.isHidden())
                self.assertTrue(self.pet.rect().contains(self.pet.subtitle.geometry()))
                self.assertGreater(self.pet.width(), tools_size.width())

                self.pet._subtitle("")
                self.assertEqual(self.pet.size(), tools_size)
                self.pet.leaveEvent(QEvent(QEvent.Leave))
                self.assertEqual(self.pet.size(), compact_size)
                self.assertEqual(self.pet.renderer.mapToGlobal(QPoint()), origin)
                self.assertEqual(self.pet.renderer.size(), render_size)
                self.assertEqual(self.pet.input.toPlainText(), "收起后保留草稿")

    def test_hidden_host_preserves_space_for_notice_and_activity(self) -> None:
        """宿主隐藏时仍为通知和活动气泡保留恢复空间，清除后收回空白。"""
        self.assertTrue(self.pet.isHidden())
        compact_size = self.pet.size()
        self.host.is_response_active.return_value = True
        self.pet.update_tool_activity("search", "检索当前对话中的相关资料", True)
        self.assertFalse(self.pet.activity_bubble.isHidden())
        self.assertTrue(self.pet.rect().contains(self.pet.activity_bubble.geometry()))
        activity_size = self.pet.size()

        self.pet.show_status("操作通知")
        self.assertTrue(self.pet.rect().contains(self.pet.notice.geometry()))
        self.pet.clear_status()
        self.assertEqual(self.pet.size(), activity_size)
        self.host.is_response_active.return_value = False
        self.pet.refresh_state()
        self.assertEqual(self.pet.size(), compact_size)

    def test_alpha_hit_test_preserves_holes_and_retina_coordinates(self) -> None:
        """两倍像素图中的透明孔洞可穿透，缩放后仍按角色像素而非外接矩形命中。"""
        renderer = self.pet.renderer
        renderer.hit_image = QImage(760, 1000, QImage.Format_RGBA8888)
        renderer.hit_image.fill(Qt.transparent)
        for x in range(300, 320):
            for y in range(400, 420):
                renderer.hit_image.setPixelColor(x, y, QColor(255, 255, 255, 255))
        self.assertTrue(renderer.hit_test(QPoint(155, 205)))
        self.assertFalse(renderer.hit_test(QPoint(170, 205)))
        self.assertFalse(renderer.hit_test(QPoint(-1, 205)))
        self.pet.set_zoom(0.6)
        self.assertTrue(renderer.hit_test(QPoint(93, 123)))
        self.assertFalse(renderer.hit_test(QPoint(102, 123)))
        renderer.hit_image.fill(Qt.transparent)
        self.assertFalse(renderer.hit_test(QPoint(93, 123)))

    def test_input_region_excludes_gaps_hidden_controls_and_notices(self) -> None:
        """输入区域仅包含角色像素与可交互控件，提示气泡和侧栏空白可穿透。"""
        region = self.pet._input_region
        self.pet.renderer.hit_image = QImage(380, 500, QImage.Format_RGBA8888)
        self.pet.renderer.hit_image.fill(Qt.transparent)
        self.pet.hovered = True
        self.pet.refresh_state()
        self.assertTrue(region.contains(self.pet.tools.geometry().center()))
        self.assertFalse(region.contains(self.pet.tools.geometry().topLeft()))
        self.assertFalse(region.contains(QPoint(self.pet.tools.x() - 5, self.pet.tools.y() + 20)))
        self.pet.expand()
        self.assertFalse(region.contains(self.pet.tools.geometry().center()))
        self.assertTrue(region.contains(self.pet.panel.geometry().center()))
        self.pet._subtitle("可滚动字幕")
        self.pet.show_status("不可交互的通知")
        self.assertTrue(region.contains(self.pet.subtitle.geometry().center()))
        self.assertFalse(region.contains(self.pet.notice.geometry().center()))
        self.pet.collapse()
        self.pet._subtitle("")
        self.assertFalse(region.contains(self.pet.panel.geometry().center()))
        self.host.is_response_active.return_value = True
        self.pet.update_tool_activity("search", "搜索", True)
        self.assertFalse(region.contains(self.pet.activity_bubble.geometry().center()))

    def test_passthrough_retains_hover_bridge_and_mouse_gesture_owner(self) -> None:
        """穿过间隙保留入口但允许下层点击，任一应用按住鼠标时不改变接收方。"""
        focus = Mock(mouse_passthrough=True, nonactivating=False)
        focus.mouse_buttons_pressed.return_value = False
        self.pet._focus = focus
        region = self.pet._input_region
        origin = self.pet.mapToGlobal(QPoint())
        with patch.object(self.pet, "isVisible", return_value=True):
            with patch("desktop_pet.input_region.QCursor.pos", return_value=origin + self.pet.bounds.center()):
                region.refresh()
            self.assertTrue(self.pet.hovered)
            focus.set_mouse_passthrough.assert_called_with(False)
            gap = QPoint(self.pet.tools.x() - 5, self.pet.tools.y() + 20)
            with patch("desktop_pet.input_region.QCursor.pos", return_value=origin + gap):
                region.refresh()
                self.assertTrue(self.pet.hovered)
                focus.set_mouse_passthrough.assert_called_with(True)
                focus.set_mouse_passthrough.reset_mock()
                focus.mouse_buttons_pressed.return_value = True
                region.refresh()
                focus.set_mouse_passthrough.assert_not_called()
            focus.mouse_buttons_pressed.return_value = False
            with patch("desktop_pet.input_region.QCursor.pos", return_value=origin - QPoint(20, 20)):
                region.refresh()
            self.assertFalse(self.pet.hovered)
            self.assertTrue(self.pet.tools.isHidden())

    def test_committed_text_clears_both_views_before_reply(self) -> None:
        """真实提交回执在回复前同步清空主窗口和桌宠草稿。"""
        from qtUI import ChatGUI

        main_input = MessageInput(self.host._theme_palette)
        self.addCleanup(main_input.deleteLater)
        binding = DraftBinding(self.drafts, main_input, "test")
        self.pet.expand()
        self.pet.input.setPlainText("纯文本消息")
        self.assertEqual(main_input.toPlainText(), "纯文本消息")
        self.drafts.submitted("test", "text-turn")
        self.host.conversation_runtime = object()
        ChatGUI._handle_structured_response(self.host, {
            "type": "user_message_committed", "chat_id": "test",
            "turn_id": "text-turn", "draft_attachment_ids": [],
        })
        self.assertEqual(main_input.toPlainText(), "")
        self.assertEqual(self.pet.input.toPlainText(), "")
        self.assertFalse(self.pet.expanded)

    def test_long_subtitle_scrolls_and_bubble_follows_model_bounds(self) -> None:
        """长回复保留全文且可滚动，气泡跟随模型轮廓而非固定窗口边缘。"""
        # 显示真实文字视口以完成布局，隐藏 GL 控件以隔离模型与显卡。
        self.pet.renderer.hide()
        self.pet.show()
        text = "这是一段较长的回复，需要能够完整阅读。" * 100
        self.pet._subtitle(text)
        self.pet.subtitle.show()
        self.app.processEvents()
        self.assertEqual(self.pet.subtitle.toPlainText(), text)
        self.assertGreater(self.pet.subtitle.verticalScrollBar().maximum(), 0)
        for zoom in (0.6, 1.0, 1.6):
            self.pet.set_zoom(zoom)
            self.app.processEvents()
            self.assertLessEqual(self.pet.subtitle.height(), self.pet.bounds.height() // 3)
            self.assertGreater(self.pet.subtitle.verticalScrollBar().maximum(), 0)
            model_right = self.pet.bounds.right() + self.pet.renderer.x()
            self.assertGreater(self.pet.subtitle.x(), model_right)
            self.assertEqual(self.pet.subtitle.x(), self.pet.panel.x())
        self.pet.set_zoom(1.0)
        self.pet._subtitle("第一段\n第二段")
        self.assertEqual(
            self.pet.subtitle.document().defaultTextOption().alignment(), Qt.AlignHCenter
        )
        self.host.is_response_active.return_value = True
        self.pet.renderer.performance.thinking = True
        self.pet.bounds = QRect(30, 70, 150, 350)
        self.pet.refresh_state()
        self.assertGreater(self.pet.tools.y(), self.pet.activity_bubble.geometry().bottom())
        self.assertGreater(self.pet.tools.geometry().center().x(), self.pet.bounds.center().x())
        before = self.pet.activity_bubble.pos()
        tools_before = self.pet.tools.pos()
        self.pet.bounds.translate(25, 30)
        self.pet.layout_controls()
        self.assertEqual(self.pet.activity_bubble.pos() - before, QPoint(25, 30))
        self.assertEqual(self.pet.tools.pos() - tools_before, QPoint(25, 30))
        self.host.is_response_active.return_value = False
        self.pet.refresh_state()
        self.assertGreater(self.pet.tools.y(), self.pet.activity_bubble.geometry().bottom())

    def test_activity_bubble_tracks_thinking_tools_and_stop(self) -> None:
        """工具覆盖思考提示，重叠调用逐个结束，停止时隐藏并清理。"""
        self.host.is_response_active.return_value = True
        self.pet.renderer.performance.thinking = True
        self.pet.refresh_state()
        self.assertEqual(self.pet.activity_bubble.text(), "思考中")
        self.assertFalse(self.pet.activity_bubble.isHidden())
        self.pet.update_tool_activity("first", "搜索", True)
        self.pet.update_tool_activity("second", "天气", True)
        self.assertEqual(self.pet.activity_bubble.text(), "用一下天气...")
        self.pet.update_tool_activity("second", "天气", False)
        self.assertEqual(self.pet.activity_bubble.text(), "用一下搜索...")
        self.pet.update_tool_activity("first", "搜索", False)
        self.assertEqual(self.pet.activity_bubble.text(), "思考中")
        self.pet.renderer.performance.thinking = False
        self.pet.refresh_state()
        self.assertTrue(self.pet.activity_bubble.isHidden())
        self.pet.update_tool_activity("third", "搜索", True)
        self.host.is_response_active.return_value = False
        self.pet.refresh_state()
        self.assertTrue(self.pet.activity_bubble.isHidden())
        self.assertEqual(self.pet._running_tools, {})

    def test_enter_waits_for_submission_commit_before_collapsing(self) -> None:
        """回车发送后等待提交确认，清空共享草稿后才收起输入面板。"""
        self.pet.expand()
        self.pet.input.text_edit.setPlainText("待发送文本")
        QTest.keyClick(self.pet.input.text_edit, Qt.Key_Return)
        self.host.handle_user_input.assert_called_once_with(self.pet.input)
        self.assertTrue(self.pet.expanded)
        self.assertEqual(self.pet.input.toPlainText(), "待发送文本")
        self.drafts.submitted("test", "turn")
        self.host.is_response_active.return_value = True
        self.assertTrue(self.drafts.committed("turn"))
        self.assertEqual(self.pet.input.toPlainText(), "")
        self.assertFalse(self.pet.expanded)
        self.assertTrue(self.pet.panel.isHidden())

    def test_image_submission_collapses_only_after_all_sent_content_is_cleared(
        self,
    ) -> None:
        """纯图片和图文发送均在提交确认同步清除附件后收起面板。"""
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        image_path = Path(directory.name) / "draft.png"
        fixture = QImage(16, 16, QImage.Format_RGB32)
        fixture.fill(0xFF7788AA)
        self.assertTrue(fixture.save(str(image_path)))
        for text in ("", "图片说明"):
            with self.subTest(text=text):
                self.pet.expand()
                self.pet.input.text_edit.setPlainText(text)
                self.pet.input.add_managed_draft(
                    dict(
                        draft_attachment_id="image",
                        staging_path=str(image_path),
                        mime_type="image/png",
                        original_name="draft.png",
                        upload_state="ready",
                    )
                )
                self.pet.send_button.click()
                self.assertTrue(self.pet.expanded)
                self.drafts.submitted("test", "turn")
                self.assertTrue(self.drafts.committed("turn"))
                self.assertEqual(self.pet.input.toPlainText(), "")
                self.assertEqual(self.pet.input.pending_image_source_paths(), [])
                self.assertFalse(self.pet.expanded)

    def test_synchronous_send_clear_collapses_input(self) -> None:
        """同步发送路径清空输入后也收起面板，不必等待异步回执。"""
        self.pet.expand()
        self.pet.input.text_edit.setPlainText("同步发送")

        def clear_sent_draft(view: MessageInput) -> None:
            """模拟同步发送成功后的草稿清理。"""
            view.clear_after_send()

        self.host.handle_user_input.side_effect = clear_sent_draft
        self.pet.send()
        self.assertFalse(self.pet.expanded)
        self.assertEqual(self.pet.input.toPlainText(), "")

    def test_failed_send_keeps_draft_error_and_input_open(self) -> None:
        """发送校验失败时保留输入面板、草稿和可处理的错误。"""
        self.pet.expand()
        self.pet.input.text_edit.setPlainText("不能提交的草稿")

        def reject_draft(view: MessageInput) -> None:
            """模拟发送校验失败。"""
            view.show_error("图片正在上传，请稍候。")

        self.host.handle_user_input.side_effect = reject_draft
        self.pet.send()
        self.assertTrue(self.pet.expanded)
        self.assertEqual(self.pet.input.toPlainText(), "不能提交的草稿")
        self.assertFalse(self.pet.input.error_bar.isHidden())

    def test_empty_send_and_manual_clear_do_not_collapse_input(self) -> None:
        """空输入发送和手动清空草稿均不作为发送成功处理。"""
        self.pet.expand()
        self.pet.send()
        self.assertTrue(self.pet.expanded)
        self.pet.input.text_edit.setPlainText("手动清空")
        self.pet.input.text_edit.clear()
        self.assertTrue(self.pet.expanded)

    def test_submission_commit_preserves_new_draft_and_ignores_other_chat(
        self,
    ) -> None:
        """提交确认不收起已有新草稿，也不影响其他对话的输入面板。"""
        self.pet.expand()
        self.pet.input.text_edit.setPlainText("上一条")
        self.pet.send()
        self.drafts.submitted("test", "turn")
        self.pet.input.text_edit.setPlainText("下一条草稿")
        self.assertTrue(self.drafts.committed("turn"))
        self.assertTrue(self.pet.expanded)
        self.assertEqual(self.pet.input.toPlainText(), "下一条草稿")
        self.pet.input.text_edit.clear()
        self.drafts.set("other", "其他对话", [])
        self.drafts.submitted("other", "other-turn")
        self.assertTrue(self.drafts.committed("other-turn"))
        self.assertTrue(self.pet.expanded)

    def test_stop_reply_keeps_input_open(self) -> None:
        """点击停止回复不按发送成功处理，保留输入面板和新草稿。"""
        self.pet.expand()
        self.pet.input.text_edit.setPlainText("下一条草稿")
        self.host.is_response_active.return_value = True
        self.pet.send()
        self.host.cancel_active_turn.assert_called_once()
        self.host.handle_user_input.assert_not_called()
        self.assertTrue(self.pet.expanded)
        self.assertEqual(self.pet.input.toPlainText(), "下一条草稿")

    def test_recognition_does_not_reactivate_inactive_mac_tool_window(self) -> None:
        """macOS 工具窗口保留活动标志时，识别完成也不能抢回应用焦点。"""
        with (
            patch.object(self.pet, "isActiveWindow", return_value=True),
            patch.object(self.pet, "isVisible", return_value=True),
            patch.object(self.pet, "expand") as expand,
            patch(
                "desktop_pet.window.QApplication.applicationState",
                return_value=Qt.ApplicationInactive,
            ),
        ):
            self.pet.recognized("test")
            expand.assert_not_called()

    def test_compact_panel_keeps_buttons_inside_with_long_error(self) -> None:
        """小桌宠显示长文本和错误时保留可见发送按钮与草稿。"""
        self.pet.set_zoom(0.6)
        self.pet.expand()
        self.pet.refresh_state()
        self.assertLess(self.pet.panel.height(), 130)
        self.pet.input.text_edit.setPlainText("长文本\n" * 20)
        self.pet.show_input_error("错误详情\n" * 40)
        self.pet._subtitle("输入期间继续显示的回复")
        QTest.qWait(20)
        self.pet.refresh_state()
        self.pet.panel.layout().activate()
        bottom = self.pet.send_button.mapTo(
            self.pet.panel, QPoint(0, self.pet.send_button.height())
        ).y()
        self.assertLessEqual(bottom, self.pet.panel.height())
        self.assertLessEqual(self.pet.panel.geometry().bottom(), self.pet.height())
        self.assertLess(
            self.pet.panel.geometry().bottom(), self.pet.subtitle.geometry().top()
        )
        self.assertGreater(self.pet.input_scroll.verticalScrollBar().maximum(), 0)
        self.assertEqual(self.drafts.get("test").text, "长文本\n" * 20)

    def test_menu_separates_open_and_switch_and_disables_switch_when_busy(self) -> None:
        """右键提供两个不同入口，并保护忙碌时的形态切换。"""
        opened, switched = Mock(), Mock()
        self.pet.openChat.connect(opened)
        self.pet.switchToWindow.connect(switched)
        menu = self.pet.create_context_menu()
        actions = {action.text(): action for action in menu.actions()}
        actions["打开聊天窗口"].trigger()
        opened.assert_called_once()
        switched.assert_not_called()
        actions["切换回桌面端形态"].trigger()
        switched.assert_called_once()
        menu.deleteLater()
        self.host.is_response_active.return_value = True
        menu = self.pet.create_context_menu()
        self.assertFalse(
            next(
                action for action in menu.actions() if action.text() == "切换回桌面端形态"
            ).isEnabled()
        )
        menu.deleteLater()

    def test_qt_settings_stay_in_qt_and_only_hidden_runtime_errors_reach_pet(
        self,
    ) -> None:
        """设置通知不再镜像到桌宠，必要错误只在主窗口隐藏时转发。"""
        from qtUI import ChatGUI

        host = Mock()
        host.isVisible.return_value = False
        pet = host.desktop_controller.pet
        host.chat_display.viewport.return_value.width.return_value = 640
        host._status_notice.width.return_value = 200
        ChatGUI._set_message_box_text(host, "已更新世界书设置")
        pet.show_status.assert_not_called()
        ChatGUI._set_message_box_text(host, "语音合成失败", notify_pet=True)
        pet.show_status.assert_called_once_with("语音合成失败")
        pet.reset_mock()
        host.isVisible.return_value = True
        ChatGUI._set_message_box_text(host, "语音合成失败", notify_pet=True)
        host._status_notice.setText.assert_called_once_with("语音合成失败")
        host._status_notice.show.assert_called_once()
        pet.show_status.assert_not_called()

    def test_switch_back_reuses_controller_and_preserves_pet_if_normal_start_fails(
        self,
    ) -> None:
        """普通窗口启动失败时保留桌宠，成功后才释放原桌宠。"""
        controller = Mock()
        controller.exiting = False
        controller.can_switch_mode.return_value = True
        controller.router.latest_model = None
        controller.pet_mode = True
        original_pet = controller.pet
        controller.router.start_normal.side_effect = RuntimeError("无法启动")
        with patch("desktop_pet.controller.QMessageBox.warning"):
            DesktopController.toggle_mode(controller)
        self.assertIs(controller.pet, original_pet)
        self.assertTrue(controller.pet_mode)
        original_pet.shutdown.assert_not_called()
        controller.router.start_normal.side_effect = None
        DesktopController.toggle_mode(controller)
        original_pet.shutdown.assert_called_once()
        self.assertIsNone(controller.pet)
        self.assertFalse(controller.pet_mode)
        controller.show_chat.assert_called_once()


class PerformanceInteractionTests(TestCase):
    """验证两个窗口共用的动作规则与桌宠字幕计时。"""

    def setUp(self) -> None:
        """使用可控时钟与模拟模型隔离声音设备和动作文件。"""
        self.player = SingleCharacterPerformance()
        self.model = Mock()
        self.audio = patch.object(self.player, "audio_busy", return_value=False)
        self.audio.start()
        self.addCleanup(self.audio.stop)

    def test_all_characters_use_idle_fallback_cooldown_and_busy_guards(self) -> None:
        """非祥子角色也会播放动作，并遵循回退、冷却与忙碌保护。"""
        self.assertFalse(self.player.if_sakiko)
        self.model.StartRandomMotion.side_effect = [False, True]
        with patch(
            "runtime.single_character_performance.time.monotonic", return_value=10.0
        ):
            self.assertTrue(self.player.play_interaction(self.model))
            self.assertFalse(self.player.play_interaction(self.model))
        self.assertEqual(
            [call.args[0] for call in self.model.StartRandomMotion.call_args_list],
            ["IDLE", "idle_motion"],
        )
        self.assertTrue(
            all(
                call.args[1] == 2
                for call in self.model.StartRandomMotion.call_args_list
            )
        )
        self.model.reset_mock()
        self.player.recording = True
        self.assertFalse(self.player.play_interaction(self.model))
        self.player.recording = False
        self.player.thinking = True
        self.assertFalse(self.player.play_interaction(self.model))
        self.player.thinking = False
        self.assertFalse(self.player.play_interaction(self.model, blocked=True))
        self.model.StartRandomMotion.assert_not_called()

    def test_text_only_subtitle_gets_reading_time_and_new_reply_resets_timer(
        self,
    ) -> None:
        """无音频长回复保留阅读时间，新回复和取消均清理旧计时。"""
        self.player.subtitle_hide_delay = 6.0
        subtitle = Mock()
        self.player.on_subtitle = subtitle
        self.model.StartRandomMotion.return_value = False
        text = "文" * 120
        segment = dict(
            type="play_segment",
            chat_id="a",
            turn_id="t",
            text=text,
            audio_path="NO_AUDIO",
            emotion="LABEL_0",
        )
        with patch(
            "runtime.single_character_performance.time.monotonic", return_value=10.0
        ):
            self.player.command(segment, self.model)
            self.player.update_playback(self.model)
        self.assertIsNone(self.player.subtitle_deadline)
        self.assertEqual(self.player.text_segment_deadline, 18.0)
        self.assertTrue(self.player.busy)
        with patch(
            "runtime.single_character_performance.time.monotonic", return_value=17.0
        ):
            self.player.update_playback(self.model)
        subtitle.assert_called_once_with(text)
        with patch(
            "runtime.single_character_performance.time.monotonic", return_value=19.0
        ):
            self.player.update_playback(self.model)
        self.assertEqual(subtitle.call_args.args, ("",))
        self.assertFalse(self.player.busy)
        self.player.command(segment, self.model)
        with patch(
            "runtime.single_character_performance.time.monotonic", return_value=40.0
        ):
            self.player.update_playback(self.model)
        self.player.command(
            dict(type="thinking", chat_id="a", turn_id="next"), self.model
        )
        self.assertIsNone(self.player.subtitle_deadline)

    def test_voiced_subtitle_timer_starts_only_after_playback(self) -> None:
        """真实音频仍在播放时不计时，结束后再保留六秒。"""
        self.player.subtitle_hide_delay = 6.0
        self.model.StartRandomMotion.return_value = False
        segment = dict(
            type="play_segment",
            chat_id="a",
            turn_id="t",
            text="回复",
            audio_path="voice.wav",
            emotion="LABEL_0",
        )
        with (
            patch.object(self.player, "onStartCallback_emotion_version"),
            patch.object(self.player, "audio_busy", return_value=True),
            patch.object(self.player.wavHandler, "Update", return_value=False),
        ):
            self.player.command(segment, self.model)
            self.player.update_playback(self.model)
            self.assertIsNone(self.player.subtitle_deadline)
        with patch(
            "runtime.single_character_performance.time.monotonic", return_value=100.0
        ):
            self.player.update_playback(self.model)
        self.assertEqual(self.player.subtitle_deadline, 106.0)
