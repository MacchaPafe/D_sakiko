from __future__ import annotations

import os
import queue as threading_queue
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from multiprocessing import Pipe, Process
from queue import Empty
from collections.abc import Mapping
from typing import cast, TYPE_CHECKING, Optional

from character import CharacterAttributes
from inference_cli import synthesize
from runtime.audio_files import VoiceModelLoadError
from qconfig import d_sakiko_config
from runtime.voice_residency import VoiceResidencyPolicy


if TYPE_CHECKING:
    import queue

SILENCE_WAV_PATH = '../reference_audio/silent_audio/silence.wav'
SAKIKO_DEFAULT_LANGUAGE = '日文'

ref_audio_language_list = [
    "中文",
    "英文",
    "日文",
    "粤语",
    "韩文",
    "中英混合",
    "日英混合",
    "粤英混合",
    "韩英混合",
    "多语种混合",
    "多语种混合(粤语)"
]


WorkerCommand = dict[str, object]
WorkerResult = dict[str, object]


@dataclass
class VoiceTaskHandle:
    """表示一条已提交 worker 命令的等待句柄。"""

    request_id: str
    command_type: str
    done_event: threading.Event = field(default_factory=threading.Event)
    result: WorkerResult | None = None
    pcm: threading_queue.Queue[tuple[int, bytes] | None] | None = None
    discarded: bool = False


