"""主聊天按轮次调用的小剧场工具。查询只读存档，写入由用户确认后的单次交稿流程负责。"""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Callable
from uuid import uuid4

from live2d_support.theater_cast import TheaterCast, theater_opening_names
from runtime.conversation_storage import CorruptConversation, conversation_lock, read_document
from theater_generation.directions import Directions
from theater_generation.types import CreationDraft, LENGTH_RANGES, ScriptRequest
from .archive import UnsupportedArchive, python_meta
from .chat import Chat, ChatType
from .theater_script_store import ScriptEdit
from .theater_submission import TheaterSubmission

LIST = "list_theater_scripts"
CREATE = "create_theater_script"
CONTINUE = "continue_theater_script"
PAGE_SIZE = 10
ARCHIVE = Path(__file__).resolve().parents[2] / "reference_audio" / "all_conversation.json"


class UnrecoverableScriptError(ValueError):
    """修改申请参数也无法解决的问题，本轮不再申请。"""


class MissingCast(UnrecoverableScriptError):
    """创作所需角色未安装，区别于模型拼错 ID 或用户取消确认。"""


def _catalog_character(key: str) -> tuple[str, str] | None:
    """按下载器目录 ID 或明确的中日文名称识别角色，不对未知 ID 做模糊猜测。"""
    from live2d_download.hosted.catalog import CHARACTERS

    key = key.strip().casefold()
    if not key:
        return None
    if key in CHARACTERS:
        return key, CHARACTERS[key]["display_name"]
    for role, info in CHARACTERS.items():
        names = [info["display_name"], *info.get("jp_aliases", [])]
        if any(key == name.casefold() for name in names):
            return role, info["display_name"]
    return None


@lru_cache(maxsize=1)
def direction_options() -> dict:
    """只加载一次内置方向表，避免每轮聊天重复读取灵感卡资源。"""
    return Directions().by_id


@dataclass(frozen=True)
class CreationPrompt:
    """跨线程传递一次创作意愿，主会话 ID 与待续写的剧本 ID 各自独立。"""

    chat_id: str
    turn_id: str
    request_id: str
    author: str
    draft: CreationDraft
    roster: TheaterCast


@dataclass(frozen=True)
class ConfirmedCreation:
    """保留表单提交时的参数与原存档快照，不能在交稿时重新选档。"""

    edit: ScriptEdit
    request: ScriptRequest


def _text(args: dict, key: str) -> str:
    """对缺省字段使用空字符串，拒绝把列表或对象隐式转换成正文。"""
    value = args.get(key, "")
    if not isinstance(value, str):
        raise ValueError(f"{key} 必须是文本")
    return value.strip()


