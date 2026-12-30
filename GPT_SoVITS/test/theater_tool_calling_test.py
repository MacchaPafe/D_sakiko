"""用临时存档、真实工具循环及 Qt 线程交互验证主聊天小剧场入口。"""
from __future__ import annotations

import json
import os
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from time import monotonic
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QWidget

from chat.chat import Chat, ChatManager, ChatType, Message, SmallTheaterPromptGenerator
from chat.theater_tools import TheaterTools, LIST, CREATE, CONTINUE
from chat.tool_calling import ToolCallRequest, ToolCallingAgentRuntime, ToolRegistry, register_theater_tools
from ui_small_theater.creation_confirmation import CreationConfirmation, CreationQuestion
from ui_small_theater.generation import GenerationDialog


@pytest.fixture(scope="module")
def app():
    """在主线程创建真实的 Qt 事件循环。"""
    return QApplication.instance() or QApplication([])


@pytest.fixture
def actors():
    """演员目录名与中文名必须严格区分。"""
    return [SimpleNamespace(character_folder_name=key, character_name=name, live2d_json=None,
                            character_description="角色资料", has_valid_voice_model=lambda: True)
            for key, name in zip(("actor0", "actor1", "actor2"), "甲乙丙")]


@pytest.fixture
def archive(tmp_path):
    """构造跨页的剧本、空档和一个永远不能被剧本工具读取的主会话。"""
    path = tmp_path / "archive.json"
    chats = [Chat("普通对话", chat_id="private")]
    for i in range(13):
        messages = [] if i == 1 else [Message.from_dict(dict(
            speaker_id="actor0", character_name="甲", text="秘密の台詞", translation="仅本轮阅读",
            audio_path="private.wav"))]
        chats.append(Chat(f"雨夜{i}", SmallTheaterPromptGenerator(["甲", "乙"]),
                          ChatType.SMALL_THEATER, message_list=messages, chat_id=f"id{i}"))
    manager = ChatManager(chats)
    manager.save(path)
    return path


def test_per_script_update_order_and_query_filters(archive, actors):
    """先全量过滤再分页，未修改剧本不受其他聊天写入的影响。"""
    session = TheaterTools("c", "t", "甲", actors, Mock(), lambda: False, archive)
    first = session.query({})
    assert first["total"] == 13 and len(first["scripts"]) == 10 and first["next_page"] == 2
    assert session.query({"page": 2})["next_page"] is None
    assert session.query({"title": "雨夜12", "character": "甲"})["total"] == 1
    assert session.query({"character": "actor1"})["total"] == 13
    assert session.query({"character": "丙"})["total"] == 0
    assert not session.query({"chat_id": "private"})["ok"]
    assert not session.query({"page": 0})["ok"]
    assert session.query({"chat_id": "id1"})["lines"] == []
    assert "仅本轮阅读" not in str(first) and first["scripts"][0]["updated_at"] is None
    manager = ChatManager.load(archive)
    manager.write_scope = ChatType.SMALL_THEATER
    manager.get_chat_by_id("id12").name = "重命名"
    manager.save(archive)
    recent = session.query({})["scripts"][0]
    assert recent["chat_id"] == "id12" and recent["updated_at"]
    manager.save(archive)
    assert session.query({})["scripts"][0] == recent


