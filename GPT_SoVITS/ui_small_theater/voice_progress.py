"""剧本进度页与独立补齐弹窗共用的配音进度视图。"""
from time import monotonic

from PyQt5.QtCore import QTimer, Qt
from PyQt5.QtWidgets import (
    QDialog, QFrame, QHBoxLayout, QProgressBar, QScrollArea, QTextEdit, QVBoxLayout, QWidget,
)

from .generation import button, generation_style, label
from .generation_progress import StatusIcon
from .multi_char_style import editor_font
from .multi_char_timeline import _character_pill_color


class VoicePanel(QWidget):
    """显示角色分组、有效台词进度、当前句与可重试的失败项。"""

    def __init__(self, batch, px):
        """角色过多时只滚动名单，当前台词与控制按钮始终留在名单外。"""
        super().__init__()
        self.batch = batch
        self.px = px
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.rows = {}
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.scroll.setStyleSheet("QScrollArea { background: white; border: none; }")
        rows = QWidget()
        stack = QVBoxLayout(rows)
        stack.setContentsMargins(0, 0, px // 2, 0)
        stack.setSpacing(0)
        for key, lines in batch.groups.items():
            group = QWidget()
            group.setFixedHeight(round(px * 2.2))
            row = QHBoxLayout(group)
            row.setContentsMargins(0, 0, 0, 0)
            name = lines[0].name
            tag = label(name)
            color = _character_pill_color(name)
            ink = "#334155" if color.lightness() >= 145 else "#ffffff"
            tag.setStyleSheet(f"background:{color.name()};color:{ink};border-radius:{px // 3}px;"
                              f"padding:{px // 6}px {px // 2}px")
            row.addWidget(tag)
            icon = StatusIcon(px)
            row.addWidget(icon)
            state = label("", "hint")
            row.addWidget(state, 1)
            count = label("", "hint")
            row.addWidget(count)
            stack.addWidget(group)
            self.rows[key] = group, icon, state, count
        self.scroll.setWidget(rows)
        self.scroll.setFixedHeight(min(4, len(self.rows)) * round(px * 2.2))
        self.scroll.setVisible(bool(self.rows))
        layout.addWidget(self.scroll)
        progress = QHBoxLayout()
        self.bar = QProgressBar()
        self.bar.setRange(0, max(1, len(batch.lines)))
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(max(6, px // 2))
        radius = self.bar.height() // 2
        self.bar.setStyleSheet(f"QProgressBar {{background:#E6EEFA;border:none;border-radius:{radius}px}}"
                               f"QProgressBar::chunk {{background:#5686D3;border-radius:{radius}px}}")
        self.bar.setVisible(bool(batch.lines))
        progress.addWidget(self.bar, 1)
        self.count = label("", "hint")
        progress.addWidget(self.count)
        self.retry = button("重试失败项", "link")
        self.retry.hide()
        progress.addWidget(self.retry)
        layout.addLayout(progress)
        self.current = label("", "hint")
        self.current.setWordWrap(True)
        layout.addWidget(self.current)
        batch.changed.connect(self.refresh)

    def refresh(self):
        """进度分母排除已有音频和主动跳过项，失败以独立计数展示。"""
        batch = self.batch
        for key, group in batch.groups.items():
            widget, icon, state, count = self.rows[key]
            done = sum(line.status == "done" for line in group)
            failed = sum(line.status == "failed" for line in group)
            count.setText(f"{done}/{len(group)}")
            if group[0].status == "skipped":
                status, note = "skipped", "缺少语音模型，已跳过"
                count.setText(f"{len(group)} 句")
            elif batch.current and batch.current.role == key:
                status, note = "running", "正在合成"
                self.scroll.ensureWidgetVisible(widget)
            elif failed:
                status, note = "degraded", f"{failed} 句失败"
            elif done == len(group):
                status, note = "done", "已完成"
            elif batch.running:
                status, note = "pending", "等待中"
            else:
                status, note = "skipped", "已停止"
            icon.set_status(status)
            state.setText(note)
        processed = batch.count("done") + batch.count("failed")
        self.bar.setValue(processed)
        self.count.setText(f"已处理 {processed}/{len(batch.lines)} 句" if batch.lines else "没有需要合成的台词")
        self.retry.setVisible(not batch.running and not batch.save_failed and batch.count("failed") > 0)
        if batch.current:
            line = batch.current
            text = " ".join(line.text.split())
            excerpt = text if len(text) <= 68 else text[:67] + "…"
            self.current.setText(f"第 {line.index + 1} 句 · {line.name}　{excerpt}")
            self.current.setToolTip(line.text)
        else:
            self.current.setText(batch.summary())
            self.current.setToolTip(batch.details())


class VoiceDialog(QDialog):
    """主界面补齐音频的独立进度窗口，停止与重试均复用同一批次。"""

    def __init__(self, owner, batch):
        """保留原窗口的输入锁，使用非阻塞的模态弹窗接收逐句回调。"""
        super().__init__(owner)
        self.batch = batch
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setWindowFlag(Qt.WindowContextHelpButtonHint, False)
        self.setWindowTitle("补齐音频")
        self.setObjectName("generation")
        self.setFont(editor_font(self))
        px = self.font().pixelSize()
        self.setStyleSheet(generation_style(px))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(px, px, px, px)
        layout.setSpacing(px)
        header = QHBoxLayout()
        self.title = label("正在补齐音频")
        self.elapsed = label("00:00", "hint")
        header.addWidget(self.title)
        header.addStretch()
        header.addWidget(self.elapsed)
        layout.addLayout(header)
        card = QFrame()
        card.setObjectName("card")
        content = QVBoxLayout(card)
        content.setContentsMargins(px, px // 2, px, px // 2)
        self.panel = VoicePanel(batch, px)
        self.panel.retry.clicked.connect(self.retry)
        content.addWidget(self.panel)
        layout.addWidget(card)
        self.details = QTextEdit()
        self.details.setObjectName("scriptPreview")
        self.details.setReadOnly(True)
        self.details.setFixedHeight(px * 6)
        self.details.hide()
        layout.addWidget(self.details)
        actions = QHBoxLayout()
        toggle = button("详细信息", "link")
        toggle.setCheckable(True)
        toggle.toggled.connect(self.details.setVisible)
        toggle.toggled.connect(lambda opened: toggle.setText("收起详情" if opened else "详细信息"))
        actions.addWidget(toggle)
        actions.addStretch()
        self.action = button("停止配音", "primary", self.reject)
        actions.addWidget(self.action)
        layout.addLayout(actions)
        self.started = monotonic()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.tick)
        self.timer.start(300)
        batch.changed.connect(self.refresh)
        self.resize(min(px * 32, int(self.screen().availableGeometry().width() * .94)), self.sizeHint().height())

    def tick(self):
        """更新实际配音耗时。"""
        seconds = int(monotonic() - self.started)
        self.elapsed.setText(f"{seconds // 60:02d}:{seconds % 60:02d}")

    def refresh(self):
        """不额外弹汇总框，结果和可重试项都保留在当前窗口。"""
        self.details.setPlainText(self.batch.details())
        if self.batch.running:
            self.title.setText("正在补齐音频")
            self.action.setText("正在停止…" if self.batch.stopping else "停止配音")
            self.action.setEnabled(not self.batch.stopping)
            return
        self.timer.stop()
        self.tick()
        title = "音频补齐完成"
        if self.batch.save_failed:
            title = "保存失败，已停止配音"
        elif self.batch.stopping:
            title = "音频补齐已停止"
        elif self.batch.count("failed"):
            title = "部分台词配音失败"
        self.title.setText(title)
        self.batch.owner.messages_box.setText(title)
        self.action.setText("完成")
        self.action.setEnabled(True)

    def retry(self):
        """仅处理失败台词，重新开始本次计时。"""
        self.started = monotonic()
        self.timer.start()
        self.batch.start(retry=True)

    def reject(self):
        """关闭或按 Esc 时也先等待当前句落盘。"""
        if self.batch.running:
            self.batch.stop()
        else:
            super().reject()
