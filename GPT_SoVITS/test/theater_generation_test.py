"""Phase 1A：真实模板、Archive 和临时存档，离线运行。"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from chat.chat import Chat, ChatManager, ChatType, Message
from chat.chat_meta import TheaterMeta
from chat.theater_script_store import ScriptConflict, ScriptEdit
from theater_generation.assets import AssetCatalog
from theater_generation.context import prepare_context, project_stage
from theater_generation.directions import Directions
from theater_generation.service import GenerationSession
from theater_generation.types import (ContinueScriptRequest, CreateScriptRequest, GenerationOutcome,
                                      RewriteSegmentRequest, RoleSpec, StageState)


@pytest.fixture
def args():
    """构造三位参演者和一位已安装的候补角色，将祥子放在第三位以验证形态传递。"""
    roles = [RoleSpec(key, name, "人设", talk_style="称呼") for key, name in
             (("a", "甲"), ("b", "乙"), ("sakiko", "祥子"), ("d", "丁"))]
    return dict(roles=roles[:3], installed_roles={r.character_id: r for r in roles},
                opening=StageState(("a", "b"), "default.png", "Normal.mp3"), sakiko_form="white")


def line(speaker="a", text="はい", **kw):
    """构造一条双语台词，允许用例单独指定说话人和附加字段。"""
    return dict(speaker_id=speaker, text=text, translation="好", emotion="like", **kw)


def test_directions_and_cards():
    """检查方向和灵感卡数量，以及自由发挥时双人、群像两类卡池的范围。"""
    d = Directions()
    assert len(d.cards) == 40 and len(d.by_id) == 5
    assert len(d.sample("free", 2, 40)) == 22
    assert len(d.sample("free", 4, 40)) == 18
    assert len(d.sample("band", 3)) == 4


@pytest.mark.parametrize("form,label", [("black", "黑祥"), ("white", "白祥")])
def test_renderer(args, form, label):
    """验证请求快照、祥子形态、导演时长约束和动作批次的目标标记。"""
    args["sakiko_form"] = form
    req = CreateScriptRequest(**args, idea="{{ payload }}", direction_id="band")
    session = GenerationSession.prepare(req)
    req.roles.clear()
    system, user = session.writer_messages()
    assert "乐队排练" in system["content"] and "Multi-Character" in system["content"]
    assert label in user["content"] and "{{ payload }}" in user["content"]
    script = session.normalize([line(), line(""), line("d")])
    system, user = session.renderer.director(session.context, script, {"backgrounds": {}, "bgm": {}})
    assert "0~3000" in system["content"] and "500~5000" in system["content"]
    assert "丁" in user["content"] and "#1 [旁白]" in user["content"]
    _, user = session.renderer.performance(script, [dict(character_id="d", display_name="丁", catalog={})])
    assert "#2 [d] [目标]" in user["content"] and "#0 [a] [目标]" not in user["content"]


def test_legacy_history_and_full_context(args):
    """验证缺少身份字段的旧消息可解析，长篇续写和不同位置的改戏都保留全文。"""
    history = [Message.from_dict(dict(character_name="甲", text=str(i))).as_dict() for i in range(160)]
    history[1] = Message.from_dict(dict(character_name="", text="終", muted=True)).as_dict()
    assert "speaker_id" not in history[0] and "speaker_id" not in history[1]
    session = GenerationSession.prepare(ContinueScriptRequest(**args, existing_messages=history))
    text = session.writer_messages()[1]["content"]
    assert "#0 [a] 0" in text and "#1 [旁白] 終" in text and "#159 [a] 159" in text
    assert "原始一句话灵感" not in text
    assert not session.context.is_script_start
    for start, end in [(0, 3), (3, 159), (0, 159), (3, 8)]:
        req = RewriteSegmentRequest(**args, existing_messages=history, start_index=start, end_index=end)
        session = GenerationSession.prepare(req)
        assert session.context.is_script_start == (start == 0)
        assert "#159 [a] 159" in session.writer_messages()[1]["content"]


def test_speaker_contract(args):
    """区分合法旁白、缺失字段、路人和临时演员，确认舞台备注不写入存档。"""
    session = GenerationSession.prepare(CreateScriptRequest(**args))
    script = session.normalize([line("甲", text="丁"), line("丁"), line("d"), line("店員"),
                                line(""), line(None), line("narrator"), line("a", stage_note="进场")])
    assert script.added_character_ids == ["d"]
    assert [m["speaker_id"] for m in script.lines[:3]] == ["a", "d", "d"]
    assert script.lines[3]["text"].startswith("【店員】")
    assert all(m["muted"] and not m["character_name"] for m in script.lines[3:7])
    assert not session.normalize([line(text="丁")]).added_character_ids
    missing = line()
    del missing["speaker_id"]
    with pytest.raises(ValueError, match="speaker_id"):
        session.normalize([missing])
    assert session.normalize([dict(missing, speaker="乙")]).lines[0]["speaker_id"] == "b"
    assert "stage_note" not in session.finalize(script, {}, {}).messages[-1]


@pytest.mark.parametrize("music", [None, "Normal.mp3"])
def test_exit_anchor(args, music):
    """验证改戏后恢复原背景、阵容和音乐，并保留后文已有的显隐及转场指令。"""
    args["opening"] = StageState(("a", "b"), "default.png", music)
    next_scene = {"capsule": {"enabled": True}, "transition": {"type": "black"}}
    old = [line(), line(scene_before=next_scene)]
    ctx = prepare_context(RewriteSegmentRequest(**args, existing_messages=old))
    assert ctx.exit_anchor([line()]) is None
    new = [line(scene_before={"cast": ["a", None], "background": "street.png",
                              "bgm": {"action": "play", "file": "other.mp3"}})]
    anchor = ctx.exit_anchor(new)
    assert anchor == {**next_scene, **args["opening"].as_dict()}
    assert "cast" not in next_scene
    next_scene.update(visible_characters=["乙"], bgm={"action": "stop"})
    ctx = prepare_context(RewriteSegmentRequest(**args, existing_messages=old))
    assert ctx.exit_anchor(new) == {**next_scene, "background": "default.png"}
    assert project_stage(old, args["opening"], {"乙": "b"}).music is None


def test_catalog(tmp_path):
    """验证升级保留用户标注，筛选有效素材，并在清单损坏时保留原文件。"""
    path = tmp_path / "catalog.json"
    catalog = AssetCatalog(path, tmp_path, tmp_path)
    path.write_text(json.dumps({"version": 1, "backgrounds": {
        "bg00023.png": {"description": "用户描述"}, "bg00474.png": {"name": "别名"},
        "无描述.png": {"description": " "}}, "bgm": {}}), encoding="utf-8")
    info = catalog.load()["backgrounds"]
    assert info["bg00023.png"]["description"] == "用户描述"
    assert info["bg00474.png"]["name"] == "别名" and info["bg00474.png"]["description"]
    import soundfile as sf
    from PIL import Image
    sf.write(str(tmp_path / "Normal.mp3"), [0.1] * 8000, 16000)
    Image.new("RGB", (8, 8)).save(tmp_path / "street.png")
    images = {f"{i}.png": {"description": "街角"} for i in range(30)}
    for name in images:
        Image.new("RGB", (8, 8)).save(tmp_path / name)
    images.update({"street.png": {"description": "乐队排练"}, "bad.exe": {"description": "排练"},
                   "无描述.png": {"description": " "}, "../bad.png": {"description": "排练"}})
    catalog.merge_entries(images, {"bad.exe": {"description": "音乐"}})
    assets = catalog.candidates("今天乐队排练")
    assert len(assets["backgrounds"]) == 25
    assert list(assets["backgrounds"])[0] == "street.png"
    assert set(assets["bgm"]) == {"Normal.mp3"}
    path.write_text("broken", encoding="utf-8")
    with pytest.raises(ValueError):
        catalog.load()
    assert path.read_text(encoding="utf-8") == "broken"


def test_meta():
    """检查旧存档的缺省值和新增角色设定的读写往返，过滤损坏条目。"""
    assert "direction_id" not in TheaterMeta().to_dict()
    data = {"direction_id": "band", "extra_character_settings": {"d": {"talk_style": "轻声"}, "": {}, "x": 0}}
    meta = TheaterMeta.from_dict(data)
    assert set(meta.extra_character_settings) == {"d"}
    assert TheaterMeta.from_dict(meta.to_dict()) == meta


def load(path):
    """按小剧场写入范围加载独立存档快照，模拟一个窗口的本地状态。"""
    manager = ChatManager.load(path)
    manager.write_scope = ChatType.SMALL_THEATER
    return manager


@pytest.fixture
def archive(tmp_path):
    """创建含两份剧本的临时存档，为原台词附上可追踪的音频路径和手调时间轴。"""
    path = tmp_path / "archive.json"
    msgs = [Message.from_dict(line(character_name="甲", text=str(i), audio_path=f"{i}.wav",
                                  performance_timeline={"test": i})) for i in range(4)]
    chat = Chat(name="原剧本", type_=ChatType.SMALL_THEATER, message_list=msgs)
    chat.meta.theater.extra_character_ids = ["sakiko", "removed"]
    ChatManager([chat, Chat(name="另一剧本", type_=ChatType.SMALL_THEATER)]).save(path)
    return path


def test_variable_rewrite_persists(archive, args):
    """将两句替换为三句，重新加载后检查区间外身份、音频、编排和后文场景。"""
    manager = load(archive)
    chat = manager.chat_list[0]
    old = [(m.id, m.audio_path, m.performance_timeline) for m in chat.message_list]
    req = RewriteSegmentRequest(**args, existing_messages=[m.as_dict() for m in chat.message_list],
                                start_index=1, end_index=2)
    session = GenerationSession.prepare(req)
    script = session.normalize([line("d"), line(""), line("b")])
    result = session.finalize(script, {0: {"background": "other.png"}}, {})
    saved = ScriptEdit.begin(chat).commit(manager, archive, req, result)
    recovered = load(archive).chat_list[0]
    assert recovered.chat_id == chat.chat_id and recovered.name == chat.name
    assert len(recovered.message_list) == 5
    assert tuple(m.id for m in recovered.message_list[1:4]) == saved.new_message_ids
    for i in [0, -1]:
        m = recovered.message_list[i]
        assert (m.id, m.audio_path, m.performance_timeline) == old[i]
    assert recovered.message_list[-1].scene_before == {"background": "default.png"}
    assert recovered.meta.theater.extra_character_ids == ["sakiko", "removed", "d"]
    assert recovered.meta.theater.extra_character_settings["sakiko"].talk_style == "称呼"
    assert recovered.get_character_form() == "white"
    assert len(chat.message_list) == 4
    saved.chat.name = "后续改名"
    manager.save(archive)


def test_save_failure_and_conflict(archive, args, monkeypatch):
    """模拟编剧失败、写盘失败和并发修改，确保旧内容或另一端的新版本得以保留。"""
    manager = load(archive)
    chat = manager.chat_list[0]
    original = archive.read_bytes()
    req = CreateScriptRequest(**args, idea="新设定")
    edit = ScriptEdit.begin(chat)
    with pytest.raises(ValueError):
        edit.commit(manager, archive, req, GenerationOutcome(ok=False))
    session = GenerationSession.prepare(req)
    result = session.finalize(session.normalize([line()]), {}, {})
    with monkeypatch.context() as patch:
        def fail(*args):
            """模拟写入时磁盘空间不足，验证失败后活动剧本仍指向原实例。"""
            raise OSError("disk full")
        patch.setattr("chat.theater_script_store.write_document", fail)
        with pytest.raises(OSError):
            edit.commit(manager, archive, req, result)
    assert manager.chat_list[0] is chat and archive.read_bytes() == original
    other = load(archive)
    other.chat_list[0].name = "外部修改"
    other.save(archive)
    with pytest.raises(ScriptConflict):
        edit.commit(manager, archive, req, result)
    assert load(archive).chat_list[0].name == "外部修改"


def test_concurrent_merge(archive, args):
    """让两个窗口分别新增和修改剧本，验证不同目标可以合并，同一目标冲突会被拒绝。"""
    manager = load(archive)
    other = load(archive)
    draft = Chat(name="新剧本", type_=ChatType.SMALL_THEATER)
    req = CreateScriptRequest(**args, direction_id="band", idea="新创意")
    session = GenerationSession.prepare(req)
    result = session.finalize(session.normalize([line()]), {}, {})
    ScriptEdit.begin(draft, creating=True).commit(other, archive, req, result)
    other.chat_list[1].name = "外部修改"
    other.save(archive)
    manager.chat_list[0].name = "本地修改"
    manager.save(archive)
    recovered = load(archive)
    assert [chat.name for chat in recovered.chat_list] == ["本地修改", "外部修改", "新剧本"]
    assert recovered.chat_list[-1].meta.theater.direction_id == "band"
    manager.chat_list[1].name = "旧快照修改"
    with pytest.raises(ScriptConflict):
        manager.save(archive)


def test_rewrite_then_continue_from_snapshot(archive, args):
    """验证完全重写、重新打开和续写之间的角色设定、舞台状态及台词身份保持连续。"""
    manager = load(archive)
    chat = manager.chat_list[0]
    original_id = chat.chat_id
    actors = [SimpleNamespace(character_folder_name=key, character_name=r.display_name,
                              character_description=r.description, live2d_json=None,
                              has_valid_voice_model=lambda: False)
              for key, r in args["installed_roles"].items()]
    req = CreateScriptRequest(**args, direction_id="drama", idea="排练")
    session = GenerationSession.prepare(req)
    result = session.finalize(session.normalize([line(""), line("sakiko")]),
                              {1: {"cast": ["a", "sakiko"], "bgm": {"action": "stop"}}}, {})
    ScriptEdit.begin(chat).commit(manager, archive, req, result)
    manager = load(archive)
    chat = manager.chat_list[0]
    assert chat.chat_id == original_id and chat.name == "原剧本"
    assert chat.start_message == "排练" and len(chat.message_list) == 2
    original_ids = [m.id for m in chat.message_list]
    edit = ScriptEdit.begin(chat)
    req = edit.request(ContinueScriptRequest, actors, background="default.png", music="Normal.mp3",
                       idea="写散场后回家的路")
    assert req.original_idea == "排练"
    prompt = GenerationSession.prepare(req).writer_messages()[1]["content"]
    assert '原始一句话灵感\n"""\n排练' in prompt and "写散场后回家的路" in prompt
    assert req.direction_id == "drama" and req.sakiko_form == "white"
    assert [r.character_id for r in req.roles] == ["a", "b", "sakiko"]
    assert req.roles[2].talk_style == "称呼"
    session = GenerationSession.prepare(req)
    assert session.context.initial_stage == StageState(("a", "sakiko"), "default.png", None)
    assert "#0 [旁白]" in session.writer_messages()[1]["content"]
    result = session.finalize(session.normalize([line("d")]), {0: {"cast": ["d", "sakiko"]}}, {})
    saved = edit.commit(manager, archive, req, result)
    recovered = load(archive).chat_list[0]
    assert recovered.meta.theater.situation == recovered.start_message == "排练"
    assert [m.id for m in recovered.message_list] == original_ids + list(saved.new_message_ids)
    assert recovered.meta.theater.extra_character_ids == ["sakiko", "d"]


