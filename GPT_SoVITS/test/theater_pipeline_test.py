"""四阶段端到端回归。真实模板和临时模型目录，所有模型响应由离线传输提供。"""
from __future__ import annotations

import asyncio
import json
import sys
import threading
from collections import Counter
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from chat.chat import Chat, ChatManager, ChatType, Message
from chat.theater_script_store import ScriptEdit
from live2d_support.multi_char_scene import resolve_casts
from live2d_support.performance_catalog import performance_config_path
from llm.errors import LLMError
from llm.types import CancellationToken, LLMConfig, LLMResult
from theater_generation.assets import AssetCatalog
from theater_generation.json_parse import parse_response
from theater_generation.pipeline import PERFORMANCE, SCENE
from theater_generation.service import GenerationService
from theater_generation.types import (ContinueScriptRequest, CreateScriptRequest, RewriteSegmentRequest,
                                      RoleSpec, StageState)


def line(speaker: str, **extra) -> dict:
    """构造一条遵循编剧协议的台词或静音旁白。"""
    return dict(speaker_id=speaker, text="はい", translation="好", emotion="like", muted=not speaker, **extra)


def model(root: Path, key: str) -> str:
    """每个测试角色拥有独立的动作和表情 ID，便于识别跨目录误用。"""
    root.mkdir()
    path = root / "actor.model3.json"
    (root / "nod.motion3.json").write_text("{}")
    (root / "smile.exp3.json").write_text("{}")
    motion = {"File": "nod.motion3.json", "LogicalId": key + "_nod"}
    expression = {"File": "smile.exp3.json", "Name": key + "_smile"}
    refs = {"Motions": {"like": [motion]}, "Expressions": [expression]}
    path.write_text(json.dumps({"FileReferences": refs}))
    performance_config_path(path).write_text(json.dumps({
        "motions": {key + "_nod": "nod"}, "expressions": {key + "_smile": "smile"}}))
    return str(path)


class Offline:
    """记录并发请求、阶段和文本，并按批次返回预设响应。"""

    def __init__(self, tmp_path):
        """使用临时素材而非用户的本地清单。"""
        self.answers = {"writer": [line("a")], SCENE: {}, PERFORMANCE: {}}
        self.calls = []
        self.lock = threading.Lock()
        self.peak = self.active = 0
        self.events = []
        self.delay = {}
        self.cancel_at = None
        self.token = CancellationToken()
        from PIL import Image
        import soundfile as sf
        Image.new("RGB", (8, 8)).save(tmp_path / "bg00023.png")
        sf.write(str(tmp_path / "Normal.mp3"), [0.1] * 8000, 16000)
        self.catalog = AssetCatalog(tmp_path / "assets.json", tmp_path, tmp_path)
        self.service = GenerationService(LLMConfig("offline", "test", timeout=3),
                                         catalog=self.catalog, transport=self.transport)

    async def transport(self, request, config):
        """模拟真实异步调用，按请求中的目录识别目标批次，避免依赖线程完成顺序。"""
        stage = request.cache_debug_phase
        with self.lock:
            self.calls.append(request)
            self.active += 1
            self.peak = max(self.peak, self.active)
        try:
            if self.cancel_at == stage:
                self.token.cancel()
            await asyncio.sleep(self.delay.get(stage, 0.01))
            value = self.answers[stage]
            if callable(value):
                value = value(request.messages[1]["content"])
            if isinstance(value, Exception):
                raise value
            if isinstance(value, LLMResult):
                return value
            return LLMResult(text=value if isinstance(value, str) else json.dumps(value), usage={"calls": 1})
        finally:
            with self.lock:
                self.active -= 1

    def counts(self):
        """汇总各阶段请求次数，用于检查重试和跳过行为。"""
        return Counter(request.cache_debug_phase for request in self.calls)


@pytest.fixture
def offline(tmp_path):
    """每个用例独立持有测试传输和取消信号。"""
    return Offline(tmp_path)


@pytest.fixture
def params(tmp_path):
    """开场两位和另外两位候补均提供可用的 V3 模型。"""
    roles = [RoleSpec(key, key.upper(), "人设", model_json_path=model(tmp_path / key, key)) for key in "abcd"]
    return dict(roles=roles[:2], installed_roles={r.character_id: r for r in roles},
                opening=StageState(("a", "b"), "base.png", "Normal.mp3"))


