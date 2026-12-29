"""小剧场分段选择器共用的滑动选中背景。"""
from PyQt5.QtCore import QEasingCurve, QPropertyAnimation, Qt
from PyQt5.QtWidgets import QButtonGroup, QFrame, QHBoxLayout, QSizePolicy, QToolButton


class SceneModeBar(QFrame):
    """为小剧场分段按钮绘制滑动的选中背景。"""

    def __init__(self, group):
        super().__init__()
        self.group = group
        # 宽度随各段内容，避免相邻控件显隐时分段条被拉宽。
        self.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(3, 3, 3, 3)
        layout.setSpacing(2)
        self.highlight = QFrame(self)
        self.highlight.setObjectName("multiCharSceneSelection")
        self.highlight.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.highlight.hide()
        self.animation = QPropertyAnimation(self.highlight, b"geometry", self)
        self.animation.setDuration(200)
        self.animation.setEasingCurve(QEasingCurve.OutCubic)
        group.buttonToggled.connect(lambda button, checked: self.update_selection() if checked else None)

    def update_selection(self, animated=True):
        button = self.group.checkedButton()
        if button is None:
            return
        target = button.geometry()
        if animated and self.animation.endValue() == target:
            return
        self.animation.stop()
        start = self.highlight.geometry()
        if animated and self.highlight.isVisible():
            self.animation.setStartValue(start)
            self.animation.setEndValue(target)
            self.animation.start()
        else:
            self.animation.setEndValue(target)
            self.highlight.setGeometry(target)
        self.highlight.show()

    def showEvent(self, event):
        super().showEvent(event)
        self.layout().activate()
        self.update_selection(False)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.layout().activate()
        self.update_selection(False)


class ModeChoiceBar(SceneModeBar):
    """按给定选项创建带主题色和滑动选中背景的分段控件。"""

    def __init__(self, choices, selected, font, text_color="#7799CC", *, palette=None):
        super().__init__(QButtonGroup())
        self.group.setParent(self)
        self.setFont(font)
        self.setObjectName("multiCharSubtitleModes")
        self.buttons = {}
        for label, mode in choices:
            button = QToolButton()
            button.setObjectName("multiCharSubtitleMode")
            button.setText(label)
            button.setCheckable(True)
            button.setCursor(Qt.PointingHandCursor)
            self.group.addButton(button)
            self.buttons[mode] = button
            self.layout().addWidget(button)
        self.buttons[selected].setChecked(True)
        self.apply_theme(palette, text_color)

    def apply_theme(self, palette, text_color=None):
        from .multi_char_style import mode_bar_stylesheet

        style = mode_bar_stylesheet(self.font().pixelSize(), text_color=text_color, palette=palette)
        self.setStyleSheet(style)
        self.highlight.setStyleSheet(style)


class SubtitleModeBar(ModeChoiceBar):
    """主聊天和小剧场共用字幕滑块，各自保存显示偏好。"""

    def __init__(self, selected, font, text_color="#7799CC", *, palette=None):
        choices = (("仅原文", "original"), ("仅翻译", "translation"), ("原文与翻译", "both"))
        super().__init__(choices, selected if selected in ("original", "translation") else "both",
                         font, text_color, palette=palette)
        for mode, button in self.buttons.items():
            button.setProperty("subtitleMode", mode)
