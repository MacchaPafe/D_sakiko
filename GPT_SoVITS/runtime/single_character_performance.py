"""单角色声音、口型与动作协调；宿主负责窗口和 OpenGL 上下文。"""

from __future__ import annotations
from collections import deque
from collections.abc import Mapping
import os
import random
import time
import wave
import pygame
from live2d.utils.lipsync import WavHandler
from live2d_support.motion_semantics import motion_group_for_emotion
from live2d_support.motion_selection import select_random_motion
from live2d_support.runtime_adapter import Live2DModelProtocol
from log import get_logger
from runtime.segment_pcm import SegmentPCM
from runtime.lip_sync import mouth_frame_interval
from runtime.speech_cue import MIN_SECONDS, follow_time, latest_follow_time, speech_pauses
from performance_types import PerformanceSelection


def has_voice_audio(path: object) -> bool:
    """统一识别缺失音频与合成器的静音占位文件。"""
    return (
        isinstance(path, str) and bool(path) and path != "NO_AUDIO"
        and not os.path.normpath(path).endswith(os.path.join("silent_audio", "silence.wav"))
    )


class SingleCharacterPerformance:
    def __init__(self):
        self.motion_is_over = False
        self.wavHandler = WavHandler()
        self.lipSyncN: float = 1.4
        self.mouth_update_interval = mouth_frame_interval(60)
        self.mouth_update_count = 0
        self.mouth_keep_open_value = 0.0
        self.live2d_this_turn_motion_complete = True
        self.think_motion_is_over = True
        self.run = True
        self.sakiko_state = True
        self.if_sakiko = False
        self.if_mask = True
        self.is_display_text = True

        # 解决睁眼太快的突兀问题，强制睁眼过渡
        self.force_eyes_open = False
        self.eye_open_pending = False
        self.eye_open_transition_start = 0.0
        self.eye_open_transition_duration = 0.1
        self.eye_open_param_ids = ("eye_l_open", "eye_r_open")
        self.eye_open_start_values = {
            param_id: 1.0 for param_id in self.eye_open_param_ids
        }

        self.follow_selection: PerformanceSelection | None = None
        self.follow_at: float | None = None
        self.follow_expression_at: float | None = None
        self.follow_pauses: tuple[float, list[tuple[float, float]]] | None = None
        self.follow_motion_end: float | None = None
        self.audio_started_at = 0.0
        self.v2_follow_candidates: tuple[str, tuple[int, ...]] | None = None
        self.long_audio_duration_seconds = 0.0
        self.long_audio_path = ""

        self.idle_recover_timer = time.time()
        self.pending = deque()
        self.active_segment = None
        self.cancelled_turns = set()
        self.thinking = False
        self.structured_mode = False
        self.on_event = lambda event: None
        self.on_subtitle = lambda text: None
        self.on_dialogue = lambda text, translation: self.on_subtitle(
            text + ("\n" + translation if translation else "")
        )
        self.last_idle = time.time()
        self.last_think_motion = float("-inf")
        self.audio_started = False
        self.audio_failed = False
        self.start_deadline = 0.0
        self.recording = False
        self.last_interaction = float("-inf")
        # 普通窗口保留字幕；桌宠按播放完成时间自动收起。
        self.subtitle_hide_delay: float | None = None
        self.subtitle_deadline: float | None = None
        self.subtitle_read_seconds = 6.0
        self.text_segment_deadline = 0.0
        self.farewell_started = False
        self.farewell_finished = False
        self.farewell_deadline = 0.0
        self.generation_open = False
        self.independent_performance = False
        self._performance_model: Live2DModelProtocol | None = None
        self.segment_motion_complete = True
        self.segment_motion_deadline = 0.0
        self.segment_motion_token = None
        self.segment_text_complete = True
        self.segment_error = ""

    def finish_farewell(self, *args: object) -> None:
        """告别动作结束后仅发送一次完成回执。"""
        if self.farewell_finished:
            return
        self.farewell_finished = True
        self.on_event({"type": "farewell_complete"})

    def start_farewell(self, model: Live2DModelProtocol) -> None:
        """清空对话演出后播放告别，缺失动作时立即完成。"""
        if self.farewell_started:
            return
        self.stop()
        self.structured_mode = True
        self.farewell_started = True
        self.farewell_deadline = time.monotonic() + 8.0
        model.set_parameter_value("mouth_open_y", 0.0)
        if not model.StartRandomMotion(
            "bye", 3, self.onStartCallback, self.finish_farewell, position="C"
        ):
            self.finish_farewell()

    def play_interaction(
        self, model: Live2DModelProtocol, *, blocked: bool = False
    ) -> bool:
        """空闲点击时播放通用待机动作，并限制连续点击频率。"""
        now = time.monotonic()
        if self.farewell_started or blocked or self.busy or self.thinking or self.recording or self.audio_busy():
            return False
        if now - self.last_interaction < 1.0:
            return False
        self.last_interaction = now
        for group in ("IDLE", "idle_motion"):
            if model.StartRandomMotion(
                group, 2, self.onStartCallback, self.onFinishCallback, position="C"
            ):
                self.last_idle = time.time()
                return True
        return False

    def _active_pcm(self) -> SegmentPCM | None:
        """读取当前演出独占的首段 PCM 播放器。"""
        return self.active_segment.get("pcm_player") if self.active_segment is not None else None

    def audio_busy(self) -> bool:
        """统一计算流式首段与完整 WAV 的播放状态。"""
        pcm = self._active_pcm()
        if pcm is not None:
            return pcm.busy()
        return bool(pygame.mixer.get_init() and pygame.mixer.music.get_busy())

    @property
    def busy(self):
        return self.active_segment is not None or bool(self.pending)

    def command(self, command: dict[str, object], model: Live2DModelProtocol) -> bool:
        kind = command.get("type")
        if kind == "farewell":
            self.start_farewell(model)
            return True
        if self.farewell_started:
            return True
        if kind in {"start_talking", "stop_talking"}:
            self.recording = kind == "start_talking"
        key = (command.get("chat_id"), command.get("turn_id"))
        if kind == "segment_text_complete":
            segment = self.active_segment
            if segment is not None and key == (segment.get("chat_id"), segment.get("turn_id")) and command.get("segment_id") == segment.get("segment_id"):
                self.segment_text_complete = True
            return True
        if kind == "play_segment":
            self.structured_mode = True
            if key not in self.cancelled_turns:
                segment = dict(command)
                if segment.get("stream_audio"):
                    segment["pcm_player"] = SegmentPCM()
                self.pending.append(segment)
            return True
        if kind in {"segment_pcm", "segment_pcm_end"}:
            segments = [self.active_segment, *self.pending]
            for segment in segments:
                if (
                    segment is not None
                    and key == (segment.get("chat_id"), segment.get("turn_id"))
                    and command.get("segment_id") == segment.get("segment_id")
                ):
                    player = segment.get("pcm_player")
                    if isinstance(player, SegmentPCM):
                        if kind == "segment_pcm_end":
                            player.finish(bool(command.get("audio_error")))
                            segment["audio_path"] = command.get("audio_path")
                        else:
                            sample_rate, pcm = command.get("sample_rate"), command.get("pcm")
                            if isinstance(sample_rate, int) and isinstance(pcm, bytes):
                                player.add(sample_rate, pcm)
                    break
            return True
        if kind == "thinking":
            self.structured_mode = True
            self.thinking = True
            self.generation_open = True
            self.subtitle_deadline = None
            if self.subtitle_hide_delay is not None:
                self.on_subtitle("")
            self._reset_visual_performance()
            self._start_thinking_motion(model)
            return True
        if kind == "generation_finished":
            self.thinking = False
            self.generation_open = False
            return True
        if kind == "cancel_turn":
            self.cancelled_turns.add(key)
            self.pending = deque(
                x for x in self.pending if (x.get("chat_id"), x.get("turn_id")) != key
            )
            if (
                self.active_segment is not None
                and (
                    self.active_segment.get("chat_id"),
                    self.active_segment.get("turn_id"),
                )
                == key
            ):
                pcm = self._active_pcm()
                if pcm is not None:
                    pcm.stop()
                if pygame.mixer.get_init():
                    pygame.mixer.music.stop()
                self.active_segment = None
                self.segment_motion_token = None
            self.thinking = False
            self.generation_open = False
            self._reset_visual_performance()
            self._reset_long_audio_motion_loop()
            self.wavHandler = WavHandler()
            model.set_parameter_value("mouth_open_y", 0.0)
            self.on_subtitle("")
            self.subtitle_deadline = None
            return True
        return False

    def _start_thinking_motion(self, model: Live2DModelProtocol) -> None:
        """立即尝试思考动作，独立记录重播时间，缺失动作时不逐帧重试。"""
        self.last_think_motion = time.monotonic()
        self.last_idle = time.time()
        self.think_motion_is_over = False
        if not model.StartRandomMotion(
            "text_generating", 3,
            self.onStartCallback_think_motion_version,
            self.onFinishCallback_think_motion_version,
            position="C",
        ):
            self.think_motion_is_over = True

    def _start_segment_audio(self, segment: dict[str, object]) -> None:
        """在动作实际开始时一次性启动声音、字幕与聊天文字显示回执。"""
        if self.active_segment is not segment or self.audio_started:
            return
        self.audio_started = True
        self.audio_started_at = time.monotonic()
        self.text_segment_deadline = time.monotonic() + self.subtitle_read_seconds
        path = segment.get("audio_path")
        if self._active_pcm() is not None:
            self._pump_pcm()
        elif has_voice_audio(path):
            self.onStartCallback_emotion_version(path)
            self.audio_failed = not self.audio_busy()
        if self.segment_motion_complete:
            self.motion_is_over = True
        text = str(segment.get("text") or "")
        translation = str(segment.get("translation") or "")
        self.on_dialogue(text, translation)
        self._emit_playback_event(segment, "playback_started")

    def _pump_pcm(self) -> None:
        """播放失败时释放通道，让文字与演出按正常回执收尾。"""
        pcm = self._active_pcm()
        if pcm is not None:
            try:
                pcm.pump()
            except pygame.error:
                get_logger(__name__).exception("首段流式音频播放失败")
                pcm.stop()
                pcm.finish(error=True)
            self.audio_failed = pcm.failed

    def _emit_playback_event(
        self, segment: dict[str, object], event_type: str, **fields: object,
    ) -> None:
        """仅向主进程发送可序列化的段落资料和演出回执。"""
        event = {key: value for key, value in segment.items() if key != "pcm_player"}
        self.on_event(dict(event, type=event_type, **fields))

    def _segment_motion_callbacks(self, segment):
        """动作回调绑定本段和本次动作，取消、换模型及后续重播后旧回调失效。"""
        token = object()
        self.segment_motion_token = token
        self.segment_motion_complete = False
        self.motion_is_over = False
        self.segment_motion_deadline = time.monotonic() + max(60.0, self.long_audio_duration_seconds + 5.0)

        def started(*args):
            """同步开启仍有效的当前段。"""
            if self.active_segment is segment and self.segment_motion_token is token:
                self.onStartCallback()
                self._start_segment_audio(segment)

        def finished(*args):
            """结束当前段的动作等待，并沿用原有眼睛恢复流程。"""
            if self.active_segment is segment and self.segment_motion_token is token:
                self.segment_motion_complete = True
                self.onFinishCallback()

        return started, finished

    def _update_segment_motion(self, model) -> None:
        """回调丢失时查询运行时；持续不结束的异常动作有界降级，避免卡住回复。"""
        if self.segment_motion_complete:
            return
        check = getattr(model, "is_motion_finished", None)
        if self.audio_started and callable(check) and check() is True:
            self.segment_motion_complete = True
            self.onFinishCallback()
        elif time.monotonic() >= self.segment_motion_deadline:
            self.segment_motion_complete = True
            self.segment_motion_token = None
            self.motion_is_over = True
            self._reset_long_audio_motion_loop()
            self.segment_error = "动作结束回执超时，已继续后续回复。"
            get_logger(__name__).warning(self.segment_error)

    def update_playback(self, model: Live2DModelProtocol) -> None:
        """每帧推进本段，声音、动作和文字均完成后才释放下一段。"""
        if self._performance_model is not model:
            self.mouth_update_count = 0
            self._reset_visual_performance()
            self._performance_model = model
            # 换装或渲染失败后旧模型不会再回调，声音和文字仍可完成。
            self.segment_motion_token = None
            self.segment_motion_complete = True
            self._reset_long_audio_motion_loop()
        if self.farewell_started:
            if time.monotonic() >= self.farewell_deadline:
                self.finish_farewell()
            return
        now = time.time()
        if self.active_segment is None and self.pending:
            segment = self.pending.popleft()
            self.active_segment = segment
            self.audio_started = False
            self.audio_failed = False
            self.start_deadline = time.monotonic() + 0.25
            self.segment_text_complete = not bool(segment.get("wait_for_text"))
            self.segment_error = ""
            self.thinking = False
            text = str(segment.get("text") or "")
            translation = str(segment.get("translation") or "")
            self.subtitle_deadline = None
            self.subtitle_read_seconds = min(8.0, len(text + translation) / 6.0)
            group = motion_group_for_emotion(
                str(segment.get("emotion")), default="happiness"
            )
            self.independent_performance = getattr(model, "version", None) == "v3"
            apply_performance = getattr(model, "apply_performance", None)
            if self.independent_performance and callable(apply_performance):
                self._reset_eye_open_transition()
            self._prepare_long_audio_motion_loop(str(segment.get("audio_path") or ""))
            if self.independent_performance:
                selection = PerformanceSelection.from_value(segment.get("performance"))
                if selection and (selection.follow_motion or selection.follow_expression):
                    self.follow_selection = selection
            on_start, on_finish = self._segment_motion_callbacks(segment)
            try:
                if self.independent_performance and callable(apply_performance):
                    started = apply_performance(
                        segment.get("performance"), str(segment.get("emotion") or ""),
                        context=(segment.get("chat_id"), segment.get("turn_id")),
                        on_start=on_start, on_finish=on_finish, restart_motion=True,
                    )
                else:
                    started = self._start_dialogue_motion(model, group, on_start, on_finish)
            except Exception:
                get_logger(__name__).exception("段落动作启动失败，保留语音与文字")
                started = False
            if not started:
                on_finish()
                self._start_segment_audio(segment)
        segment = self.active_segment
        if segment is not None:
            if not self.audio_started and time.monotonic() >= self.start_deadline:
                self._start_segment_audio(segment)
            if self.audio_started:
                self._pump_pcm()
            self._update_segment_motion(model)
            self._update_follow_up(model, segment)
            text_only = self._active_pcm() is None and not has_voice_audio(segment.get("audio_path"))
            if self.audio_started and not self.audio_busy() and self.segment_motion_complete and self.segment_text_complete and (
                not (text_only or self.audio_failed)
                or time.monotonic() >= self.text_segment_deadline
            ):
                self.active_segment = None
                self.segment_motion_token = None
                self.idle_recover_timer = now
                self._reset_long_audio_motion_loop()
                if self.subtitle_hide_delay is not None:
                    has_audio = not text_only
                    # 无声音段落已在演出阶段保留阅读时间，结束后直接收起。
                    delay = self.subtitle_hide_delay if has_audio and not self.audio_failed else 0.0
                    self.subtitle_deadline = time.monotonic() + delay
                self._emit_playback_event(
                    segment,
                    "playback_failed" if self.audio_failed or self.segment_error else "playback_complete",
                    error=self.segment_error or ("音频播放失败，已保留文字。" if self.audio_failed else ""),
                )
        if (
            self.subtitle_deadline is not None
            and not self.busy
            and not self.thinking
            and time.monotonic() >= self.subtitle_deadline
        ):
            self.subtitle_deadline = None
            self.on_subtitle("")
        if self.thinking and self.think_motion_is_over and time.monotonic() - self.last_think_motion >= 15:
            self._start_thinking_motion(model)
        elif not self.busy and not self.thinking and not self.generation_open and now - self.last_idle > 25 and now - self.idle_recover_timer > 2.5:
            self._reset_visual_performance()
            started = model.StartRandomMotion(
                "IDLE", 1, self.onStartCallback, self.onFinishCallback, position="C"
            )
            if started:
                self.motion_is_over = False
            self.last_idle = now
        if (
            not self.busy
            and not self.thinking
            and not self.generation_open
            and self.motion_is_over
            and now - self.idle_recover_timer > 2.5
        ):
            self._reset_visual_performance()
            model.StartRandomMotion(
                "idle_motion", 1, self.onStartCallback, position="C"
            )
            self.idle_recover_timer = now
            self.last_idle = now
        self._update_long_audio_motion_loop(model)
        if not self.independent_performance:
            self._update_eye_open_transition(model)
        mouth = 0.0
        pcm = self._active_pcm()
        if pcm is not None:
            playing = pcm.channel is not None and pcm.channel.get_busy()
        else:
            playing = self.audio_busy() and self.wavHandler.Update()
        if playing:
            if self.mouth_update_count % self.mouth_update_interval == 0:
                rms = pcm.rms() if pcm is not None else self.wavHandler.GetRms()
                self.mouth_keep_open_value = rms * self.lipSyncN
                if not __import__("math").isfinite(self.mouth_keep_open_value):
                    self.mouth_keep_open_value = 0.0
            mouth = self.mouth_keep_open_value
            self.mouth_update_count += 1
        else:
            self.mouth_update_count = 0
            self.mouth_keep_open_value = 0.0
        # V3 每帧都会重新应用动作尾值和表情，无声时也要在绘制前覆盖开合度。
        model.set_parameter_value("mouth_open_y", mouth)

    def _reset_visual_performance(self) -> None:
        """清除旧模型选择和表情保护，使取消及外部切换即时生效。"""
        reset = getattr(self._performance_model, "reset_performance", None)
        if callable(reset):
            reset()
        self.independent_performance = False
        self._reset_eye_open_transition()

    def stop(self):
        self._reset_visual_performance()
        self.generation_open = False
        self.pending.clear()
        pcm = self._active_pcm()
        if pcm is not None:
            pcm.stop()
        self.active_segment = None
        self.segment_motion_token = None
        self.thinking = False
        self.recording = False
        self.subtitle_deadline = None
        self.on_subtitle("")
        self._reset_long_audio_motion_loop()
        if pygame.mixer.get_init():
            pygame.mixer.music.stop()

    # 动作播放开始后调用
    def onStartCallback(self, *args):
        self.motion_is_over = False
        self._reset_eye_open_transition()
        # print(f"touched and motion [] is started")

    def onStartCallback_think_motion_version(self, *args):
        self.think_motion_is_over = False
        self._reset_eye_open_transition()

    def onStartCallback_emotion_version(self, audio_file_path, *args):
        self.mouth_update_count = 0
        self.mouth_keep_open_value = 0.0
        if not self.independent_performance:
            self.motion_is_over = False
        self._reset_eye_open_transition()
        # print(f"touched and motion [] is started")
        logger = get_logger(__name__)
        if not audio_file_path or not os.path.isfile(audio_file_path):
            logger.warning("跳过无效音频路径：%s", audio_file_path)
            return
        try:
            # 播放音频
            pygame.mixer.music.load(audio_file_path)
            pygame.mixer.music.play()
            self.audio_started_at = time.monotonic()
        except pygame.error as exc:
            logger.warning("播放音频失败，已跳过：%s，错误：%s", audio_file_path, exc)
            return
        # 处理口型同步
        if (
            audio_file_path != "../reference_audio/silent_audio/silence.wav"
        ):  # 该函数无法处理无声音频
            try:
                self.wavHandler.Start(audio_file_path)
            except Exception as exc:
                logger.warning(
                    "口型同步读取音频失败，已跳过：%s，错误：%s", audio_file_path, exc
                )

    # 动作播放结束后调用
    def onFinishCallback(self, *args):
        # print("motion finished")
        self.motion_is_over = True
        if not self.independent_performance:
            self._queue_eye_open_transition()
        self.idle_recover_timer = time.time()

    def onFinishCallback_think_motion_version(self, *args):
        self.think_motion_is_over = True
        self._queue_eye_open_transition()

    def _reset_eye_open_transition(self):
        self.force_eyes_open = False
        self.eye_open_pending = False
        self.eye_open_transition_start = 0.0
        self.eye_open_start_values = {
            param_id: 1.0 for param_id in self.eye_open_param_ids
        }

    def _queue_eye_open_transition(self):
        self.force_eyes_open = False
        self.eye_open_pending = True
        self.eye_open_transition_start = 0.0

    def _get_model_parameter_value(
        self, model, param_id: str, default: float = 1.0
    ) -> float:
        get_parameter_value = getattr(model, "get_parameter_value", None)
        if callable(get_parameter_value):
            try:
                return float(get_parameter_value(param_id, default))
            except Exception:
                return default
        try:
            for index in range(model.GetParameterCount()):
                param = model.GetParameter(index)
                if getattr(param, "id", "") == param_id:
                    return max(0.0, min(1.0, float(getattr(param, "value", default))))
        except Exception:
            pass
        return default

    def _set_model_eye_open_values(self, model, value_by_param_id):
        set_parameter_value = getattr(model, "set_parameter_value", None)
        if callable(set_parameter_value):
            for param_id, value in value_by_param_id.items():
                try:
                    set_parameter_value(param_id, value)
                except Exception:
                    pass
            return
        try:
            for param_id, value in value_by_param_id.items():
                model.SetParameterValue(param_id, value)
        except Exception:
            pass

    def _update_eye_open_transition(self, model):
        if self.eye_open_pending:
            self.eye_open_start_values = {
                param_id: self._get_model_parameter_value(model, param_id)
                for param_id in self.eye_open_param_ids
            }
            if self.eye_open_start_values.get("eye_l_open", 1.0) > 0.5:
                self._reset_eye_open_transition()
                return
            self.eye_open_transition_start = time.time()
            self.eye_open_pending = False

        if self.eye_open_transition_start <= 0:
            if self.force_eyes_open:
                self._set_model_eye_open_values(
                    model, {param_id: 1.0 for param_id in self.eye_open_param_ids}
                )
                self._reset_eye_open_transition()
            return

        elapsed = time.time() - self.eye_open_transition_start
        progress = max(0.0, min(1.0, elapsed / self.eye_open_transition_duration))
        eye_values = {
            param_id: start_value + (1.0 - start_value) * progress
            for param_id, start_value in self.eye_open_start_values.items()
        }
        self._set_model_eye_open_values(model, eye_values)
        if progress >= 1.0:
            self._set_model_eye_open_values(
                model, {param_id: 1.0 for param_id in self.eye_open_param_ids}
            )
            self._reset_eye_open_transition()

    def _update_follow_up(self, model, segment) -> None:
        """两个通道共享一次录音分析，同一停顿合并提交，只有动作等待首动作结束。"""
        selection = self.follow_selection
        if not selection or not self.audio_started:
            return
        pcm = self._active_pcm()
        if self.audio_failed or self.segment_error or not self.audio_busy() or (pcm and pcm.failed):
            self.follow_selection = None
            return
        position = pcm.position() if pcm else time.monotonic() - self.audio_started_at
        if self.segment_motion_complete and self.follow_motion_end is None:
            self.follow_motion_end = position
        if pcm and not pcm.ended:
            return
        try:
            if self.follow_pauses is None:
                self.follow_pauses = speech_pauses(segment["audio_path"])
                if selection.follow_expression:
                    self.follow_expression_at = follow_time(*self.follow_pauses, None, position)
            motion, face = selection.follow_motion, selection.follow_expression
            if motion and self.follow_motion_end is not None and self.follow_at is None:
                self.follow_at = follow_time(*self.follow_pauses, self.follow_motion_end, position)

            due_motion = due_face = None
            if face and (self.follow_expression_at is None or position >= self.follow_expression_at):
                if self.follow_expression_at is not None and position - self.follow_expression_at <= .20:
                    due_face = face
                face = None
            if motion and self.follow_motion_end is not None and (self.follow_at is None or position >= self.follow_at):
                if self.follow_at is not None and position - self.follow_at <= .20:
                    due_motion = motion
                motion = None
            if not motion and not face:
                self.follow_selection = None
            elif motion != selection.follow_motion or face != selection.follow_expression:
                self.follow_selection = PerformanceSelection(follow_motion=motion, follow_expression=face)
            if (due_motion or due_face) and position <= latest_follow_time(*self.follow_pauses):
                model.apply_follow_up(PerformanceSelection(follow_motion=due_motion, follow_expression=due_face))
        except Exception:
            self.follow_selection = None
            get_logger(__name__).warning("跳过本段可选续接，保留原演出", exc_info=True)

    def _reset_long_audio_motion_loop(self):
        self.follow_selection = None
        self.follow_at = None
        self.follow_expression_at = None
        self.follow_pauses = None
        self.follow_motion_end = None
        self.v2_follow_candidates = None
        self.long_audio_duration_seconds = 0.0
        self.long_audio_path = ""

    def _get_audio_duration_seconds(self, audio_file_path: str) -> float:
        if not audio_file_path or not os.path.isfile(audio_file_path):
            return 0.0
        try:
            with wave.open(audio_file_path, "rb") as audio_file:
                frame_rate = audio_file.getframerate()
                if frame_rate <= 0:
                    return 0.0
                return audio_file.getnframes() / frame_rate
        except Exception:
            pass
        try:
            return float(pygame.mixer.Sound(audio_file_path).get_length())
        except Exception:
            return 0.0

    def _prepare_long_audio_motion_loop(self, audio_file_path: str):
        self._reset_long_audio_motion_loop()
        self.long_audio_duration_seconds = self._get_audio_duration_seconds(audio_file_path)
        self.long_audio_path = audio_file_path

    def _start_dialogue_motion(self, model, group, on_start, on_finish):
        """V2 长句显式抽取起手，保留同一朝向组中其余动作的原生索引。"""
        files = getattr(model, "motion_files_by_group", None)
        if (getattr(model, "version", None) == "v2" and isinstance(files, Mapping)
                and (self.long_audio_duration_seconds >= MIN_SECONDS or self._active_pcm() is not None)):
            selected = select_random_motion(group, "C", files, files)
            if selected is not None:
                resolved, first = selected
                # 同一个 .mtn 常被重复列出以增加权重，不能只排除一个索引。
                paths = [os.path.normcase(os.path.normpath(path)) for path in files[resolved]]
                alternatives = tuple(i for i, path in enumerate(paths) if path != paths[first])
                if alternatives:
                    started = model.StartMotion(resolved, first, 3, on_start, on_finish)
                    if started:
                        self.v2_follow_candidates = (resolved, alternatives)
                    return started
        return model.StartRandomMotion(group, 3, on_start, on_finish, position="C")

    def _update_long_audio_motion_loop(self, model):
        """V2 和 V3 共用 RMS 停顿、首动作留白、尾声保护与迟帧限制。"""
        candidates = self.v2_follow_candidates
        if not candidates or (self.active_segment is not None and not self.audio_started):
            return
        pcm = self._active_pcm()
        if (not self.audio_busy() or (pcm and pcm.failed) or getattr(model, "version", None) != "v2"
                or (self.active_segment is not None and (self.audio_failed or self.segment_error))):
            self.v2_follow_candidates = None
            return
        if not self.motion_is_over:
            return
        position = pcm.position() if pcm else time.monotonic() - self.audio_started_at
        if self.follow_motion_end is None:
            self.follow_motion_end = position
        if pcm and not pcm.ended:
            return
        if self.follow_pauses is None:
            # 流式首段直到 PCM 结束才有完整的录音路径。
            path = self.active_segment.get("audio_path") if pcm else self.long_audio_path
            try:
                self.follow_pauses = speech_pauses(path)
                self.follow_at = follow_time(*self.follow_pauses, self.follow_motion_end, position)
            except (OSError, EOFError, wave.Error, ValueError, TypeError):
                self.v2_follow_candidates = None
                return
        if self.follow_at is not None and position < self.follow_at:
            return
        self.v2_follow_candidates = None
        if (self.follow_at is None or position - self.follow_at > .20
                or position > latest_follow_time(*self.follow_pauses)):
            return

        group, indices = candidates
        on_start, on_finish = self.onStartCallback, self.onFinishCallback
        if self.active_segment is not None:
            on_start, on_finish = self._segment_motion_callbacks(self.active_segment)
        self.motion_is_over = False
        try:
            started = model.StartMotion(group, random.choice(indices), 3, on_start, on_finish)
        except Exception:
            get_logger(__name__).exception("长语音追加动作失败，继续当前声音与文字")
            started = False
        if not started:
            on_finish()