@pytest.mark.parametrize("raw", ["", "[]", "前言", "[{}", '[{"speaker_id":"a"}]',
                                 '[{"a":1,"a":2}]', "[1,NaN]", "{}[]", '{"lines":[]}'])
def test_writer_rejects_incomplete_or_wrong_json(offline, params, raw):
    """错误或空剧本不能进入导演阶段，也不丢掉已完成请求的用量。"""
    offline.answers["writer"] = raw
    result = offline.service.create_script(CreateScriptRequest(**params), on_progress=offline.events.append)
    assert not result.ok and result.error and not result.messages
    assert len(result.llm_results) == 1 and offline.counts() == {"writer": 1}
    assert offline.events[-1].status == "failed"


@pytest.mark.parametrize("kind", [CreateScriptRequest, ContinueScriptRequest])
def test_submitted_lines_use_both_directors_without_writer(offline, params, kind):
    """外部交稿应保留备注、并行走两类导演，不重复请求编剧。"""
    offline.answers[SCENE] = {"0": {"background": "bg00023.png"}}
    offline.answers[PERFORMANCE] = {"0": {"motion": "a_nod", "expression": "a_smile"}}
    lines = [line("a", stage_note="提到其他人 C"), line("")]
    result = offline.service.direct_submitted_script(kind(**params), lines)
    assert result.ok and offline.counts() == {SCENE: 1, PERFORMANCE: 1}
    assert result.messages[0]["performance"]["motion"] == "a_nod"
    assert result.messages[0]["scene_before"]["background"] == "bg00023.png"
    assert result.messages[1]["muted"] and not result.added_character_ids
    assert any("提到其他人 C" in call.messages[1]["content"] for call in offline.calls)


@pytest.mark.parametrize("raw", [None, [], [line("c")], [line("未安装")], [line("A")],
                                 [line(None)], [{"speaker": "a"}], [line("a"), line("d")],
                                 [dict(line("a"), emotion="bad")], [dict(line(""), muted=False)],
                                 [line("a", stage_note=123)], [dict(line("a"), translation="")]])
def test_invalid_submission_never_starts_generation(offline, params, raw):
    """无效交稿不能触发兜底编剧、自动加人或导演请求。"""
    result = offline.service.direct_submitted_script(CreateScriptRequest(**params), raw)
    assert not result.ok and not result.messages and not offline.calls
    if raw:
        assert f"第 {len(raw)} 句" in result.error


def test_json_boundaries():
    """围栏与解释文字可以剥离，正文中的括号和转义字符不能干扰解析。"""
    data = [line("a", stage_note='[{}] "門"')]
    assert parse_response("台词如下\n```json\n" + json.dumps(data) + "\n```", list) == data
    assert parse_response("结果 {} 完成", dict) == {}


def test_truncated_result_and_context_error(offline, params):
    """即使文本碰巧闭合，达到输出上限也不可当作完整剧本保存。"""
    offline.answers["writer"] = LLMResult(text=json.dumps([line("a")]), finish_reason="length")
    assert not offline.service.create_script(CreateScriptRequest(**params)).ok
    offline.answers["writer"] = LLMError("context_too_long", "too long")
    result = offline.service.continue_script(ContinueScriptRequest(**params, existing_messages=[line("a")] * 160))
    assert "更长上下文" in result.error and "#159" in offline.calls[-1].messages[1]["content"]


