"""Phase 3D 真实 Qt 控件、本地通信及双开存档回归，全部使用临时目录。"""
from __future__ import annotations

import json
import wave
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from queue import Queue
from time import monotonic
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PyQt5.QtCore import QEvent, QUrl
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QFileDialog, QMenu, QMessageBox

from chat.chat import Chat, ChatManager, ChatType, Message, SmallTheaterPromptGenerator
from runtime.runtime_lock import acquire_runtime_lock
from ui_qt.components.chat_display import ChatDisplay
from ui_qt.theater_link import saved_target, send_open, startup_target
from ui_qt.theme import derive_theme_palette
from ui_small_theater.archive_sync import ArchiveSync, TheaterServer, idle, locate


@pytest.fixture(scope="module")
def app():
    """为真实控件和本地套接字提供主线程事件循环。"""
    return QApplication.instance() or QApplication([])


def wait_for(done, seconds=6):
    """轮询时继续派发 Qt 事件，避免阻塞跨线程的读取和回执。"""
    end = monotonic() + seconds
    while not done() and monotonic() < end:
        QTest.qWait(15)
    assert done()


def make_chat(key):
    """生成同名但 ID 不同的两句剧本，便于检验按 ID 而非标题定位。"""
    return Chat(name="同名", chat_id=key, type_=ChatType.SMALL_THEATER,
                prompt_generator=SmallTheaterPromptGenerator(["A", "B"]),
                message_list=[Message.from_dict({"character_name": "A", "text": key + str(i)}) for i in range(2)])


@pytest.fixture
def disk(tmp_path):
    """创建包含普通会话和两个剧本的共享文件。"""
    path = tmp_path / "reference_audio" / "all_conversation.json"
    ChatManager([Chat(chat_id="private"), make_chat("a"), make_chat("b")]).save(path)
    return path


def saved(path):
    """模拟另一个进程按小剧场写入范围读取存档。"""
    manager = ChatManager.load(path)
    manager.write_scope = ChatType.SMALL_THEATER
    return manager


@pytest.fixture
def viewer(disk, app, monkeypatch):
    """真实创建小剧场主控窗口，隔离音频、用户配置写盘和原生渲染进程。"""
    import multi_char_main as main
    manager = saved(disk)
    monkeypatch.setattr(main, "get_chat_manager", lambda **kw: manager)
    for kind in (main.DisplayTalkText, main.CommunicateThreadMessages):
        monkeypatch.setattr(kind, "start", lambda self: None)
    monkeypatch.setattr(main.ViewerGUI, "_load_bgm", lambda *args: True)
    monkeypatch.setattr(main.ViewerGUI, "closeEvent", lambda self, event: event.accept())
    chars = [SimpleNamespace(character_name=name, character_folder_name=name, live2d_json=None,
                             has_valid_voice_model=lambda: False) for name in ("A", "B")]
    commands = Queue()
    window = main.ViewerGUI(chars, Queue(), SimpleNamespace(), Queue(), commands, Queue())
    commands.get_nowait()
    window._playback_pending.clear()
    window._playback_status = {"busy": False}
    sync = ArchiveSync(window, disk)
    window.archive_sync = sync
    target = ("click", "b", manager.get_chat_by_id("b").message_list[1].id)
    try:
        assert idle(window) and not sync.dirty()
        yield window, sync, target, commands
    finally:
        sync.shutdown()
        window.close()
        window.deleteLater()
        QTest.qWait(20)


def test_main_toolbar_assets_and_status(viewer, monkeypatch):
    window, _, _, _ = viewer
    open_library = Mock()
    monkeypatch.setattr("multi_char_main.open_asset_library", open_library)
    row = window.top_layout
    assert [row.itemAt(i).widget() for i in (0, 1, 3, 4, 5, 7, 8)] == [
        window.btn_settings, window.btn_close, window.btn_save, window.btn_assets,
        window.play_bgm_btn, window.btn_fullscreen, window.btn_toggle_chat_panel]
    assert not window.btn_assets.icon().isNull()
    window.btn_assets.click()
    open_library.assert_called_once_with(window, window.bgm_player)
    message = "当前角色：" + "角色名" * 100
    window.handle_messages(message)
    assert window.messages_box.toolTip() == message
    assert len(window.messages_box.text()) < len(message)


