"""主聊天一次确认后可局部修稿，导演和存档只接收一份校验通过的稿件。"""
from __future__ import annotations

import json
from copy import deepcopy
from time import monotonic

from llm.types import CancellationToken
from log import get_logger
from theater_generation.context import prepare_context
from .chat import Chat, ChatManager
from .theater_draft import CORRECT, SUBMIT, TheaterDraft
from .theater_script_store import ScriptConflict

logger = get_logger(__name__)
DIRECTORS = {"scene_director": "舞台", "performance_director": "动作表情"}


class TheaterSubmission:
    """绑定一个已确认的目标，独立管理临时写稿资料、进度及写盘结果。"""

    MAX_CORRECTIONS = 2

    def __init__(self, session, service):
        """冻结连接及请求。临时管理器只装入原始快照，绝不从磁盘重新选取续写目标。"""
        self.session = session
        self.service = service
        self.answer = session.confirmed
        self.started = monotonic()
        self.remaining = {}
        self.used = False
        self.result = None
        self.draft = None
        self.corrections = 0
        self._log_id = str(getattr(session, "turn_id", ""))[:12]

    @property
    def tool_name(self):
        """每轮只允许当前阶段的工具，修稿期间不接收另一份全文。"""
        return CORRECT if self.draft is not None else SUBMIT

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
            self.draft = None
            self.result = result
            self.session.report(result["message"], result)
        return self.result

    def fail(self, reason):
        """终态失败后收回权限，避免重试编排或重复写盘。"""
        return self.finish(dict(ok=False, saved=False, message=reason, instruction="未保存剧本，请如实告知用户，勿重试。"))

    def submit(self, args):
        """接收一次全文，后续请求只能对这份草稿局部修正。"""
        if self.used:
            return self.result or dict(ok=False, message="本次交稿已受理，请勿重复提交。")
        if self.session.cancelled():
            return self.fail("创作已停止，未保存剧本。")
        if self.draft is not None:
            return self.fail("不能重新提交全文，未保存剧本。")
        lines = args.get("lines")
        if not isinstance(lines, list) or not lines:
            logger.info("[小剧场交稿][%s] 初稿未通过，缺少有效的 lines 数组", self._log_id)
            return self.fail("本次没有收到有效台词，未保存剧本。")
        self.draft = TheaterDraft(lines, args.get("summary"), self.answer.request.roles)
        extra = len(args.keys() - {"lines", "summary"})
        if extra:
            self.draft.repairs["忽略交稿顶层额外字段"] += extra
        return self._check_or_direct()

    def correct(self, args):
        """每个修稿请求消耗一次机会，包括参数无效的请求。"""
        if self.used or self.draft is None:
            return self.result or dict(ok=False, saved=False, message="没有待修正的剧本。")
        if self.session.cancelled():
            return self.fail("创作已停止，未保存剧本。")
        self.corrections += 1
        try:
            self.draft.correct(args)
        except ValueError as exc:
            return self._check_or_direct(str(exc))
        return self._check_or_direct()

    def _log_validation(self, problem):
        """按轮次记录校验统计和安全的修复明细，不记录原稿、补丁原文或摘要。"""
        draft = self.draft
        stage = f"第 {self.corrections} 次局部修稿" if self.corrections else "初稿"
        remaining = sum(map(len, draft.errors.values())) + int(draft.needs_summary)
        if remaining:
            outcome = "修稿次数用尽" if self.corrections >= self.MAX_CORRECTIONS else "等待局部修稿"
        else:
            outcome = "校验通过，进入导演阶段"
        logger.info("[小剧场交稿][%s] %s共 %d 句，自动修复 %d 处，剩余问题 %d 处，%s",
                    self._log_id, stage, len(draft.lines), sum(draft.repairs.values()), remaining, outcome)
        for detail, count in draft.repairs.items():
            suffix = f"（{count} 处）" if count > 1 else ""
            logger.debug("[小剧场交稿][%s] 自动修复 %s%s", self._log_id, detail, suffix)
        if problem:
            logger.debug("[小剧场交稿][%s] 本次修稿参数不合规，整批未合并", self._log_id)
        for number, fields in draft.errors.items():
            logger.debug("[小剧场交稿][%s] 第 %d 句待修正 %s", self._log_id, number, ", ".join(fields))
        if draft.needs_summary:
            logger.debug("[小剧场交稿][%s] 待补交 summary", self._log_id)

    def _check_or_direct(self, problem=""):
        """只向模型回传句子编号及问题字段，合格后关闭修稿入口并启动导演。"""
        draft = self.draft
        self._log_validation(problem)
        if draft.errors or draft.needs_summary:
            issues = [f"第 {n} 句需修正 {', '.join(fields)}" for n, fields in draft.errors.items()]
            if draft.needs_summary:
                issues.append("缺少非空剧情摘要 summary")
            if problem:
                issues.insert(0, problem)
            if self.corrections >= self.MAX_CORRECTIONS:
                return self.fail("修稿后仍未通过校验，未保存剧本。" + "；".join(issues[:3]))
            self.session.report(f"正在修正剧本…（{self.corrections + 1}/{self.MAX_CORRECTIONS}）")
            return dict(ok=False, saved=False, status="correction_required", message="；".join(issues),
                        instruction=f"保留原稿，立即单独调用 {CORRECT}，只补上述字段。同一句的修改放在一起。"
                                    "说话人须用已确认角色 ID，旁白用空字符串。不要重交全文。")

        self.used = True
        lines, summary = draft.lines, draft.summary
        self.draft = None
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
            logger.exception("小剧场编排或保存失败")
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
            instruction="若有降级请说明使用默认编排的部分，不要复述全篇。"))