class AudioGenerate:
    """管理主线程侧的语音生成流程与 worker 进程通信。"""

    def __init__(self, log_queue: object | None = None) -> None:
        # gpt（t2s）模型路径
        self.GPT_model_file: str | None = ''
        # sovits 模型路径
        self.SoVITS_model_file: str | None = ''
        # 参考音频文件的相对路径
        self.ref_audio_file: str | None = ''
        # 白祥的参考音频路径（固定的）
        self.ref_audio_file_white_sakiko: str = '../reference_audio/sakiko/white_sakiko.wav'
        # 黑祥的参考音频路径（固定的）
        self.ref_audio_file_black_sakiko: str = '../reference_audio/sakiko/black_sakiko.wav'
        # 参考音频的语言类型
        self.ref_audio_language: str | None = ''
        # 存放参考音频文本的文件
        self.ref_text_file: str | None = ''
        # 存放白祥参考音频文本的文件路径（固定的）
        self.ref_text_file_white_sakiko: str = '../reference_audio/sakiko/reference_text_white_sakiko.txt'
        # 存放黑祥参考音频文本的文件路径（固定的）
        self.ref_text_file_black_sakiko: str = '../reference_audio/sakiko/reference_text_black_sakiko.txt'
        # 生成的所有音频文件的相对目录
        self.program_output_path: str = "../reference_audio/generated_audios_temp"
        # 生成的语音的速度
        self.speed: float = 1.0
        # 生成语音中，每两句话之间暂停的时间
        self.pause_second: float = 0.5
        # 生成出的音频文件的路径。默认为一个空白的 wav 文件（用作生成失败时的占位符）
        self.audio_file_path: str = SILENCE_WAV_PATH
        self._ready = threading.Event()
        # 待生成文本的语言类型，一般从“中文”、“日英混合“、”中英混合“中选择。
        self.audio_language_choice: str = "中文"
        # 当前正在生成音频的角色是否是祥子
        self.if_sakiko: bool = False
        # 常见的名词（角色名称）-> 假名的映射，用于强制模型按照特定发音合成日语音频
        self.replacements_jap: dict[str, str] = {
            '豊川祥子': 'とがわさきこ',
            '祥子': 'さきこ',
            '三角初華': 'みすみういか',
            '初華': 'ういか',
            '若葉睦': 'わかばむつみ',
            '睦': 'むつみ',
            '八幡海鈴': 'やはたうみり',
            '海鈴': 'うみり',
            '祐天寺': 'ゆうてんじ',
            '若麦': 'にゃむ',
            '喵梦': 'にゃむ',
            '高松燈': 'たかまつともり',
            '燈': 'ともり',
            '灯': 'ともり',
            '椎名立希': 'しいなたき',
            '素世': 'そよ',
            '爽世': 'そよ',
            '千早愛音': 'ちはやアノン',
            '愛音': 'アノン',
            '要楽奈': 'かなめらーな',
            '楽奈': 'らーな',
            '春日影': 'はるひかげ',
            'Doloris': 'ドロリス',
            'Mortis': 'モーティス',
            'Timoris': 'ティモリス',
            'Amoris': 'アモーリス',
            'Oblivionis': 'オブリビオニス',
            'live': 'ライブ',
            'MyGO': 'まいご',
            'RiNG': 'リング',
            '戸山香澄': 'とやまかすみ',
            '户山香澄': 'とやまかすみ',
            '香澄': 'かすみ',
            '市ヶ谷有咲': 'いちがやありさ',
            '市谷有咲': 'いちがやありさ',
            '有咲': 'ありさ',
            '有咲ちゃん': 'ありさ',
            '牛込里美': 'うしごめりみ',
            '里美': 'りみ',
            'りみっち': 'りみりん',
            '山吹沙綾': 'やまぶきさあや',
            '沙綾': 'さあや',
            '沙绫': 'さあや',
            '沙綾さん': 'さあや',
            '花园多惠': 'はなぞのたえ',
            '花園多惠': 'はなぞのたえ',
            '多惠': 'おたえ',
            'たえちゃん': 'おたえ',
            'Afterglow': 'アフターグロウ',
            'Pastel*Palettes': 'パステルパレット',
            "Poppin'Party": 'ポッピンパーティー',
            'Roselia': 'ロゼリア',
            'STAR BEAT': 'スタービート',
            'RAISE A SUILEN': 'レイズアスイレン',
            'Morfonica': 'モルフォニカ',
            'SPACE': 'スペース',
            '六花': 'ろっか',
        }
        # 常见的名词（角色名称）-> 中文的映射
        self.replacements_chi: dict[str, str] = {
            'CRYCHIC': 'C团',
            'live': "演出",
            'RiNG': "ring",
            'Doloris': '初华',
            'Mortis': '睦',
            'Timoris': '海铃',
            'Amoris': '喵梦',
            'Oblivionis': '我',
            'MyGO': 'mygo',
            'ちゃん': ''
        }
        # 软件中所有角色的列表
        self.character_list: list[CharacterAttributes] = []
        # 主进程日志队列。正式 GUI 入口会传入；测试或独立脚本可保持 None。
        self.log_queue = log_queue

        # 命令、进度和结果共用一个连接，既保留消息顺序，也在 worker 退出时唤醒接收方。
        self.worker_connection, self._worker_process_connection = Pipe()
        # 实际执行音频生成的子进程
        self.gptsovits_process: Process = Process(
            target=synthesize,
            args=(
                self._worker_process_connection,
                self.worker_connection,
                self.log_queue,
            ),
            daemon=True
        )
        # 当前是否是小剧场模式。True：是小剧场；False：是普通的对话
        self.if_small_theater_mode: bool = False
        # 祥子状态。True：黑祥 False：白祥
        self.sakiko_which_state: bool = True
        # 转发子进程的语音合成进度到界面中
        self.message_queue: queue.Queue | None = None
        # 主线程侧待发送给 worker 的命令队列
        self.pending_worker_commands: threading_queue.Queue[tuple[WorkerCommand, VoiceTaskHandle]] = (
            threading_queue.Queue()
        )
        # 已提交命令的等待句柄表
        self.command_handles: dict[int, VoiceTaskHandle] = {}
        self.command_handles_lock = threading.Lock()
        self.worker_dispatch_thread: threading.Thread | None = None
        self.worker_dispatch_stopped = False
        # 语音模型调度状态：正式合成任务走 pending_worker_commands，预加载目标只保留最新一个。
        self.voice_schedule_lock = threading.Lock()
        self.voice_residency = VoiceResidencyPolicy(time.monotonic())
        self.models_may_be_loaded = False
        self.next_unload_attempt = 0.0
        self.loaded_voice_key: str | None = None
        self.loading_voice_key: str | None = None
        self.pending_preload_key: str | None = None
        self.pending_preload_command: WorkerCommand | None = None
        self.pending_preload_not_before: float = 0.0    # 预加载命令最早可执行的时间（单调时钟），用于防止模型加载过慢，加载时又切换了一次，角色导致正式合成时耗时反而更长（要加载两次模型）

        self._load_sakiko_default_reference_paths()

    def _load_sakiko_default_reference_paths(self) -> None:
        """
        读取祥子黑白状态的参考音频路径。
        只有在手动设置过参考音频时，这两个文件才会存在
        """
        black_path = os.path.join("../reference_audio", 'sakiko', "default_ref_audio_black.txt")
        if os.path.exists(black_path):
            with open(black_path, 'r', encoding='utf-8') as file:
                default_ref_audio_black_path = file.read().strip()
            if os.path.exists(default_ref_audio_black_path):
                self.ref_audio_file_black_sakiko = default_ref_audio_black_path
        white_path = os.path.join("../reference_audio", 'sakiko', "default_ref_audio_white.txt")
        if os.path.exists(white_path):
            with open(white_path, 'r', encoding='utf-8') as file:
                default_ref_audio_white_path = file.read().strip()
            if os.path.exists(default_ref_audio_white_path):
                self.ref_audio_file_white_sakiko = default_ref_audio_white_path

    @staticmethod
    def _read_reference_text_file(path: str | None) -> str | None:
        if not path:
            return None
        try:
            with open(path, "r", encoding="utf-8") as file:
                return file.read().strip()
        except Exception:
            return None

    def initialize(self, character_list: list[CharacterAttributes], message_queue: queue.Queue | None) -> None:
        """初始化语音生成模块并启动 worker 进程。"""
        self.character_list = character_list
        self.message_queue = message_queue
        if self.gptsovits_process.pid is None:
            self.gptsovits_process.start()
            # 保留两端会掩盖 worker 崩溃时的 EOF。
            self._worker_process_connection.close()
        self._ensure_worker_dispatch_thread()
        self._ready.set()
        if self.character_list:
            self.request_preload_character(self.character_list[0])

    def wait_until_ready(self) -> None:
        """等待语音模块建立 worker 通信。"""
        self._ready.wait()

    def _resolve_reference_materials(self, character: CharacterAttributes,
                                     sakiko_state: bool | None = None,
                                     emotion: str | None = None) -> tuple[str | None, str | None, str | None]:
        """
        根据显式角色对象和祥子状态解析参考音频材料。

        :returns: 三元组：参考音频文件路径、参考音频文本内容、参考音频的语言
        """
        if sakiko_state is None:
            sakiko_state: bool = self.sakiko_which_state

        if character.is_sakiko:
            if sakiko_state:
                return (
                    self.ref_audio_file_black_sakiko,
                    self._read_reference_text_file(self.ref_text_file_black_sakiko),
                    character.gptsovits_ref_audio_lan,
                )
            return (
                self.ref_audio_file_white_sakiko,
                self._read_reference_text_file(self.ref_text_file_white_sakiko),
                character.gptsovits_ref_audio_lan,
            )
        return character.get_reference_materials_for_emotion(emotion)

    @staticmethod
    def _build_model_payload(character: CharacterAttributes) -> dict[str, object]:
        """构造模型加载命令需要的最小 payload。"""
        return {
            "gpt_model_path": character.GPT_model_path,
            "sovits_model_path": character.sovits_model_path,
        }

    def build_generation_payload(
        self,
        text: str,
        audio_lang_choice: str,
        character: CharacterAttributes,
        sakiko_state: bool | None = None,
        segment_index: int | None = None,
        segment_total: int | None = None,
        emotion: str | None = None,
    ) -> dict[str, object]:
        """构造角色的一次语音生成 payload。"""
        ref_audio_path, prompt_text, ref_language = self._resolve_reference_materials(
            character=character,
            sakiko_state=sakiko_state,
            emotion=emotion,
        )
        payload = {
            "character_name": character.character_name,
            "gpt_model_path": character.GPT_model_path,
            "sovits_model_path": character.sovits_model_path,
            "ref_audio_path": ref_audio_path,
            "prompt_text": prompt_text,
            "ref_language": ref_language,
            "text": text,
            "text_language": audio_lang_choice,
            "output_dir": self.program_output_path,
            "speed_factor": self.speed,
            "fragment_interval": self.pause_second,
            "text_split_method": "cut0",
        }
        if segment_index is not None:
            payload["segment_index"] = segment_index
        if segment_total is not None:
            payload["segment_total"] = segment_total
        return payload

    def _build_synthesize_command(self, text: str, audio_lang_choice: str,
                                  character: CharacterAttributes,
                                  sakiko_state: bool | None = None,
                                  segment_index: int | None = None,
                                  segment_total: int | None = None,
                                  emotion: str | None = None) -> WorkerCommand:
        """构造发送给 worker 的语音生成命令。"""
        return {
            "type": "synthesize",
            "character_name": character.character_name,
            "character": character,
            "payload": self.build_generation_payload(
                text,
                audio_lang_choice,
                character,
                sakiko_state,
                segment_index,
                segment_total,
                emotion,
            ),
        }