def test_sidebar_refresh_and_delete_other_script(viewer, disk, monkeypatch):
    """右键删除非当前条目时，不能误删或重载正在展示的剧本。"""
    window, _, _, commands = viewer
    assert window.chat_manage_panel.isAncestorOf(window.btn_refresh)
    assert window.top_layout.indexOf(window.btn_refresh) == -1
    assert not hasattr(window, "btn_delete_chat")
    current = window.current_chat
    other = next(chat for chat in window.theater_chats() if chat is not current)
    other.name = "准备删除"
    window.refresh_chat_list()
    manager = window.chat_manager
    monkeypatch.setattr(manager, "save", partial(manager.save, disk))
    monkeypatch.setattr(QMenu, "exec_", lambda menu, pos: next(a for a in menu.actions() if a.text() == "删除"))
    prompts = []
    monkeypatch.setattr(QMessageBox, "exec_", lambda box: prompts.append(box.text()) or QMessageBox.Yes)
    item = window.chat_list.item(window.theater_chats().index(other))
    window.show_chat_list_menu(window.chat_list.visualItemRect(item).center())
    assert prompts == ["确定删除对话“准备删除”吗？"]
    assert window.current_chat is current and commands.empty()
    assert [chat.chat_id for chat in saved(disk).theater_chats()] == [current.chat_id]


@pytest.mark.parametrize("suffix", ["zip", "json"])
def test_sidebar_import_into_playback(viewer, disk, tmp_path, monkeypatch, suffix):
    """导入后重读共享存档，再经真实舞台消息投影检查换人、编排和录音。"""
    from chat.chat import _resolve_runtime_audio_path
    window, _, _, commands = viewer
    monkeypatch.setattr("chat.chat._project_root_dir", lambda: tmp_path)
    monkeypatch.setattr(window.chat_manager, "save", partial(window.chat_manager.save, disk))
    guest = SimpleNamespace(character_folder_name="C", character_name="C", live2d_json=None,
                            has_valid_voice_model=lambda: False)
    window.character_list.append(guest)
    monkeypatch.setattr("character.GetCharacterAttributes", lambda: SimpleNamespace(
        character_class_list=window.character_list))
    audio = tmp_path / "line.wav"
    with wave.open(str(audio), "wb") as stream:
        stream.setparams((1, 2, 16000, 0, "NONE", ""))
        stream.writeframes(bytes(32000))
    timeline = {"characters": {"C": {"motions": [{"at_ms": 100}], "expressions": []}}}
    scene = {"cast": ["C", "B"], "background": "day.png",
             "bgm": {"action": "play", "file": "day.wav"}}
    source = make_chat("source")
    source.meta.theater.character_0.character_id = "A"
    source.meta.theater.character_1.character_id = "B"
    source.meta.theater.extra_character_ids = ["C"]
    source.message_list.append(Message.from_dict(dict(character_name="C", speaker_id="C", text="换人",
        scene_before=scene, performance_timeline=timeline, audio_path=str(audio))))
    archive = tmp_path / f"script.{suffix}"
    ChatManager([source]).export_chats_to_backup([source.chat_id], archive)
    audio.unlink()
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *args: (str(archive), ""))
    notice = Mock()
    monkeypatch.setattr(QMessageBox, "information", notice)
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: pytest.fail(str(args[-1])))
    window.btn_import.click()
    assert "已导入 1 个小剧场" in notice.call_args.args[2]
    assert window.chat_list.count() == 3
    restored = saved(disk)
    assert restored.get_chat_by_id("private") is not None
    script = restored.theater_chats()[-1]
    assert script.chat_id not in ("source", "a", "b")
    assert script.meta.theater.extra_character_ids == ["C"]
    window.switch_chat(script)
    load = commands.get_nowait()
    assert load["action"] == "load"
    last = load["messages"][-1]
    assert last["scene_before"] == scene and last["performance_timeline"] == timeline
    assert [slot["character_name"] for slot in last["stage_slots"]["slots"]] == ["C", "B"]
    with wave.open(str(_resolve_runtime_audio_path(last["audio_path"])), "rb") as stream:
        assert stream.getnframes() == 16000


