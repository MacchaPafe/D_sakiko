"""桌宠输入视图：角色右侧按层排列的交互入口、共享草稿与回复字幕。"""

from __future__ import annotations

from pathlib import Path
import sys
from typing import TYPE_CHECKING
from PyQt5 import sip
from PyQt5.QtCore import (
    QByteArray,
    Qt,
    QEvent,
    QTimer,
    QPoint,
    QRect,
    QSize,
    QObject,
    pyqtSignal,
)
from PyQt5.QtGui import QColor, QContextMenuEvent, QHideEvent, QIcon, QPainter, QShowEvent
from PyQt5.QtWidgets import (
    QWidget,
    QFrame,
    QHBoxLayout,
    QVBoxLayout,
    QPushButton,
    QLabel,
    QMenu,
    QApplication,
    QGraphicsDropShadowEffect,
    QScrollArea,
    QTextBrowser,
)
from ui_qt.components.message_input import MessageInput
from ui_qt.theme import ThemePalette, build_menu_theme_stylesheet
from runtime.drafts import DraftBinding
from desktop_pet.renderer import PetRenderer
from desktop_pet.focus import create_pet_focus
from desktop_pet.input_region import PetInputRegion

if TYPE_CHECKING:
    from multiprocessing.queues import Queue as ProcessQueue
    from multiprocessing.sharedctypes import Synchronized
    from queue import Queue
    from qtUI import ChatGUI


class SubtitleBubble(QTextBrowser):
    """可滚动的纯文本字幕，短回复自适应高度，长回复可完整阅读。"""

    def text(self) -> str:
        """保持字幕读取接口与原标签一致。"""
        return self.toPlainText()

    def setText(self, text: str) -> None:
        """按纯文本显示字幕，并从新回复的开头开始阅读。"""
        self.setPlainText(text)
        self.verticalScrollBar().setValue(0)