def test_runtime_read_is_transient(archive, actors):
    """正文可进入当前工具循环，界面、归档回调和跨轮记录只留概要。"""
    registry = ToolRegistry()
    confirm = Mock()
    register_theater_tools(registry, TheaterTools("c", "t", "甲", actors, confirm, lambda: False, archive))
    persisted = []

    def completion(**kwargs):
        """第一轮请求读取，第二轮验证主模型拿到纯正文后结束。"""
        assert [tool["function"]["name"] for tool in kwargs["tools"]] == [LIST]
        if kwargs["messages"]:
            text = kwargs["messages"][-1]["content"]
            assert "仅本轮阅读" in text and "private.wav" not in text
            message = {"content": "读完了"}
        else:
            message = {"content": "", "tool_calls": [
                {"id": "r1", "type": "function", "function": {"name": LIST, "arguments": '{"chat_id":"id0"}'}}]}
        return {"choices": [{"message": message}]}

    runtime = ToolCallingAgentRuntime(llm_completion=completion, tool_registry=registry,
                                      on_tool_result=persisted.append)
    try:
        result = runtime.run(model="test", messages=[], enabled_general_tools=frozenset({LIST}))
        assert result.final_content == "读完了" and "雨夜0" in persisted[0]["content"]
        assert "仅本轮阅读" not in str(persisted) + str(result.tool_execution_records)
        confirm.assert_not_called()
    finally:
        runtime._executor.shutdown(wait=True)


@pytest.mark.parametrize("args, expected", [
    ({"characters": ["甲"]}, "甲"), ({"characters": "actor0"}, "字符串数组"),
    ({"direction": "bad"}, "daily"), ({"length": "medium"}, "standard"),
    ({"sakiko_form": "dark"}, "black"), ({"premise": {}}, "premise"),
])
def test_invalid_application_and_one_prompt_limit(archive, actors, args, expected):
    """模型可以修正参数，但确认窗口一旦打开，驳回后也不能换工具再次申请。"""
    confirm = Mock(return_value=None)
    session = TheaterTools("c", "t", "甲", actors, confirm, lambda: False, archive)
    invalid = session.create(args)
    assert not invalid["ok"] and expected in invalid["message"] and not session.requested
    confirm.assert_not_called()
    assert not session.create({"characters": ["actor0", "actor1"]})["ok"]
    assert session.requested
    assert not session.extend({"chat_id": "id0"})["ok"]
    confirm.assert_called_once()


def test_retry_read_failure_and_corrupt_archive(archive, actors, monkeypatch):
    """短暂锁超时可恢复，损坏的存档不能靠改申请参数绕过。"""
    from filelock import Timeout
    from chat import theater_tools

    confirm = Mock(return_value=None)
    session = TheaterTools("c", "t", "甲", actors, confirm, lambda: False, archive)
    with monkeypatch.context() as context:
        context.setattr(theater_tools, "read_document", Mock(side_effect=Timeout("test.lock")))
        assert not session.extend({"chat_id": "id0"})["ok"] and not session.requested
    session.extend({"chat_id": "id0"})
    confirm.assert_called_once()
    archive.write_text("{", encoding="utf-8")
    broken = TheaterTools("c", "t2", "甲", actors, confirm, lambda: False, archive)
    assert "损坏" in broken.extend({"chat_id": "id0"})["message"]
    assert broken.requested and not broken.create({})["ok"]
    confirm.assert_called_once()


@pytest.mark.parametrize("batched", [False, True])
def test_application_retry_in_tool_loop(archive, actors, batched):
    """同一响应内修正或先查剧本再续写，状态事件均需指向正确的调用。"""
    confirm = Mock(return_value=None)
    reports = []
    session = TheaterTools("c", "t", "甲", actors, confirm, lambda: False, archive,
                           on_status=lambda *event: reports.append(event))
    registry = ToolRegistry()
    register_theater_tools(registry, session)

    def call(identifier, name, args):
        return {"id": identifier, "type": "function",
                "function": {"name": name, "arguments": json.dumps(args)}}

    def completion(**kwargs):
        messages = kwargs["messages"]
        if not messages:
            calls = [call("wrong", CONTINUE, {"chat_id": "private"})]
            if batched:
                calls.append(call("fixed", CONTINUE, {"chat_id": "id0"}))
        elif messages[-1]["tool_call_id"] == "wrong":
            assert "list_theater_scripts" in messages[-1]["content"]
            calls = [call("lookup", LIST, {"title": "雨夜0"})]
        elif messages[-1]["tool_call_id"] == "lookup":
            target = json.loads(messages[-1]["content"])["scripts"][0]["chat_id"]
            calls = [call("fixed", CONTINUE, {"chat_id": target})]
        else:
            assert messages[-1]["tool_call_id"] == "fixed"
            return {"choices": [{"message": {"content": "收到"}}]}
        return {"choices": [{"message": {"content": "", "tool_calls": calls}}]}

    runtime = ToolCallingAgentRuntime(llm_completion=completion, tool_registry=registry)
    try:
        result = runtime.run(model="test", messages=[], enabled_general_tools=frozenset({LIST, CONTINUE}))
    finally:
        runtime._executor.shutdown(wait=True)
    assert result.final_content == "收到" and result.tool_errors == 2
    assert [key for key, _, outcome in reports if outcome] == ["wrong", "fixed"]
    confirm.assert_called_once()
    assert confirm.call_args.args[0].roster.chat.chat_id == "id0"