def test_external_deletion_not_revived(archive):
    """验证旧窗口保存其他剧本时不会恢复已删除的剧本，直接修改已删除项也会失败。"""
    local = load(archive)
    remote = load(archive)
    remote.chat_list.pop()
    remote.save(archive)
    local.chat_list[0].name = "保留"
    local.save(archive)
    assert [c.name for c in load(archive).chat_list] == ["保留"]
    local.chat_list[1].name = "复活"
    with pytest.raises(ScriptConflict):
        local.save(archive)


def test_revision_only_change_and_local_reorder(archive):
    """验证仅版本号变化不会引发冲突，且本地改名与调序能一起保存。"""
    local = load(archive)
    remote = ChatManager.load(archive)
    remote.save(archive)  # 旧批量保存只递增 revision
    local.chat_list[0].name = "改名"
    local.chat_list.reverse()
    local.save(archive)
    assert [c.name for c in load(archive).chat_list] == ["另一剧本", "改名"]


def test_ambiguous_legacy_name_and_invalid_range(args):
    """验证同名角色按稳定 ID 消歧，并拒绝越界改戏。"""
    args["installed_roles"]["x"] = RoleSpec("x", "丁", "")
    session = GenerationSession.prepare(CreateScriptRequest(**args))
    script = session.normalize([line("丁"), line("d")])
    assert script.lines[0]["muted"] and script.lines[1]["speaker_id"] == "d"
    with pytest.raises(ValueError, match="区间"):
        prepare_context(RewriteSegmentRequest(**args, existing_messages=[line()], end_index=1))