def test_stage_repair_and_speaker_addition(offline, params):
    """验证双语旁白、自动加人、空镜、黑场位置、非法资源与时间上下限。"""
    params["enable_v3_performance"] = False
    offline.answers["writer"] = [line(""), line("c", stage_note="新成员入场"), line("店员"), line("b")]
    black = {"type": "black", "fade_in_ms": 9000, "hold_ms": 9000}
    offline.answers[SCENE] = {
        "0": {"cast": [None, None], "transition": black, "capsule": {"enabled": True, "text": "开场", "hold_ms": 1}},
        "1": {"cast": ["c", "c"], "transition": black, "background": "bg00023.png",
              "bgm": {"action": "play", "file": "Normal.mp3", "fade_out_ms": -3, "fade_in_ms": 9000}},
        "2": {"background": "../other.png", "bgm": {"action": "play", "file": "absent.wav"}},
        "3": {"cast": ["bad", "a"], "bgm": {"action": "stop", "file": "x", "fade_out_ms": 9000}},
        "1000": {"cast": ["c", "a"]}}
    result = offline.service.create_script(CreateScriptRequest(**params), on_progress=offline.events.append)
    assert result.ok and result.added_character_ids == ["c"]
    first, second, third, fourth = result.messages
    assert first["scene_before"] == {"cast": [None, None], "capsule": dict(enabled=True, text="开场", hold_ms=500)}
    scene = second["scene_before"]
    assert scene["cast"] == ["c", None] and scene["background"] == "bg00023.png"
    assert scene["bgm"] == dict(action="play", file="Normal.mp3", fade_out_ms=0, fade_in_ms=3000)
    assert sum(v for k, v in scene["transition"].items() if k.endswith("_ms")) == 4000
    assert "scene_before" not in third and third["muted"] and third["text"].startswith("【店员】")
    assert fourth["scene_before"] == {"cast": ["c", "b"], "bgm": dict(action="stop", fade_out_ms=3000)}
    assert "新成员入场" in offline.calls[-1].messages[1]["content"] and "stage_note" not in second
    assert any(e.stage_id == PERFORMANCE and e.status == "skipped" for e in offline.events)


def test_two_directors_fail_and_retry_independently(offline, params):
    """请求失败仍有出场和自动动作，按节点重试时保留其他成果和原台词。"""
    offline.answers.update(writer=[line("c"), line("b"), line("c")],
                           scene_director=LLMError("rate_limit", "busy"), performance_director="invalid")
    result = offline.service.create_script(CreateScriptRequest(**params), on_progress=offline.events.append)
    assert result.ok and set(result.retryable_stages) == {SCENE, PERFORMANCE}
    assert resolve_casts(result.messages, ("a", "b"), {}) == [("c", "b")] * 3
    assert all(row["performance"]["motion"] == "auto" for row in result.messages)
    assert {e.stage_id for e in offline.events if e.status == "degraded"} >= {SCENE, PERFORMANCE}
    old = deepcopy(result.messages)
    again = offline.service.retry(result, SCENE)
    assert again.ok and again.messages == old and SCENE in again.retryable_stages
    offline.answers[SCENE] = {"0": {"cast": ["c", "b"], "background": "bg00023.png"}}
    staged = offline.service.retry(again, SCENE)
    assert staged.retryable_stages == (PERFORMANCE,)
    offline.answers[PERFORMANCE] = {"0": {"motion": "c_nod", "expression": "b_smile"},
                                    "1": {"motion": "c_nod", "expression": "b_smile"}}
    final = offline.service.retry(staged, PERFORMANCE)
    assert final.ok and not final.retryable_stages and result.messages == old
    assert final.messages[0]["performance"] == dict(motion="c_nod", expression="auto")
    assert final.messages[1]["performance"] == dict(motion="auto", expression="b_smile")
    assert final.messages[0]["scene_before"]["background"] == "bg00023.png"
    assert offline.counts() == {"writer": 1, SCENE: 3, PERFORMANCE: 2}
    assert len(final.llm_results) == 1


def test_batched_retry_isolation(offline, params):
    """四人分两批，第二批的错误和越界索引均不得覆盖第一批。"""
    offline.answers["writer"] = [line(key) for key in "acbd"]
    offline.delay = {SCENE: 0.08, PERFORMANCE: 0.04}

    def batches(text):
        """前两位的目录可正常返回，另一批模拟服务端故障。"""
        if "a_nod" in text:
            return {"0": {"motion": "a_nod", "expression": "auto"},
                    "2": {"motion": "auto", "expression": "auto"}}
        return TimeoutError("timeout")

    offline.answers[PERFORMANCE] = batches
    result = offline.service.create_script(CreateScriptRequest(**params))
    assert offline.peak == 2 and offline.counts()[PERFORMANCE] == 2
    assert result.messages[0]["performance"]["motion"] == "a_nod"
    assert result.messages[1]["performance"]["motion"] == "auto"
    offline.answers[PERFORMANCE] = {"0": {"motion": "auto"}, "1": {"motion": "c_nod"}, "3": {"expression": "d_smile"}}
    final = offline.service.retry(result, PERFORMANCE)
    assert not final.retryable_stages and offline.counts()[PERFORMANCE] == 3
    assert final.messages[0] == result.messages[0] and final.messages[1]["performance"]["motion"] == "c_nod"
    assert "a_nod" not in offline.calls[-1].messages[1]["content"]