@pytest.mark.parametrize("tool, args, expected", [
    (CREATE, {"characters": ["actor0", "anon", "愛音", "都子"]}, "软件包中缺少爱音、都子，无法创建指定剧本。"),
    (CONTINUE, {"chat_id": "id0", "add_characters": ["nonoka"]}, "软件包中缺少野乃花，无法续写指定剧本。"),
    (CONTINUE, {"chat_id": "id0"}, "软件包中缺少乙，无法续写指定剧本。"),
    (CREATE, {}, "软件包中可用角色不足两位，无法创建剧本。"),
])
def test_missing_cast_feedback(archive, actors, tool, args, expected):
    """缺人时只在前台解释安装步骤，主模型只收到事实，拼写问题不提示下载。"""
    confirm = Mock()
    if not args or args == {"chat_id": "id0"}:
        actors = actors[:1]
    reports, persisted = [], []
    session = TheaterTools("private", "turn", "甲", actors, confirm, lambda: False, archive,
                           on_status=lambda *event: reports.append(event))
    registry = ToolRegistry()
    register_theater_tools(registry, session)

    def completion(**kwargs):
        """先申请创作，再核对模型实际看到的结果。"""
        if not kwargs["messages"]:
            message = {"content": "", "tool_calls": [{"id": "apply", "type": "function",
                       "function": {"name": tool, "arguments": json.dumps(args)}}]}
        else:
            assert json.loads(kwargs["messages"][-1]["content"]) == {"ok": False, "message": expected}
            message = {"content": "收到"}
        return {"choices": [{"message": message}]}

    runtime = ToolCallingAgentRuntime(llm_completion=completion, tool_registry=registry,
                                      on_tool_result=persisted.append)
    try:
        runtime.run(model="test", messages=[], enabled_general_tools=frozenset({tool}))
    finally:
        runtime._executor.shutdown(wait=True)
    confirm.assert_not_called()
    assert not session.submission
    call_id, status, result = reports[-1]
    assert call_id == "apply" and result == {"ok": False, "message": expected}
    assert json.loads(persisted[-1]["content"]) == result
    assert status.startswith(expected) and "下载器" in status and "重启主程序" in status
    assert session.requested and not session.create({"characters": ["actor0", "actor1"]})["ok"]
    confirm.assert_not_called()


