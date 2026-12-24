"""普通 Qt 与桌宠共享的轮次、TTS 和演出编排，不依赖聊天控件。"""

from __future__ import annotations

from copy import copy, deepcopy
from collections import deque
import re
import threading
from typing import TYPE_CHECKING, cast
import uuid

from llm.errors import LLMError

# 单段动作已有 60 秒保护，额外留出合成、展示和调度时间。超时只能停止，不能放行。
INTERIM_TIMEOUT_PER_LINE = 120.0

if TYPE_CHECKING:
    from audio_generator import VoiceTaskHandle, WorkerCommand
    from character import CharacterAttributes


def clean_text_for_audio(text: str) -> str:
    text = (
        re.sub(r"（.*?）|\(.*?\)|\[.*?]", "", text)
        .replace("「", "")
        .replace("」", "")
        .strip()
    )
    return text if text and not re.fullmatch(r"[\W_]+", text) else "不能送去合成"


class RuntimeEventSink:
    """提供生成器沿用的 Queue.put 接口，将完成事件交给公共运行时。"""

    def __init__(self, runtime):
        self.runtime = runtime

    def put(self, event):
        self.runtime.accept_event(event)

    def track_interim(self, payload):
        """在投递给语音线程之前登记本批台词，避免漏掉快速回执。"""
        return self.runtime.track_interim(payload)


class RuntimeInputQueue:
    """让引擎的提醒回调也遵守公共忙碌状态；普通命令仍沿用原队列。"""

    def __init__(self, runtime):
        self.runtime = runtime

    def put(self, event):
        if isinstance(event, str):
            command = self.runtime.engine._normalize_input_command(event)
            if command and command.get("type") == "send_message":
                self.runtime.queue_internal(command["chat_id"], event)
                return
        self.runtime.commands.put(event)

    def get(self, *args, **kwargs):
        return self.runtime.commands.get(*args, **kwargs)

    def empty(self):
        return self.runtime.commands.empty()


