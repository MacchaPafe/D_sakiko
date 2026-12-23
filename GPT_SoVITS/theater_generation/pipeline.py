"""一次生成的调度器。网络任务只返回数据，合并结果和进度通知均在调用线程执行。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

from llm.errors import LLMError

from .model_client import ModelClient, error_message
from .performance_director import collect_batches, direct_batch
from .scene_director import direct_scenes
from .speaker_resolver import NormalizedScript
from .types import GenerationOutcome, ProgressCallback, StageProgressEvent
from .validator import validate_batch, validate_scenes
from .writer import write_lines

if TYPE_CHECKING:
    from .service import GenerationSession


SCENE = "scene_director"
PERFORMANCE = "performance_director"
Job = tuple[str, int]
LABELS = {SCENE: "舞台编排", PERFORMANCE: "动作表情搭配"}


@dataclass
class DirectorState:
    """保留本次片段、批次及独立任务结果，重试时复用已成功部分。"""

    session: GenerationSession
    script: NormalizedScript
    batches: list[list[dict]]
    scenes: dict[int, dict] = field(default_factory=dict)
    selections: dict[int, dict] = field(default_factory=dict)
    failures: dict[Job, str] = field(default_factory=dict)
    notes: dict[Job, list[str]] = field(default_factory=dict)
    asset_entries: dict | None = None

    def for_retry(self) -> DirectorState:
        """浅复制任务结果表。每个任务整项替换，取消或失败时旧版本仍可使用。"""
        return replace(self, selections=self.selections.copy(), failures=self.failures.copy(),
                       notes=self.notes.copy())

    def warnings(self) -> list[str]:
        """按阶段和批次汇总警告，避免并发完成顺序改变展示顺序。"""
        result = list(self.script.warnings)
        for key in sorted(self.notes):
            result.extend(self.notes[key])
        result.extend(self.failures[key] for key in sorted(self.failures))
        return result


class Pipeline:
    """编排一次完整创作或一次局部重试，本身不接触活动存档。"""

    def __init__(self, client: ModelClient, catalog, progress: ProgressCallback | None):
        """绑定本轮请求、素材源和可选的进度监听器。"""
        self.client = client
        self.catalog = catalog
        self.progress = progress
        self.stage = "writer"

    def emit(self, stage: str, status: str, message: str, current: int = 0, total: int = 0) -> None:
        """在任务边界发送结构化进度，回调中触发取消也能阻止后续工作。"""
        self.stage = stage
        if self.progress:
            self.progress(StageProgressEvent(stage, status, message, current, total))
        self.client.check()

    def failure(self, exc: Exception) -> GenerationOutcome:
        """取消与编剧错误都不产出可保存结果，保留已发生的用量记录。"""
        cancelled = self.client.cancel.cancelled or getattr(exc, "code", "") == "cancelled"
        message = "生成已取消" if cancelled else error_message(exc)
        if self.progress:
            self.progress(StageProgressEvent(self.stage, "skipped" if cancelled else "failed", message))
        return GenerationOutcome(False, error=message, cancelled=cancelled, llm_results=self.client.results)

    def prepare_script(self, session, submitted_lines=None) -> DirectorState:
        """两种编剧入口共用标准化和动作分批，交稿模式不请求独立编剧。"""
        external = submitted_lines is not None
        if external:
            raw = submitted_lines
        else:
            self.emit("writer", "running", "正在构思台词")
            raw = write_lines(session, self.client)
        self.emit("normalize", "running", "正在核对说话人")
        try:
            script = session.normalize(raw, confirmed_cast=external)
        except ValueError:
            # 进度页将身份核对归在编剧节点，不能把缺字段的台词标记为编剧成功。
            self.stage = "writer"
            raise
        self.emit("normalize", "degraded" if script.warnings else "done",
                  "；".join(script.warnings) or "已核对参演名单")
        self.emit("writer", "done", f"已生成 {len(script.lines)} 句台词")
        batches = []
        if session.context.request.enable_v3_performance:
            batches = collect_batches(script, script.warnings)
        return DirectorState(session, script, batches)

    def _request(self, state: DirectorState, job: Job):
        """在线程池中执行单个导演请求，排队期间已取消的任务不会发起网络调用。"""
        self.client.check()
        stage, index = job
        if stage == SCENE:
            return direct_scenes(state.session, state.script, self.catalog, self.client, state.asset_entries)
        return direct_batch(state.session, state.script, state.batches[index], self.client)

    def _accept(self, state: DirectorState, job: Job, response, notes: list[str]) -> None:
        """只在校验成功后替换该任务负责的结果，避免错误批次污染其他角色。"""
        stage, index = job
        if stage == SCENE:
            raw, assets = response
            context = state.session.context
            if raw and not any(isinstance(raw.get(str(row["idx"])), dict) for row in state.script.lines):
                raise ValueError("舞台导演没有返回有效的台词序号")
            state.scenes = validate_scenes(state.script, context.initial_stage.cast, context.is_script_start,
                                           raw, assets, notes)
        else:
            valid = validate_batch(state.script, state.batches[index], response, notes)
            state.selections.update(valid)
        state.failures.pop(job, None)

    def _fallback(self, state: DirectorState, job: Job, exc: Exception) -> None:
        """舞台失败时本地补位，动作失败仅将该批次的目标句交给情绪自动匹配。"""
        stage, index = job
        if stage == SCENE:
            context = state.session.context
            state.scenes = validate_scenes(state.script, context.initial_stage.cast,
                                           context.is_script_start, {}, {}, [])
            message = "舞台编排失败，已自动安排出场"
        else:
            batch = state.batches[index]
            ids = {role["character_id"] for role in batch}
            for row in state.script.lines:
                if row["speaker_id"] in ids:
                    state.selections[row["idx"]] = {"motion": "auto", "expression": "auto"}
            names = "、".join(role["display_name"] for role in batch)
            message = f"「{names}」动作搭配失败，已按情绪匹配"
        state.failures[job] = f"{message}（{error_message(exc)}）"

    def direct(self, state: DirectorState, jobs: list[Job]) -> None:
        """舞台和所有动作批次共享两个并发名额，按节点独立汇报降级和进度。"""
        totals = {stage: sum(key[0] == stage for key in jobs) for stage in LABELS}
        completed = {stage: 0 for stage in LABELS}
        for stage, total in totals.items():
            if total:
                self.emit(stage, "running", "正在进行" + LABELS[stage], 0, total)
        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="theater") as pool:
            futures = {pool.submit(self._request, state, job): job for job in jobs}
            for future in as_completed(futures):
                self.client.check()
                job = futures[future]
                stage, _ = job
                notes = []
                try:
                    self._accept(state, job, future.result(), notes)
                except Exception as exc:
                    # 用户主动停止和模型超时有不同语义。前者必须终止整轮，不能保存降级剧本。
                    if isinstance(exc, LLMError) and exc.code == "cancelled":
                        self.client.cancel.cancel()
                    self.client.check()
                    self._fallback(state, job, exc)
                state.notes[job] = notes
                completed[stage] += 1
                failures = [msg for key, msg in state.failures.items() if key[0] == stage]
                status = "running"
                message = f"{LABELS[stage]} {completed[stage]}/{totals[stage]}"
                if completed[stage] == totals[stage]:
                    status = "degraded" if failures else "done"
                    message = "；".join(failures) if failures else LABELS[stage] + "完成"
                self.emit(stage, status, message, completed[stage], totals[stage])

    def finish(self, state: DirectorState) -> GenerationOutcome:
        """从原始上下文重新计算出口保护，保留进度页需要的失败任务及本轮用量。"""
        self.emit("validator", "running", "正在校验剧本和后文衔接")
        outcome = state.session.finalize(state.script, state.scenes, state.selections)
        outcome.warnings = state.warnings()
        outcome.llm_results = self.client.results
        if state.failures:
            outcome.retry_state = state
        self.emit("validator", "done", "剧本校验完成")
        return outcome

    def run(self, session, on_preview=None, *, submitted_lines=None) -> GenerationOutcome:
        """执行编剧、标准化、两个导演及最终校验，未开启的动作阶段不发请求。"""
        state = self.prepare_script(session, submitted_lines)
        if on_preview:
            # 只交付阅读所需的不可变文本，不暴露待编排的台词字典或导演备注。
            on_preview(tuple((line["character_name"], line["translation"] or line["text"])
                             for line in state.script.lines))
            self.client.check()
        jobs = [(SCENE, 0)]
        if state.batches:
            jobs.extend((PERFORMANCE, idx) for idx in range(len(state.batches)))
        else:
            self.emit(PERFORMANCE, "skipped", "未启用动作搭配或无可用的 V3 发言角色")
        self.direct(state, jobs)
        return self.finish(state)
