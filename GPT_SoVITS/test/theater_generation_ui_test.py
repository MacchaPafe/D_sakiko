"""小剧场生成配置页离线交互回归。"""
import os
from time import monotonic
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PyQt5.QtCore import Qt
from PyQt5.QtGui import QInputMethodEvent
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QLabel, QMessageBox, QPushButton, QTableWidgetSelectionRange

from chat.chat import Chat, ChatManager, ChatType, Message, SmallTheaterPromptGenerator
from live2d_support.theater_cast import TheaterCast
from theater_generation.types import CreationDraft
from ui_small_theater.generation import GenerationDialog


@pytest.fixture(scope="module")
def app():
    """测试共用一个 Qt 事件循环。"""
    return QApplication.instance() or QApplication([])


def make_dialog(app, existing=True, line_count=4, draft=None):
    """用未安装模型的虚拟演员构建含可选场景行的剧本。"""
    names = ["甲", "乙", "丙", "丁", "戊"] + [f"长名称演员{i}" for i in range(15)]
    actors = [SimpleNamespace(character_folder_name=f"actor{i}", character_name=name, live2d_json=None,
                              character_description="人设", has_valid_voice_model=Mock(return_value=True))
              for i, name in enumerate(names)]
    lines = [Message.from_dict(dict(character_name="甲", text="旧台词", translation="中文",
                                    scene_before={"background": "room.png"} if i == 1 else {}))
             for i in range(line_count)] if existing else []
    chat = Chat("测试", SmallTheaterPromptGenerator(names[:2]), ChatType.SMALL_THEATER, message_list=lines)
    chat.meta.theater.direction_id = "band"
    roster = TheaterCast(chat, names[:2], actors, "screen")
    dialog = GenerationDialog(None, roster, background="room.png", music=None, draft=draft)
    dialog.show()
    app.processEvents()
    return dialog


def wait_until(predicate, timeout=5):
    """等待真实工作线程返回，同时让 Qt 消费排队事件。"""
    end = monotonic() + timeout
    while not predicate() and monotonic() < end:
        QTest.qWait(10)
    assert predicate()


def connected_dialog(app, tmp_path, existing=True, persisted=True):
    """接入实际服务和独立存档，仅替换模型网络传输。"""
    from .theater_pipeline_test import Offline, line

    dialog = make_dialog(app, existing)
    offline = Offline(tmp_path)
    offline.answers["writer"] = [line("actor0"), line("actor1")]
    dialog.manager = ChatManager([dialog.roster.chat], write_scope=ChatType.SMALL_THEATER)
    dialog.archive = tmp_path / "archive.json"
    if persisted:
        dialog.manager.save(dialog.archive)
    dialog.service_factory = lambda: offline.service
    return dialog, offline


@pytest.mark.parametrize("mode,expected,first", [
    ("empty", 2, 0), ("continue", 6, 4), ("rewrite", 5, 1), ("create", 2, 0),
])
def test_progress_commit_modes(app, tmp_path, monkeypatch, mode, expected, first):
    """四个入口都走真实模板、并行导演、台词预览及落盘，初始空档允许首次写入。"""
    existing = mode != "empty"
    dialog, offline = connected_dialog(app, tmp_path, existing, persisted=existing)
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.Yes)
    if existing:
        dialog.show_mode(mode)
    form = dialog.pages.currentWidget().widget()
    if mode == "rewrite":
        form.lines.selectRow(1)
    assert form.title_edit.text() == "测试"
    form.title_edit.setText("  排练室的雨  ")
    form.idea.setPlainText("排练室里")
    offline.delay["scene_director"] = .25
    dialog.submit.click()
    page = dialog.progress
    wait_until(lambda: "尚未保存" in page.preview_note.text())
    assert page.reader.toPlainText().count("好") == 2
    assert dialog.saved is None and page.state == "running"
    wait_until(lambda: page.state == "done")
    assert page.rows["performance_director"].icon.status == "skipped"
    assert page.rows["validator"].icon.status == "done"
    saved = dialog.saved
    assert saved.chat is dialog.manager.chat_list[0]
    assert saved.chat.chat_id == dialog.roster.chat.chat_id
    assert dialog.roster.chat.name == "测试"
    assert saved.chat.name == ChatManager.load(dialog.archive).chat_list[0].name == "排练室的雨"
    messages = ChatManager.load(dialog.archive).chat_list[0].message_list
    assert len(messages) == expected
    assert tuple(m.id for m in messages[first:first + 2]) == saved.new_message_ids
    page.action.click()
    assert dialog.result() == dialog.Accepted