class PetWindow(QWidget):
    openChat = pyqtSignal()
    switchToWindow = pyqtSignal()
    quitRequested = pyqtSignal()

    def __init__(
        self,
        host: ChatGUI,
        commands: Queue[dict[str, object]],
        playback_events: ProcessQueue,
        motion_complete: Synchronized,
    ) -> None:
        super().__init__()
        self.host = host
        self.setWindowFlags(
            Qt.FramelessWindowHint
            | Qt.Tool
            | Qt.WindowStaysOnTopHint
            | Qt.NoDropShadowWindowHint
        )
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_MacAlwaysShowToolWindow)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setWindowTitle("桌宠")
        dpi_scale = self._model_dpi_scale()
        self.base_render_size = QSize(round(380 * dpi_scale), round(500 * dpi_scale))
        self.resize(self.base_render_size.width(), self.base_render_size.height() + 110)
        self._focus = create_pet_focus(self)
        self._input_region: PetInputRegion | None = None
        self.renderer = PetRenderer(commands, playback_events, motion_complete, self)
        self.renderer.setGeometry(QRect(QPoint(), self.base_render_size))
        self.renderer.clicked.connect(self.play_interaction)
        self.renderer.zoomRequested.connect(self.zoom_by)
        self.renderer.modelReady.connect(self._model_ready)
        self.renderer.failed.connect(self._model_failed)
        self.renderer.subtitleChanged.connect(self._subtitle)
        self.hovered = False
        self.expanded = False
        self._expanding_input = False
        self.popup_open = False
        self.anchor = round(440 * dpi_scale)
        self.bounds = self.renderer.rect()
        self.zoom = 1.0
        self.base_bounds = QRect(self.bounds)
        self.fallback = QPushButton("", self)
        self.fallback.setGeometry(65, 140, 250, 100)
        self.fallback.clicked.connect(self.openChat)
        self.fallback.hide()
        self.subtitle = SubtitleBubble(self)
        self.subtitle.setFrameShape(QFrame.NoFrame)
        self.subtitle.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.subtitle.setFocusPolicy(Qt.NoFocus)
        subtitle_option = self.subtitle.document().defaultTextOption()
        subtitle_option.setAlignment(Qt.AlignHCenter)
        self.subtitle.document().setDefaultTextOption(subtitle_option)
        self.subtitle.setStyleSheet(
            "background:rgba(30,35,45,210);color:white;border-radius:8px;padding:7px;"
        )
        self.subtitle.hide()
        self.activity_bubble = QLabel("", self)
        self.activity_bubble.setObjectName("petActivity")
        self.activity_bubble.setTextFormat(Qt.PlainText)
        self.activity_bubble.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.activity_bubble.hide()
        self._running_tools = {}
        self.notice = QLabel("", self)
        self.notice.setObjectName("petNotice")
        self.notice.setWordWrap(True)
        self.notice.setAlignment(Qt.AlignCenter)
        self.notice.hide()
        self.notice_timer = QTimer(self)
        self.notice_timer.setSingleShot(True)
        self.notice_timer.timeout.connect(self.clear_status)
        self.tools = QFrame(self)
        self.tools.setObjectName("petTools")
        self.tools.setStyleSheet(
            "QFrame#petTools{background:rgba(35,40,50,230);border-radius:12px;}"
            "QPushButton{background:transparent;border:1px solid transparent;border-radius:9px;padding:0;}"
            "QPushButton:hover{background:rgba(255,255,255,28);}"
            "QPushButton:pressed{background:rgba(255,255,255,45);}"
            "QPushButton:focus{border-color:rgba(255,255,255,160);}"
        )
        row = QHBoxLayout(self.tools)
        row.setContentsMargins(4, 0, 4, 0)
        row.setSpacing(4)
        self.text_button = QPushButton("", self.tools)
        self.text_button.setToolTip("输入消息")
        self.text_button.setAccessibleName("输入消息")
        self.text_button.setIcon(self._tinted_icon("keyboard.svg", "white"))
        self.voice_button = QPushButton("", self.tools)
        self.voice_button.setToolTip("语音输入")
        for button in (self.text_button, self.voice_button):
            button.setFixedSize(36, 36)
            button.setIconSize(QSize(20, 20))
        row.addWidget(self.text_button)
        row.addWidget(self.voice_button)
        self.text_button.clicked.connect(self.expand)
        self.voice_button.clicked.connect(self.toggle_voice)
        self.tools.hide()
        self.panel = QFrame(self)
        self.panel.setObjectName("petComposer")
        shadow = QGraphicsDropShadowEffect(self.panel)
        shadow.setBlurRadius(16)
        shadow.setOffset(0, 3)
        shadow.setColor(QColor(20, 30, 45, 40))
        self.panel.setGraphicsEffect(shadow)
        panel_layout = QVBoxLayout(self.panel)
        panel_layout.setContentsMargins(12, 10, 12, 8)
        panel_layout.setSpacing(6)
        self.input = MessageInput(host._theme_palette, self.panel)
        self.input.set_compact_mode(True)
        self.input.set_managed_attachment_mode(True)
        self.input.setPlaceholderText("输入消息…")
        self.input.set_vision_support_checker(host._current_model_supports_vision)
        self.input.set_image_upload_override_handlers(
            host._current_litellm_model_name,
            host._current_model_can_force_image_upload,
            host._force_allow_current_model_image_upload,
        )
        self.input.set_vision_switch_available_checker(
            host._deepseek_vision_switch_available
        )
        self.input.imageAddRequested.connect(host._add_managed_draft_image)
        self.input.imageRemoveRequested.connect(host._remove_managed_draft_image)
        self.input.imageRetryRequested.connect(host._retry_managed_draft_image)
        self.input.visionSwitchRequested.connect(
            host._handle_deepseek_vision_switch_requested
        )
        self.input.sendRequested.connect(self.send)
        self.binding = DraftBinding(host.drafts, self.input, host.current_chat_id)
        host.drafts.submissionCommitted.connect(self._collapse_after_submission)
        self.input_scroll = QScrollArea(self.panel)
        self.input_scroll.setFrameShape(QFrame.NoFrame)
        self.input_scroll.setWidgetResizable(True)
        self.input_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.input_scroll.setStyleSheet(
            "QScrollArea{background:transparent;border:0;} QScrollArea > QWidget > QWidget{background:transparent;}"
        )
        self.input_scroll.setWidget(self.input)
        panel_layout.addWidget(self.input_scroll)
        buttons = QHBoxLayout()
        self.add_button = QPushButton("+")
        self.record_button = QPushButton("")
        self.record_button.setObjectName("petRecord")
        self.send_button = QPushButton("")
        self.send_button.setObjectName("petSend")
        self.add_button.setFixedSize(30, 30)
        self.add_button.setToolTip("添加图片")
        self.add_button.setAccessibleName("添加图片")
        for button in (self.record_button, self.send_button):
            button.setFixedSize(30, 30)
            button.setIconSize(QSize(18, 18))
        self.dismiss_error_button = QPushButton("×")
        self.dismiss_error_button.setFixedSize(30, 30)
        self.dismiss_error_button.setToolTip("关闭错误提示")
        self.dismiss_error_button.setAccessibleName("关闭错误提示")
        self.dismiss_error_button.clicked.connect(self.input.hide_error)
        self.dismiss_error_button.hide()
        buttons.addWidget(self.add_button)
        buttons.addWidget(self.record_button)
        buttons.addStretch()
        buttons.addWidget(self.dismiss_error_button)
        buttons.addWidget(self.send_button)
        panel_layout.addLayout(buttons)
        self.add_button.clicked.connect(self.add_images)
        self.record_button.clicked.connect(self.toggle_voice)
        self.send_button.clicked.connect(self.send)
        self.panel.hide()
        if self._focus.passive_mouse:
            for button in (
                self.text_button,
                self.voice_button,
                self.record_button,
                self.send_button,
                self.add_button,
                self.dismiss_error_button,
            ):
                button.setFocusPolicy(Qt.NoFocus)
        self.host.voice_input.stateChanged.connect(self.refresh_state)
        self.host.voice_input.recognized.connect(self.recognized)
        self.host.voice_input.error.connect(self.show_input_error)
        self.host.themePaletteChanged.connect(self.set_theme_palette)
        self.set_theme_palette(host._theme_palette)
        QApplication.instance().focusChanged.connect(self.focus_changed)
        QApplication.instance().installEventFilter(self)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh_state)
        self.timer.start(100)
        self.set_zoom(1.0)
        area = QApplication.primaryScreen().availableGeometry()
        self.move(area.right() - self.width() - 36, area.bottom() - self.height() - 24)
        self._input_region = PetInputRegion(self)

    def showEvent(self, event: QShowEvent) -> None:
        """恢复显示时刷新原生悬浮追踪，不激活应用或修正拖动位置。"""
        super().showEvent(event)
        self._focus.refresh_native()
        if self._input_region is not None:
            self._input_region.start()

    def hideEvent(self, event: QHideEvent) -> None:
        """隐藏桌宠时停止鼠标区域轮询，恢复时再重新命中。"""
        if self._input_region is not None:
            self._input_region.stop()
        super().hideEvent(event)

    def nativeEvent(
        self, event_type: QByteArray, message: sip.voidptr
    ) -> tuple[bool, int]:
        """将平台焦点消息交给对应适配，不影响其他原生事件。"""
        focus = getattr(self, "_focus", None)
        if focus is not None:
            handled, result = focus.native_event(event_type, message)
            if handled:
                return True, result
        return super().nativeEvent(event_type, message)

    @staticmethod
    def _tinted_icon(filename: str, color: str) -> QIcon:
        """复用图标资源并按主题着色，保留高分屏所需的像素密度。"""
        path = Path(__file__).resolve().parent.parent / "icons" / filename
        pixmap = QIcon(str(path)).pixmap(QSize(48, 48))
        if pixmap.isNull():
            return QIcon()
        painter = QPainter(pixmap)
        painter.setCompositionMode(QPainter.CompositionMode_SourceIn)
        painter.fillRect(pixmap.rect(), QColor(color))
        painter.end()
        pixmap.setDevicePixelRatio(2.0)
        return QIcon(pixmap)

    def set_theme_palette(self, palette: ThemePalette) -> None:
        """统一卡片、按钮和提示配色，仅强调发送这一主要操作。"""
        self.input.set_theme_palette(palette)
        self.panel.setStyleSheet(f"""
            QFrame#petComposer {{ background: {palette.surface}; border: 1px solid {palette.border_subtle}; border-radius: 16px; }}
            QFrame#petComposer QPushButton {{ color: {palette.text_secondary}; background: transparent; border: 1px solid transparent; border-radius: 9px; padding: 3px 6px; font-size: 13px; }}
            QFrame#petComposer QPushButton:hover {{ background: {palette.surface_selected}; color: {palette.text_primary}; }}
            QFrame#petComposer QPushButton:focus {{ border-color: {palette.focus_ring}; }}
            QFrame#petComposer QPushButton:disabled {{ color: {palette.text_secondary}; background: {palette.surface_tint}; }}
            QFrame#petComposer QPushButton#petSend {{ background: {palette.accent}; color: {palette.on_accent}; padding: 0; }}
            QFrame#petComposer QPushButton#petRecord {{ padding: 0; }}
            QFrame#petComposer QPushButton#petSend:hover {{ background: {palette.accent_hover}; }}
            QFrame#petComposer QPushButton#petSend:pressed {{ background: {palette.accent_pressed}; }}
            QFrame#petComposer QPushButton#petSend:disabled {{ background: {palette.surface_selected}; color: {palette.text_secondary}; }}
        """)
        self.notice.setStyleSheet(
            f"QLabel#petNotice {{ background: {palette.surface_tint}; color: {palette.text_primary}; border: 1px solid {palette.border_subtle}; border-radius: 10px; padding: 8px; }}"
        )
        self.activity_bubble.setStyleSheet(
            f"QLabel#petActivity {{ background: {palette.surface_tint}; color: {palette.text_primary}; "
            f"border: 1px solid {palette.border_subtle}; border-radius: 12px; border-bottom-left-radius: 0px; padding: 8px 12px; }}"
        )
        self._send_icons = {
            False: self._tinted_icon("send.svg", palette.on_accent),
            True: self._tinted_icon("stop.svg", palette.on_accent),
        }
        # 只在主题变化时生成图标，状态轮询直接复用缓存。
        self._voice_icons = {
            filename: (
                self._tinted_icon(filename, "white"),
                self._tinted_icon(filename, palette.text_accent),
            )
            for filename in ("microphone.png", "stop.svg", "refresh.svg")
        }
        self.refresh_state()

    def layout_controls(self) -> None:
        """右侧依次堆叠入口、输入、字幕和通知，沿用原有组件尺寸规则。"""
        model_column_width = max(380, self.renderer.width())
        canvas_height = self.renderer.height() + 110
        panel_width = min(360, model_column_width - 20)
        self.panel.setFixedWidth(panel_width)
        self.panel.layout().activate()
        self.input.refresh_height()
        # 预留滚动条宽度测量换行；超长回复在有限区域内滚动查看。
        document = self.subtitle.document().clone()
        document.setTextWidth(max(40, panel_width - 38))
        subtitle_height = min(
            max(48, round(document.size().height()) + 24),
            max(1, self.bounds.height() // 3),
        )
        document.deleteLater()
        subtitle_space = subtitle_height + 10 if self.subtitle.text() else 0
        panel_height_limit = min(360, canvas_height - 16 - subtitle_space)
        # 极长错误或附件仍可滚动查看，操作按钮始终留在卡片内。
        self.input_scroll.setFixedHeight(
            min(self.input.height(), max(48, panel_height_limit - 60))
        )
        panel_height = max(96, self.panel.layout().sizeHint().height())
        self._layout_activity_bubble()
        x = self.tools.x()
        y = self.tools.geometry().bottom() + 10
        self.panel.setGeometry(x, y, panel_width, panel_height)
        if self.expanded:
            y = self.panel.geometry().bottom() + 10
        self.subtitle.setGeometry(x, y, panel_width, subtitle_height)
        if self.subtitle.text():
            y = self.subtitle.geometry().bottom() + 10
        notice_height = max(40, self.notice.heightForWidth(panel_width))
        self.notice.setGeometry(x, y, panel_width, notice_height)
        # 只为当前展开的控件扩展宿主，隐藏侧栏不占据透明窗口区域。
        width, height = model_column_width, canvas_height
        for control in (
            self.tools, self.panel, self.subtitle, self.notice, self.activity_bubble
        ):
            # 宿主隐藏时仍保留控件的显示意图，恢复桌宠后无需重新展开。
            if not control.isHidden():
                geometry = control.geometry()
                width = max(width, geometry.x() + geometry.width() + 8)
                height = max(height, geometry.y() + geometry.height() + 8)
        self.resize(width, height)
        self.tools.raise_()
        self.panel.raise_()
        self.subtitle.raise_()
        self.notice.raise_()
        if self._input_region is not None:
            self._input_region.refresh()

    def _layout_activity_bubble(self) -> None:
        """气泡与入口对齐模型右侧，为下方输入和字幕提供统一锚点。"""
        self.activity_bubble.adjustSize()
        width = min(self.activity_bubble.width(), max(380, self.renderer.width()) - 16)
        height = max(self.activity_bubble.height(), self.activity_bubble.fontMetrics().height() + 18)
        self.activity_bubble.resize(width, height)
        # bounds 是模型可见轮廓的渲染器局部坐标，不能直接贴窗口右上角。
        model_bounds = self.bounds.translated(self.renderer.pos())
        x = model_bounds.right() + 12
        y = max(8, model_bounds.top() - self.activity_bubble.height() // 2)
        self.activity_bubble.move(x, y)
        self.tools.setGeometry(
            x,
            self.activity_bubble.geometry().bottom() + 9,
            84,
            44,
        )
        self.tools.raise_()
        self.activity_bubble.raise_()

    def update_tool_activity(self, tool_id: str, name: str, running: bool) -> None:
        """记录正在执行的工具，支持多个调用重叠并在完成后恢复思考提示。"""
        if running:
            self._running_tools[tool_id] = name
        else:
            self._running_tools.pop(tool_id, None)
        self.refresh_state()

    def _refresh_activity_bubble(self, busy: bool) -> None:
        """按工具调用、思考、空闲的优先级更新气泡，停止后清除旧状态。"""
        if not busy:
            self._running_tools.clear()
        text = ""
        if busy and self._running_tools:
            text = f"用一下{list(self._running_tools.values())[-1]}..."
        elif busy and self.renderer.performance.thinking:
            text = "思考中"
        self.activity_bubble.setText(text)
        self.activity_bubble.setVisible(bool(text))

    def play_interaction(self) -> None:
        """单击收起输入卡片并保留草稿，空闲时继续播放角色动作。"""
        if self.expanded:
            self.collapse()
        else:
            self.refresh_state()
        self.renderer.request_interaction()

    def zoom_by(self, factor: float) -> None:
        """以角色下边缘中心为锚点调整桌宠大小。"""
        self.set_zoom(self.zoom * factor)

    def _model_dpi_scale(self) -> float:
        """只补偿 Windows 未被 Qt 吸收的 DPI 缩放，不再次乘设备像素比。"""
        if sys.platform != "win32":
            return 1.0
        return max(1.0, self.screen().logicalDotsPerInch() / 96.0)

    def reset_zoom(self) -> None:
        """恢复本次运行的默认桌宠大小。"""
        self.set_zoom(1.0)

    def set_zoom(self, requested: float) -> None:
        """同步调整渲染视口和稳定轮廓，避免放大模型后被固定视口裁切。"""
        area = self.screen().availableGeometry()
        base_width, base_height = self.base_render_size.width(), self.base_render_size.height()
        maximum = min(1.6, area.width() / base_width, (area.height() - 110) / base_height)
        zoom = max(min(0.6, maximum), min(maximum, requested))
        foot = self.renderer.mapToGlobal(QPoint(self.renderer.width() // 2, self.anchor))
        self.zoom = zoom
        render_width, render_height = round(base_width * zoom), round(base_height * zoom)
        model_column_width = min(area.width(), max(380, render_width))
        self.renderer.setGeometry(
            (model_column_width - render_width) // 2, 0, render_width, render_height
        )
        self.bounds = QRect(
            round(self.base_bounds.x() * zoom),
            round(self.base_bounds.y() * zoom),
            round(self.base_bounds.width() * zoom),
            round(self.base_bounds.height() * zoom),
        )
        self.renderer.hit_bounds = QRect(self.bounds)
        self.anchor = self.bounds.bottom()
        self.fallback.setGeometry(
            (model_column_width - 250) // 2, max(20, render_height // 3), 250, 100
        )
        self.layout_controls()
        self.move(foot - QPoint(self.renderer.x() + render_width // 2, self.anchor))
        self.renderer.update()

    def _model_failed(self, message: str) -> None:
        self.fallback.setText(message + "\n点击打开聊天")
        self.fallback.show()
        self.fallback.raise_()

    def _model_ready(self) -> None:
        from live2d_support.runtime_adapter import NullLive2DModel

        if not isinstance(self.renderer.model, NullLive2DModel):
            self.fallback.hide()
        self.bounds = self.renderer.fit_and_bounds()
        self.base_bounds = QRect(
            round(self.bounds.x() / self.zoom),
            round(self.bounds.y() / self.zoom),
            round(self.bounds.width() / self.zoom),
            round(self.bounds.height() / self.zoom),
        )
        self.renderer.hit_bounds = QRect(self.bounds)
        self.anchor = self.bounds.bottom()
        self.layout_controls()

    def _subtitle(self, text: str) -> None:
        """更新回复字幕，不与操作通知共享文字或计时器。"""
        self.subtitle.setText(text)
        self.subtitle.setVisible(bool(text))
        self.layout_controls()

    def show_status(self, text: str) -> None:
        """显示独立的短时操作通知，不覆盖回复字幕。"""
        self.notice.setText(text)
        self.notice.setVisible(bool(text))
        self.notice_timer.start(4500)
        self.layout_controls()

    def clear_status(self) -> None:
        """收起操作通知并清除旧文本。"""
        self.notice_timer.stop()
        self.notice.clear()
        self.notice.hide()
        self.layout_controls()

    def show_input_error(self, message: str) -> None:
        """保留可处理的输入错误，面板收起时另给出短时提示。"""
        self.input.show_error(message)
        if not self.expanded and not self.host.isVisible():
            self.show_status(message)
        self.layout_controls()

    def expand(self) -> None:
        """展开输入卡片，仅在用户主动输入时获取焦点。"""
        # 显示控件和获取原生焦点会同步触发 Qt 信号；完成交接前不能
        # 将尚未拿到的键盘焦点当成失焦，否则首次展开会被重入的收起打断。
        self._expanding_input = True
        try:
            self.expanded = True
            self.tools.hide()
            self.panel.show()
            self.panel.raise_()
            self._focus.request_input()
            self.input.setFocus(Qt.MouseFocusReason)
            self.layout_controls()
        finally:
            self._expanding_input = False

    def collapse(self) -> None:
        """收起输入卡片并释放非激活面板的键盘焦点，保留草稿。"""
        self.expanded = False
        self.panel.hide()
        self.subtitle.setVisible(bool(self.subtitle.text()))
        # 先确定收起后的窗口尺寸，再让原生焦点适配器恢复显示该窗口。
        self.refresh_state()
        self._focus.release_input()

    def focus_changed(self, old: QWidget | None, new: QWidget | None) -> None:
        """普通窗口按 Qt 焦点收起，非激活面板统一由原生焦点检查决定。"""
        if not self.expanded or self._expanding_input or self._focus.nonactivating:
            # Cocoa 的 key window 与 Qt 控件焦点在交接中可能暂时不一致。
            # 非激活面板由 refresh_state 检查真实失焦，不在此释放其键盘。
            return
        if new is not None and new.window() is not self and not self.popup_open:
            if (
                QApplication.activeModalWidget() is None
                and QApplication.activePopupWidget() is None
            ):
                self.collapse()

    def enterEvent(self, event: QEvent) -> None:
        if not self._focus.mouse_passthrough:
            self.hovered = True
            self.refresh_state()
        super().enterEvent(event)

    def leaveEvent(self, event: QEvent) -> None:
        if not self._focus.mouse_passthrough:
            self.hovered = False
            self.refresh_state()
        super().leaveEvent(event)

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:
        if not self._focus.mouse_passthrough and obj is self.renderer and event.type() == QEvent.MouseMove:
            # 跨过模型与侧栏之间的透明间隙时，入口不能先消失。
            hover_bounds = self.bounds.united(self.tools.geometry().translated(-self.renderer.pos()))
            self.hovered = hover_bounds.contains(event.pos())
            self.refresh_state()
        if (
            event.type() == QEvent.ApplicationDeactivate
            and not self._focus.nonactivating
            and not self.popup_open
        ):
            self.collapse()
        return False

    def refresh_state(self, *args: object) -> None:
        """刷新回复、录音和输入错误状态，保持面板布局稳定。"""
        if (
            self._focus.nonactivating
            and self.expanded
            and not self._expanding_input
            and not self.popup_open
            and QApplication.activePopupWidget() is None
            and QApplication.activeModalWidget() is None
            and not self._focus.has_input_focus()
        ):
            self.collapse()
            return
        voice = self.host.voice_input.state
        recording = voice == "recording"
        busy = self.host.is_response_active()
        self._refresh_activity_bubble(busy)
        self.renderer.interaction_blocked = busy or voice in {
            "recording",
            "transcribing",
            "preparing",
        }
        self.send_button.setIcon(self._send_icons[busy])
        send_label = "停止回复" if busy else "发送"
        self.send_button.setToolTip(send_label)
        self.send_button.setAccessibleName(send_label)
        self.send_button.setEnabled(
            busy or not bool(self.input.draft_upload_block_reason())
        )
        self.add_button.setEnabled(
            not busy and (self.host._current_model_supports_vision()
                          or self.host._current_model_can_force_image_upload())
        )
        voice_label = (
            "结束录音"
            if recording
            else "识别中…"
            if voice == "transcribing"
            else "正在加载，点击取消录音"
            if voice == "preparing"
            else "正在加载语音模型…"
            if voice == "loading"
            else "重试语音"
            if voice == "unavailable"
            else "语音输入"
        )
        voice_icon = (
            "stop.svg"
            if recording or voice == "preparing"
            else "refresh.svg"
            if voice == "unavailable"
            else "microphone.png"
        )
        self.dismiss_error_button.setVisible(not self.input.error_bar.isHidden())
        for button, icon in zip(
            (self.voice_button, self.record_button), self._voice_icons[voice_icon]
        ):
            button.setIcon(icon)
            button.setToolTip(voice_label)
            button.setAccessibleName(voice_label)
            button.setEnabled(
                voice in {
                    "idle", "recording", "unavailable", "dormant", "unloading", "preparing"
                }
            )
        self.tools.setVisible(
            not self.expanded and (self.hovered or recording or voice == "preparing")
        )
        self.layout_controls()
        self.renderer.tick_hidden()

    def toggle_voice(self) -> None:
        if self.host.voice_input.state in {"idle", "unavailable", "dormant", "unloading"}:
            self.input.hide_error()
        self.host.voice_input.toggle(
            self.host.current_chat_id, self.input.text_edit.textCursor().position()
        )

    def recognized(self, chat_id: str) -> None:
        if (
            chat_id == self.host.current_chat_id
            and self._focus.has_input_focus()
            and self.isVisible()
        ):
            self.expand()

    def add_images(self) -> None:
        from PyQt5.QtWidgets import QFileDialog

        self.popup_open = True
        try:
            paths, _ = QFileDialog.getOpenFileNames(
                self, "选择图片", "", "图片 (*.png *.jpg *.jpeg *.webp *.gif *.bmp)"
            )
            if paths:
                self.input.handle_dropped_paths(paths)
        finally:
            self.popup_open = False

    def send(self) -> None:
        """发送成功清空草稿后收起面板，等待后台确认时保持展开。"""
        if self.host.is_response_active():
            self.host.cancel_active_turn()
        else:
            had_draft = bool(
                self.input.toPlainText() or self.input.pending_image_source_paths()
            )
            self.host.handle_user_input(self.input)
            if had_draft:
                self._collapse_after_submission(self.binding.chat_id)
        self.refresh_state()

    def _collapse_after_submission(self, chat_id: str) -> None:
        """当前对话发送确认后仅收起空草稿，保留等待期间新增的内容。"""
        if (
            chat_id == self.binding.chat_id
            and self.expanded
            and not self.input.toPlainText()
            and not self.input.pending_image_source_paths()
        ):
            self.collapse()

    def create_context_menu(self) -> QMenu:
        """创建明确区分临时打开窗口与退出桌宠形态的菜单。"""
        menu = QMenu(self)
        menu.setStyleSheet(build_menu_theme_stylesheet(self.host._theme_palette))
        menu.setToolTipsVisible(True)
        menu.addAction("打开聊天窗口", self.openChat.emit)
        switch = menu.addAction("切换回桌面端形态", self.switchToWindow.emit)
        controller = getattr(self.host, "desktop_controller", None)
        allowed = (
            controller.can_switch_mode()
            if controller is not None
            else not self.host.is_response_active()
        )
        switch.setEnabled(allowed)
        if not allowed:
            switch.setToolTip("请等待当前回复、播放或录音完成后切换")
        menu.addAction("恢复默认大小", self.reset_zoom)
        menu.addSeparator()
        menu.addAction("隐藏桌宠", self.hide)
        menu.addAction("退出程序", self.quitRequested.emit)
        return menu

    def contextMenuEvent(self, event: QContextMenuEvent) -> None:
        """通过右键菜单打开窗口，并在菜单关闭后释放资源。"""
        menu = self.create_context_menu()
        self.popup_open = True
        try:
            menu.exec_(event.globalPos())
        finally:
            self.popup_open = False
            menu.deleteLater()

    def shutdown(self) -> None:
        if self._input_region is not None:
            self._input_region.stop()
        self.timer.stop()
        self.notice_timer.stop()
        QApplication.instance().removeEventFilter(self)
        try:
            QApplication.instance().focusChanged.disconnect(self.focus_changed)
        except (TypeError, RuntimeError):
            pass
        self.renderer.shutdown()
        self.close()
        self.deleteLater()
