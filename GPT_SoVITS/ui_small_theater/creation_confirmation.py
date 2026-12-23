"""主程序小剧场两步确认。只有生成线程等待用户，窗口和停止按钮始终由 Qt 线程处理。"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from threading import Event

from PyQt5.QtCore import QObject, Qt, pyqtSignal
from PyQt5.QtWidgets import QApplication, QDialog, QHBoxLayout, QVBoxLayout

from chat.theater_tools import ConfirmedCreation, CreationPrompt
from log import get_logger

logger = get_logger(__name__)


@dataclass
class PendingCreation:
    """一次申请独享回传事件，旧窗口无法唤醒下一轮的等待者。"""

    prompt: CreationPrompt
    done: Event = field(default_factory=Event)
    answer: ConfirmedCreation | None = None


class CreationQuestion(QDialog):
    """轻量意愿小窗。点击同意只打开草稿，回车不会默认同意。"""

    def __init__(self, parent, text: str):
        """沿用生成表单样式，用纯文本显示角色名和存档标题。"""
        from .generation import button, editor_font, generation_style, label

        super().__init__(parent)
        self.setWindowTitle("小剧场创作申请")
        self.setWindowFlag(Qt.WindowContextHelpButtonHint, False)
        self.setObjectName("generation")
        self.setFont(editor_font(self))
        px = self.font().pixelSize()
        self.setStyleSheet(generation_style(px))
        self.setFixedWidth(px * 23)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(px, px, px, px)
        layout.setSpacing(px)
        self.question = label(text)
        self.question.setWordWrap(True)
        layout.addWidget(self.question)
        row = QHBoxLayout()
        row.addStretch()
        self.decline = button("驳回", callback=self.reject)
        self.agree = button("同意", "primary", self.accept)
        row.addWidget(self.decline)
        row.addWidget(self.agree)
        layout.addLayout(row)


class CreationConfirmation(QObject):
    """桥接主聊天工作线程与桌面窗口，不向模型开放同意按钮。"""

    requested = pyqtSignal(object)
    withdrawn = pyqtSignal(object)

    def __init__(self, window):
        """请求和撤回都排入 Qt 事件循环，禁止工作线程直接操作窗口。"""
        super().__init__(window)
        self.window = window
        self.pending = None
        self.dialog = None
        self.stopped = Event()
        self.requested.connect(self._ask, Qt.QueuedConnection)
        self.withdrawn.connect(self._withdraw, Qt.QueuedConnection)
        QApplication.instance().aboutToQuit.connect(self.shutdown)

    def confirm(self, prompt: CreationPrompt) -> ConfirmedCreation | None:
        """由生成线程调用，只检查停止信号，不对用户填写表单设置超时。"""
        pending = PendingCreation(prompt)
        if self.stopped.is_set():
            return None
        self.requested.emit(pending)
        while not pending.done.wait(.1):
            if self.stopped.is_set() or self.window.dp_chat.is_turn_cancelled(prompt.chat_id, prompt.turn_id):
                pending.done.set()
                self.withdrawn.emit(pending)
                return None
        return pending.answer

    def _active(self, pending):
        """核实当前可见会话、轮次和取消状态；运行时也负责桌宠发起的轮次。"""
        prompt = pending.prompt
        event = dict(chat_id=prompt.chat_id, turn_id=prompt.turn_id)
        runtime = self.window.conversation_runtime
        return (not pending.done.is_set() and not self.stopped.is_set()
                and self.window.current_chat_id == prompt.chat_id
                and not self.window.dp_chat.is_turn_cancelled(prompt.chat_id, prompt.turn_id)
                and (runtime.matches(event) if runtime else self.window._is_active_turn_payload(event)))

    def _ask(self, pending):
        """第一步只问意愿，不提前加载表单、启动模型或新建空档。"""
        if self.pending is not None or not self._active(pending):
            pending.done.set()
            return
        self.pending = pending
        prompt = pending.prompt
        chat = prompt.roster.chat
        if prompt.draft.mode == "create":
            text = f"{prompt.author}想创建一个小剧场剧本"
        else:
            text = f"{prompt.author}想续写《{chat.name}》"
        try:
            self._show(CreationQuestion(self.window, text), pending)
        except Exception:
            logger.exception("打开创作申请失败")
            self._withdraw(pending)

    def _show(self, dialog, pending):
        """用非模态窗口保持主界面停止按钮可用，绑定具体窗口防止重复回执。"""
        self.dialog = dialog
        dialog.setModal(False)
        dialog.finished.connect(lambda code: self._finished(pending, dialog, code))
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def _form(self, pending):
        """第二步复用小剧场配置页；背景和默认音乐沿用独立入口的规则。"""
        from qconfig import d_sakiko_config
        from theater_generation.assets import AssetCatalog
        from .generation import GenerationDialog

        opening = AssetCatalog().opening_background()
        music = d_sakiko_config.multi_char_background_music_path.value
        prompt = pending.prompt
        form = GenerationDialog(self.window, prompt.roster, background=opening.name if opening else "",
                                music=Path(music).name if music else None, draft=prompt.draft)
        form.submit.setText("开始创作" if prompt.draft.mode == "create" else "开始续写")
        form.info.setText("将使用模型额度编写台词和编排演出，完成后自动保存剧本。")
        self._show(form, pending)

    def _finished(self, pending, dialog, code):
        """仅由当前步骤推进，关闭、驳回和过期确认都不交付请求。"""
        if self.pending is not pending or self.dialog is not dialog:
            return
        self.dialog = None
        dialog.deleteLater()
        if self._active(pending):
            if isinstance(dialog, CreationQuestion) and code == QDialog.Accepted:
                try:
                    self._form(pending)
                    return
                except Exception:
                    logger.exception("打开小剧场创作表单失败")
                    self._withdraw(pending)
                    return
            elif code == QDialog.Accepted and getattr(dialog, "confirmed_request", None) is not None:
                pending.answer = ConfirmedCreation(dialog.edit, dialog.confirmed_request)
        self.pending = None
        pending.done.set()

    def _withdraw(self, pending):
        """停止或退出时收起对应窗口，不触发下一步。"""
        if self.pending is pending:
            self.pending = None
            dialog, self.dialog = self.dialog, None
            pending.done.set()
            if dialog is not None:
                dialog.reject()
                dialog.deleteLater()

    def shutdown(self):
        """程序退出时释放仍在等待的生成线程。"""
        self.stopped.set()
        if self.pending is not None:
            self._withdraw(self.pending)
