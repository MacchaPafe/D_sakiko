"""小剧场的目标级保存。短锁只覆盖版本检查、合并和原子替换。"""
from __future__ import annotations

import hashlib
import json
import weakref
from copy import deepcopy
from datetime import datetime, timezone
from dataclasses import dataclass
from pathlib import Path

from performance_types import PerformanceSelection
from runtime.conversation_storage import conversation_lock, migrate_document, read_document, write_document
from live2d_support.theater_cast import TheaterCast, theater_opening_names
from theater_generation.types import (ContinueScriptRequest, CreateScriptRequest, GenerationOutcome,
                                      RewriteSegmentRequest, RoleSpec, ScriptRequest, StageState)
from .archive import python_meta
from .chat import Chat, ChatManager, ChatType, Message, SmallTheaterPromptGenerator
from .chat_meta import TheaterCharacterMeta


def unique_script_title(title: str, existing: set[str]) -> str:
    """仅为新建剧本消除重名，既有剧本始终以 ID 定位。"""
    if title not in existing:
        return title
    number = 2
    while f"{title}（{number}）" in existing:
        number += 1
    return f"{title}（{number}）"


class ScriptConflict(RuntimeError):
    """表示目标剧本已变化，调用方应停止当前保存并提示刷新。"""

    def __init__(self):
        """为目标剧本被修改或删除的情况提供统一的用户提示。"""
        super().__init__("这份剧本已在另一处修改或删除，请刷新后再操作。")