def test_chat_creation_returns_only_confirmed_draft(app, tmp_path):
    """新建可撤换前两人，确认只返回请求，交稿成功后才创建去重的存档。"""
    from .theater_pipeline_test import Offline, line

    draft = CreationDraft("create", ("actor0", "actor1", "actor1"), "雨天", "初稿", "daily", "long")
    dialog = make_dialog(app, existing=False, draft=draft)
    form = dialog.pages.currentWidget().widget()
    assert dialog.modes is None and not form.audio.isVisible()
    assert form.idea.toPlainText() == "初稿" and form.title_edit.text() == "雨天"
    assert form.roles == ["actor0", "actor1"]
    form.role_buttons["actor0"].click()
    dialog.submit.click()
    assert dialog.confirmed_request is None and "两位" in dialog.info.text()
    form.add_role("actor2")
    form.idea.setPlainText("修改后的想法")
    form.title_edit.setText("雨夜")
    dialog.submit.click()
    request = dialog.confirmed_request
    assert dialog.result() == dialog.Accepted and dialog.progress is None and dialog.saved is None
    assert request.idea == "修改后的想法" and request.length == "long" and request.direction_id == "daily"
    assert request.opening.cast == ("actor1", "actor2")
    assert dialog.roster.chat.name == "测试" and not dialog.roster.chat.message_list
    existing = Chat("雨夜", SmallTheaterPromptGenerator(["甲", "乙"]), ChatType.SMALL_THEATER)
    manager = ChatManager([existing], write_scope=ChatType.SMALL_THEATER)
    archive = tmp_path / "archive.json"
    manager.save(archive)
    result = Offline(tmp_path).service.direct_submitted_script(request, [line("actor2")])
    saved = dialog.edit.commit(manager, archive, request, result)
    assert saved.chat.name == "雨夜（2）"
    assert [chat.name for chat in ChatManager.load(archive).chat_list] == ["雨夜", "雨夜（2）"]


@pytest.mark.parametrize("existing", [False, True])
def test_chat_continuation_keeps_target_and_old_roles(app, existing):
    """空档也能续写，保留原角色并允许用户撤回新角色和修改标题。"""
    draft = CreationDraft("continue", characters=("actor2",), idea="继续")
    dialog = make_dialog(app, existing=existing, draft=draft)
    form = dialog.pages.currentWidget().widget()
    assert dialog.modes is None and form.title_edit.text() == "测试"
    form.remove_role("actor0")
    form.remove_role("actor2")
    form.title_edit.setText("新标题")
    dialog.submit.click()
    request = dialog.confirmed_request
    assert request.title == "新标题" and request.idea == "继续"
    assert [role.character_id for role in request.roles] == ["actor0", "actor1"]
    assert request.direction_id == "band" and request.length == "short"
    assert len(request.existing_messages) == (4 if existing else 0)
    assert not dialog.edit.creating and dialog.roster.chat.name == "测试"


