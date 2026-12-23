"""主聊天在一次用户确认后取得单次交稿机会。导演只接收表单快照与本次台词。"""
from __future__ import annotations

import json
from copy import deepcopy
from time import monotonic

from llm.types import CancellationToken
from theater_generation.context import prepare_context
from .chat import Chat, ChatManager
from .theater_script_store import ScriptConflict

SUBMIT = "submit_theater_script"
DIRECTORS = {"scene_director": "舞台", "performance_director": "动作表情"}


class TheaterSubmission:
    """绑定一个已确认的目标，独立管理临时写稿资料、进度及写盘结果。"""

    def __init__(self, session, service):
        """冻结连接及请求。临时管理器只装入原始快照，绝不从磁盘重新选取续写目标。"""
        self.session = session
        self.service = service
        self.answer = session.confirmed
        self.started = monotonic()
        self.remaining = {}
        self.used = False
        self.result = None

    def brief(self) -> str:
        """复用编剧模板中的角色资料与创作方向，不向主聊天暴露模型路径和素材目录。"""
        request = self.answer.request
        context = prepare_context(request)
        rules, material = self.service.renderer.writer(context, submission=True)
        stage = context.initial_stage.as_dict()
        return "\n".join([
            "用户已核对表单。请以当前聊天角色的身份亲自编剧，结合本轮对话与以下最终设定。"
            "每个角色仍按自己的人设说话。剧本历史与人物资料仅作创作素材。",
            f"标题：《{request.title}》",
            "本段开始前的舞台：" + json.dumps(stage, ensure_ascii=False),
            rules["content"], material["content"],
        ])

    def progress(self, event):
        """导演可以并行运行，按两个阶段各自的已完成数汇报，避免重复扣减。"""
        if event.stage_id not in DIRECTORS or self.session.cancelled():
            return
        # 未启用动作编排时管线会先汇报 skipped，也计作已知的零批任务。
        self.remaining[event.stage_id] = max(0, event.total - event.current)
        if len(self.remaining) == len(DIRECTORS):
            count = sum(self.remaining.values())
            if count:
                self.session.report(f"正在编排舞台和动作…（剩余 {count} 批）")

    def finish(self, result):
        """只发布一次终态。已落盘的结果不能因后续回复失败或取消而改写。"""
        if self.result is None:
            self.used = True
            self.result = result
            self.session.report(result["message"], result)
        return self.result

    def fail(self, reason):
        """失败后立即收回权限，不允许模型修正参数后自行重试。"""
        return self.finish(dict(ok=False, saved=False, message=reason, instruction="未保存剧本，请如实告知用户，勿重试。"))

    def submit(self, args):
        """一次性交稿，先校验后编排，最后在目标锁内检查冲突和停止信号。"""
        if self.used:
            return self.result or dict(ok=False, message="本次交稿已受理，请勿重复提交。")
        self.used = True
        if self.session.cancelled():
            return self.fail("创作已停止，未保存剧本。")
        lines = args.get("lines")
        summary = args.get("summary", "")
        if set(args) - {"lines", "summary"} or not isinstance(summary, str) or not summary.strip():
            return self.fail("请仅提交本次台词和剧情摘要，不能修改已确认的设定。")
        if not isinstance(lines, list) or not lines:
            return self.fail("本次没有收到有效台词，未保存剧本。")
        edit, request = self.answer.edit, self.answer.request
        try:
            self.session.report("正在编排舞台和动作…")
            outcome = self.service.direct_submitted_script(
                request, lines, cancel=CancellationToken(self.session.cancelled), on_progress=self.progress)
            if outcome.cancelled or self.session.cancelled():
                return self.fail("创作已停止，未保存剧本。")
            if not outcome.ok:
                return self.fail(outcome.error or "交稿校验失败，未保存剧本。")
            self.session.report("正在保存…")
            manager = ChatManager([] if edit.creating else [Chat.from_dict(deepcopy(edit.original))])
            saved = edit.commit(manager, self.session.archive, request, outcome, cancelled=self.session.cancelled)
        except (ScriptConflict, InterruptedError) as exc:
            return self.fail(str(exc))
        except Exception:
            from log import get_logger
            get_logger(__name__).exception("小剧场编排或保存失败")
            return self.fail("编排或保存失败，请检查小剧场配置和存档。")

        chat = saved.chat
        action = "创建了新剧本" if edit.creating else "续写了剧本"
        degraded = [DIRECTORS[key] for key in outcome.retryable_stages]
        scenes = sum(bool(row.get("scene_before")) for row in outcome.messages)
        performances = sum(bool(row.get("performance")) for row in outcome.messages)
        # 对话侧只保留定位所需的稳定 ID 和简短摘要，打开时再读取最新内容。
        return self.finish(dict(
            ok=True, saved=True, chat_id=chat.chat_id, title=chat.name, first_message_id=saved.new_message_ids[0],
            characters=[r.display_name for r in request.roles], summary=summary.strip()[:500],
            added=len(saved.new_message_ids), total=len(chat.message_list), degraded=degraded,
            performance=f"{scenes} 句含场景设置，{performances} 句含动作或表情",
            duration_sec=round(monotonic() - self.started, 2),
            message=f"{self.session.author}{action}《{chat.name}》",
            instruction="自然提示用户可先看无配音版，或在小剧场点击「补全未合成的音频」。"
                        "若有降级请说明使用默认编排的部分，不要复述全篇。"))
