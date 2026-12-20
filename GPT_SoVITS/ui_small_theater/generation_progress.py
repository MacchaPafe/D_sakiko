"""小剧场生成进度。模型任务只交付结果，保存由界面明确发起，旧任务没有写入权限。"""
from functools import partial
from time import monotonic

from PyQt5.QtCore import QObject, QRunnable, QThreadPool, QTimer, Qt, pyqtSignal
from PyQt5.QtGui import QColor, QPainter, QPen, QTextCursor, QTextFormat
from PyQt5.QtWidgets import (
    QFrame, QHBoxLayout, QMessageBox, QScrollArea, QTextEdit, QVBoxLayout, QWidget,
)

from chat.theater_script_store import ScriptConflict, ScriptEdit
from llm.types import CancellationToken
from theater_generation.model_client import error_message
from theater_generation.pipeline import PERFORMANCE, SCENE
from theater_generation.types import ContinueScriptRequest, RewriteSegmentRequest
from .generation import button, label, render_script
from .multi_char_insert_dialog import FlowLayout, role_button


STAGES = {
    "writer": "构思台词",
    SCENE: "编排舞台与转场",
    PERFORMANCE: "搭配 Live2D 动作与表情",
    "validator": "校验与保存剧本",
    "tts": "合成角色语音",
}
COLORS = {"pending": "#B9C9DE", "running": "#507BC1", "done": "#35996A",
          "skipped": "#92A4BD", "degraded": "#C48624", "failed": "#CE5258"}


class TaskEvents(QObject):
    """携带任务身份跨线程传递消息，窗口退出时由 Qt 自动断开接收端。"""

    received = pyqtSignal(object, str, object)


class GenerationTask(QRunnable):
    """在工作线程执行一次生成、导演重试或存档写入，不持有任何界面控件。"""

    def __init__(self, operation, saving=False, preview=False):
        """区分可取消的模型任务与必须等待结束的保存任务。"""
        super().__init__()
        self.operation = operation
        self.saving = saving
        self.preview = preview
        self.token = CancellationToken()
        self.events = TaskEvents()
        self.ticket = object()

    def send(self, name, payload):
        """发送独立快照，取消后的迟到事件还会在接收端再次过滤。"""
        if not self.token.cancelled:
            self.events.received.emit(self.ticket, name, payload)

    def request_changed(self, ticket, stage):
        """记录实际请求起止，避免将并发批次的总时间误当作单次等待。"""
        self.send("request", (ticket, stage, monotonic()))

    def run(self):
        """所有耗时操作统一在后台执行；只有保存任务能接触存档。"""
        try:
            if self.saving:
                result = self.operation()
            else:
                callbacks = {"on_preview": partial(self.send, "preview")} if self.preview else {}
                result = self.operation(cancel=self.token, on_progress=partial(self.send, "progress"),
                                        on_request=self.request_changed, **callbacks)
        except Exception as exc:
            self.send("error", exc)
        else:
            self.send("result", result)


class StatusIcon(QWidget):
    """时间线状态图标，用矢量线条绘制转圈、对勾及警告等标记。"""

    def __init__(self, pixels):
        """固定图标占位，切换状态不会引发文字跳动。"""
        super().__init__()
        self.status = "pending"
        self.setFixedSize(pixels, pixels)
        self.timer = QTimer(self)
        self.timer.setInterval(40)
        self.timer.timeout.connect(self.update)

    def set_status(self, status):
        """只有正在执行的节点需要持续重绘。"""
        self.status = status
        if status == "running":
            self.timer.start()
        else:
            self.timer.stop()
        self.update()

    def paintEvent(self, event):
        """按统一的 24 单位画布缩放，保持不同 DPI 下的笔画比例。"""
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.scale(self.width() / 24, self.height() / 24)
        color = QColor(COLORS[self.status])
        painter.setPen(QPen(color, 2.5, Qt.SolidLine, Qt.RoundCap))
        if self.status == "running":
            painter.drawArc(3, 3, 18, 18, -int(monotonic() * 360 % 360) * 16, 260 * 16)
            return
        if self.status == "pending":
            painter.drawEllipse(5, 5, 14, 14)
            return
        painter.setBrush(color)
        painter.drawEllipse(2, 2, 20, 20)
        painter.setPen(QPen(QColor("white"), 2.3, Qt.SolidLine, Qt.RoundCap))
        if self.status == "done":
            painter.drawLine(6, 12, 10, 16)
            painter.drawLine(10, 16, 18, 8)
        elif self.status == "failed":
            painter.drawLine(8, 8, 16, 16)
            painter.drawLine(8, 16, 16, 8)
        elif self.status == "degraded":
            painter.drawLine(12, 6, 12, 13)
            painter.drawPoint(12, 17)
        else:
            painter.drawLine(7, 12, 17, 12)