def test_live_and_reloaded_links(app):
    """详情与打开入口独立可点，重复通知不新增链接，失败记录没有打开入口。"""
    display = ChatDisplay(derive_theme_palette("#7799CC"))
    details, opened = [], []
    display.toolCallClicked.connect(details.append)
    display.theaterOpenClicked.connect(opened.append)
    result = dict(saved=True, chat_id="story", first_message_id="start")
    row = dict(tool_name="continue_theater_script", tool_call_id="call_1", status="completed",
               raw_result_content=json.dumps(result), result_content="甲续写了剧本《标题》\n摘要", ok=True)
    assert saved_target(row) == ("story", "start")
    display.append_tool_status_line("call_1", "正在保存")
    display.append("后续回复")
    for _ in range(2):
        display.append_tool_status_line("call_1", display.tool_record_status(row), theater_link=True)
    assert display.toPlainText().count("打开小剧场体验") == 1
    assert display.toPlainText().endswith("后续回复")
    for mode in ("live", "restored"):
        if mode == "restored":
            display.setHtml(display._render_tool_record_html(row))
        assert display._has_open_link(display.document().firstBlock(), "call_1")
        display.anchorClicked.emit(QUrl("toolcall:call_1"))
        display.anchorClicked.emit(QUrl("theater:call_1"))
    assert details == opened == ["call_1", "call_1"]
    for change in (dict(ok=False), dict(raw_result_content="{}"), dict(tool_name="web_search")):
        assert "打开小剧场" not in display._render_tool_record_html(dict(row, **change))
    display.close()


def test_active_ipc_rename_insert_and_no_autoplay(viewer, disk):
    """已打开实例收到 IPC 后按新位置定位，保留普通聊天，不额外启动或自动播放。"""
    window, sync, target, commands = viewer
    server = TheaterServer(sync)
    assert server.isListening()
    ordinary = window.chat_manager.get_chat_by_id("private")
    other = saved(disk)
    story = other.get_chat_by_id("b")
    story.name = "改过的标题"
    story.message_list.insert(0, Message.from_dict({"character_name": "A", "text": "插入"}))
    other.save(disk)
    launch = Mock()
    with ThreadPoolExecutor() as pool:
        task = pool.submit(send_open, target, disk, launch=launch)
        wait_for(task.done)
        assert task.result() == "ok"
    launch.assert_not_called()
    assert window.current_chat.name == "改过的标题"
    assert window._playback_highlight.index == 2
    assert window.chat_manager.get_chat_by_id("private") is ordinary
    load = commands.get_nowait()
    assert load["action"] == "load" and load["start_index"] == 2 and commands.empty()
    server.close()


@pytest.mark.parametrize("attr,value", [
    ("settings_dialog", object()), ("performance_editor", object()), ("_generation_context", object()),
    ("_audio_fill", object()), ("_editor_request", object()), ("_audio_regeneration", object()),
    ("_playback_pending", {"load"}), ("_playback_blocked_reasons", {"generation"}),
    ("_playback_status", {"busy": False, "auto": True}), ("_playback_status", {"busy": True, "single": True}),
    ("playback_idle_value", SimpleNamespace(value=False)), ("_bgm_phase", "in")])