class TheaterTools:
    """每个用户轮次独立持有申请状态，不向其他轮次或会话授予权限。"""

    def __init__(self, chat_id: str, turn_id: str, author: str, characters,
                 confirm: Callable[[CreationPrompt], ConfirmedCreation | None],
                 cancelled: Callable[[], bool], archive: Path = ARCHIVE, *,
                 service_factory=None, on_status=None):
        """仅保存本轮依赖，普通聊天不会因此加载小剧场存档。"""
        self.chat_id = chat_id
        self.turn_id = turn_id
        self.author = author
        self.characters = {c.character_folder_name: c for c in characters if c.character_folder_name
                           and not getattr(c, "is_user", False)}
        self.confirm = confirm
        self.cancelled = cancelled
        self.archive = archive
        self.service_factory = service_factory
        self.on_status = on_status
        self.call_id = ""
        self.submission = None
        self.requested = False  # 已进入确认流程或遇到不可恢复错误，新建和续写共用此限制。
        self.missing_cast = False
        self.confirmed: ConfirmedCreation | None = None
        self.directions = direction_options()

    def report(self, message, result=None):
        """只刷新申请对应的状态行。展示异常不能撤销已经成功的写入。"""
        if self.on_status and self.call_id:
            try:
                if self.missing_cast and result and not result.get("ok"):
                    message += "可以打开「Live2D 模型下载器」，下载缺少的角色后重启主程序。"
                self.on_status(self.call_id, message, result)
            except Exception:
                from log import get_logger
                get_logger(__name__).exception("小剧场进度通知失败")

    def _read(self, target: str = "") -> list[Chat]:
        """锁内读取最新磁盘文档，锁外解析目标剧本，不触碰主聊天管理器的缓存。"""
        with conversation_lock(self.archive):
            rows = read_document(self.archive)["chat_list"]
        try:
            scripts = [Chat.from_dict(row) for row in rows if row.get("mode") == "scripted-dialogue"
                       and (not target or row.get("id") == target)]
        except (ValueError, UnsupportedArchive) as exc:
            raise UnrecoverableScriptError("剧本存档损坏或版本不兼容，无法读取。") from exc
        if target and len(scripts) != 1:
            raise ValueError("chat_id 未匹配到唯一的剧本，请用 list_theater_scripts 重新查询。")
        return scripts

    def _roster(self, chat: Chat) -> TheaterCast:
        """用存档身份和本机已安装资源解析中文名，保留缺失的历史角色。"""
        return TheaterCast(chat, theater_opening_names(chat), list(self.characters.values()), facing=None)

    def query(self, args: dict) -> dict:
        """列表按全量筛选后分页，按 ID 回看只返回台词和必要的说话人信息。"""
        if self.cancelled():
            return {"ok": False, "message": "本轮已停止"}
        try:
            target = _text(args, "chat_id")
            title = _text(args, "title").casefold()
            actor = _text(args, "character").casefold()
            page = args.get("page", 1)
            if type(page) is not int or page < 1:
                raise ValueError("页码应为正整数")
            matches = []
            for chat in self._read(target):
                cast = self._roster(chat)
                ids = cast.role_ids()
                names = [cast.label(key) for key in ids]
                summary = dict(chat_id=chat.chat_id, title=chat.name, characters=names,
                               line_count=len(chat.message_list),
                               updated_at=python_meta(chat._timeline.data).get("theaterUpdatedAt"))
                if target:
                    lines = [dict(speaker=cast.label(msg.speaker_id) if msg.speaker_id else msg.character_name,
                                  text=msg.text, translation=msg.translation) for msg in chat.message_list]
                    return dict(ok=True, **summary, lines=lines)
                if title in chat.name.casefold() and (not actor or any(
                        actor in value.casefold() for value in ids + names)):
                    matches.append(summary)
            # 旧档没有可靠的更新时间，保留原顺序，绝不把整份聊天文件的时间当成每篇的时间。
            matches.sort(key=lambda row: row["updated_at"] or "", reverse=True)
            start = (page - 1) * PAGE_SIZE
            return dict(ok=True, scripts=matches[start:start + PAGE_SIZE], total=len(matches),
                        page=page, next_page=page + 1 if start + PAGE_SIZE < len(matches) else None)
        except (ValueError, OSError, TimeoutError) as exc:
            return {"ok": False, "message": str(exc)}

    def create(self, args: dict) -> dict:
        """申请新建，确认之前只使用临时空白剧本。"""
        return self._apply(args, creating=True)

    def extend(self, args: dict) -> dict:
        """申请续写，必须用用户所指的剧本 ID 定位。"""
        return self._apply(args, creating=False)

    def _prepare(self, args: dict, creating: bool) -> CreationPrompt:
        """校验模型参数并建立表单快照，补齐人数、方向等工作留给用户。"""
        field = "characters" if creating else "add_characters"
        keys = args.get(field, [])
        if not isinstance(keys, list) or any(not isinstance(k, str) for k in keys):
            raise ValueError(f"{field} 必须是角色 ID 字符串数组。")
        if creating:
            chat = Chat(type_=ChatType.SMALL_THEATER)
        else:
            target = _text(args, "chat_id")
            if not target:
                raise ValueError("续写缺少 chat_id，请用 list_theater_scripts 查询目标剧本。")
            chat = self._read(target)[0]
        roster = self._roster(chat)
        missing = []
        if not creating:
            for role in roster.opening:
                if not role:
                    raise UnrecoverableScriptError("剧本缺少开场角色信息，无法续写。")
                if role not in self.characters:
                    known = _catalog_character(role)
                    missing.append(known[1] if known else roster.label(role))
        installed_names = {character.character_name for character in self.characters.values()}
        for key in keys:
            if key not in self.characters:
                known = _catalog_character(key)
                if known and known[0] not in self.characters and known[1] not in installed_names:
                    missing.append(known[1])
        if missing:
            action = "创建" if creating else "续写"
            raise MissingCast(f"软件包中缺少{'、'.join(dict.fromkeys(missing))}，无法{action}指定剧本。")
        if creating and len(self.characters) < 2:
            raise MissingCast("软件包中可用角色不足两位，无法创建剧本。")
        invalid = [key for key in dict.fromkeys(keys) if key not in self.characters]
        if invalid:
            names = "、".join(repr(key[:48]) for key in invalid[:5])
            raise ValueError(f"{field} 中的角色 ID {names} 无效，请按工具参数中的已安装角色名单修正。")
        length = _text(args, "length")
        direction = _text(args, "direction")
        form = _text(args, "sakiko_form")
        if length and length not in LENGTH_RANGES:
            raise ValueError("length 必须是以下篇幅之一：" + "、".join(LENGTH_RANGES))
        if direction and direction not in self.directions:
            raise ValueError("direction 必须是以下创作方向之一：" + "、".join(self.directions))
        if form not in ("", "black", "white"):
            raise ValueError("sakiko_form 只能是 black 或 white。")
        draft = CreationDraft(mode="create" if creating else "continue",
                              characters=tuple(dict.fromkeys(keys)), idea=_text(args, "premise"),
                              title=_text(args, "title") if creating else chat.name,
                              direction_id=direction, length=length or None, sakiko_form=form or None)
        return CreationPrompt(self.chat_id, self.turn_id, uuid4().hex, self.author, draft, roster)

    def _apply(self, args: dict, creating: bool) -> dict:
        """确认前可修正参数，整轮最多弹出一次确认窗口。"""
        if self.submission and self.submission.result is not None:
            return self.submission.result
        if self.cancelled() or self.requested:
            return {"ok": False, "message": "本轮不能再次申请创作，请勿重试。"}
        try:
            prompt = self._prepare(args, creating)
        except (UnrecoverableScriptError, CorruptConversation) as exc:
            self.requested = True
            self.missing_cast = isinstance(exc, MissingCast)
            return {"ok": False, "message": str(exc)}
        except (ValueError, OSError) as exc:
            return {"ok": False, "message": str(exc)}
        # 进入确认前关闭申请入口。驳回、关闭或确认后发生异常都不能再次弹窗。
        self.requested = True
        if self.cancelled():
            return {"ok": False, "message": "本轮已停止"}
        answer = self.confirm(prompt)
        if self.cancelled() or answer is None:
            return {"ok": False, "message": "用户未确认创作，本轮不再申请，未生成或保存剧本。"}
        self.confirmed = answer
        request = answer.request
        try:
            service = self.service_factory()
            config = service.config
            # 本地兼容接口可以无密钥，订阅路线必须能定位到已授权账户。
            if not config.model.rsplit("/", 1)[-1].strip():
                return {"ok": False, "message": "请先选择小剧场生成模型，未保存剧本。"}
            if not service.transport:
                if config.route == "chatgpt-subscription" and not config.account_id:
                    return {"ok": False, "message": "请先连接 ChatGPT 账户，未保存剧本。"}
                if config.provider == "custom" and not config.base_url:
                    return {"ok": False, "message": "请先配置自定义模型地址，未保存剧本。"}
                if config.route == "standard" and not (config.api_key or config.base_url):
                    return {"ok": False, "message": "请先配置小剧场模型的连接凭据，未保存剧本。"}
            submission = TheaterSubmission(self, service)
            brief = submission.brief()
        except Exception:
            from log import get_logger
            get_logger(__name__).exception("准备小剧场创作失败")
            return {"ok": False, "message": "无法准备创作，请检查模型连接和角色资料。"}
        self.submission = submission
        self.report(f"{self.author}正在编写台词…")
        return dict(ok=True, status="settings_confirmed", saved=False, title=request.title,
                    characters=[r.character_id for r in request.roles], premise=request.idea,
                    direction=request.direction_id, length=request.length, sakiko_form=request.sakiko_form,
                    writing_brief=brief, message="请立即调用 submit_theater_script 交稿。提交成功前不能声称已保存。")