def test_desktop_turn_overlay(actors):
    """主聊天按轮次组装工具，保留世界书，且驳回不会影响下一轮。"""
    from dp_local2 import DSLocalAndVoiceGen

    engine = DSLocalAndVoiceGen.__new__(DSLocalAndVoiceGen)
    engine.confirm_theater_creation = Mock(return_value=None)
    engine.is_turn_cancelled = Mock(return_value=False)
    engine.character_list = actors
    assert engine._turn_tool_overlay(None, frozenset(), "c", "t", "甲") is None
    enabled = frozenset({CREATE})
    worldbook = Mock()
    hidden = ToolRegistry()
    hidden.register_tool("lookup", "查阅", {}, Mock(), channel="worldbook-hidden")
    worldbook.build_registry.return_value = hidden
    tools = engine._turn_tool_overlay(worldbook, enabled, "c", "t", "甲").with_enabled_general_tools(enabled)
    assert tools.has_tool("lookup") and tools.has_tool(CREATE)
    assert not tools.has_tool(CONTINUE) and not tools.has_tool(LIST)
    schema = json.dumps(tools.build_tools_schema(), ensure_ascii=False)
    assert "actor0" in schema and "甲" in schema
    call = ToolCallRequest("call", CREATE, {})
    tools.execute(call)
    tools.execute(call)
    engine.confirm_theater_creation.assert_called_once()
    engine._turn_tool_overlay(None, enabled, "c", "t2", "甲").execute(call)
    assert engine.confirm_theater_creation.call_count == 2
    assert engine.confirm_theater_creation.call_args.args[0].turn_id == "t2"


def wait_for(condition):
    """让 Qt 继续处理跨线程信号，测试超时只用于报告回归。"""
    end = monotonic() + 5
    while not condition() and monotonic() < end:
        QTest.qWait(10)
    assert condition()


@pytest.mark.parametrize("action", ["reject", "stale", "stop", "close", "create", "continue", "empty"])
def test_confirmation_round_trip(app, archive, actors, action):
    """工作线程发起申请，真实窗口完成两步确认；任何分支都不会写入剧本。"""
    window = QWidget()
    cancelled = Event()
    window.current_chat_id = "c"
    window.dp_chat = SimpleNamespace(is_turn_cancelled=lambda *_: cancelled.is_set())
    window.conversation_runtime = SimpleNamespace(matches=lambda event: event == {"chat_id": "c", "turn_id": "t"})
    bridge = CreationConfirmation(window)
    from llm.types import LLMConfig
    from theater_generation.service import GenerationService
    session = TheaterTools("c", "t", "甲", actors, bridge.confirm, cancelled.is_set, archive,
                           service_factory=lambda: GenerationService(LLMConfig("test", "model", "test")))
    registry = ToolRegistry()
    register_theater_tools(registry, session)
    original = archive.read_bytes()
    args = dict(premise="放学", length="long", direction="daily")
    if action in ("continue", "empty"):
        tool = CONTINUE
        args.update(chat_id="id1" if action == "empty" else "id0", add_characters=["actor2"])
    else:
        tool = CREATE
        args.update(characters=["actor0", "actor1"], title="雨夜")
    with ThreadPoolExecutor() as worker:
        future = worker.submit(registry.execute, ToolCallRequest("call", tool, args))
        try:
            wait_for(lambda: isinstance(bridge.dialog, CreationQuestion))
            box = bridge.dialog
            assert "甲" in box.question.text() and not box.isModal()
            if action == "stale":
                window.current_chat_id = "another"
            (box.decline if action == "reject" else box.agree).click()
            if action not in ("reject", "stale"):
                wait_for(lambda: isinstance(bridge.dialog, GenerationDialog))
                form = bridge.dialog.pages.currentWidget().widget()
                assert form.idea.toPlainText() == "放学" and form.direction == "daily"
                if action == "stop":
                    cancelled.set()
                elif action == "close":
                    bridge.dialog.reject()
                else:
                    form.title_edit.setText("已修改")
                    form.idea.setPlainText("新要求")
                    bridge.dialog.submit.click()
            wait_for(lambda: future.done() and bridge.dialog is None)
            payload = json.loads(future.result().model_content)
            if action in ("reject", "stale", "stop", "close"):
                assert not payload["ok"] and session.confirmed is None
            else:
                assert payload["ok"] and not payload["saved"]
                assert payload["title"] == "已修改" and payload["premise"] == "新要求"
                assert session.confirmed.edit.creating == (tool == CREATE)
                if tool == CONTINUE:
                    assert payload["characters"] == ["actor0", "actor1", "actor2"]
            assert archive.read_bytes() == original and not session.create({})["ok"]
        finally:
            bridge.shutdown()
            window.close()