@pytest.mark.parametrize("stage", ["writer", SCENE, PERFORMANCE])
def test_cancel_never_degrades(offline, params, stage):
    """取消优先于失败降级，不能返回部分可提交结果。"""
    offline.cancel_at = stage
    result = offline.service.create_script(CreateScriptRequest(**params), cancel=offline.token)
    assert result.cancelled and not result.ok and not result.messages and not offline.active


def test_deadline(offline, params):
    """传输未主动报错时也受请求超时约束，超时只降级该阶段。"""
    offline.service.config = LLMConfig("offline", "test", timeout=0.15)
    offline.delay[SCENE] = 2
    offline.answers[PERFORMANCE] = {"0": {"motion": "auto", "expression": "auto"}}
    result = offline.service.create_script(CreateScriptRequest(**params))
    assert result.ok and result.retryable_stages == (SCENE,) and not offline.active


def test_direct_existing_and_continue(offline, params):
    """单独调度不改原台词，续写起点允许黑场且继承停播状态。"""
    history = [line("a", scene_before={"bgm": {"action": "stop"}})]
    before = deepcopy(history)
    offline.answers[SCENE] = {"0": {"transition": {"type": "black", "fade_out_ms": 0, "hold_ms": 0, "fade_in_ms": 0}}}
    direct = offline.service.direct_existing_script(history, ["a", "b"])
    assert direct.ok and not direct.scenes and history == before and offline.counts() == {SCENE: 1}
    result = offline.service.continue_script(ContinueScriptRequest(**params, existing_messages=history,
                                                                   enable_v3_performance=False))
    assert result.messages[0]["scene_before"]["transition"]["hold_ms"] == 200
    assert "已停播" in offline.calls[-1].messages[1]["content"]


def test_settings_snapshot(offline):
    """小剧场单独的请求超时与采样偏好从设置快照读取。"""
    settings = SimpleNamespace(theater_request_timeout_seconds=SimpleNamespace(value=42),
                               llm_temperature=SimpleNamespace(value=0.7))
    service = GenerationService.from_settings(settings, transport=offline.transport)
    assert service.config.timeout == 42 and service.options["temperature"] == 0.7


def test_narration_only_and_emptied_assets(offline, params):
    """纯旁白无需动作请求；导演等待期间消失的背景不能写回，而停播依然有效。"""
    offline.answers["writer"] = [line(""), line("")]

    def remove_background(text):
        """模拟另一窗口在请求发出后移走临时测试背景。"""
        assert "bg00023.png" in text
        image = offline.catalog.backgrounds / "bg00023.png"
        image.rename(image.with_suffix(".moved"))
        return {"0": {"cast": [None, None], "background": "bg00023.png", "bgm": {"action": "stop"}}}

    offline.answers[SCENE] = remove_background
    result = offline.service.create_script(CreateScriptRequest(**params))
    assert result.ok and not result.retryable_stages and offline.counts() == {"writer": 1, SCENE: 1}
    assert result.messages[0]["scene_before"] == {"cast": [None, None], "bgm": dict(action="stop", fade_out_ms=500)}
    assert all(m["muted"] and not m["speaker_id"] and "performance" not in m for m in result.messages)


def test_direct_only_honors_supplied_assets(offline):
    """单独调度时调用方可缩小素材范围，目录中其他文件不能被选中。"""
    offline.answers[SCENE] = {"0": {"background": "bg00023.png", "bgm": {"action": "play", "file": "Normal.mp3"}}}
    assets = {"bgm": {"Normal.mp3": {"description": "日常"}}}
    result = offline.service.direct_existing_script([line("a")], ["a", "b"], assets)
    assert result.ok and result.scenes[0] == {"bgm": dict(action="play", file="Normal.mp3",
                                                          fade_in_ms=500, fade_out_ms=500)}