def test_blank_chat_draft_and_sakiko_form(app, monkeypatch):
    """主聊天可以从空名单开始，替换祥子形态变更能力提示，原剧本不受影响。"""
    from ui_small_theater import generation

    chat = Chat(type_=ChatType.SMALL_THEATER)
    actors = [SimpleNamespace(character_folder_name=key, character_name=name, live2d_json=None,
                              character_description="", has_valid_voice_model=Mock(return_value=True))
              for key, name in (("sakiko", "祥子"), ("actor1", "乙"))]
    roster = TheaterCast(chat, [], actors, "screen")
    # 两种形态用不同的动作可用性，检测是否错误复用了上一形态的缓存。
    monkeypatch.setattr(generation, "theater_default_model",
                        lambda role, path, form: "white.json" if form == "white" else None)
    catalog = SimpleNamespace(version="v3", prompt_projection=lambda: {"motions": ["nod"]})
    monkeypatch.setattr(generation, "load_performance_catalog", lambda path: catalog)
    dialog = GenerationDialog(None, roster, background="room.png", music=None,
                              draft=CreationDraft("create", sakiko_form="white"))
    form = dialog.pages.currentWidget().widget()
    assert form.roles == [] and form.form_row.isHidden()
    form.add_role("sakiko")
    form.add_role("actor1")
    assert not form.form_row.isHidden() and form.motion.isEnabled()
    form.sakiko.group.buttons()[0].click()
    assert not form.motion.isEnabled()
    form.sakiko.group.buttons()[1].click()
    form.idea.setPlainText("雨天")
    dialog.submit.click()
    assert dialog.confirmed_request.sakiko_form == "white"
    assert dialog.confirmed_request.title == "祥子与乙 · 雨天"
    assert chat.get_character_form() == "black"


def test_dismiss_chat_form_without_creating_archive(app):
    """关闭预填页时不应返回可执行的请求或修改旧记录。"""
    dialog = make_dialog(app, draft=CreationDraft("continue"))
    form = dialog.pages.currentWidget().widget()
    form.title_edit.setText("不提交")
    dialog.reject()
    assert dialog.confirmed_request is None and dialog.saved is None
    assert dialog.roster.chat.name == "测试"


def test_progress_cancel_while_confirming(app, tmp_path, monkeypatch):
    """在取消确认框内收到成功结果时先暂存，用户确定取消后不能写盘。"""
    dialog, offline = connected_dialog(app, tmp_path)
    original = dialog.archive.read_bytes()
    form = dialog.pages.currentWidget().widget()
    form.title_edit.setText("取消的改名")
    form.idea.setPlainText("保留草稿")
    dialog.submit.click()
    page = dialog.progress

    def confirm(*args):
        """模拟用户一直等到导演已经完成才确认取消。"""
        wait_until(lambda: page.deferred is not None)
        assert dialog.archive.read_bytes() == original
        return QMessageBox.Yes

    monkeypatch.setattr(QMessageBox, "question", confirm)
    QTest.keyClick(dialog, Qt.Key_Escape)
    assert dialog.progress is None and form.idea.toPlainText() == "保留草稿"
    assert dialog.archive.read_bytes() == original and dialog.saved is None
    dialog.close()


def test_progress_cancel_and_restart(app, tmp_path, monkeypatch):
    """慢请求按单批计时，取消后立即重开时前一轮结果不能进入新页面或存档。"""
    dialog, offline = connected_dialog(app, tmp_path)
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.Yes)
    offline.delay["scene_director"] = 1
    dialog.submit.click()
    page = dialog.progress
    wait_until(lambda: page.rows["scene_director"].icon.status == "running" and page.requests)
    page.started -= 35
    page.tick()
    assert not page.notice.text()
    for key in page.requests:
        page.requests[key] -= 31
    page.tick()
    assert "耐心等待" in page.notice.text()
    page.action.click()
    assert dialog.progress is None
    offline.delay.clear()
    dialog.submit.click()
    wait_until(lambda: dialog.progress.state == "done" and not offline.active)
    assert len(ChatManager.load(dialog.archive).chat_list[0].message_list) == 6
    dialog.close()


def test_progress_saving_cannot_close(app, tmp_path, monkeypatch):
    """写盘期间禁用取消、Esc 和窗口关闭，完成后才能退出。"""
    from threading import Event
    import chat.theater_script_store as storage

    dialog, offline = connected_dialog(app, tmp_path)
    release = Event()
    write = storage.write_document

    def delayed_write(*args):
        """模拟慢磁盘，让主线程有机会处理用户操作。"""
        assert release.wait(5)
        write(*args)

    monkeypatch.setattr(storage, "write_document", delayed_write)
    dialog.submit.click()
    page = dialog.progress
    try:
        wait_until(lambda: page.state == "saving")
        assert not page.action.isEnabled()
        QTest.keyClick(dialog, Qt.Key_Escape)
        dialog.close()
        assert dialog.isVisible() and dialog.saved is None
    finally:
        release.set()
    wait_until(lambda: page.state == "done")
    dialog.close()