def test_status_replaces_in_place(app):
    """当前进度与完成结果始终占据同一行，后方消息及其位置不受影响。"""
    from ui_qt.components.chat_display import ChatDisplay
    from ui_qt.theme import derive_theme_palette

    display = ChatDisplay(derive_theme_palette("#7799CC"))
    display.append_tool_status_line("job", "等待意愿")
    display.append("保留我")
    for text in ("编写中", "正在保存", "甲创建了新剧本《雨夜》"):
        display.append_tool_status_line("job", text)
        assert display.toPlainText().splitlines() == ["› " + text, "保留我"]
    display.close()


@pytest.mark.parametrize("case", ["create", "continue", "invalid", "correct", "conflict", "stopped", "degraded",
                                   "no_submit", "reply_error", "write_error", "same_response", "timeout", "missing",
                                   "retry_application"])
def test_desktop_submission_lifecycle(actors, archive, case, monkeypatch):
    """串联真实主聊天工具循环、存档、导演与状态事件，只有模型网络和用户点击使用替身。"""
    from queue import Queue
    from chat.theater_script_store import ScriptEdit
    from chat.theater_tools import ConfirmedCreation
    from chat.theater_draft import CORRECT, SUBMIT
    from dp_local2 import DSLocalAndVoiceGen
    from emotion_enum import EmotionEnum
    from llm.errors import LLMError
    from llm.types import LLMConfig, LLMResult
    from theater_generation.service import GenerationService
    from theater_generation.types import CreateScriptRequest, ContinueScriptRequest

    extending = case in {"continue", "conflict", "correct"}
    tool = CONTINUE if extending else CREATE
    queue = Queue()
    stopped = Event()
    engine = DSLocalAndVoiceGen.__new__(DSLocalAndVoiceGen)
    engine.chat_manager = ChatManager.load(archive)
    engine.chat_manager.write_scope = ChatType.SINGLE_CHARACTER
    save = engine.chat_manager.save
    engine.chat_manager.save = lambda: save(archive)
    engine.current_chat_id = "private"
    engine._session_tool_call_records = []
    chat = engine.current_chat
    chat.add_message(Message("User", "想看雨夜", "", EmotionEnum.HAPPINESS, ""))
    stages = []
    requests = []

    async def direct(request, config):
        """检测编剧没有被额外调用，并模拟导演网络异常。"""
        stages.append(request.cache_debug_phase)
        if case == "degraded":
            raise RuntimeError("不可用")
        return LLMResult(text="{}")

    def confirm(prompt):
        """用同一份目标快照模拟用户改名和修改灵感。"""
        edit = ScriptEdit.begin(prompt.roster.chat, creating=not extending)
        kind = ContinueScriptRequest if extending else CreateScriptRequest
        request = edit.request(kind, actors, background="", music=None, role_ids=["actor0", "actor1"],
                               title="雨夜0", idea="用户修改后的最终构想")
        return ConfirmedCreation(edit, request)

    def status(call_id, text, result):
        """模拟在入锁前停止，确保最后一次检查生效。"""
        if text == "正在保存…" and case == "stopped":
            stopped.set()
        engine._theater_status(queue, "private", "turn", call_id, text, result)

    session = TheaterTools("private", "turn", "甲", actors, confirm, stopped.is_set, archive,
                           service_factory=lambda: GenerationService(LLMConfig("offline", "test", timeout=180),
                                                                      transport=direct), on_status=status)
    overlay = ToolRegistry()
    register_theater_tools(overlay, session)

    def call(identifier, name, arguments):
        """构造供应商原生函数调用。"""
        return {"id": identifier, "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)}}

    def completion(**kwargs):
        """模拟申请、交稿、局部修稿和回复，观察每个阶段允许使用的工具。"""
        names = [item["function"]["name"] for item in kwargs["tools"]]
        requests.append(names)
        line = dict(speaker_id="other" if case == "invalid" else "actor0", text="雨です", translation="下雨了",
                    emotion="like", muted=False)
        if case == "correct":
            line.update(translation="", emotion="idle")
        elif case == "create":
            line.update(emotion="neutral", extra="ignore")
        submit = call("submit", SUBMIT, {"lines": [line], "summary": "雨夜相遇"})
        if case == "retry_application" and len(requests) == 1:
            calls = [call("wrong", tool, {"characters": ["actor0", "typo"]})]
        elif len(requests) == 1 or (case == "retry_application" and len(requests) == 2):
            assert names == [tool] and kwargs["timeout"] == 30
            assert "prelude" in kwargs["tools"][0]["function"]["parameters"]["required"]
            args = {"chat_id": "id0"} if extending else {}
            if case == "retry_application":
                assert "typo" in kwargs["messages"][-1]["content"]
                args["characters"] = ["actor0", "actor1"]
            if case == "missing":
                args["characters"] = ["actor0", "anon"]
            calls = [call("apply", tool, args)]
            if case == "same_response":
                calls.append(call("premature", SUBMIT, {"lines": [line], "summary": "不应写入"}))
        elif case == "missing":
            assert json.loads(kwargs["messages"][-1]["content"]) == {
                "ok": False, "message": "软件包中缺少爱音，无法创建指定剧本。"}
            return LLMResult(text="收到")
        elif names == [SUBMIT]:
            assert names == [SUBMIT] and kwargs["timeout"] == 180
            assert "prelude" not in kwargs["tools"][0]["function"]["parameters"]["properties"]
            assert "用户修改后的最终构想" in str(kwargs["messages"])
            if extending:
                assert "秘密の台詞" in str(kwargs["messages"])
            if case == "conflict":
                other = ChatManager.load(archive)
                other.write_scope = ChatType.SMALL_THEATER
                other.get_chat_by_id("id0").name = "手动修改"
                other.save(archive)
            if case == "write_error":
                monkeypatch.setattr("chat.theater_script_store.write_document", Mock(side_effect=OSError("写入失败")))
            if case == "timeout":
                raise LLMError("timeout", "请求超时")
            if case == "no_submit":
                return LLMResult(text="已完成")
            calls = [submit]
        elif names == [CORRECT]:
            assert case in {"invalid", "correct"} and len(requests) <= 4
            assert not stages and session.submission.result is None
            assert kwargs["timeout"] == 180 and "雨です" in str(kwargs["messages"])
            feedback = json.loads(kwargs["messages"][-1]["content"])
            assert feedback["status"] == "correction_required" and "第 1 句" in feedback["message"]
            fields = kwargs["tools"][0]["function"]["parameters"]["properties"]
            assert list(fields) == ["corrections"]
            correction = {"translation": "修正后的译文"} if case == "correct" else {"speaker_id": "other"}
            assert set(fields["corrections"]["items"]["properties"]) == {"line_number", *correction}
            calls = [call(f"fix{len(requests)}", CORRECT, {"corrections": [dict(line_number=1, **correction)]})]
        else:
            assert len(requests) == {"correct": 4, "invalid": 5, "retry_application": 4}.get(case, 3)
            assert names == [tool] and kwargs["timeout"] == 30
            assert "雨です" in str(kwargs["messages"])
            assert session.submission.result is not None
            if case == "reply_error":
                raise RuntimeError("收尾失败")
            return LLMResult(text="收到")
        result = LLMResult(tool_calls=calls, finish_reason="tool_calls",
                           content=[dict(type="tool-call", toolCallId=c["id"], toolName=c["function"]["name"],
                                         input=json.loads(c["function"]["arguments"])) for c in calls],
                           protocol={"content": calls})
        chat.record_model_response(result)
        return result

    def interim(text, calls, silent, response):
        """静默申请也要保留后续创作进度和最终链接。"""
        assert silent and not text
        for c in calls:
            engine._record_tool_call_started(queue, c.tool_call_id, c.name, c.arguments, -1)

    runtime = ToolCallingAgentRuntime(llm_completion=completion, tool_registry=ToolRegistry(),
                                      on_tool_result=engine._persist_tool_result)
    options = dict(model="tool-runtime", messages=[], llm_kwargs={"timeout": 30},
                   on_interim_message=interim, tool_overlay=overlay, enabled_general_tools=frozenset({tool}))
    try:
        if case in {"stopped", "no_submit", "reply_error", "timeout"}:
            with pytest.raises(RuntimeError if case == "reply_error" else LLMError):
                runtime.run(**options)
        else:
            result = runtime.run(**options)
            assert result.final_content == "收到"
    finally:
        runtime._executor.shutdown(wait=True)
    if case == "missing":
        from ui_qt.components.chat_display import ChatDisplay
        assert session.submission is None and not stages
        main = ChatManager.load(archive).get_chat_by_id("private")
        record, = main.get_tool_call_record_dicts()
        status = ChatDisplay.tool_record_status(record)
        assert record["status"] == "completed" and not record["ok"]
        assert "缺少爱音" in status and "下载器" in status and "重启主程序" in status
        return
    saved = session.submission.result
    assert session.submission.draft is None
    assert saved["ok"] == (case in {"create", "continue", "correct", "degraded", "reply_error", "same_response",
                                    "retry_application"})
    disk = ChatManager.load(archive)
    main = disk.get_chat_by_id("private")
    raw = str(main.to_dict())
    assert "雨です" not in raw and "秘密の台詞" not in raw and "writing_brief" not in raw
    assert "修正后的译文" not in raw
    displays = main.get_tool_call_record_dicts()
    if case == "retry_application":
        failed = displays.pop(0)
        assert failed["tool_call_id"] == "wrong" and not failed["ok"] and failed["status"] == "completed"
        assert displays[0]["tool_call_id"] == "apply" and len(disk.chat_list) == 15
    assert len(displays) == 1 and displays[0]["status"] == "completed" and displays[0]["ok"] == saved["ok"]
    if case != "retry_application":
        assert all(item["tool_call_id"] == "apply" for item in queue.queue)
    assert "writer" not in stages
    if saved["ok"]:
        target = disk.get_chat_by_id(saved["chat_id"])
        assert target.name == ("雨夜0" if extending else "雨夜0（2）")
        assert target.message_list[-1].id == saved["first_message_id"]
        assert target.message_list[-1].text == "雨です" and "雨夜相遇" in raw
        assert bool(saved["degraded"]) == (case == "degraded")
        if extending:
            assert len(target.message_list) == 2 and target.message_list[0].audio_path == "private.wav"
        if case == "correct":
            assert "修正后的译文" in str(target.to_dict())
            assert result.tool_errors == 0
        assert session.submission.submit({}) == saved
        assert session.create({}) == saved
    else:
        assert len(disk.chat_list) == 14
        if case == "conflict":
            assert disk.get_chat_by_id("id0").name == "手动修改"
        if case == "invalid":
            assert "第 1 句" in saved["message"] and not stages


def test_draft_corrects_only_problem_fields():
    """容错不改原始参数，越界、重复编号和修改正常字段都不能污染稿件。"""
    from chat.theater_draft import TheaterDraft

    roles = [SimpleNamespace(character_id="actor0")]
    line = dict(speaker_id="actor0", text="雨です", translation="下雨了", emotion=" SuRprIsE ", muted=False)
    lines = [dict(line, extra=1), dict(line, speaker_id="", emotion="idle"),
             dict(line, speaker_id="other", text=""), dict(line, translation="")]
    draft = TheaterDraft(lines, "", roles)
    assert draft.lines[0] == dict(line, emotion="surprise")
    assert draft.lines[1]["muted"] and draft.lines[1]["emotion"] == "happiness"
    assert not lines[1]["muted"] and lines[1]["emotion"] == "idle"
    assert draft.errors == {3: ["speaker_id", "text"], 4: ["translation"]}
    valid = dict(line_number=3, speaker_id="actor0", text="雨が降る")
    for bad in [valid, {"line_number": 0}, {"line_number": 5}, {"line_number": True},
                {"line_number": 1, "text": "偷改"}, {"line_number": 4, "text": "偷改"}]:
        with pytest.raises(ValueError):
            draft.correct({"corrections": [valid, bad]})
        assert draft.lines[2]["text"] == ""
    draft.correct({"corrections": [valid, dict(line_number=4, translation="雨来了")], "summary": "雨"})
    assert not draft.errors and not draft.needs_summary
    assert draft.lines[2]["text"] == "雨が降る" and draft.lines[3]["translation"] == "雨来了"


def test_summary_only_correction_and_cancel():
    """缺少摘要时不重交台词，停止创作后丢弃草稿且不启动导演。"""
    from chat.theater_submission import TheaterSubmission
    from chat.tool_calling import _submission_registry

    stopped = Event()
    request = SimpleNamespace(roles=[SimpleNamespace(character_id="actor0")])
    session = SimpleNamespace(confirmed=SimpleNamespace(request=request), cancelled=stopped.is_set, report=Mock())
    service = Mock()
    submission = TheaterSubmission(session, service)
    result = submission.submit({"lines": [{"speaker_id": "", "text": "雨", "translation": "雨"}]})
    assert result["status"] == "correction_required" and submission.draft.lines[0]["muted"]
    params = _submission_registry(submission).build_tools_schema()[0]["function"]["parameters"]
    assert list(params["properties"]) == params["required"] == ["summary"]
    stopped.set()
    failure = submission.correct({"summary": "雨夜"})
    assert not failure["saved"] and submission.draft is None and submission.used
    assert submission.correct({}) == failure
    service.direct_submitted_script.assert_not_called()


def test_submission_log_reports_only_safe_fields():
    """日志区分自动修复、拒绝补丁和修稿通过，不泄露原稿、未知字段或补交内容。"""
    from unittest import TestCase
    from chat.theater_submission import TheaterSubmission, logger

    request = SimpleNamespace(roles=[SimpleNamespace(character_id="actor0")])
    session = SimpleNamespace(confirmed=SimpleNamespace(request=request, edit=Mock()), turn_id="test-turn",
                              cancelled=lambda: False, report=Mock())
    service = Mock()
    service.direct_submitted_script.return_value.cancelled = True
    submission = TheaterSubmission(session, service)
    line = dict(speaker_id="actor0", text="私密原文", translation="私密译文", emotion="idle", muted=False)
    with TestCase().assertLogs(logger, level="DEBUG") as capture:
        submission.submit({"lines": [line, dict(line, speaker_id="", emotion="私密枚举\n伪造日志",
                                                私密字段="私密内容", other=1),
                                      dict(line, emotion=" SuRpRiSe ", translation="")],
                           "summary": "私密摘要"})
        submission.correct({"corrections": [{"line_number": 1, "text": "私密修改"}]})
        submission.correct({"corrections": [{"line_number": 3, "translation": "私密补交"}]})
    output = "\n".join(capture.output)
    assert "[小剧场交稿][test-turn] 初稿共 3 句，自动修复 6 处，剩余问题 1 处" in output
    assert output.count("第 1 句 emotion: idle -> happiness") == 1
    assert "第 2 句 emotion: 未知值 -> happiness" in output
    assert "第 2 句 muted: false -> true" in output and "忽略额外字段（2 处）" in output
    assert "第 3 句待修正 translation" in output and "整批未合并" in output
    assert "第 1 次局部修稿共 3 句，自动修复 0 处，剩余问题 1 处" in output
    assert "第 2 次局部修稿共 3 句，自动修复 0 处，剩余问题 0 处，校验通过" in output
    assert "私密" not in output and "伪造日志" not in output
    service.direct_submitted_script.assert_called_once()