class StageRow(QWidget):
    """展示单个阶段，保留完整诊断供详细信息查看。"""

    def __init__(self, stage, page):
        """导演行额外提供局部重试入口，保存完成之前隐藏。"""
        super().__init__()
        self.px = page.px
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, self.px // 3, 0, self.px // 3)
        self.icon = StatusIcon(round(self.px * 1.22))
        layout.addWidget(self.icon)
        text = QVBoxLayout()
        text.setSpacing(2)
        text.addWidget(label(STAGES[stage]))
        self.note = label("", "hint")
        self.note.setWordWrap(True)
        text.addWidget(self.note)
        layout.addLayout(text, 1)
        self.retry = button("重试", "link", lambda: page.start(stage))
        layout.addWidget(self.retry)
        self.reset()

    def reset(self):
        """新一轮开始时清除上一轮耗时和错误。"""
        self.retry.hide()
        self.started = None
        self.elapsed = 0
        self.set_state("pending", "等待中")

    def set_state(self, status, message):
        """按实际开始时间统计耗时，重复进度事件不会重新计时。"""
        if status == "running" and self.icon.status != "running":
            self.started = monotonic()
        if self.started is not None and self.icon.status == "running":
            self.elapsed = monotonic() - self.started
        self.icon.set_status(status)
        self.message = message
        brief = message if len(message) <= 54 else message[:52] + "…"
        self.note.setText(brief)
        self.note.setToolTip(message)
        color = COLORS[status] if status in ("failed", "degraded", "running") else "#677FA2"
        self.note.setStyleSheet(f"color: {color}")