#-------------------------------加载模型调度状态机相关的函数-------------------------------
    def _build_load_model_command(self, character: CharacterAttributes) -> WorkerCommand:
        """构造后台预加载语音模型的命令。"""
        return {
            "type": "load_model",
            "character_name": character.character_name,
            "character": character,
            "payload": self._build_model_payload(character),
            "silent": True,
        }

    def _clear_pending_preload_locked(self) -> None:
        """清空尚未提交给 worker 的语音模型预加载请求。"""
        self.pending_preload_key = None
        self.pending_preload_command = None
        self.pending_preload_not_before = 0.0

    def update_voice_activity(self, *, pet_mode: bool, busy: bool) -> None:
        """由界面报告对话、播放和录音状态；实际卸载由 worker 调度线程完成。"""
        with self.voice_schedule_lock:
            self.voice_residency.observe(
                time.monotonic(),
                pet_mode=pet_mode,
                busy=busy,
                voice_enabled=self._voice_output_enabled(),
            )

    def _voice_output_enabled(self) -> bool:
        """普通对话遵守持久化静音偏好，小剧场沿用独立的语音能力策略。"""
        return self.if_small_theater_mode or bool(d_sakiko_config.voice_output_enabled.value)

    def _preload_allowed_locked(self) -> bool:
        """静音或桌宠已进入省内存状态时禁止后台重新加载。"""
        return bool(
            d_sakiko_config.enable_voice_model_preload.value
            and self._voice_output_enabled()
            and not self.voice_residency.pet_idle(
                time.monotonic(), bool(d_sakiko_config.unload_voice_models_when_pet_idle.value)
            )
        )

    def _take_idle_unload_command(self) -> tuple[WorkerCommand, VoiceTaskHandle] | None:
        """仅在正式命令队列空闲时生成一次全部卸载命令，避免打断推理。"""
        with self.voice_schedule_lock:
            now = time.monotonic()
            self.voice_residency.observe(
                now,
                pet_mode=self.voice_residency.pet_mode,
                busy=self.voice_residency.busy,
                voice_enabled=self._voice_output_enabled(),
            )
            if (
                now < self.next_unload_attempt
                or not self.models_may_be_loaded
                or not self.voice_residency.should_unload(
                    now, bool(d_sakiko_config.unload_voice_models_when_pet_idle.value)
                )
            ):
                return None
            self._clear_pending_preload_locked()
            self.next_unload_attempt = now + 30.0
        request_id = self._create_request_id()
        handle = VoiceTaskHandle(request_id, "unload_all")
        self._register_command_handle(handle)
        return {"type": "unload_all", "request_id": request_id}, handle

    def request_preload_character(self, character: CharacterAttributes | None) -> None:
        """
        请求后台预加载某个角色的语音模型。

        预加载不会进入正式 worker FIFO 队列，只在调度线程空闲且没有正式合成任务时执行。
        连续切换角色时，等待区只保留最新目标。
        """
        with self.voice_schedule_lock:
            if not self._preload_allowed_locked():
                self._clear_pending_preload_locked()
                return

        if character is None or not character.has_valid_voice_model():
            return

        key = character.character_name
        command = self._build_load_model_command(character)
        not_before = time.monotonic() + 1.5 #用户在同一角色页面停留1.5s后才正式预加载
        with self.voice_schedule_lock:
            if self.loading_voice_key is not None:
                if key == self.loading_voice_key:
                    self._clear_pending_preload_locked()
                else:
                    self.pending_preload_key = key
                    self.pending_preload_command = command
                    self.pending_preload_not_before = not_before
                return

            if key == self.loaded_voice_key:
                self._clear_pending_preload_locked()
                return

            self.pending_preload_key = key
            self.pending_preload_command = command
            self.pending_preload_not_before = not_before

    def _take_pending_preload_command(self) -> tuple[WorkerCommand, VoiceTaskHandle] | None:
        """在正式任务队列为空时，取出最新的预加载目标。"""
        with self.voice_schedule_lock:
            if not self._preload_allowed_locked():
                self._clear_pending_preload_locked()
                return None
            if self.pending_preload_command is None:
                return None
            if time.monotonic() < self.pending_preload_not_before:
                return None
            command = dict(self.pending_preload_command)
            key = self.pending_preload_key or cast(str, command.get("character_name", ""))
            self._clear_pending_preload_locked()
            self.loading_voice_key = key or None

        request_id = self._create_request_id()
        command["request_id"] = request_id
        handle = VoiceTaskHandle(
            request_id=request_id,
            command_type=cast(str, command.get("type", "")),
        )
        self._register_command_handle(handle)
        return command, handle

    def _mark_worker_command_started(self, command: WorkerCommand) -> None:
        """记录当前 worker 正在处理的语音模型目标。"""
        command_type = cast(str, command.get("type", ""))
        character_name = cast(str, command.get("character_name", ""))
        if character_name == "":
            return
        with self.voice_schedule_lock:
            if command_type in {"load_model", "synthesize", "set_device"}:
                self.models_may_be_loaded = True
            if command_type == "synthesize":
                self.voice_residency.last_activity = time.monotonic()
            if command_type == "load_model":
                self.loading_voice_key = character_name
            elif command_type == "synthesize":
                if self.loaded_voice_key != character_name:
                    self.loading_voice_key = character_name
                if self.pending_preload_key == character_name:
                    self._clear_pending_preload_locked()

    def _mark_worker_command_finished(self, command: WorkerCommand, result: WorkerResult) -> None:
        """根据 worker 返回结果更新语音模型调度状态。"""
        command_type = cast(str, command.get("type", ""))
        character_name = cast(str, command.get("character_name", ""))
        result_type = cast(str, result.get("type", ""))
        if command_type == "unload_all":
            with self.voice_schedule_lock:
                if result_type == "ack" and bool(result.get("ok", False)):
                    self.loaded_voice_key = None
                    self.loading_voice_key = None
                    self.models_may_be_loaded = False
            return
        if character_name == "":
            return

        with self.voice_schedule_lock:
            if self.loading_voice_key == character_name:
                self.loading_voice_key = None

            if command_type == "load_model":
                if result_type == "ack" and bool(result.get("ok", False)):
                    self.loaded_voice_key = character_name
            elif command_type == "synthesize":
                if result_type == "synthesize_result":
                    self.loaded_voice_key = character_name

            if self.pending_preload_key == self.loaded_voice_key:
                self._clear_pending_preload_locked()