def test_progress_save_and_director_retry(app, tmp_path, monkeypatch):
    """写盘失败只补存，降级后重试只触发失败导演，不重复写入续写内容。"""
    import chat.theater_script_store as storage

    dialog, offline = connected_dialog(app, tmp_path)
    original = dialog.archive.read_bytes()
    offline.answers["scene_director"] = "bad"
    with monkeypatch.context() as patch:
        patch.setattr(storage, "write_document", Mock(side_effect=PermissionError("暂时只读")))
        dialog.submit.click()
        page = dialog.progress
        wait_until(lambda: page.state == "save_error")
        assert dialog.saved is None and dialog.archive.read_bytes() == original
    page.action.click()
    wait_until(lambda: page.state == "done")
    row = page.rows["scene_director"]
    assert row.retry.isVisible() and row.icon.status == "degraded"
    ids = dialog.saved.new_message_ids
    # 再次失败或主动取消时，不能重复发布已保存的兜底版。
    original = dialog.archive.read_bytes()
    row.retry.click()
    wait_until(lambda: page.state == "done")
    assert row.retry.isVisible() and dialog.archive.read_bytes() == original
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.Yes)
    offline.delay["scene_director"] = .5
    row.retry.click()
    wait_until(lambda: offline.active)
    page.action.click()
    wait_until(lambda: not offline.active)
    assert row.retry.isVisible() and dialog.archive.read_bytes() == original
    offline.delay.clear()
    offline.answers["scene_director"] = {}
    row.retry.click()
    wait_until(lambda: page.state == "done")
    assert not row.retry.isVisible() and row.icon.status == "done"
    assert dialog.saved.new_message_ids == ids
    assert offline.counts() == {"writer": 1, "scene_director": 4}
    assert len(ChatManager.load(dialog.archive).chat_list[0].message_list) == 6
    dialog.close()
    assert dialog.result() == dialog.Accepted


def test_progress_writer_failure_and_conflict(app, tmp_path):
    """编剧失败可重新生成，同剧本外部变更则停止覆盖且不提供重试。"""
    dialog, offline = connected_dialog(app, tmp_path)
    dialog.pages.currentWidget().widget().title_edit.setText("不应保存")
    answer = offline.answers["writer"]
    offline.answers["writer"] = "bad"
    dialog.submit.click()
    page = dialog.progress
    wait_until(lambda: page.state == "failed")
    assert page.back.isVisible() and page.action.text() == "重新生成"
    other = ChatManager.load(dialog.archive)
    other.chat_list[0].message_list[0].text = "来自另一窗口"
    other.save(dialog.archive)
    original = dialog.archive.read_bytes()
    offline.answers["writer"] = answer
    page.action.click()
    wait_until(lambda: page.state == "conflict")
    assert not page.back.isVisible() and page.action.text() == "关闭窗口"
    assert dialog.archive.read_bytes() == original and dialog.saved is None
    assert dialog.roster.chat.name == ChatManager.load(dialog.archive).chat_list[0].name == "测试"
    dialog.close()


def test_continuation_reads_full_script_and_keeps_position(app):
    """右栏首次展示末句，回看前文后切换页面不会丢失阅读位置或草稿。"""
    dialog = make_dialog(app, line_count=60)
    try:
        form = dialog.pages.currentWidget().widget()
        assert form.script.isReadOnly()
        assert form.script.toPlainText().count("中文") == 60
        assert abs(form.script.width() - form.idea.width()) <= 1
        bar = form.script.verticalScrollBar()
        # Qt 可能保留几像素的文档底边距，只要求最后一行完整可见。
        assert bar.maximum() > 0
        assert form.script.viewport().rect().contains(form.script.cursorRect())
        bar.setValue(0)
        form.idea.setPlainText("接着写")
        dialog.show_mode("rewrite")
        dialog.show_mode("continue")
        app.processEvents()
        assert bar.value() == 0
        assert form.idea.toPlainText() == "接着写"
    finally:
        dialog.close()


