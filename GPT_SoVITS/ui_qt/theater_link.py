"""主聊天与同一安装目录下的小剧场之间的单次定位协议。"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PyQt5.QtCore import QObject, QTimer
from PyQt5.QtNetwork import QLocalSocket

from runtime.conversation_storage import conversation_lock, read_document
from runtime.runtime_lock import other_mode_running

ROOT = Path(__file__).resolve().parents[2]
ARCHIVE = ROOT / "reference_audio" / "all_conversation.json"
OPEN_FLAG = "--theater-open"
MESSAGES = {
    "ok": "已打开小剧场。",
    "busy": "小剧场正在使用中，请结束当前操作后再点击打开。",
    "missing": "找不到这份剧本，可能已被删除。",
    "line_missing": "原台词已删除，已打开对应剧本。",
    "failed": "无法打开小剧场，请稍后再次点击。无需重新生成剧本。",
}


def channel_name(path: Path) -> str:
    """按存档绝对路径隔离多个工作树，避免把定位请求发给另一个版本。"""
    key = os.path.normcase(str(path.resolve())).encode("utf8")
    return "DSakikoTheater-" + hashlib.sha256(key).hexdigest()[:24]


def parse_target(data: object) -> tuple[str, str, str]:
    """只接受请求、剧本和消息三个稳定标识，不接受路径、命令或脚本内容。"""
    if not isinstance(data, list) or len(data) != 3 or not all(
            isinstance(item, str) and 0 < len(item) <= 256 and item.isprintable() for item in data):
        raise ValueError("无效的小剧场定位请求")
    return tuple(data)


def startup_target(argv):
    """只从显式启动参数解析初始位置，普通启动沿用原来的首个剧本。"""
    if OPEN_FLAG not in argv:
        return None
    return parse_target(json.loads(argv[argv.index(OPEN_FLAG) + 1]))


def saved_target(record: dict):
    """仅在创作成功的工具记录中解析可重复打开的目标，历史记录缺字段时隐藏入口。"""
    if (record.get("tool_name") not in {"create_theater_script", "continue_theater_script"}
            or record.get("status") != "completed" or record.get("ok") is not True):
        return None
    try:
        result = json.loads(record.get("raw_result_content") or "")
        if isinstance(result, dict) and result.get("saved") is True:
            return parse_target(["link", result.get("chat_id"), result.get("first_message_id")])[1:]
    except (TypeError, ValueError):
        pass
    return None


def send_open(target, path=ARCHIVE, *, launch=subprocess.Popen, timeout=25):
    """工作线程先联系已运行实例。仅在没有租约时启动一次，连上后只发一次。"""
    name = channel_name(path)
    data = json.dumps(target, ensure_ascii=False)
    deadline = time.monotonic() + timeout
    process = None
    checked = False
    while time.monotonic() < deadline:
        socket = QLocalSocket()
        socket.connectToServer(name)
        if socket.waitForConnected(200):
            # 同一个请求不能因等待响应超时而在后台重放。
            packet = json.dumps([target, time.time() + 9], ensure_ascii=False).encode("utf8") + b"\n"
            socket.write(packet)
            socket.flush()
            end = time.monotonic() + 10
            while not socket.canReadLine() and time.monotonic() < end:
                if not socket.waitForReadyRead(300) and socket.state() == QLocalSocket.UnconnectedState:
                    break
            response = bytes(socket.readLine()).decode("ascii", errors="replace").strip()
            socket.abort()
            return response if response in MESSAGES else "failed"
        socket.abort()
        if not checked:
            checked = True
            with conversation_lock(path):
                running = other_mode_running(path.parent, theater=False)
                if not running and not any(row.get("id") == target[1] and row.get("mode") == "scripted-dialogue"
                                           for row in read_document(path)["chat_list"]):
                    return "missing"
            if not running:
                base = ROOT / "GPT_SoVITS"
                process = launch([sys.executable, str(base / "multi_char_main.py"), OPEN_FLAG, data], cwd=str(base))
        if process is not None and process.poll() is not None:
            return "failed"
        time.sleep(.2)
    return "failed"


class TheaterLink(QObject):
    """聊天窗口的定位入口，等待启动及 IPC 回执时仍可继续聊天。"""

    def __init__(self, window):
        """将生命周期绑定到主窗口，后台只负责通信，不读写 Qt 控件。"""
        super().__init__(window)
        self.window = window
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="theater-open")
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._poll)

    def open(self, call_id):
        """点击后再次核对本会话的工具记录，拒绝重复点击及失效链接。"""
        if self.timer.isActive():
            return
        target = saved_target(self.window.tool_call_records_cache.get(call_id, {}))
        if not target:
            self.window._set_message_box_text(MESSAGES["missing"])
            return
        self.chat_id = self.window.current_chat_id
        self.window._set_message_box_text("正在打开小剧场…")
        self.future = self.worker.submit(send_open, (uuid.uuid4().hex, *target))
        self.timer.start(100)

    def _poll(self):
        """只在原会话显示反馈，不覆盖用户切换到其他会话后的状态。"""
        if not self.future.done():
            return
        self.timer.stop()
        if self.window.current_chat_id == self.chat_id:
            status = "failed" if self.future.exception() else self.future.result()
            self.window._set_message_box_text(MESSAGES[status])
