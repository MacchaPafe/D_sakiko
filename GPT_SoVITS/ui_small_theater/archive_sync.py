"""在小剧场主线程核对空闲状态，后台只读取独立快照。主动定位永不排队。"""
from __future__ import annotations

import json
import time
import weakref
from concurrent.futures import ThreadPoolExecutor

from PyQt5.QtCore import QEvent, QObject, QTimer
from PyQt5.QtNetwork import QLocalServer, QLocalSocket
from PyQt5.QtWidgets import QApplication, QDialog, QMessageBox

from chat.chat import ChatManager, ChatType
from chat.theater_script_store import baseline
from log import get_logger
from ui_qt.theater_link import ARCHIVE, MESSAGES, channel_name, parse_target

logger = get_logger(__name__)


def signature(path):
    """文件时间、大小及替换后的文件标识一起参与快速变化检测。"""
    stat = path.stat()
    return stat.st_mtime_ns, stat.st_size, stat.st_dev, stat.st_ino


def read_snapshot(path):
    """在后台读锁内加载安全副本。缺失、重复 ID 或损坏均不视为清空列表。"""
    before = signature(path)
    snapshot = ChatManager.load(path)
    if len(snapshot.chat_list) != len({chat.chat_id for chat in snapshot.chat_list}):
        raise ValueError("存档中的对话 ID 重复")
    return before, snapshot


def line_index(chat, line_id, fallback=0):
    """优先定位稳定消息 ID。历史句被删除后就近恢复，空剧本没有播放起点。"""
    for index, message in enumerate(chat.message_list):
        if message.id == line_id:
            return index, True
    return (min(max(0, fallback), len(chat.message_list) - 1) if chat.message_list else None), False


def show_position(window, chat, index):
    """设置待播位置和正文高亮，绝不触发单句回放或自动播放。"""
    window.switch_chat(chat, start_index=index)
    if index is not None:
        window._playback_highlight.index = index
        window._playback_highlight.apply(scroll=True)


def locate(window, target):
    """启动和运行中定位使用相同的 ID 解析，不按标题匹配。"""
    _, chat_id, line_id = target
    chat = next((item for item in window.theater_chats() if item.chat_id == chat_id), None)
    if chat is None:
        return "missing"
    index, found = line_index(chat, line_id)
    show_position(window, chat, index)
    return "ok" if found else "line_missing"


def idle(window):
    """同时检查主控窗口、舞台共享状态、请求回执、非模态设置及打开的菜单。"""
    if not window.isEnabled() or not window.playback_available():
        return False
    state = window._playback_status
    if state.get("single") or state.get("phase") in ("playing", "transition"):
        return False
    if window.settings_dialog is not None or window._bgm_phase:
        return False
    if QApplication.activeModalWidget() is not None or QApplication.activePopupWidget() is not None:
        return False
    return not any(isinstance(widget, QDialog) and widget.isVisible()
                   for widget in QApplication.topLevelWidgets())