class ConversationRuntime:
    def __init__(self, engine, audio, characters, commands, events, presentation):
        self.engine = engine
        self.audio = audio
        self.characters = {c.character_name: c for c in characters}
        self.commands = commands
        self.events = events
        self.presentation = presentation
        self.chat_manager = engine.chat_manager
        self._lock = threading.RLock()
        self._interim_condition = threading.Condition(self._lock)
        self._interim_lines: set[str] = set()
        self._interim_failed = False
        self.active = None
        self._replaying: bool = False
        self._pending = set()
        self._generation_done = False
        self._status = "ok"
        self._sequence = 0
        self._closed = False
        self.event_sink = RuntimeEventSink(self)
        self.input_queue = RuntimeInputQueue(self)
        self._internal = deque()
        self._segments = {}
        self._started_segments = set()
        self._display_start = None
        self._displayed_indices = set()
        self._preview: tuple[WorkerCommand, VoiceTaskHandle] | None = None
        self._streaming_first: VoiceTaskHandle | None = None
        self._refresh_audio_on_complete = False

    def queue_internal(self, chat_id, text):
        with self._lock:
            if not self._closed:
                self._internal.append((chat_id, text))

    def take_internal(self, chat_id):
        with self._lock:
            if self.busy or self._closed:
                return None
            for item in tuple(self._internal):
                if self.chat_manager.get_chat_by_id(item[0]) is None:
                    self._internal.remove(item)
                elif item[0] == chat_id:
                    self._internal.remove(item)
                    return item[1]
            return None

    @property
    def busy(self):
        with self._lock:
            return self.active is not None

    @property
    def is_replaying(self) -> bool:
        """区分可被下一次回放替换的历史演出与正在生成的新回复。"""
        with self._lock:
            return self.active is not None and self._replaying

    def matches(self, event):
        with self._lock:
            return self.active == (
                str(event.get("chat_id") or ""),
                str(event.get("turn_id") or ""),
            )

    def submit(
        self,
        chat_id,
        text,
        *,
        append_user_message=True,
        image_source_paths=(),
        draft_attachments=(),
        worldbook_snapshot=None,
    ):
        with self._lock:
            storage_error = getattr(self.chat_manager, "storage_error", None)
            if isinstance(storage_error, str) and storage_error:
                raise RuntimeError(storage_error)
            if self._closed or self.active is not None:
                raise RuntimeError("请等待当前回复或播放完成。")
            if self.chat_manager.get_chat_by_id(chat_id) is None:
                raise ValueError("对话不存在。")
            turn_id = uuid.uuid4().hex
            payload = deepcopy(
                dict(
                    type="send_message",
                    chat_id=chat_id,
                    turn_id=turn_id,
                    text=text,
                    append_user_message=append_user_message,
                    image_source_paths=list(image_source_paths),
                    draft_attachments=list(draft_attachments),
                    worldbook_snapshot=worldbook_snapshot,
                )
            )
            self._submitted = payload
            self._committed = False
            self.active = (chat_id, turn_id)
            self._replaying = False
            self._pending.clear()
            self._generation_done = False
            self._status = "ok"
            self._refresh_audio_on_complete = False
            self._sequence = 0
            self._message_indices = set()
            self._segments.clear()
            self._started_segments.clear()
            self._display_start = len(self.chat_manager.get_chat_by_id(chat_id).message_list)
            self._displayed_indices.clear()
            self._voice_options = {
                key: float(value)
                for key, value in [
                    ("speed_factor", getattr(self.audio, "speed", None)),
                    ("fragment_interval", getattr(self.audio, "pause_second", None)),
                ]
                if isinstance(value, (int, float))
            }
            try:
                self.commands.put(payload)
                self.presentation.put(
                    dict(type="thinking", chat_id=chat_id, turn_id=turn_id)
                )
            except Exception:
                self.active = None
                raise
            return turn_id

    def switch_chat(self, chat_id: str) -> None:
        """切换对话时终止历史回放，仍保护正在生成或自动播放的新回复。"""
        with self._lock:
            if self.busy and not self.is_replaying:
                raise RuntimeError("回复尚未完成，不能切换对话。")
            if self.chat_manager.get_chat_by_id(chat_id) is None:
                raise ValueError("对话不存在。")
            if self.is_replaying:
                self.cancel()
            self.commands.put(dict(type="switch_chat", chat_id=chat_id))

    def track_interim(self, payload):
        """为一批过渡语创建等待函数。先登记全部稳定行 ID，实际段号由播放队列分配。"""
        lines = {segment["line_id"] for segment in payload["segments"]}
        if not lines or not all(lines) or len(lines) != len(payload["segments"]):
            raise ValueError("等待播放的台词缺少唯一身份。")
        timeout = INTERIM_TIMEOUT_PER_LINE * len(lines)
        with self._lock:
            if not self.matches(payload) or self._replaying:
                raise LLMError("cancelled", "本轮对话已停止。")
            if self._interim_lines:
                raise RuntimeError("上一批过渡语尚未结束。")
            self._interim_lines = lines
            self._interim_failed = False
            payload["wait_for_playback"] = True

        def wait():
            """等待实际演出完成，停止、失败及丢失回执均不得触发后续操作。"""
            with self._interim_condition:
                ready = self._interim_condition.wait_for(
                    lambda: not lines or not self.matches(payload) or self._generation_done, timeout)
                if not self.matches(payload) or self._generation_done:
                    raise LLMError("cancelled", "本轮对话已停止。")
                if not ready:
                    self.presentation.put(dict(type="cancel_turn", chat_id=self.active[0], turn_id=self.active[1]))
                    self._pending.clear()
                    self._segments.clear()
                    self._started_segments.clear()
                    lines.clear()
                    raise LLMError("playback_timeout", "等待过渡语播放超时，后续操作已停止。")
                if self._interim_failed:
                    raise LLMError("playback_failed", "过渡语未能完整播放，后续操作已停止。")

        return wait

    def cancel(self):
        with self._lock:
            if self.active is None:
                return
            chat_id, turn_id = self.active
            self.engine.request_cancel_turn(chat_id, turn_id)
            self._discard_preview()
            if self._streaming_first is not None:
                self.audio.discard_preview(self._streaming_first)
                self._streaming_first = None
            chat = self.chat_manager.get_chat_by_id(chat_id)
            if chat is not None:
                for index in getattr(self, "_message_indices", set()):
                    if (
                        isinstance(index, int)
                        and 0 <= index < len(chat.message_list)
                        and not chat.message_list[index].audio_path
                    ):
                        chat.message_list[index].audio_path = "NO_AUDIO"
            self.presentation.put(
                dict(type="cancel_turn", chat_id=chat_id, turn_id=turn_id)
            )
            self.active = None
            self._replaying = False
            self._interim_lines.clear()
            self._interim_condition.notify_all()
            self._pending.clear()
            self._segments.clear()
            self._started_segments.clear()

    def visible_chat(self, chat):
        """重绘时只投影已开始演出的回复，避免合成中的存档内容提前显示。"""
        from chat.chat import Chat

        with self._lock:
            if self.active is None or self.active[0] != chat.chat_id or self._display_start is None:
                return chat
            end = len(chat.message_list)
            for index in range(self._display_start, end):
                if index not in self._displayed_indices and not Chat.is_real_user_message(chat.message_list[index]):
                    end = index
                    break
            visible = copy(chat)
            visible.message_list = chat.message_list[:end]
            visible._display_source = chat
            return visible

    def text_display_finished(self, event):
        """把文字显示完成回执交给当前段，旧轮次和重复回执不能推进其他段。"""
        with self._lock:
            if self.matches(event) and event.get("segment_id") in self._started_segments:
                self.presentation.put(dict(event, type="segment_text_complete"))

    def text_display_started(self, event):
        """Qt 消费开始事件后才纳入重绘，避免排队中的刷新先全文显示又重复追加。"""
        with self._lock:
            if self.matches(event) and event.get("segment_id") in self._started_segments:
                segment = self._segments.get(event.get("segment_id"))
                if segment is not None:
                    self._displayed_indices.add(segment.get("message_index"))

    def accept_event(self, event):
        with self._lock:
            if not isinstance(event, dict):
                self.events.put(event)
                return
            if event.get("type") == "user_message_committed":
                if self.matches(event):
                    self._committed = True
                # 保存成功是草稿确认，即使用户刚停止回复也必须确认原提交。
                self.events.put(event)
                return
            if event.get("type") == "assistant_turn_complete":
                if self.matches(event):
                    self._generation_done = True
                    self._interim_lines.clear()
                    self._interim_condition.notify_all()
                    self._status = str(event.get("status") or "ok")
                    self._finish_if_ready()
                return
            if event.get("turn_id") and not self.matches(event):
                return
            self.events.put(event)

    def playback_event(self, event):
        with self._lock:
            if not self.matches(event) or event.get("segment_id") not in self._pending:
                return
            segment_id = event.get("segment_id")
            if event.get("type") == "playback_started":
                if segment_id in self._started_segments:
                    return
                self._started_segments.add(segment_id)
                segment = self._segments.get(segment_id)
                if segment is not None:
                    self.events.put(dict(segment, type="assistant_segment_started"))
                return
            if event.get("type") in ("playback_complete", "playback_failed"):
                self._pending.discard(segment_id)
                segment = self._segments.pop(segment_id, {})
                # 以本地登记的段号反查台词，不能信任外部事件自报的行 ID。
                line_id = segment.get("line_id")
                if line_id in self._interim_lines:
                    self._interim_lines.remove(line_id)
                    self._interim_failed |= event["type"] == "playback_failed"
                    if not self._interim_lines:
                        self._interim_condition.notify_all()
                self._started_segments.discard(segment_id)
                if event.get("type") == "playback_failed":
                    self.events.put(
                        dict(
                            type="assistant_turn_error",
                            chat_id=self.active[0],
                            turn_id=self.active[1],
                            message=str(event.get("error") or "音频播放失败，已保留文字。"),
                        )
                    )
                self._finish_if_ready()

    def _finish_if_ready(self):
        if self.active is None or not self._generation_done or self._pending:
            return
        chat_id, turn_id = self.active
        self._discard_preview()
        status = self._status
        try:
            self.chat_manager.save()
        except Exception as error:
            status = "error"
            self.events.put(
                dict(
                    type="assistant_turn_error",
                    chat_id=chat_id,
                    turn_id=turn_id,
                    message=f"保存失败，内容仍在内存中：{error}",
                )
            )
        self.active = None
        self._replaying = False
        self.presentation.put(
            dict(type="generation_finished", chat_id=chat_id, turn_id=turn_id)
        )
        self.events.put(
            dict(
                type="assistant_turn_complete",
                chat_id=chat_id,
                turn_id=turn_id,
                status=status,
                refresh_audio=self._refresh_audio_on_complete,
            )
        )
        self._refresh_audio_on_complete = False

    def _discard_preview(self) -> None:
        """释放本轮未被正式回复采用的首段语音。"""
        if self._preview is not None:
            self.audio.discard_preview(self._preview[1])
            self._preview = None

    def discard_first_audio(self, payload: dict[str, object]) -> None:
        """清除工具过渡请求产生的候选首段。"""
        with self._lock:
            if self.matches(payload):
                self._discard_preview()

    def _prepare_speech(
        self, payload: dict[str, object], character: CharacterAttributes,
        segment: dict[str, object], index: int, total: int, options: dict[str, float],
    ) -> WorkerCommand | None:
        """为单段解析实际合成条件，预合成与批量分组使用相同规则。"""
        if not payload.get("if_generate_audio", self.engine.if_generate_audio) or segment.get("force_no_audio"):
            return None
        return self.audio.prepare_character_synthesis(
            clean_text_for_audio(str(segment.get("text") or "")),
            character,
            bool(payload.get("sakiko_state", self.engine.sakiko_state)),
            str(payload.get("audio_language_choice") or self.engine.audio_language_choice),
            segment_index=index + 1,
            segment_total=total,
            emotion=str(segment.get("emotion") or "LABEL_0"),
            pronunciation_overrides=segment.get("pronunciation_overrides") or payload.get("pronunciation_overrides"),
            generation_options=options,
        )

    def prepare_first_audio(self, payload: dict[str, object]) -> None:
        """提交已校验的候选首段，直到整轮确认前仅缓存 PCM。"""
        with self._lock:
            if not self.matches(payload) or self._preview is not None:
                return
            character = self.characters.get(str(payload.get("character_name") or ""))
            segments = payload.get("segments")
            if character is None or not isinstance(segments, list) or not segments or not isinstance(segments[0], dict):
                return
            command = self._prepare_speech(payload, character, segments[0], 0, 1, self._voice_options)
            if command is not None:
                request = cast(dict[str, object], command["payload"])
                request["stream_first"] = True
                self._preview = command, self.audio.submit_voice_task(command)

    @staticmethod
    def _speech_condition(command: WorkerCommand, *, same_text: bool = False) -> dict[str, object]:
        """比较语音模型、参考条件和合成设置，排除纯进度字段。"""
        ignored = {"segment_index", "segment_total", "stream_first"}
        if not same_text:
            ignored.add("text")
        return {key: value for key, value in cast(dict[str, object], command["payload"]).items() if key not in ignored}

    def _play_first_audio(
        self, payload: dict[str, object], segment: dict[str, object], command: WorkerCommand,
    ) -> bool:
        """复用通过确认的首段，边接收 PCM 边交给演出宿主。"""
        with self._lock:
            if not self.matches(payload):
                return True
            preview = self._preview
            condition = self._speech_condition(command, same_text=True)
            if preview is not None and self._speech_condition(preview[0], same_text=True) == condition:
                self._preview = None
                handle = preview[1]
            else:
                self._discard_preview()
                cast(dict[str, object], command["payload"])["stream_first"] = True
                handle = self.audio.submit_voice_task(command)
            self._streaming_first = handle

        event = None
        chunks = handle.pcm
        try:
            while chunks is not None:
                chunk = chunks.get()
                with self._lock:
                    if not self.matches(payload):
                        return True
                    if chunk is None:
                        break
                    if event is None:
                        event = self._queue_segment_playback(payload, segment, "", stream_audio=True)
                    sample_rate, pcm = chunk
                    self.presentation.put(dict(event, type="segment_pcm", sample_rate=sample_rate, pcm=pcm))
            result = self.audio.wait_for_task(handle)
            with self._lock:
                if not self.matches(payload):
                    return True
                path = result.get("output_wav_path")
                valid_path = isinstance(path, str) and bool(path)
                if event is None:
                    if not valid_path:
                        return False
                    self._queue_segment_playback(payload, segment, cast(str, path))
                else:
                    self._store_segment_audio(payload, event, cast(str, path) if valid_path else "NO_AUDIO")
                    self.presentation.put(dict(event, type="segment_pcm_end", audio_error=not valid_path))
                    self._refresh_audio_on_complete = valid_path
                # WAV 已归本轮记录所有，取消不能再按候选文件清理。
                self._streaming_first = None
                return True
        finally:
            with self._lock:
                if self._streaming_first is handle:
                    self._streaming_first = None

    def _batch_after_first(
        self, payload: dict[str, object], character: CharacterAttributes,
        segments: list[object], start: int, options: dict[str, float],
    ) -> tuple[dict[int, str], int]:
        """合成下一组连续且条件相同的台词，失败时由逐段合成接手。"""
        first = segments[start]
        if not isinstance(first, dict):
            return {}, start + 1
        command = self._prepare_speech(payload, character, first, start, len(segments), options)
        if command is None:
            return {}, start + 1
        condition = self._speech_condition(command)
        request = cast(dict[str, object], command["payload"])
        texts = [cast(str, request["text"])]
        end = start + 1
        # 保持原顺序，并限制一批的显存开销和下一段等待时间。
        for index in range(start + 1, min(start + 4, len(segments))):
            segment = segments[index]
            if not isinstance(segment, dict):
                break
            following = self._prepare_speech(payload, character, segment, index, len(segments), options)
            if following is None or self._speech_condition(following) != condition:
                break
            texts.append(cast(str, cast(dict[str, object], following["payload"])["text"]))
            end = index + 1
        if len(texts) == 1 or not self.matches(payload):
            return {}, end
        request["batch_texts"] = texts
        handle = self.audio.submit_voice_task(command)
        result = self.audio.wait_for_task(handle)
        if not self.matches(payload):
            self.audio.discard_preview(handle)
            return {}, end
        paths = result.get("output_wav_paths")
        if not isinstance(paths, list) or len(paths) != len(texts) or not all(isinstance(path, str) for path in paths):
            return {}, end
        return dict(zip(range(start, end), paths)), end

    def _store_segment_audio(
        self, payload: dict[str, object], event: dict[str, object], audio_path: str,
    ) -> None:
        """保存最终 WAV 到当前台词，供播放结束后回放和导出。"""
        chat = self.chat_manager.get_chat_by_id(payload["chat_id"])
        message_index = self._resolve_message_index(chat, event)
        if chat is not None and 0 <= message_index < len(chat.message_list):
            chat.message_list[message_index].audio_path = audio_path
            chat.message_list[message_index].translation = event["translation"]
        event["audio_path"] = audio_path

    @staticmethod
    def _resolve_message_index(chat: object, event: dict[str, object]) -> int:
        """支持以稳定台词 ID 匹配消息的对话记录。"""
        messages = getattr(chat, "message_list", None)
        line_id = event.get("line_id")
        if messages is not None and isinstance(line_id, str) and line_id:
            return next(
                (index for index, message in enumerate(messages) if getattr(message, "id", "") == line_id),
                -1,
            )
        index = event.get("message_index")
        return index if isinstance(index, int) else -1

    def _queue_segment_playback(
        self, payload: dict[str, object], segment: dict[str, object], audio_path: str, *,
        stream_audio: bool = False,
    ) -> dict[str, object]:
        """在当前轮内登记演出，声音流与完成回执共用段落编号。"""
        if payload.get("wait_for_playback") and segment.get("line_id") not in self._interim_lines:
            # 停止或超时后迟到的合成结果不得重新启动表演。
            return {}
        self._sequence += 1
        event = dict(
            type="assistant_segment_ready",
            final_reply=bool(payload.get("turn_complete", True)),
            chat_id=payload["chat_id"],
            turn_id=payload["turn_id"],
            segment_id=self._sequence,
            character_name=payload["character_name"],
            message_index=segment.get("message_index", -1),
            text=str(segment.get("text") or ""),
            translation=str(segment.get("translation") or ""),
            emotion=str(segment.get("emotion") or "LABEL_0"),
            audio_path=audio_path,
            performance=segment.get("performance"),
        )
        if segment.get("line_id"):
            event["line_id"] = segment["line_id"]
            event["message_index"] = self._resolve_message_index(self.chat_manager.get_chat_by_id(payload["chat_id"]), event)
        if stream_audio:
            event["stream_audio"] = True
        if not stream_audio:
            self._store_segment_audio(payload, event, audio_path)
        self._pending.add(self._sequence)
        self._segments[self._sequence] = event
        self.presentation.put(dict(event, type="play_segment", wait_for_text=True))
        return event

    def process_response(self, payload):
        """在 TTS 工作线程中逐段处理，返回路径与轮次绑定，不依赖共享 audio_file_path。"""
        with self._lock:
            if not self.matches(payload) or (payload.get("wait_for_playback") and not self._interim_lines):
                return
            character = self.characters.get(str(payload.get("character_name") or ""))
            segments = payload.get("segments")
            if character is None or not isinstance(segments, list):
                self.accept_event(
                    dict(payload, type="assistant_turn_complete", status="error")
                )
                return
            self._message_indices.update(
                s.get("message_index") for s in segments if isinstance(s, dict)
            )
            if not self._committed:
                self.accept_event(
                    dict(
                        type="user_message_committed",
                        chat_id=payload["chat_id"],
                        turn_id=payload["turn_id"],
                        draft_attachment_ids=[],
                    )
                )
            self.accept_event(
                dict(
                    payload,
                    type="assistant_turn_phase",
                    phase="tts",
                    message_indices=[
                        s.get("message_index") for s in segments if isinstance(s, dict)
                    ],
                )
            )
            voice_options = dict(self._voice_options)
        optimized = payload.get("optimize_voice") is True
        batched: dict[int, str] = {}
        next_batch = 1
        for index, segment in enumerate(segments):
            if not isinstance(segment, dict) or not self.matches(payload):
                continue
            if payload.get("wait_for_playback"):
                with self._lock:
                    if segment.get("line_id") not in self._interim_lines:
                        return
            if optimized and index == 0:
                command = self._prepare_speech(payload, character, segment, index, len(segments), voice_options)
                if command is not None and self._play_first_audio(payload, segment, command):
                    continue
            if optimized and index == next_batch:
                batched, next_batch = self._batch_after_first(payload, character, segments, index, voice_options)
            audio_path = batched.get(index, "NO_AUDIO")
            if index not in batched and payload.get(
                "if_generate_audio", self.engine.if_generate_audio
            ) and not segment.get("force_no_audio"):
                for attempt in range(2):
                    if not self.matches(payload):
                        return
                    try:
                        audio_path = self.audio.generate_audio_for_character_sync(
                            clean_text_for_audio(str(segment.get("text") or "")),
                            character,
                            bool(payload.get("sakiko_state", self.engine.sakiko_state)),
                            str(
                                payload.get("audio_language_choice")
                                or self.engine.audio_language_choice
                            ),
                            segment_index=index + 1,
                            segment_total=len(segments),
                            emotion=str(segment.get("emotion") or "LABEL_0"),
                            pronunciation_overrides=segment.get(
                                "pronunciation_overrides"
                            )
                            or payload.get("pronunciation_overrides"),
                            generation_options=voice_options,
                        )
                        break
                    except Exception as error:
                        self.accept_event(
                            dict(
                                payload,
                                type="assistant_turn_error",
                                message=f"语音合成失败{'，重试中' if attempt == 0 else '，保留文字'}：{error}",
                            )
                        )
            with self._lock:
                if not self.matches(payload):
                    return
                self._queue_segment_playback(payload, segment, audio_path or "NO_AUDIO")
        if payload.get("turn_complete", True):
            self.accept_event(
                dict(payload, type="assistant_turn_complete", status="ok")
            )

    def replay(self, chat_id: str, audio_path: str, emotion: str, text: str = "", translation: str = "", performance: object = None) -> str:
        """替换历史回放并返回新轮次标识，正在生成的新回复仍不可打断。"""
        from performance_types import performance_payload

        with self._lock:
            if self._closed or (self.busy and not self.is_replaying):
                raise RuntimeError("请等待当前回复或播放完成。")
            if self.is_replaying:
                self.cancel()
            turn_id = uuid.uuid4().hex
            self.active = (chat_id, turn_id)
            self._replaying = True
            self._message_indices = set()
            self._pending = {1}
            self._generation_done = True
            self._status = "ok"
            self._refresh_audio_on_complete = False
            self._segments.clear()
            self._started_segments.clear()
            self._display_start = None
            self.presentation.put(
                dict(
                    type="play_segment",
                    chat_id=chat_id,
                    turn_id=turn_id,
                    segment_id=1,
                    # 历史记录已显示，回放只等待动作与声音/阅读时间，不重复打印。
                    wait_for_text=False,
                    audio_path=audio_path,
                    emotion=emotion,
                    text=text,
                    translation=translation,
                    performance=performance_payload(performance),
                )
            )
            return turn_id

    def close(self):
        with self._lock:
            self.cancel()
            self._closed = True