def test_refuse_busy_without_replaying(viewer, attr, value):
    """编辑、播放、句间等待等状态收到定位一律拒绝，恢复后没有延迟切换。"""
    window, sync, target, commands = viewer
    old = getattr(window, attr)
    setattr(window, attr, value)
    results = []
    sync.open(target, results.append, lambda: True)
    setattr(window, attr, old)
    assert results == ["busy"] and sync.target is None and not sync.pending
    assert window.current_chat.chat_id == "a" and commands.empty()


def test_busy_during_read_and_passive_refresh(viewer, disk):
    """读档过程中开始编辑，主动请求作废，只在退出后补查新增列表。"""
    window, sync, target, commands = viewer
    current = window.current_chat
    other = saved(disk)
    other.add_chat(make_chat("extra"))
    other.save(disk)
    results = []
    sync.open(target, results.append, lambda: True)
    window._editor_request = {"kind": "edit"}
    wait_for(lambda: bool(results))
    assert results == ["busy"] and sync.pending
    window._editor_request = None
    wait_for(lambda: window.chat_manager.get_chat_by_id("extra") is not None)
    assert current is window.current_chat and commands.empty()


def test_activation_manual_and_current_position(viewer, disk):
    """激活后按原句恢复当前剧本位置，普通聊天变化不重装舞台。"""
    window, sync, target, commands = viewer
    other = ChatManager.load(disk)
    other.write_scope = ChatType.SINGLE_CHARACTER
    other.get_chat_by_id("private").name = "普通变化"
    other.save(disk)
    sync.eventFilter(window, QEvent(QEvent.WindowActivate))
    wait_for(lambda: sync.last is not None)
    assert commands.empty()
    window._playback_highlight.index = 1
    other = saved(disk)
    other.get_chat_by_id("a").message_list.insert(0, Message.from_dict({"character_name": "A", "text": "前插"}))
    other.save(disk)
    from ui_small_theater.archive_sync import signature
    sync.last = signature(disk)
    window.btn_refresh.click()
    wait_for(lambda: not commands.empty())
    assert commands.get()["start_index"] == 2
    assert window.current_chat.message_list[2].text == "a1"


def test_dirty_and_corrupt_keep_local_state(viewer, disk, monkeypatch):
    """草稿不可被覆盖，用户取消刷新或磁盘损坏时保留当前对象及基线。"""
    window, sync, target, commands = viewer
    old = window.chat_manager._theater_baseline.copy()
    window.current_chat.name = "未保存"
    reply = []
    sync.open(target, reply.append, lambda: True)
    assert reply == ["busy"]
    question = Mock(return_value=QMessageBox.Cancel)
    monkeypatch.setattr(QMessageBox, "question", question)
    sync.refresh()
    wait_for(lambda: question.called)
    disk.write_text("{", encoding="utf8")
    sync.refresh()
    wait_for(lambda: not sync.pending and sync.future is None)
    assert window.current_chat.name == "未保存" and commands.empty()
    assert window.chat_manager._theater_baseline == old


def test_deleted_line_and_deleted_target(viewer, disk):
    """同名不会误跳，失去原句可打开剩余内容，剧本删除后不再定位。"""
    window, sync, target, commands = viewer
    other = saved(disk)
    del other.get_chat_by_id("b").message_list[1]
    other.save(disk)
    results = []
    sync.open(target, results.append, lambda: True)
    wait_for(lambda: bool(results))
    assert results == ["line_missing"] and commands.get_nowait()["start_index"] == 0
    window._playback_pending.clear()
    window._playback_status = {"busy": False}
    other.chat_list.remove(other.get_chat_by_id("b"))
    other.save(disk)
    sync.open(target, results.append, lambda: True)
    wait_for(lambda: len(results) == 2)
    assert results[-1] == "missing" and window.current_chat.chat_id == "a"
    assert window.chat_manager.get_chat_by_id("b") is None


