"""主聊天按轮次调用的小剧场工具。查询只读存档，写入由用户确认后的单次交稿流程负责。"""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Callable
from uuid import uuid4

from live2d_support.theater_cast import TheaterCast, theater_opening_names
from runtime.conversation_storage import conversation_lock, read_document
from theater_generation.directions import Directions
from theater_generation.types import CreationDraft, LENGTH_RANGES, ScriptRequest
from .archive import python_meta
from .chat import Chat, ChatType
from .theater_script_store import ScriptEdit
from .theater_submission import TheaterSubmission

LIST = "list_theater_scripts"
CREATE = "create_theater_script"
CONTINUE = "continue_theater_script"
PAGE_SIZE = 10
ARCHIVE = Path(__file__).resolve().parents[2] / "reference_audio" / "all_conversation.json"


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
        self.requested = False
        self.confirmed: ConfirmedCreation | None = None
        self.directions = direction_options()

    def report(self, message, result=None):
        """只刷新申请对应的状态行。展示异常不能撤销已经成功的写入。"""
        if self.on_status and self.call_id:
            try:
                self.on_status(self.call_id, message, result)
            except Exception:
                from log import get_logger
                get_logger(__name__).exception("小剧场进度通知失败")

    def _read(self, target: str = "") -> list[Chat]:
        """锁内读取最新磁盘文档，锁外解析目标剧本，不触碰主聊天管理器的缓存。"""
        with conversation_lock(self.archive):
            rows = read_document(self.archive)["chat_list"]
        scripts = [Chat.from_dict(row) for row in rows if row.get("mode") == "scripted-dialogue"
                   and (not target or row.get("id") == target)]
        if target and len(scripts) != 1:
            raise ValueError("未找到唯一的目标剧本，请重新查询")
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
        keys = args.get("characters" if creating else "add_characters", [])
        if not isinstance(keys, list) or any(not isinstance(k, str) or k not in self.characters for k in keys):
            raise ValueError("请使用已安装角色的准确 ID")
        length = _text(args, "length")
        direction = _text(args, "direction")
        form = _text(args, "sakiko_form")
        if length and length not in LENGTH_RANGES:
            raise ValueError("无效的篇幅")
        if direction and direction not in self.directions:
            raise ValueError("无效的创作方向")
        if form not in ("", "black", "white"):
            raise ValueError("无效的祥子形态")
        if creating:
            chat = Chat(type_=ChatType.SMALL_THEATER)
        else:
            target = _text(args, "chat_id")
            if not target:
                raise ValueError("请先查询并选择要续写的剧本")
            chat = self._read(target)[0]
        roster = self._roster(chat)
        if not creating:
            missing = [roster.label(k) if k else "未知角色" for k in roster.opening if k not in self.characters]
            if missing:
                raise ValueError("无法续写，缺少基础角色：" + "、".join(missing))
        draft = CreationDraft(mode="create" if creating else "continue",
                              characters=tuple(dict.fromkeys(keys)), idea=_text(args, "premise"),
                              title=_text(args, "title") if creating else chat.name,
                              direction_id=direction, length=length or None, sakiko_form=form or None)
        return CreationPrompt(self.chat_id, self.turn_id, uuid4().hex, self.author, draft, roster)

    def _apply(self, args: dict, creating: bool) -> dict:
        """同轮最多申请一次。确认后只开放一次交稿机会，随后由导演和存档服务接管。"""
        if self.submission and self.submission.result is not None:
            return self.submission.result
        if self.cancelled() or self.requested:
            return {"ok": False, "message": "本轮不能再次申请创作，请勿重试。"}
        # 先占用本轮申请机会，避免无效草稿之后再用其他参数发起第二次申请。
        self.requested = True
        try:
            prompt = self._prepare(args, creating)
        except (ValueError, OSError, TimeoutError) as exc:
            return {"ok": False, "message": str(exc)}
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