class Timeline(QFrame):
    """同一条时间线上的两个导演可并行，只有选择配音时才追加第五个节点。"""

    def __init__(self, page):
        """保持节点位置稳定，让长提示按需增高。"""
        super().__init__()
        self.setObjectName("card")
        self.rows = {}
        layout = QVBoxLayout(self)
        px = page.px
        layout.setContentsMargins(px, px // 3, px, px // 3)
        layout.setSpacing(0)
        for stage in STAGES:
            if stage == "tts" and not page.with_audio:
                continue
            row = StageRow(stage, page)
            self.rows[stage] = row
            layout.addWidget(row)

    def paintEvent(self, event):
        """根据图标实际中心连线，适应告警文案换行和窗口缩放。"""
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setPen(QPen(QColor("#D9E5F6"), max(1, self.rows["writer"].px // 12)))
        points = [row.icon.mapTo(self, row.icon.rect().center()) for row in self.rows.values()]
        gap = self.rows["writer"].icon.width() // 2 + 3
        # 分段连线，避免竖线穿过转圈动画或空心状态图标。
        for start, end in zip(points, points[1:]):
            painter.drawLine(start.x(), start.y() + gap, end.x(), end.y() - gap)


class GenerationProgress(QWidget):
    """管理单份请求的进度、原子保存、导演补救和返回草稿。"""

    def __init__(self, dialog, service, request):
        """一个进度页对应一份确认过的表单快照，重试不再读取控件。"""
        super().__init__()
        self.dialog = dialog
        self.service = service
        self.request = request
        self.with_audio = dialog.pages.currentWidget().widget().audio.isChecked()
        self.voice = None
        self.conflict = False
        self.px = dialog.px
        self.outcome = None
        self.pending = None
        self.job = None
        self.confirming = False
        self.deferred = None
        self.requests = {}
        self.clock = QTimer(self)
        self.clock.setInterval(300)
        self.clock.timeout.connect(self.tick)
        self.build_page()

    def build_page(self):
        """摘要、时间线、预览随窗口滚动，操作栏始终可见。"""
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        outer.addWidget(scroll, 1)
        sheet = QWidget()
        sheet.setObjectName("sheet")
        scroll.setWidget(sheet)
        body = QVBoxLayout(sheet)
        px = self.px
        body.setContentsMargins(px, px, px, px // 2)
        body.setSpacing(round(px * .7))
        header = QHBoxLayout()
        self.title = label("")
        self.title.setStyleSheet(f"font-size: {round(px * 1.24)}px")
        header.addWidget(self.title)
        header.addStretch()
        self.elapsed = label("", "hint")
        header.addWidget(self.elapsed)
        body.addLayout(header)
        cast = FlowLayout()
        for role in self.request.roles:
            pill = role_button(self.dialog.roster, role.character_id, active=True)
            pill.setAttribute(Qt.WA_TransparentForMouseEvents)
            pill.setFocusPolicy(Qt.NoFocus)
            pill.setAutoDefault(False)
            cast.addWidget(pill)
        direction = self.dialog.directions.by_id[self.request.direction_id]["label"]
        cast.addWidget(label("创作方向："+direction, "hint"))
        body.addLayout(cast)
        self.timeline = Timeline(self)
        self.rows = self.timeline.rows
        body.addWidget(self.timeline)
        preview = QFrame()
        preview.setObjectName("card")
        box = QVBoxLayout(preview)
        box.setContentsMargins(px, px * 2 // 3, px, px * 2 // 3)
        heading = QHBoxLayout()
        heading.addWidget(label("剧本预览"))
        heading.addStretch()
        self.preview_note = label("", "hint")
        heading.addWidget(self.preview_note)
        box.addLayout(heading)
        self.reader = QTextEdit()
        self.reader.setObjectName("scriptPreview")
        self.reader.setReadOnly(True)
        self.reader.setMinimumHeight(px * 6)
        self.reader.setPlaceholderText("台词写好后，会在这里显示台词内容。")
        box.addWidget(self.reader)
        body.addWidget(preview, 1)
        self.details = QTextEdit()
        self.details.setObjectName("scriptPreview")
        self.details.setReadOnly(True)
        self.details.setFixedHeight(px * 7)
        self.details.hide()
        body.addWidget(self.details)
        footer = QFrame()
        footer.setObjectName("footer")
        outer.addWidget(footer)
        row = QHBoxLayout(footer)
        row.setContentsMargins(px, px // 2, px, px // 2)
        toggle = button("详细信息", "link")
        toggle.setCheckable(True)
        toggle.toggled.connect(self.details.setVisible)
        toggle.toggled.connect(lambda shown: toggle.setText("收起详情" if shown else "详细信息"))
        self.scroll = scroll
        toggle.toggled.connect(self.reveal_details)
        row.addWidget(toggle)
        self.notice = label("", "hint")
        self.notice.setWordWrap(True)
        row.addWidget(self.notice, 1)
        self.back = button("返回修改设定", callback=self.dialog.return_to_form)
        row.addWidget(self.back)
        self.action = button("", "primary", self.act)
        row.addWidget(self.action)

    def reveal_details(self, shown):
        """等折叠区完成布局后再滚动，避免详情在小窗口底部被遮挡。"""
        if shown:
            QTimer.singleShot(0, self.scroll_to_details)

    def scroll_to_details(self):
        """定时回调绑定当前页面，销毁页面时自动断开。"""
        if self.details.isVisible():
            self.scroll.ensureWidgetVisible(self.details)

    def launch(self, task):
        """排队执行后台任务。用独立票据隔离取消后仍在返回的旧请求。"""
        self.job = task
        task.events.received.connect(self.receive, Qt.QueuedConnection)
        QThreadPool.globalInstance().start(task)

    def start(self, stage=None):
        """启动已确认的请求，或仅重跑一个导演节点中的失败任务。"""
        if self.job is not None:
            return
        self.retry_stage = stage
        if not stage:
            self.started = monotonic()
        self.requests.clear()
        self.pending = None
        self.notice.clear()
        self.back.hide()
        self.action.setEnabled(True)
        self.action.setText("取消重试" if stage else "取消生成")
        self.state = "running"
        for row in self.rows.values():
            row.retry.hide()
        if stage:
            self.title.setText(f"正在重试{STAGES[stage]}")
            self.rows[stage].reset()
            task = GenerationTask(partial(self.service.retry, self.outcome, stage))
        else:
            for row in self.rows.values():
                row.reset()
            self.reader.clear()
            self.preview_note.setText("等待台词")
            if isinstance(self.request, ContinueScriptRequest):
                method = self.service.continue_script
                title = "正在续写下一段"
            elif isinstance(self.request, RewriteSegmentRequest):
                method = self.service.rewrite_segment
                title = f"正在重写第 {self.request.start_index + 1}～{self.request.end_index + 1} 句"
            else:
                method = self.service.create_script
                title = "正在重新创作剧本" if self.dialog.has_script else "创作剧本中"
            self.title.setText(title)
            task = GenerationTask(partial(method, self.request), preview=True)
        self.clock.start()
        self.tick()
        self.refresh_details()
        self.launch(task)

    def tick(self):
        """展示真实耗时，只在存在尚未结束的慢请求时显示等待说明。"""
        now = monotonic()
        seconds = int(now - self.started)
        self.elapsed.setText(f"{seconds // 60:02d}:{seconds % 60:02d}")
        if self.state == "running":
            slow = any(now - start >= 30 for start in self.requests.values())
            self.notice.setText("模型仍在处理中，请耐心等待..." if slow else "")

    def receive(self, ticket, name, value):
        """所有界面操作和是否提交的决定都串行发生在 GUI 线程。"""
        if self.job is None or self.job.ticket is not ticket:
            return
        if name == "request":
            key, stage, time = value
            if stage:
                self.requests[key] = time
            else:
                self.requests.pop(key, None)
            return
        if name == "preview":
            render_script(self.reader, value, self.px)
            self.preview_note.setText(f"共 {len(value)} 句 · 尚未保存")
            return
        if name == "progress":
            self.update_stage(value)
            return
        # 确认框有自己的事件循环。即使模型此刻完成，也必须等用户决定后才能启动保存。
        if self.confirming:
            self.deferred = (ticket, name, value)
            return
        self.job = None
        self.requests.clear()
        self.notice.clear()
        if name == "error":
            self.fail(error_message(value), conflict=isinstance(value, ScriptConflict),
                      disk=isinstance(value, OSError))
        elif self.state == "saving":
            self.dialog.saved = value
            self.outcome = self.pending
            self.pending = None
            if self.with_audio and not self.retry_stage:
                self.begin_audio()
            else:
                self.finish()
        elif not value.ok:
            self.fail(value.error or "模型未返回可用的剧本")
        elif (self.retry_stage and value.retry_state
              and self.outcome.retry_state.failures.keys() == value.retry_state.failures.keys()):
            # 所有重试批次都失败时无需再写盘，保留之前的可播放版本及其重试上下文。
            self.finish("重试未成功，已保留原编排。")
            messages = [msg for (stage, _), msg in value.retry_state.failures.items() if stage == self.retry_stage]
            self.rows[self.retry_stage].set_state("degraded", "；".join(messages))
            self.refresh_details()
        else:
            self.pending = value
            self.save()

    def update_stage(self, event):
        """将身份核对归入编剧节点；校验成功仍需等写入回执。"""
        stage = event.stage_id
        if stage == "normalize":
            if event.status == "done":
                return
            stage = "writer"
        row = self.rows[stage]
        if stage == "writer" and row.icon.status == "degraded" and event.status == "done":
            return
        if stage == "validator" and event.status == "done":
            return
        message = event.message
        if stage == PERFORMANCE and event.status == "skipped":
            message = "已跳过 · " + ("没有支持动作搭配的 Live2D V3 角色" if self.request.enable_v3_performance else "未启用")
        elif stage == PERFORMANCE and event.status == "running" and event.total > 1:
            message = f"已完成 {event.current}/{event.total} 批"
        row.set_state(event.status, message)
        self.refresh_details()

    def save(self):
        """保存失败后复用同一生成结果；导演重试只合并本次片段的演出字段。"""
        self.state = "saving"
        self.title.setText("正在保存剧本")
        self.notice.clear()
        self.action.setText("正在保存…")
        self.action.setEnabled(False)
        self.back.hide()
        self.rows["validator"].set_state("running", "正在写入存档…")
        self.refresh_details()
        self.clock.start()
        manager, path = self.dialog.manager, self.dialog.archive
        if self.retry_stage:
            saved = self.dialog.saved
            operation = partial(ScriptEdit.begin(saved.chat).commit_retry, manager, path,
                                saved.new_message_ids, self.outcome, self.pending)
        else:
            operation = partial(self.dialog.edit.commit, manager, path, self.request, self.pending)
        self.launch(GenerationTask(operation, saving=True))

    def fail(self, message, *, conflict=False, disk=False):
        """写入错误可单独重存；冲突停止覆盖；重试异常保留已有的可播放版本。"""
        saving = self.state == "saving"
        self.clock.stop()
        self.tick()
        self.action.setEnabled(True)
        if self.retry_stage and not (saving and disk):
            self.finish(f"重试未写入。{message}", conflict=conflict)
            return
        self.state = "conflict" if conflict else "save_error" if saving and disk else "failed"
        self.title.setText("未能保存剧本" if saving else "剧本生成未完成")
        failed_stage = "validator" if saving else "writer"
        for key, row in self.rows.items():
            if row.icon.status in ("running", "failed"):
                failed_stage = key
                break
        self.rows[failed_stage].set_state("failed", message)
        self.back.setVisible(not conflict and not self.retry_stage)
        self.action.setText({"conflict": "关闭窗口", "save_error": "重试保存",
                             "failed": "重新生成"}[self.state])
        self.notice.setText("请刷新剧本后再操作。" if conflict else
                            "已保留上次保存的版本。" if self.retry_stage else "原剧本未改动。")
        self.refresh_details()

    def begin_audio(self):
        """仅在首次保存成功后建立本次片段的队列，导演重试不再合成语音。"""
        from .voice_batch import VoiceBatch
        from .voice_progress import VoicePanel

        saved = self.dialog.saved
        self.preview_note.setText(f"共 {len(saved.new_message_ids)} 句 · 已保存")
        self.rows["validator"].set_state("done", "剧本已保存")
        self.voice = VoiceBatch(self.dialog.parentWidget(), saved.chat, saved.new_message_ids)
        self.preview_indices = {key: index for index, key in enumerate(saved.new_message_ids)}
        self.voice_panel = VoicePanel(self.voice, self.px)
        self.timeline.layout().addWidget(self.voice_panel)
        self.voice_panel.retry.clicked.connect(self.run_audio)
        self.voice.changed.connect(self.update_audio)
        self.voice.finished.connect(self.audio_finished)
        self.run_audio(retry=False)

    def run_audio(self, checked=False, *, retry=True):
        """配音与导演写回互斥，重试时使用最新保存的剧本实例。"""
        if self.job or self.conflict or self.voice.running:
            return
        self.state = "audio"
        self.voice.chat = self.dialog.saved.chat
        self.title.setText("剧本已保存，正在合成语音")
        self.notice.clear()
        for row in self.rows.values():
            row.retry.hide()
        self.clock.start()
        self.voice.start(retry)

    def update_audio(self):
        """按原台词 ID 高亮本句，不改变滚动位置或用户的文字选择。"""
        task = self.voice
        self.reader.setExtraSelections([])
        if not task.running:
            return
        self.action.setText("正在停止…" if task.stopping else "停止配音")
        self.action.setEnabled(not task.stopping)
        if not task.current:
            return
        item = task.current
        block = self.reader.document().findBlockByNumber(self.preview_indices[item.message_id])
        if block.isValid():
            highlight = QTextEdit.ExtraSelection()
            highlight.cursor = QTextCursor(block)
            # 从本段开头选到段末，覆盖折行后的整句，避免选中上一句末尾的换行符。
            highlight.cursor.movePosition(QTextCursor.EndOfBlock, QTextCursor.KeepAnchor)
            highlight.format.setBackground(QColor("#DCEAFF"))
            highlight.format.setProperty(QTextFormat.FullWidthSelection, True)
            self.reader.setExtraSelections([highlight])
        self.rows["tts"].set_state("running", f"正在为{item.name}配音 · 第 {item.index + 1} 句")
        self.refresh_details()

    def audio_finished(self):
        """部分失败、主动停止均保留已保存剧本，随后允许独立重试导演。"""
        task = self.voice
        if task.save_failed:
            status, note = "failed", "音频保存失败，已停止配音"
        elif not task.lines:
            status, note = "skipped", "已跳过 · 没有可配音的台词"
        elif task.stopping or task.count("pending"):
            status, note = "degraded", "已停止配音，已合成的音频已保留"
        elif task.count("failed"):
            status, note = "degraded", "部分台词合成失败，可重试失败项"
        else:
            status, note = "done", "配音完成"
        self.rows["tts"].set_state(status, note)
        self.finish()

    def finish(self, notice="", conflict=False):
        """保留已保存快照和重试上下文，直到用户主动查看剧本。"""
        self.clock.stop()
        self.tick()
        self.state = "done"
        self.conflict = conflict
        self.title.setText("剧本已保存" if self.outcome.retryable_stages else "剧本生成完成")
        self.preview_note.setText(f"共 {len(self.outcome.messages)} 句 · 已保存")
        self.rows["validator"].set_state("done", "已保存，可查看剧本")
        for stage in (SCENE, PERFORMANCE):
            row = self.rows[stage]
            if stage in self.outcome.retryable_stages:
                failures = self.outcome.retry_state.failures
                row.set_state("degraded", "；".join(msg for (key, _), msg in failures.items() if key == stage))
                row.retry.setVisible(not conflict and not (self.voice and self.voice.save_failed))
        self.notice.setText(notice or ("已采用自动编排，可直接查看或重试。" if self.outcome.retryable_stages else ""))
        self.action.setText("完成并查看剧本")
        self.action.setEnabled(True)
        self.refresh_details()

    def refresh_details(self):
        """只展示模型名、阶段耗时与可读提示，不展示凭据、请求正文或用量。"""
        lines = [f"模型  {self.service.config.model}"]
        if self.voice:
            self.voice_panel.retry.setEnabled(self.state == "done" and not self.conflict)
        for stage, row in self.rows.items():
            elapsed = f"  {row.elapsed:.1f} 秒" if row.started and row.icon.status != "running" else ""
            lines.append(f"{STAGES[stage]}{elapsed}  {row.message}")
        result = self.pending or self.outcome
        if result:
            shown = {note for row in self.rows.values() for note in row.message.split("；")}
            lines.extend(note for note in dict.fromkeys(result.warnings) if note not in shown)
        if self.voice:
            lines.append(self.voice.details())
        self.details.setPlainText("\n".join(lines))

    def act(self):
        """根据当前操作阶段分派主按钮，避免失败时重复发送已完成的请求。"""
        if self.state == "save_error":
            self.save()
        elif self.state == "failed":
            self.start()
        else:
            self.request_close()

    def request_close(self):
        """运行中须确认取消；写入不可中断；完成后关闭即查看。"""
        if self.state == "saving" or self.confirming:
            return
        if self.state == "audio":
            self.voice.stop()
            return
        if self.state == "running":
            self.confirming = True
            title = "取消重试" if self.retry_stage else "取消生成"
            note = "取消后保留已保存的剧本。" if self.retry_stage else "取消后不保存本次结果，已填写的设定会保留。"
            answer = QMessageBox.question(self, title, note + "确定取消吗？",
                                          QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            self.confirming = False
            deferred, self.deferred = self.deferred, None
            if answer != QMessageBox.Yes:
                if deferred:
                    self.receive(*deferred)
                return
            self.job.token.cancel()
            self.job = None
            self.clock.stop()
            if self.retry_stage:
                self.finish("已取消重试，保留原编排。")
            else:
                self.dialog.return_to_form()
        elif self.dialog.saved is not None:
            self.dialog.accept()
        elif self.state == "conflict":
            self.dialog.done(0)
        else:
            self.dialog.return_to_form()