def test_cold_launch_once_and_handshake(viewer, disk):
    """首次启动参数带定位目标，启动回执不会再装载相同剧本。"""
    window, sync, target, commands = viewer
    launched = Queue()
    def launch(argv, cwd):
        """拦截进程创建并把参数交给当前 Qt 线程模拟启动。"""
        launched.put(startup_target(argv))
        return SimpleNamespace(poll=lambda: None)
    with ThreadPoolExecutor() as pool:
        task = pool.submit(send_open, target, disk, launch=launch, timeout=3)
        wait_for(lambda: not launched.empty())
        initial = launched.get_nowait()
        assert initial == target
        server = TheaterServer(sync, initial, locate(window, initial))
        wait_for(task.done)
        assert task.result() == "ok" and launched.empty()
        assert commands.get_nowait()["start_index"] == 1 and commands.empty()
        server.close()


def test_starting_instance_and_missing_archive(disk):
    """租约存在但 IPC 尚未就绪时不再拉起进程；历史目标已删除时也不启动。"""
    launch = Mock()
    lease = acquire_runtime_lock(disk.parents[1], "theater")
    try:
        assert send_open(("id", "a", "line"), disk, launch=launch, timeout=.3) == "failed"
    finally:
        lease.release()
    assert send_open(("id", "removed", "line"), disk, launch=launch) == "missing"
    launch.assert_not_called()


@pytest.mark.parametrize("busy", [False, True])
def test_separate_client_process(viewer, disk, busy):
    """独立解释器发起真实 IPC，空闲时从最小化恢复，忙碌时保持窗口与剧本不变。"""
    import subprocess
    import sys
    from pathlib import Path

    window, sync, target, commands = viewer
    window.showMinimized()
    window._playback_status["auto"] = busy
    server = TheaterServer(sync)
    assert server.isListening()
    # 若通道意外失效，也不允许此测试启动用户的真实小剧场。
    source = (
        "import sys,json;from pathlib import Path;from PyQt5.QtCore import QCoreApplication;"
        "from ui_qt.theater_link import send_open;app=QCoreApplication([]);"
        "print(send_open(json.loads(sys.argv[1]),Path(sys.argv[2]),launch=None,timeout=3))"
    )
    cmd = [sys.executable, "-B", "-X", "utf8", "-c", source, json.dumps(target), str(disk)]
    with ThreadPoolExecutor() as pool:
        job = pool.submit(subprocess.run, cmd, cwd=Path(__file__).resolve().parents[1],
                          text=True, capture_output=True, timeout=15, check=True)
        wait_for(job.done, 16)
        assert job.result().stdout.strip() == ("busy" if busy else "ok")
    assert window.isMinimized() == busy
    if busy:
        window._playback_status["auto"] = False
        QTest.qWait(600)
        assert commands.empty() and window.current_chat.chat_id == "a"
    else:
        assert commands.get_nowait()["start_index"] == 1
        assert window.current_chat.chat_id == "b" and commands.empty()
    server.close()


def test_starting_server_accepts_without_duplicate_launch(viewer, disk):
    """持有启动锁但稍后才监听的实例应接收原请求，不能再拉起一个进程。"""
    window, sync, target, commands = viewer
    lease = acquire_runtime_lock(disk.parents[1], "theater")
    launch = Mock()
    try:
        with ThreadPoolExecutor() as pool:
            job = pool.submit(send_open, target, disk, launch=launch, timeout=4)
            QTest.qWait(350)
            server = TheaterServer(sync)
            wait_for(job.done)
            assert job.result() == "ok" and window.current_chat.chat_id == "b"
            server.close()
        launch.assert_not_called()
    finally:
        lease.release()


@pytest.mark.parametrize("change", ["disconnected", "dirty", "replaced"])
def test_recheck_after_background_read(viewer, disk, change):
    """读完但尚未应用时，断开、编辑、磁盘更新都不能让旧请求切换剧本。"""
    window, sync, target, commands = viewer
    results = []
    connected = True
    sync.open(target, results.append, lambda: connected)
    sync.future.result(timeout=5)
    if change == "disconnected":
        connected = False
    elif change == "dirty":
        window.current_chat.name = "保留草稿"
    else:
        other = saved(disk)
        other.get_chat_by_id("b").name = "更新的标题"
        other.save(disk)
    wait_for(lambda: bool(results))
    assert results == ["busy" if change == "dirty" else "failed"]
    if change == "replaced":
        wait_for(lambda: window.chat_manager.get_chat_by_id("b").name == "更新的标题")
    if change == "dirty":
        assert window.current_chat.name == "保留草稿"
    assert window.current_chat.chat_id == "a" and commands.empty()