def test_cancel_retry_keeps_previous_result(offline, params):
    """取消一次导演重试不影响原来的降级成稿，下一次可正常继续重试。"""
    offline.answers[SCENE] = "bad"
    params["enable_v3_performance"] = False
    previous = offline.service.create_script(CreateScriptRequest(**params))
    before = deepcopy(previous.messages)
    offline.cancel_at = SCENE
    cancelled = offline.service.retry(previous, SCENE, cancel=offline.token)
    assert cancelled.cancelled and not cancelled.ok
    assert previous.messages == before and previous.retryable_stages == (SCENE,)
    offline.cancel_at = None
    offline.answers[SCENE] = {}
    final = offline.service.retry(previous, SCENE)
    assert final.ok and not final.retryable_stages and offline.counts()["writer"] == 1


def test_retry_after_saved_rewrite(tmp_path, offline, params):
    """局部改戏降级后先配音再重试。恢复原阵容时撤回多余出口补偿，保留后文手调内容。"""
    path = tmp_path / "history.json"
    manual = {"capsule": {"enabled": True, "text": "下一幕", "hold_ms": 2000}}
    original = [Message.from_dict(line("a", character_name="A")),
                Message.from_dict(line("b", character_name="B", scene_before=manual, audio_path="old.wav",
                                       performance_timeline={"custom": 42}))]
    chat = Chat(type_=ChatType.SMALL_THEATER, message_list=original)
    manager = ChatManager([chat], write_scope=ChatType.SMALL_THEATER)
    manager.save(path)
    history = [msg.as_dict() for msg in chat.message_list]
    req = RewriteSegmentRequest(**params, existing_messages=history, start_index=0, end_index=0)
    offline.answers.update(writer=[line("c"), line("a")], scene_director="bad",
                           performance_director=TimeoutError())
    edit = ScriptEdit.begin(chat)
    outcome = offline.service.rewrite_segment(req)
    assert outcome.next_anchor_scene_before == {**manual, "cast": ["a", "b"]}
    saved = edit.commit(manager, path, req, outcome)
    saved.chat.message_list[0].audio_path = "generated.wav"
    manager.save(path)

    # 第二句主动恢复原阵容，后文便无需额外补偿。
    offline.answers[SCENE] = {"0": {"cast": ["a", "c"]}, "1": {"cast": ["a", "b"]}}
    scene_retry = offline.service.retry(outcome, SCENE)
    assert scene_retry.next_anchor_scene_before is None
    saved = ScriptEdit.begin(saved.chat).commit_retry(manager, path, saved.new_message_ids, outcome, scene_retry)
    offline.answers[PERFORMANCE] = {"0": {"motion": "c_nod", "expression": "auto"},
                                    "1": {"motion": "auto", "expression": "auto"}}
    final = offline.service.retry(scene_retry, PERFORMANCE)
    ScriptEdit.begin(saved.chat).commit_retry(manager, path, saved.new_message_ids, scene_retry, final)
    messages = ChatManager.load(path).chat_list[0].message_list
    assert len(messages) == 3 and tuple(msg.id for msg in messages[:2]) == saved.new_message_ids
    assert messages[0].audio_path == "generated.wav" and messages[0].performance.motion == "c_nod"
    assert messages[-1].scene_before == manual and messages[-1].id == original[-1].id
    assert messages[-1].audio_path == "old.wav" and messages[-1].performance_timeline == {"custom": 42}
    assert offline.counts() == {"writer": 1, SCENE: 2, PERFORMANCE: 2}


def test_unreadable_stage_assets_are_never_sent(offline, params):
    """损坏的开场背景和消失的播放中曲目不能从上下文或候选清单进入任何阶段。"""
    catalog = offline.catalog
    params["opening"] = StageState(("a", "b"), "bg00023.png", "Normal.mp3")
    catalog.update("backgrounds", "bg00023.png", title="不可发送的名称", description="不可发送的背景")
    catalog.update("bgm", "Normal.mp3", description="不可发送的音乐")
    (catalog.backgrounds / "bg00023.png").write_bytes(b"broken")
    (catalog.bgm / "Normal.mp3").unlink()
    result = offline.service.create_script(CreateScriptRequest(**params))
    assert result.ok and SCENE in offline.counts()
    for request in offline.calls:
        payload = str(request.messages)
        for text in ("不可发送", "bg00023.png", "Normal.mp3"):
            assert text not in payload
    saved = catalog.load()
    assert not saved["backgrounds"]["bg00023.png"]["enabled"]
    assert not saved["bgm"]["Normal.mp3"]["enabled"]