def fingerprint(payload: dict) -> str:
    """版本和排序时间均不属于剧本正文，单独变化不能导致编辑或配音写回冲突。"""
    content = {k: v for k, v in payload.items() if k != "revision"}
    # 只复制时间戳所在的字典路径，避免复制整部剧本或改动调用方的快照。
    meta = payload.get("meta", {})
    extensions = meta.get("extensions", {})
    settings = extensions.get("python", {})
    if "theaterUpdatedAt" in settings:
        filtered = {k: v for k, v in settings.items() if k != "theaterUpdatedAt"}
        content["meta"] = dict(meta, extensions=dict(extensions, python=filtered))
    return hashlib.sha256(json.dumps(content, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def baseline(chats: list[Chat]) -> dict[str, str]:
    """按剧本 ID 记录本地内容指纹，供下次保存时识别新增、修改和删除。"""
    return {chat.chat_id: fingerprint(chat.to_dict()) for chat in chats if chat.type == ChatType.SMALL_THEATER}


def sync_saved_fields(chat: Chat, row: dict) -> None:
    """原子写盘成功后才同步版本和修改时间，避免失败时影响内存中的基线。"""
    chat._timeline.data["revision"] = row.get("revision", 0)
    stamp = python_meta(row).get("theaterUpdatedAt")
    if stamp:
        python_meta(chat._timeline.data)["theaterUpdatedAt"] = stamp


def merge_scripts(latest: dict, local: list[dict], previous: dict[str, str]) -> dict[str, str]:
    """锁内三方合并。远端新增或更新过、但本地未编辑的条目沿用磁盘版本。"""
    rows = latest["chat_list"]
    disk = {row["id"]: row for row in rows}
    mine = {row["id"]: row for row in local if row.get("mode") == "scripted-dialogue"}
    if len(disk) != len(rows) or len(mine) != sum(row.get("mode") == "scripted-dialogue" for row in local):
        raise ValueError("存档中有重复的对话 ID，已停止写入")
    current = {key: fingerprint(row) for key, row in mine.items()}
    # 同一次保存中的所有变更共用时间。未改变的剧本不更新时间，普通聊天写盘也不影响排序。
    changed_at = datetime.now(timezone.utc).isoformat(timespec="microseconds")
    # 两次本地快照取并集才能发现删除。对没有本地改动的剧本，直接保留磁盘现状，
    # 包括另一端已删除该剧本的情况。
    for key in previous.keys() | current.keys():
        if previous.get(key) == current.get(key):
            continue
        saved = disk.get(key)
        if key in previous:
            # 基线取自 Chat.to_dict()。磁盘上的旧格式也要经过同样的缺省值处理后再比较。
            if (saved is None or saved.get("mode") != "scripted-dialogue"
                    or fingerprint(Chat.from_dict(saved).to_dict()) != previous[key]):
                raise ScriptConflict()
        elif saved is not None:
            # 本地视为新建，但磁盘已经占用了这个 ID，不能直接替换同名键。
            raise ScriptConflict()
        if key not in mine:
            del disk[key]
        else:
            updated = mine[key]
            updated["revision"] = max(int((saved or {}).get("revision", 0)), int(updated.get("revision", 0))) + 1
            python_meta(updated)["theaterUpdatedAt"] = changed_at
            disk[key] = updated

    # 仅主动调序时改动本地已知剧本的相对顺序；外部新增项保留原位置。
    order = [row["id"] for row in rows if row["id"] in disk]
    if list(previous) != list(current):
        # 只在本地认识的槽位中依次放回剧本，普通对话和外部新增项无需参与排序。
        ordered = iter(key for key in mine if key in disk)
        order = [next(ordered) if key in mine else key for key in order]
        order.extend(ordered)
    latest["chat_list"] = [disk[key] for key in order]
    latest["conversation_schema_version"] = 1
    return current


@dataclass(frozen=True)
class SavedScript:
    """返回保存后的剧本实例及本次新增台词的稳定 ID，供界面重新绑定和增量配音。"""

    chat: Chat
    new_message_ids: tuple[str, ...]


@dataclass
class ScriptEdit:
    """请求发出前捕获原剧本。提交失败时不替换活动实例或保存草稿。"""
    original: dict
    creating: bool

    @classmethod
    def begin(cls, chat: Chat, *, creating: bool = False) -> ScriptEdit:
        """在生成前捕获目标小剧场的存档快照，区分新建存档和修改已有剧本。"""
        if chat.type != ChatType.SMALL_THEATER:
            raise ValueError("目标不是小剧场")
        return cls(chat.to_dict(), creating)

    def request(self, kind: type[ScriptRequest], characters, *, background: str,
                music: str | None, role_ids: list[str] | None = None, **options) -> ScriptRequest:
        """从提交所用的同一快照准备角色、形态和台词。默认背景和音乐由调用端提供。"""
        chat = Chat.from_dict(deepcopy(self.original))
        if options.get("sakiko_form"):
            chat.set_character_form(options["sakiko_form"])
        roster = TheaterCast(chat, theater_opening_names(chat), characters, facing=None)
        meta = chat.meta.theater
        selected = roster.role_ids() if role_ids is None else list(role_ids)
        if len(selected) < 2 or not all(selected) or len(set(selected)) != len(selected):
            raise ValueError("至少需要两位参演角色")
        if not self.creating and tuple(selected[:2]) != roster.opening:
            raise ValueError("生成请求不能替换开场角色")
        if self.creating and kind is not CreateScriptRequest:
            raise ValueError("新建存档需要使用全新生成模式")
        missing = set(selected) - roster.characters.keys()
        unavailable = missing if self.creating else missing - set(meta.extra_character_ids)
        if unavailable:
            names = "、".join(roster.label(key) for key in selected if key in unavailable)
            raise ValueError(f"开场及新增角色必须已安装，缺少：{names}")
        settings = dict(meta.extra_character_settings)
        # 开场两人沿用旧存档的独立字段，后续角色才从额外设定表中取值。
        settings.update(zip(roster.opening, (meta.character_0, meta.character_1)))
        installed = {}
        for key, character in roster.characters.items():
            setting = settings.get(key, TheaterCharacterMeta())
            model = roster.payload((key, None))["slots"][0]["model_json_path"]
            installed[key] = RoleSpec(key, character.character_name, character.character_description,
                                      setting.talk_style, setting.interaction_details, model,
                                      character.has_valid_voice_model())
        roles = []
        for key in selected:
            if key in installed:
                roles.append(installed[key])
            else:
                # 旧剧本中的额外角色可能已卸载。保留身份和原设定，不为其假定模型或语音。
                setting = settings.get(key, TheaterCharacterMeta())
                roles.append(RoleSpec(key, roster.label(key), "", setting.talk_style, setting.interaction_details))
        if kind is not CreateScriptRequest:
            options["existing_messages"] = [msg.as_dict() for msg in chat.message_list]
        if kind is ContinueScriptRequest:
            # 旧剧本可能仅在起始消息中保留了最初的灵感。
            options["original_idea"] = (meta.situation or "").strip() or (chat.start_message or "").strip()
        options.setdefault("direction_id", meta.direction_id)
        options.setdefault("sakiko_form", chat.get_character_form() if "sakiko" in selected else None)
        return kind(roles=roles, installed_roles=installed, legacy_ids=roster.legacy_ids,
                    opening=StageState((selected[0], selected[1]), background, music), **options)

    def _prepare(self, request: ScriptRequest, outcome: GenerationOutcome) -> SavedScript:
        """在独立副本上应用台词和角色设置，计算待配音的消息 ID，不写磁盘。"""
        if not outcome.ok or not outcome.messages:
            raise ValueError(outcome.error or "没有可保存的台词")
        draft = Chat.from_dict(deepcopy(self.original))
        # 改名只发生在副本上，写盘失败、取消或冲突时不污染原剧本。
        if request.title.strip():
            draft.name = request.title.strip()
        messages = draft.message_list
        new = [Message.from_dict(row) for row in outcome.messages]
        if isinstance(request, CreateScriptRequest):
            messages.clear()
            messages.extend(new)
        elif isinstance(request, ContinueScriptRequest):
            messages.extend(new)
        elif isinstance(request, RewriteSegmentRequest):
            start, end = request.start_index, request.end_index
            if not 0 <= start <= end < len(messages):
                raise ValueError("无效的改写区间")
            messages[start:end + 1] = new
            if outcome.next_anchor_scene_before is not None:
                # 片段可变长。原 end + 1 句现在紧跟最后一条新台词，只改它的句前场景。
                messages[start + len(new)].scene_before = deepcopy(outcome.next_anchor_scene_before)
        else:
            raise TypeError("未知生成模式")

        meta = draft.meta.theater
        if isinstance(request, CreateScriptRequest):
            meta.situation = draft.start_message = request.idea
            draft.prompt_generator = SmallTheaterPromptGenerator([r.display_name for r in request.roles[:2]])
        if not isinstance(request, RewriteSegmentRequest):
            meta.direction_id = request.direction_id
        if request.sakiko_form and ("sakiko" in outcome.added_character_ids
                                    or any(r.character_id == "sakiko" for r in request.roles)):
            draft.set_character_form(request.sakiko_form)
        settings = [TheaterCharacterMeta(character_id=r.character_id, talk_style=r.talk_style,
                                         interaction_details=r.interaction_details) for r in request.roles]
        meta.character_0, meta.character_1 = settings[:2]
        extra = [role.character_id for role in settings[2:]]
        if not isinstance(request, CreateScriptRequest):
            # 删除某位演员的全部戏份也不意味着将其移出可用名单。
            extra = meta.extra_character_ids + extra
        meta.extra_character_ids = list(dict.fromkeys(extra + outcome.added_character_ids))
        for role in settings[2:]:
            meta.extra_character_settings[role.character_id] = role
        return SavedScript(draft, tuple(message.id for message in new))

    def commit(self, manager: ChatManager, file: Path, request: ScriptRequest, outcome: GenerationOutcome,
               *, cancelled=None) -> SavedScript:
        """提交本剧，返回应绑定的新实例及配音范围。主程序可使用独立的临时 manager。"""
        result = self._prepare(request, outcome)
        return self._publish(manager, file, result, cancelled=cancelled)

    def commit_retry(self, manager: ChatManager, file: Path, ids: tuple[str, ...],
                     previous: GenerationOutcome, updated: GenerationOutcome) -> SavedScript:
        """按首次提交返回的台词 ID 合并重试结果，绝不重复插入台词或重新安排配音。"""
        if (self.creating or not previous.retry_state or not updated.ok or not ids
                or len(previous.messages) != len(ids) or len(updated.messages) != len(ids)):
            raise ValueError("缺少有效的导演重试结果")
        draft = Chat.from_dict(deepcopy(self.original))
        messages = draft.message_list
        start = next((i for i, msg in enumerate(messages) if msg.id == ids[0]), -1)
        if start < 0 or tuple(msg.id for msg in messages[start:start + len(ids)]) != ids:
            raise ScriptConflict()
        for offset, (old, new) in enumerate(zip(previous.messages, updated.messages)):
            message = messages[start + offset]
            # 在最新快照上只改导演负责的字段。首次保存后才完成的音频、静音和时间轴均原样保留。
            if old.get("scene_before") != new.get("scene_before"):
                if message.scene_before != old.get("scene_before"):
                    raise ScriptConflict()
                message.scene_before = deepcopy(new.get("scene_before"))
            if old.get("performance") != new.get("performance"):
                if message.performance != PerformanceSelection.from_value(old.get("performance")):
                    raise ScriptConflict()
                message.performance = PerformanceSelection.from_value(new.get("performance"))

        if previous.next_anchor_scene_before != updated.next_anchor_scene_before:
            # 原有补偿可能因为重试后已恢复场景而不再需要，此时须还原改戏之前的后文指令。
            request = previous.retry_state.session.context.request
            if not isinstance(request, RewriteSegmentRequest) or start + len(ids) >= len(messages):
                raise ScriptConflict()
            original_scene = request.existing_messages[request.end_index + 1].get("scene_before")
            following = messages[start + len(ids)]
            if following.scene_before != (previous.next_anchor_scene_before or original_scene):
                raise ScriptConflict()
            following.scene_before = deepcopy(updated.next_anchor_scene_before or original_scene)
        return self._publish(manager, file, SavedScript(draft, ids))

    def _publish(self, manager: ChatManager, file: Path, result: SavedScript, *, cancelled=None) -> SavedScript:
        """普通生成和导演重试共用同一套锁、冲突检查及原子写入流程。"""
        draft = result.chat
        key = draft.chat_id
        target = Path(file).resolve()
        expected = fingerprint(self.original)
        with manager._save_lock, conversation_lock(target):
            if manager.storage_error:
                raise RuntimeError(manager.storage_error)
            live = manager.get_chat_by_id(key)
            if self.creating:
                if live is not None:
                    raise ScriptConflict()
                previous = {}
            else:
                # 先检查生成期间当前窗口是否继续编辑，再由 merge_scripts 检查磁盘上的并发修改。
                if live is None or fingerprint(live.to_dict()) != expected:
                    raise ScriptConflict()
                # 首次启动时默认空剧本只在内存中。按新增项合并，磁盘若已占用同一 ID 仍拒绝覆盖。
                if (manager.write_scope == ChatType.SMALL_THEATER and key not in manager._theater_baseline
                        and not live.message_list):
                    previous = {}
                else:
                    previous = {key: manager._theater_baseline.get(key, expected)}
            latest, _ = migrate_document(target, read_document(target))
            if self.creating:
                # 用户填写表单期间，另一个窗口也可能创建同名剧本。
                titles = {row.get("title") for row in latest["chat_list"]
                          if row.get("mode") == "scripted-dialogue"}
                draft.name = unique_script_title(draft.name, titles)
            payload = draft.to_dict()
            current = merge_scripts(latest, [payload], previous)
            # 等待存档锁期间用户也能停止。原子替换开始后以真实落盘结果为准。
            if cancelled is not None and cancelled():
                raise InterruptedError("创作已停止，未保存剧本。")
            write_document(target, latest)
            # 至此原子替换已成功，才让界面和后续配音任务看到新的剧本实例。
            sync_saved_fields(draft, payload)
            draft._timeline.storage_owner = weakref.ref(manager)
            if live is None:
                manager.chat_list.append(draft)
            else:
                manager.chat_list[manager.chat_list.index(live)] = draft
            manager._theater_baseline.update(current)
        return result