@pytest.mark.parametrize("legacy", [False, True])
def test_summary_requires_explicit_reveal(app, legacy):
    """新旧成功记录默认隐藏剧情，展开及收起都不影响演出摘要。"""
    from PyQt5.QtWidgets import QCheckBox, QTextBrowser
    from qtUI import ToolCallInfoDialog

    raw = dict(saved=True, chat_id="b", first_message_id="first", summary="谜底是冰袋")
    text = "完成\n" + ("谜底是冰袋\n" if legacy else "") + "两句含动作"
    record = dict(tool_name="create_theater_script", status="completed", ok=True,
                  raw_result_content=json.dumps(raw), result_content=text)
    dialog = ToolCallInfoDialog(None, record, (440, 300))
    browser = dialog.findChild(QTextBrowser)
    checkbox = dialog.findChild(QCheckBox)
    for visible in (False, True, False):
        checkbox.setChecked(visible)
        assert ("谜底是冰袋" in browser.toPlainText()) == visible
        assert "两句含动作" in browser.toPlainText()
    dialog.close()


def test_saved_reply_error_only_for_same_turn():
    """剧本成功时单独解释收尾失败，不能遮住其他会话和下一轮的正常错误。"""
    from dp_local2 import DSLocalAndVoiceGen

    engine = DSLocalAndVoiceGen.__new__(DSLocalAndVoiceGen)
    engine.chat_manager = ChatManager([])
    queue = Queue()
    engine._theater_status(queue, "a", "turn", "call", "完成", {"saved": True})
    for chat_id, turn in (("a", "turn"), ("b", "turn"), ("a", "next")):
        engine._emit_turn_error(queue, chat_id, turn, "请求超时")
        message = queue.get_nowait()["message"]
        assert ("剧本已成功保存" in message) == ((chat_id, turn) == ("a", "turn"))


@pytest.mark.parametrize("batches", [0, 1, 3])
def test_remaining_batches_never_increase(batches):
    """两类导演均上报总量后显示剩余工作量，跳过动作导演也能正确计数。"""
    from chat.theater_submission import TheaterSubmission
    from theater_generation.types import StageProgressEvent

    reports = []
    session = SimpleNamespace(confirmed=None, cancelled=lambda: False, report=reports.append)
    job = TheaterSubmission(session, None)
    if not batches:
        job.progress(StageProgressEvent("performance_director", "skipped", ""))
    job.progress(StageProgressEvent("scene_director", "running", "", 0, 1))
    for i in range(batches + 1 if batches else 0):
        job.progress(StageProgressEvent("performance_director", "running", "", i, batches))
    job.progress(StageProgressEvent("scene_director", "done", "", 1, 1))
    assert reports == [f"正在编排舞台和动作…（剩余 {i} 批）" for i in range(batches + 1, 0, -1)]


def test_destroy_view_while_restoring_history(app):
    """历史重绘后立即清空或销毁窗口，不能再访问已被释放的滚动条。"""
    from PyQt5.QtCore import QCoreApplication
    from PyQt5 import sip

    display = ChatDisplay(derive_theme_palette("#7799CC"))
    display.render_chat(Chat(), preserve_scroll=False)
    timer = display._scroll_timer
    assert timer.isActive()
    display.clear_chat()
    assert not timer.isActive()
    display.render_chat(Chat())
    display.deleteLater()
    QCoreApplication.sendPostedEvents(display, QEvent.DeferredDelete)
    assert sip.isdeleted(timer)
    QTest.qWait(30)