#-------------------------------加载模型调度状态机相关的函数（结束）-------------------------------
    @staticmethod
    def _create_request_id() -> str:
        """生成一条新的 worker 请求编号。"""
        return uuid.uuid4().hex

    def _ensure_worker_dispatch_thread(self) -> None:
        """确保主线程侧的 worker 调度线程已经启动。"""
        with self.command_handles_lock:
            if self.worker_dispatch_thread is not None:
                return
            self.worker_dispatch_thread = threading.Thread(
                target=self._dispatch_worker_commands,
                daemon=True,
                name="AudioGenerateWorkerDispatch",
            )
            self.worker_dispatch_thread.start()

    def _register_command_handle(self, handle: VoiceTaskHandle) -> None:
        """登记一条待完成命令的等待句柄。"""
        with self.command_handles_lock:
            self.command_handles[id(handle)] = handle

    def _submit_worker_command_via_dispatch(self, command: WorkerCommand) -> VoiceTaskHandle:
        """将命令提交到主线程侧调度队列，并返回等待句柄。"""
        queued_command = dict(command)

        request_id = cast(Optional[str], command.get("request_id"))
        # 如果 request_id 不知道为啥为空，就新分配一个
        if request_id is None or not isinstance(request_id, str) or request_id == '':
            request_id = self._create_request_id()
            queued_command["request_id"] = request_id

        handle = VoiceTaskHandle(
            request_id=request_id,
            command_type=cast(str, queued_command.get("type", "")),
        )
        payload = queued_command.get("payload")
        if isinstance(payload, dict) and payload.get("stream_first"):
            handle.pcm = threading_queue.Queue()
        with self.command_handles_lock:
            if self.worker_dispatch_thread is None or self.worker_dispatch_stopped:
                self._complete_handle_locked(handle, self._worker_stopped_result(handle))
            else:
                # 请求编号由调用方提供时可能重复，句柄仍须独立结算。
                self.command_handles[id(handle)] = handle
                self.pending_worker_commands.put((queued_command, handle))
        return handle

    def _receive_worker_result(self, handle: VoiceTaskHandle) -> WorkerResult:
        """按顺序转发本次请求的进度，阻塞等待最终结果或连接关闭。"""
        while True:
            result = cast(WorkerResult, self.worker_connection.recv())
            if not self._matches_request_id(result, handle.request_id):
                continue
            if result.get("type") == "audio_chunk":
                with self.command_handles_lock:
                    if handle.pcm is not None and not handle.discarded:
                        handle.pcm.put((cast(int, result["sample_rate"]), cast(bytes, result["pcm"])))
                continue
            if result.get("type") != "progress":
                return result
            message = result.get("message")
            if isinstance(message, str) and message and self.message_queue is not None:
                self.message_queue.put(message)

    def _set_handle_result(self, handle: VoiceTaskHandle, result: WorkerResult) -> None:
        """写入一条等待句柄的最终结果。"""
        with self.command_handles_lock:
            self._complete_handle_locked(handle, result)

    def _complete_handle_locked(self, handle: VoiceTaskHandle, result: WorkerResult) -> None:
        """先结算结果，再唤醒普通请求与 PCM 消费方。"""
        self.command_handles.pop(id(handle), None)
        handle.result = result
        if handle.discarded:
            self._remove_discarded_wav(handle)
        handle.done_event.set()
        if handle.pcm is not None:
            handle.pcm.put(None)

    @staticmethod
    def _remove_discarded_wav(handle: VoiceTaskHandle) -> None:
        """清理预合成已生成、但未进入对话记录的 WAV。"""
        result = handle.result or {}
        paths = result.get("output_wav_paths")
        if not isinstance(paths, list):
            paths = [result.get("output_wav_path")]
        for path in paths:
            if not isinstance(path, str):
                continue
            try:
                os.unlink(path)
            except OSError:
                pass

    def discard_preview(self, handle: VoiceTaskHandle) -> None:
        """放弃未确认的首段，停止积累 PCM 并在 worker 返回后清理 WAV。"""
        with self.command_handles_lock:
            handle.discarded = True
            if handle.pcm is not None:
                handle.pcm.put(None)
            self._remove_discarded_wav(handle)

    @staticmethod
    def _matches_request_id(result: WorkerResult, request_id: str) -> bool:
        """判断 worker 返回结果是否属于指定请求。"""
        result_request_id = cast(str, result.get("request_id", ""))
        if result_request_id:
            return result_request_id == request_id
        return True

    def _dispatch_worker_commands(self) -> None:
        """串行处理命令，并在连接或调度结束时唤醒所有等待者。"""
        try:
            self._run_worker_commands()
        except (EOFError, OSError):
            # 子进程退出会关闭管道，正在执行和排队的命令都不能再完成。
            pass
        finally:
            self.worker_connection.close()
            with self.command_handles_lock:
                self.worker_dispatch_stopped = True
                handles = list(self.command_handles.values())
                for handle in handles:
                    self._complete_handle_locked(handle, self._worker_stopped_result(handle))

    def _run_worker_commands(self) -> None:
        """有任务立即发送，空闲时才检查预加载与卸载时机。"""
        while self.gptsovits_process.is_alive():
            try:
                # 超时只用于后台驻留维护，正式命令入队会立即唤醒调度线程。
                command, handle = self.pending_worker_commands.get(timeout=0.1)
            except Empty:
                preload_item = self._take_idle_unload_command() or self._take_pending_preload_command()
                if preload_item is None:
                    continue
                command, handle = preload_item

            command_type = cast(str, command.get("type", ""))
            if not command_type:
                self._set_handle_result(handle, {
                    "type": "error",
                    "command": "",
                    "request_id": handle.request_id,
                    "character_name": cast(str, command.get("character_name", "")),
                    "message": "无效的 worker 命令类型",
                })
                continue

            self._mark_worker_command_started(command)
            self.worker_connection.send(command)
            if command_type == "shutdown":
                self.gptsovits_process.join()
                if self.gptsovits_process.exitcode == 0:
                    self._set_handle_result(handle, {
                        "type": "ack",
                        "command": "shutdown",
                        "request_id": handle.request_id,
                        "ok": True,
                    })
                return
            result = self._receive_worker_result(handle)
            self._mark_worker_command_finished(command, result)
            self._set_handle_result(handle, result)

    @staticmethod
    def _worker_stopped_result(handle: VoiceTaskHandle) -> WorkerResult:
        """为无法完成的请求返回与正常 worker 错误一致的结果。"""
        return {
            "type": "error",
            "command": handle.command_type,
            "request_id": handle.request_id,
            "message": "语音合成 worker 未启动或已经退出",
        }

    def _wait_for_handle_result(self, handle: VoiceTaskHandle) -> WorkerResult:
        """等待某条命令句柄完成，并返回 worker 结果。"""
        handle.done_event.wait()
        return cast(WorkerResult, handle.result)

    def _wait_for_ack(self, handle: VoiceTaskHandle, command_name: str) -> bool:
        """等待某个管理命令的确认结果。"""
        result = self._wait_for_handle_result(handle)
        result_type = cast(str, result.get("type", ""))
        if result_type == "ack" and cast(str, result.get("command", "")) == command_name:
            return cast(bool, result.get("ok", False))
        return False

    def _wait_for_status(self, handle: VoiceTaskHandle) -> WorkerResult:
        """等待 worker 返回当前角色运行时状态。"""
        result = self._wait_for_handle_result(handle)
        if cast(str, result.get("type", "")) == "status":
            return result
        return dict()

    @staticmethod
    def _format_worker_error_result(result: WorkerResult) -> str:
        """把 worker 返回的错误结果格式化为可定位的一行异常消息。"""
        command = cast(str, result.get("command", ""))
        character_name = cast(str, result.get("character_name", ""))
        request_id = cast(str, result.get("request_id", ""))
        message = cast(str, result.get("message", ""))
        return (
            "语音合成 worker 返回错误 "
            f"command={command or '<unknown>'} "
            f"character={character_name or '<unknown>'} "
            f"request_id={request_id or '<unknown>'}: "
            f"{message or '<empty message>'}"
        )

    def _wait_for_synthesize_result(self, handle: VoiceTaskHandle) -> str:
        """等待 worker 返回一次语音生成结果。"""
        result = self._wait_for_handle_result(handle)
        result_type = cast(str, result.get("type", ""))
        if result_type == "synthesize_result":
            return cast(str, result.get("output_wav_path", SILENCE_WAV_PATH))
        if result_type == "error":
            error_type = VoiceModelLoadError if result.get("model_load_failed") else RuntimeError
            raise error_type(self._format_worker_error_result(result))
        return SILENCE_WAV_PATH

    def submit_voice_task(self, command: WorkerCommand) -> VoiceTaskHandle:
        """提交一条 worker 命令，并返回可等待的句柄。"""
        return self._submit_worker_command_via_dispatch(command)

    def wait_for_task(self, handle: VoiceTaskHandle) -> WorkerResult:
        """等待某条已提交命令完成，并返回结果字典。"""
        return self._wait_for_handle_result(handle)

    def _normalize_text_for_generation(
        self,
        text: str,
        audio_language_choice: str,
        character: CharacterAttributes,
        pronunciation_overrides: Mapping[str, str] | None = None,
    ) -> tuple[str, bool]:
        """将待合成文本转换为适合送入语音模块的内容。"""
        if audio_language_choice == '日英混合':
            text = self._apply_pronunciation_overrides(text, pronunciation_overrides)
            text = re.sub(r'CRYCHIC', 'クライシック', text, flags=re.IGNORECASE)
            text = re.sub(r'\bave\s*mujica\b', 'アヴェムジカ', text, flags=re.IGNORECASE)
            if character.character_name == "爱音":
                text = re.sub(r'立希', 'りっき', text, flags=re.IGNORECASE)
            else:
                text = re.sub(r'立希', 'りっき', text, flags=re.IGNORECASE)
            for key, value in self.replacements_jap.items():
                text = re.sub(re.escape(key), value, text, flags=re.IGNORECASE)
        else:
            for key, value in self.replacements_chi.items():
                text = re.sub(re.escape(key), value, text, flags=re.IGNORECASE)

        pattern = r'^[^A-Za-z0-9\u3040-\u30FF\u4E00-\u9FFF]+'
        text = re.sub(pattern, '', text)
        text = text.replace(' ', '')
        text = text.replace('...', '，')
        if text == '' or text == '不能送去合成':
            return '今年', False
        return text, True

    @staticmethod
    def _apply_pronunciation_overrides(
        text: str,
        pronunciation_overrides: Mapping[str, str] | None,
    ) -> str:
        """按原文本长度降序应用单次请求的读音覆盖。"""

        if not pronunciation_overrides:
            return text
        ordered_items = sorted(
            pronunciation_overrides.items(),
            key=lambda item: len(item[0]),
            reverse=True,
        )
        for source_text, pronunciation in ordered_items:
            if not source_text:
                continue
            text = re.sub(
                re.escape(source_text),
                pronunciation,
                text,
                flags=re.IGNORECASE,
            )
        return text

    def generate_audio(
        self,
        text: str,
        character: CharacterAttributes,
        sakiko_state: bool,
        audio_lan_choice: str,
        segment_index: int | None = None,
        segment_total: int | None = None,
        emotion: str | None = None,
    ) -> VoiceTaskHandle:
        """提交一条语音生成命令，并返回等待句柄。"""
        command = self._build_synthesize_command(
            text,
            audio_lan_choice,
            character=character,
            sakiko_state=sakiko_state,
            segment_index=segment_index,
            segment_total=segment_total,
            emotion=emotion,
        )
        return self.submit_voice_task(command)

    def shutdown_worker(self) -> None:
        """通过调度线程关闭 GPT-SoVITS worker 进程。"""
        if not self.gptsovits_process.is_alive():
            return
        handle = self.submit_voice_task({"type": "shutdown"})
        self._wait_for_ack(handle, "shutdown")

    def prepare_character_synthesis(
        self,
        text: str,
        character: CharacterAttributes,
        sakiko_state: bool,
        audio_lan_choice: str,
        segment_index: int | None = None,
        segment_total: int | None = None,
        emotion: str | None = None,
        pronunciation_overrides: Mapping[str, str] | None = None,
        generation_options: Mapping[str, float] | None = None,
    ) -> WorkerCommand | None:
        """在提交前解析台词和实际参考条件，供合成、预合成及批处理共用。"""
        if not character.has_valid_voice_model():
            return None

        normalized_text, is_valid_text = self._normalize_text_for_generation(
            text,
            audio_lan_choice,
            character,
            pronunciation_overrides=pronunciation_overrides,
        )
        if not is_valid_text:
            return None

        command = self._build_synthesize_command(
            normalized_text,
            audio_lan_choice,
            character,
            sakiko_state,
            segment_index=segment_index,
            segment_total=segment_total,
            emotion=emotion,
        )
        payload = cast(dict[str, object], command["payload"])
        if generation_options:
            for key in ('speed_factor', 'fragment_interval'):
                if key in generation_options:
                    payload[key] = float(generation_options[key])
        return command

    def generate_audio_for_character_sync(
        self,
        text: str,
        character: CharacterAttributes,
        sakiko_state: bool,
        audio_lan_choice: str,
        segment_index: int | None = None,
        segment_total: int | None = None,
        emotion: str | None = None,
        pronunciation_overrides: Mapping[str, str] | None = None,
        generation_options: Mapping[str, float] | None = None,
    ) -> str:
        """按显式给定角色配置同步生成语音。"""
        command = self.prepare_character_synthesis(
            text, character, sakiko_state, audio_lan_choice, segment_index, segment_total,
            emotion, pronunciation_overrides, generation_options,
        )
        if command is None:
            self.audio_file_path = SILENCE_WAV_PATH
            return self.audio_file_path
        handle = self.submit_voice_task(command)
        self.audio_file_path = self._wait_for_synthesize_result(handle)
        return self.audio_file_path

    def clean_text_for_audio(
        self,
        text: str,
        pronunciation_overrides: Mapping[str, str] | None = None,
    ) -> str:
        """清洗文本使其适合送入语音合成模块。"""
        cleaned = re.sub(r"（.*?）", "", text)
        cleaned = re.sub(r"\(.*?\)", "", cleaned)
        cleaned = re.sub(r"\[.*?]", "", cleaned)
        cleaned = cleaned.replace('「', '')
        cleaned = cleaned.replace('」', '')
        cleaned = cleaned.strip()
        pattern = r'^[^A-Za-z0-9\u3040-\u30FF\u4E00-\u9FFF]+'
        cleaned = re.sub(pattern, '', cleaned)
        cleaned = cleaned.replace(' ', '')
        cleaned = cleaned.replace('...', '，')
        if not cleaned or bool(re.fullmatch(r'[\W_]+', cleaned)):
            cleaned = '不能送去合成'
        cleaned = self._apply_pronunciation_overrides(cleaned, pronunciation_overrides)
        for key, value in self.replacements_jap.items():
            cleaned = re.sub(re.escape(key), value, cleaned, flags=re.IGNORECASE)
        return cleaned

    def generate_audio_sync(
        self,
        text: str,
        character: CharacterAttributes,
        sakiko_state: bool,
        audio_lan_choice: str,
        emotion: str | None = None,
        pronunciation_overrides: Mapping[str, str] | None = None,
    ) -> str:
        """同步生成音频，用于重新生成音频功能。"""
        if not character.has_valid_voice_model():
            return SILENCE_WAV_PATH

        if audio_lan_choice == '日英混合':
            text = re.sub(r'CRYCHIC', 'クライシック', text, flags=re.IGNORECASE)
            text = re.sub(r'\bave\s*mujica\b', 'アヴェムジカ', text, flags=re.IGNORECASE)
            text = re.sub(r'立希', 'りっき', text, flags=re.IGNORECASE)
        text = self.clean_text_for_audio(
            text,
            pronunciation_overrides=(
                pronunciation_overrides if audio_lan_choice == '日英混合' else None
            ),
        )
        if text == '' or text == '不能送去合成':
            return SILENCE_WAV_PATH

        handle = self.generate_audio(text, character, sakiko_state, audio_lan_choice, emotion=emotion)
        return self._wait_for_synthesize_result(handle)