class ArchiveSync(QObject):
    """共享同一条读档路径，只有被动刷新可以在忙碌结束后补查。"""

    def __init__(self, window, path=ARCHIVE):
        """安装窗口激活监听。首次激活也要核对启动加载之后的写入。"""
        super().__init__(window)
        self.window = window
        self.path = path
        self.last = None
        self.pending = self.manual = False
        self.future = None
        self.target = None
        self.closed = False
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="theater-refresh")
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self._tick)
        self.placeholder = None
        self.remember_placeholder()
        window.installEventFilter(self)
        QApplication.instance().aboutToQuit.connect(self.shutdown)

    def remember_placeholder(self):
        """首启自动创建的未编辑空白页不算用户草稿，也不冒充已持久化的基线。"""
        manager = self.window.chat_manager
        if not manager._theater_baseline and len(self.window.theater_chats()) == 1:
            chat = self.window.current_chat
            if chat is not None and not chat.message_list:
                self.placeholder = baseline([chat])

    def dirty(self):
        """检查正文、增删及排序，另一个窗口的写入永远不能覆盖本地未保存内容。"""
        manager = self.window.chat_manager
        local = list(baseline(manager.chat_list).items())
        if not manager._theater_baseline and self.placeholder and local == list(self.placeholder.items()):
            return False
        return local != list(manager._theater_baseline.items())

    def eventFilter(self, watched, event):
        """合并反复激活事件，不因激活而抢占进行中的定位。"""
        if watched is self.window and event.type() == QEvent.WindowActivate:
            self.schedule()
        return False

    def schedule(self, manual=False):
        """暂存一次无目标的刷新意图，不携带任何历史点击信息。"""
        if not self.closed:
            self.pending = True
            self.manual |= manual
            if self.future is None:
                self.timer.start(0 if manual else 250)

    def refresh(self):
        """手动刷新绕过文件标记，即使时间戳没有变化也核对内容。"""
        self.schedule(True)

    def open(self, target, reply, valid):
        """立即判定主动请求能否受理。读档完成时仍要再次通过相同检查。"""
        if self.closed or self.future is not None or not idle(self.window) or self.dirty():
            reply("busy")
            return
        self.target = (target, reply, valid)
        self._begin(False)

    def _begin(self, manual):
        """后台线程不接触本地管理器；记录发起时的播放版本以识别中途切换。"""
        self.version = self.window._playback_revision
        self.was_manual = manual
        self.future = self.worker.submit(read_snapshot, self.path)
        self.timer.start(40)

    def _tick(self):
        """轮询读档结果或等待被动刷新条件满足，空闲且无任务时停止计时。"""
        if self.closed:
            return
        if self.future is not None:
            if not self.future.done():
                self.timer.start(40)
                return
            target = self.target
            status = "failed"
            try:
                status = self._accept(self.future.result())
            except Exception:
                logger.exception("小剧场刷新失败")
                self.window.handle_messages("读取剧本失败，已保留当前内容，请重试。")
            finally:
                self.future = self.target = None
                if target:
                    target[1](status)
                if self.pending:
                    self.timer.start(300)
            return
        if not self.pending:
            return
        if not self.window._playback_stage_available:
            self.pending = self.manual = False
            self.window.handle_messages("演出窗口已关闭，请重新打开小剧场。")
            return
        if not idle(self.window):
            self.timer.start(450)
            return
        manual = self.manual
        self.pending = self.manual = False
        try:
            if not manual and signature(self.path) == self.last:
                return
        except OSError:
            self.window.handle_messages("暂时无法读取存档，已保留当前内容。")
            return
        self._begin(manual)

    def _accept(self, result):
        """最终检查通过后才触碰界面；忙碌或文件再变时仅保留普通刷新。"""
        before, snapshot = result
        window = self.window
        manager = window.chat_manager
        if self.target and not self.target[2]():
            return "failed"
        if not idle(window) or window._playback_revision != self.version:
            self.schedule(self.was_manual)
            return "busy"
        if signature(self.path) != before:
            self.schedule(self.was_manual)
            return "failed"
        old = manager._theater_baseline
        new = snapshot._theater_baseline
        changed = list(old.items()) != list(new.items())
        if not changed and not self.target and not self.was_manual:
            self.last = before
            return "ok"
        dirty = self.dirty()
        if dirty:
            if self.target:
                return "busy"
            if not self.was_manual:
                window.handle_messages("有未保存的剧本修改，已暂缓刷新。请先保存或手动刷新。")
                return "busy"
            answer = QMessageBox.question(window, "刷新剧本", "有未保存的修改，放弃这些修改并重新加载磁盘存档？",
                                          QMessageBox.Discard | QMessageBox.Cancel, QMessageBox.Cancel)
            if answer != QMessageBox.Discard:
                return "busy"
            if not idle(window) or signature(self.path) != before or window._playback_revision != self.version:
                window.handle_messages("状态已变化，请重新刷新。")
                return "busy"
        if changed or dirty:
            self._sync(snapshot, dirty)
        self.last = before
        if not self.target:
            if self.was_manual and not changed and not dirty:
                window.handle_messages("剧本列表已是最新。")
            return "ok"
        status = locate(window, self.target[0])
        if status != "missing":
            if window.isMinimized():
                window.showNormal()
            window.raise_()
            window.activateWindow()
            if status == "line_missing":
                window.handle_messages(MESSAGES[status])
        return status

    def _sync(self, snapshot, discard):
        """只替换小剧场数据；未变化的当前剧本继续使用原对象和舞台。"""
        window = self.window
        manager = window.chat_manager
        current = window.current_chat
        key = current.chat_id if current else None
        previous = manager._theater_baseline
        latest = snapshot._theater_baseline
        keep = not discard and key in latest and previous.get(key) == latest[key]
        incoming = []
        for chat in snapshot.chat_list:
            if chat.type == ChatType.SMALL_THEATER:
                item = current if keep and chat.chat_id == key else chat
                item._timeline.storage_owner = weakref.ref(manager)
                incoming.append(item)
        manager.chat_list[:] = [c for c in manager.chat_list if c.type != ChatType.SMALL_THEATER] + incoming
        manager._theater_baseline = latest.copy()
        if discard:
            manager.storage_error = None
        self.placeholder = None
        if self.target and self.target[0][1] in latest:
            # 主动定位会直接装载目标，避免先装载一遍原剧本。
            return
        if keep:
            window.refresh_chat_list()
            return
        if key in latest:
            index = window._playback_highlight.index
            line_id = current.message_list[index].id if index is not None and 0 <= index < len(current.message_list) else None
            updated = manager.get_chat_by_id(key)
            position = line_index(updated, line_id, index)[0] if line_id else None
            show_position(window, updated, position)
            return
        window.current_chat = None
        window.ensure_theater_chat_exists()
        self.remember_placeholder()
        if key and key in previous:
            window.handle_messages("原剧本已删除，已刷新剧本列表。")

    def shutdown(self):
        """退出时不再应用后台读取结果，也不在关闭后重新显示窗口。"""
        self.closed = True
        self.timer.stop()
        self.worker.shutdown(wait=False, cancel_futures=True)