def test_card_selection_and_undo(app):
    """点卡片后可一步恢复多行输入，修改、撤销和换批同步选中标记。"""
    dialog = make_dialog(app, False)
    try:
        form = dialog.pages.currentWidget().widget()
        draft = "第一行\n第二行"
        form.idea.setPlainText(draft)
        tile = form.cards[0]
        QTest.mouseClick(tile, Qt.LeftButton)
        assert tile.check.isVisible()
        QTest.keyClick(form.idea, Qt.Key_Z, Qt.ControlModifier)
        QTest.keyRelease(form.idea, Qt.Key_Control)
        assert form.idea.toPlainText() == draft
        assert not tile.check.isVisible()
        form.idea.redo()
        assert tile.check.isVisible()
        form.idea.insertPlainText("！")
        assert not tile.check.isVisible()
        text = form.idea.toPlainText()
        form.shuffle()
        QTest.qWait(220)
        assert form.fade.currentValue() == 1.0
        assert form.idea.toPlainText() == text
        assert not any(card.check.isVisible() for card in form.cards)
    finally:
        dialog.close()


def test_inline_help_follows_modes_without_resetting_draft(app):
    """帮助开关同步已创建与延迟创建的页签，切换时保留输入和选区。"""
    dialog = make_dialog(app)
    try:
        first = dialog.pages.currentWidget().widget()
        first.idea.setPlainText("回排练室")
        assert not any(note.isVisible() for note in first.findChildren(QLabel, "guide"))
        dialog.help_toggle.click()
        assert dialog.help_toggle.text() == "隐藏帮助"
        assert any(note.isVisible() for note in first.findChildren(QLabel, "guide"))
        dialog.modes.group.buttons()[1].click()
        rewrite = dialog.pages.currentWidget().widget()
        assert any(note.isVisible() for note in rewrite.findChildren(QLabel, "guide"))
        rewrite.lines.selectRow(1)
        dialog.help_toggle.click()
        assert rewrite.lines.selectedRanges()[0].topRow() == 1
        assert all(note.isHidden() for note in dialog.findChildren(QLabel, "guide"))
        assert first.idea.toPlainText() == "回排练室"
    finally:
        dialog.close()


def test_empty_form_cards_and_settings(app):
    """检查空档直达、零输入、可用资源、切换卡池与多人提示。"""
    dialog = make_dialog(app, False)
    try:
        assert dialog.modes is None
        form = dialog.pages.currentWidget().widget()
        assert not form.motion.isEnabled() and not form.motion.isChecked()
        assert not form.audio.isChecked() and not form.toggle.isChecked()
        assert not form.build_request("room.png", None).idea
        QTest.mouseClick(form.cards[0], Qt.LeftButton)
        text = form.idea.toPlainText()
        assert text and text == form.cards[0].text()
        dialog.supported["actor2"] = True
        for i in range(2, 5):
            form.add_role(f"actor{i}")
        assert form.motion.isChecked() and "丙" in form.help.toolTip()
        assert form.hint.isVisible() and form.idea.toPlainText() == text
        form.toggle.click()
        form.actor.setCurrentIndex(2)
        form.styles["actor2"][1].setText("慢慢说")
        assert form.audio.isEnabled()
        form.audio.click()
        form.length.group.buttons()[2].click()
        assert "合成" in form.hint.text()
        request = form.build_request("room.png", None)
        assert request.roles[2].talk_style == "慢慢说" and request.length == "long"
        assert dialog.roster.role_ids() == ["actor0", "actor1"]
        form.remove_role("actor2")
        assert not form.motion.isEnabled()
        form.add_role("actor2")
        assert form.styles["actor2"][1].text() == "慢慢说"
        for i in range(5, 19):
            form.add_role(f"actor{i}")
        app.processEvents()
        assert form.add_button.isVisible()
        assert form.add_button.geometry().bottom() < form.add_button.parent().height()
        assert form.add_button.y() > form.role_buttons["actor0"].y()
    finally:
        dialog.close()


