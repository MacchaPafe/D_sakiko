"""生成后配音与补齐音频共用的逐句调度。所有状态变化都在 Qt 主线程发生。"""
from collections import deque
from dataclasses import dataclass

from PyQt5.QtCore import QObject, QTimer, pyqtSignal

from live2d_support.multi_char_resources import audio_span
from log import get_logger

logger = get_logger(__name__)


@dataclass
class VoiceLine:
    """记录原始剧本中的位置与身份，合成顺序改变时仍能准确定位。"""

    message_id: str
    index: int
    role: str
    name: str
    text: str
    status: str = "pending"
    reason: str = ""


class VoiceBatch(QObject):
    """按角色首次出现顺序串行配音，沿用主控窗口已有的单句合成与保存流程。"""

    changed = pyqtSignal()
    finished = pyqtSignal()

    def __init__(self, owner, chat, message_ids=None):
        """只检查指定 ID 范围。没有指定范围时才补齐整份剧本。"""
        super().__init__()
        self.owner = owner
        self.chat = chat
        self.incremental = message_ids is not None
        selected = set(message_ids) if self.incremental else None
        self.groups = {}
        self.existing = 0
        self.skipped = 0
        self.current = None
        self.running = False
        self.stopping = False
        self.save_failed = False
        self.pending = deque()
        self.widgets = []
        available = {}
        for index, message in enumerate(chat.message_list):
            if selected is not None and message.id not in selected:
                continue
            if audio_span(message.audio_path or "", message.text).path:
                self.existing += 1
                continue
            if message.muted or not message.text.strip() or not (message.speaker_id or message.character_name):
                self.skipped += 1
                continue
            actor = owner._voice_character(message)
            role = actor.character_folder_name if actor else message.speaker_id or message.character_name
            name = actor.character_name if actor else message.character_name or role
            item = VoiceLine(message.id, index, role, name, message.translation or message.text)
            if role not in available:
                available[role] = actor is not None and actor.has_valid_voice_model()
            if not available[role]:
                item.status = "skipped"
                item.reason = "缺少可用语音模型或参考音频"
                self.skipped += 1
            self.groups.setdefault(role, []).append(item)
        self.lines = [item for group in self.groups.values() for item in group if item.status != "skipped"]

    def count(self, status):
        """计算当前总数，重试成功后自然从失败数中扣除。"""
        return sum(item.status == status for item in self.lines)

    def summary(self):
        """保留停止时尚未开始的数量，区分失败与未处理。"""
        text = f"成功 {self.count('done')} 句，失败 {self.count('failed')} 句，跳过 {self.skipped} 句。"
        if self.count("pending"):
            text += f"剩余 {self.count('pending')} 句未处理。"
        return text

    def details(self):
        """按原剧本句号给出失败列表，缺少模型的角色只报告一次。"""
        notes = [self.summary()]
        for group in self.groups.values():
            if group[0].status == "skipped":
                notes.append(f"{group[0].name} · {group[0].reason}，跳过 {len(group)} 句")
            for item in group:
                if item.status == "failed":
                    notes.append(f"第 {item.index + 1} 句 · {item.name} · {item.reason}")
        return "\n".join(notes)

    def start(self, retry=False):
        """首次只合成待处理项，重试只排入上次失败项，停止后未开始的台词不混入重试。"""
        if self.running or self.owner._audio_fill is not None or self.save_failed:
            return
        status = "failed" if retry else "pending"
        self.pending = deque(item for item in self.lines if item.status == status)
        self.retrying = retry
        for item in self.pending:
            item.status = "pending"
        self.stopping = False
        self.running = True
        self.owner._audio_fill = self
        if not self.incremental:
            # 生成窗口已持有整轮播放锁，独立补齐则在本批内单独占用舞台。
            owner = self.owner
            widgets = [owner.fill_audio_btn, owner.generate_btn, owner.edit_script_btn,
                       owner.chat_manage_panel, owner.chat_display, owner.btn_settings]
            if owner.settings_dialog is not None:
                widgets.append(owner.settings_dialog)
            self.widgets = [(widget, widget.isEnabled()) for widget in widgets]
            owner.display_timer.stop()
            owner.set_playback_block("audio_fill", True)
            for widget in widgets:
                widget.setEnabled(False)
        self.advance()

    def stop(self):
        """只阻止下一句启动，让正在推理的台词完整保存。"""
        if self.running:
            self.stopping = True
            self.changed.emit()

    def advance(self):
        """上一句完成保存且工作线程退出后再启动下一句。"""
        if not self.running or self.current is not None:
            return
        if self.stopping or not self.pending:
            self.finish()
            return
        item = self.current = self.pending.popleft()
        item.status = "running"
        self.thread_done = False
        self.changed.emit()
        messages = self.chat.message_list
        # 导演重试会重建 Chat，不能依赖首次生成时的 Python 对象身份。
        if item.index >= len(messages) or messages[item.index].id != item.message_id:
            self.stopping = True
            self.thread_done = True
            self.record(False, "台词已变化，已停止配音")
            return
        try:
            started = self.owner.regenerate_audio(item.index, self.record, autoplay=False, batch_task=self)
        except Exception:
            logger.exception("未能启动配音线程")
            started = False
        if not started:
            self.thread_done = True
            context = self.owner._audio_regeneration
            if context is not None:
                self.owner.finish_audio_regeneration(context, False, "未能启动语音合成")
            else:
                self.record(False, "未能启动语音合成")

    def thread_finished(self):
        """保存失败提示可能进入嵌套事件循环，必须等回填也结束再继续。"""
        self.thread_done = True
        if self.current is None:
            self.advance()

    def record(self, success, reason):
        """模型加载失败时整组标为可重试，单句推理失败只影响本句。"""
        item = self.current
        item.status = "done" if success else "failed"
        item.reason = reason
        worker = getattr(self.owner, "generate_thread", None)
        if not success and not self.thread_done and getattr(worker, "model_load_failed", False):
            item.reason = "语音模型加载失败"
            while self.pending and self.pending[0].role == item.role:
                other = self.pending.popleft()
                other.status = "failed"
                other.reason = item.reason
        self.current = None
        if self.thread_done:
            QTimer.singleShot(0, self.advance)

    def finish(self):
        """本轮合成结束后释放占用，进度视图保留明细和失败项重试入口。"""
        # 中途停止重试时，队列中尚未重新请求的台词仍有上次的失败记录。
        if self.retrying:
            for item in self.pending:
                item.status = "failed"
        self.running = False
        owner = self.owner
        if not self.incremental:
            owner.refresh_chat_display()
            owner.load_playback_script(preserve_scene=True)
            owner.set_playback_block("audio_fill", False)
            for widget, enabled in self.widgets:
                widget.setEnabled(enabled)
            self.widgets.clear()
        owner._audio_fill = None
        self.changed.emit()
        self.finished.emit()