class TheaterServer(QLocalServer):
    """同一项目的本地只读定位服务，每条连接只处理一条有时限的请求。"""

    def __init__(self, sync, startup=None, initial_status=None):
        """仅小剧场租约持有者监听，同一用户的客户端可以请求切换。"""
        super().__init__(sync)
        self.sync = sync
        self.startup = startup
        self.initial_status = initial_status
        self.setSocketOptions(QLocalServer.UserAccessOption)
        name = channel_name(sync.path)
        self.newConnection.connect(self._accept)
        # 进程锁已排除第二个实例。Unix 异常退出后可能残留套接字文件。
        if not self.listen(name):
            self.removeServer(name)
            if not self.listen(name):
                logger.error("小剧场定位服务无法启动：%s", self.errorString())
                sync.window.handle_messages("定位服务启动失败，仍可手动刷新剧本。")

    def _accept(self):
        """限制请求长度及等待时间，避免未发完的连接占用主线程。"""
        while self.hasPendingConnections():
            socket = self.nextPendingConnection()
            socket.setReadBufferSize(4096)
            socket.disconnected.connect(socket.deleteLater)
            socket.readyRead.connect(lambda s=socket: self._read(s))
            timeout = QTimer(socket)
            timeout.setSingleShot(True)
            timeout.timeout.connect(socket.abort)
            timeout.start(11000)
            self._read(socket)

    def _read(self, socket):
        """处理完整的一行，客户端超时或断开后不再跳转。"""
        if socket.property("received") or not socket.canReadLine():
            return
        socket.setProperty("received", True)
        try:
            raw, deadline = json.loads(bytes(socket.readLine()))
            target = parse_target(raw)
            if not isinstance(deadline, (int, float)) or not time.time() < deadline <= time.time() + 12:
                raise ValueError("定位请求过期")
        except (TypeError, ValueError, RecursionError):
            socket.abort()
            return

        def valid():
            """请求只对当前连接及其等待期限有效。"""
            try:
                return time.time() < deadline and socket.state() == QLocalSocket.ConnectedState
            except RuntimeError:
                return False

        def reply(status):
            """发送最后一次结果，不对失败或忙碌的请求安排重试。"""
            if valid():
                socket.write((status + "\n").encode("ascii"))
                socket.flush()
                socket.disconnectFromServer()

        if target == self.startup:
            # 这次点击已经在构建窗口时完成定位，回执不应重载舞台。
            self.startup = None
            reply(self.initial_status)
        else:
            self.sync.open(target, reply, valid)