def test_japanese_mentions_use_chinese_labels(app):
    """日文名命中下载提醒和加入提醒，中日文混写不重复，加入后不再提示。"""
    dialog = make_dialog(app, False)
    try:
        form = dialog.pages.currentWidget().widget()
        form.idea.setPlainText("仲町あられ")
        form.refresh_mentions()
        assert form.mention_matches == [("阿拉蕾", None)]
        form.roster.characters["actor2"].character_name = "阿拉蕾"
        for text in ("あられ", "阿拉蕾", "阿拉蕾和あられ"):
            form.idea.setPlainText(text)
            form.refresh_mentions()
            assert form.mentions.count() == 1
            row = form.mentions.itemAt(0).widget()
            assert any("可能提到了还没加入剧本的角色「阿拉蕾」" in item.text()
                       for item in row.findChildren(QLabel))
        row.findChild(QPushButton).click()
        assert "actor2" in form.roles
        assert form.mentions.count() == 0
    finally:
        dialog.close()


def test_mentions_wait_for_ime_and_keep_existing_rows(app):
    """连续拼音输入期间不改动布局，选字后仅在命中名单变化时更新提醒。"""
    dialog = make_dialog(app, False)
    try:
        form = dialog.pages.currentWidget().widget()
        form.idea.setFocus()
        form.idea.insertPlainText("丙")
        # 模拟刚打完角色名就接着打字，候选词停留时间超过提醒的防抖间隔。
        app.sendEvent(form.idea, QInputMethodEvent("h", []))
        QTest.qWait(240)
        assert form.mentions.count() == 0
        app.sendEvent(form.idea, QInputMethodEvent("he", []))
        commit = QInputMethodEvent()
        commit.setCommitString("和")
        app.sendEvent(form.idea, commit)
        QTest.qWait(240)
        assert form.idea.toPlainText() == "丙和"
        assert form.mentions.count() == 1
        row = form.mentions.itemAt(0).widget()
        app.sendEvent(form.idea, QInputMethodEvent("wo", []))
        QTest.qWait(240)
        assert form.mentions.itemAt(0).widget() is row
        commit = QInputMethodEvent()
        commit.setCommitString("我")
        app.sendEvent(form.idea, commit)
        QTest.qWait(240)
        assert form.idea.toPlainText() == "丙和我"
        assert form.mentions.itemAt(0).widget() is row
        form.idea.clear()
        QTest.qWait(240)
        assert form.mentions.count() == 0
    finally:
        dialog.close()


def test_modes_keep_drafts_and_protect_archive(app, monkeypatch):
    """校验角色提醒、连续区间、同页草稿和拒绝覆盖时的原档保护。"""
    dialog = make_dialog(app)
    original = dialog.roster.chat.to_dict()
    try:
        more, rewrite, reset = dialog.modes.group.buttons()
        first = dialog.pages.currentWidget().widget()
        assert first.direction == "band" and first.length.group.checkedButton().property("key") == "short"
        first.idea.setPlainText("丙和立希")
        QTest.qWait(240)
        assert first.mentions.count() == 1
        first.mentions.itemAt(0).widget().findChild(QPushButton).click()
        assert first.roles[-1] == "actor2"
        assert first.mentions.itemAt(0).widget().findChild(QPushButton).text() == "打开资源下载器"
        rewrite.click()
        form = dialog.pages.currentWidget().widget()
        assert len(form.roles) == 2 and form.lines.columnCount() == 3
        dialog.submit.click()
        assert "连续" in dialog.info.text()
        form.lines.setRangeSelected(QTableWidgetSelectionRange(1, 0, 2, 2), True)
        form.idea.setPlainText("缩短一点")
        req = form.build_request("room.png", None)
        assert req.existing_messages[1]["scene_before"]["background"] == "room.png"
        assert (req.start_index, req.end_index, len(req.existing_messages)) == (1, 2, 4)
        reset.click()
        question = Mock(return_value=QMessageBox.No)
        monkeypatch.setattr(QMessageBox, "question", question)
        dialog.submit.click()
        question.assert_called_once()
        assert dialog.isVisible()
        more.click()
        assert first.idea.toPlainText() == "丙和立希"
        assert dialog.submit.text() == "开始续写"
        assert dialog.roster.chat.to_dict() == original
    finally:
        dialog.close()
