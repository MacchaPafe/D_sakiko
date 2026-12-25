"""从完整录音中选择一次可选演出续接的时机。"""
from __future__ import annotations

import wave

import numpy as np

MIN_SECONDS = 8.0
TAIL_SECONDS = 2.5


def speech_pauses(path: str) -> tuple[float, list[tuple[float, float]]]:
    """每 20ms 测一次相对能量，只保留连续至少 220ms 的安静区间。"""
    with wave.open(str(path), "rb") as wav:
        if wav.getsampwidth() != 2 or wav.getnframes() > wav.getframerate() * 300:
            return 0.0, []
        rate = wav.getframerate()
        width = max(1, rate // 50)
        samples = np.frombuffer(wav.readframes(wav.getnframes()), "<i2")
        mono = samples.reshape(-1, wav.getnchannels()).mean(axis=1, dtype=np.float32)
    length = len(mono) / rate
    if len(mono) < width:
        return length, []
    frames = mono[:len(mono) // width * width].reshape(-1, width)
    rms = np.sqrt(np.mean(frames * frames, axis=1))
    quiet = rms < max(40, np.percentile(rms, 90) * .065)
    bounds = np.flatnonzero(np.diff(np.r_[0, quiet, 0])).reshape(-1, 2)
    return length, [(int(a) * width / rate, int(b) * width / rate)
                    for a, b in bounds if (b-a) * width >= .22 * rate]


def latest_follow_time(duration: float, gaps: list[tuple[float, float]]) -> float:
    """两个版本的续接都按末尾静音前的语音终点预留时间。"""
    end = gaps[-1][0] if gaps and gaps[-1][1] >= duration - .021 else duration
    return end - TAIL_SECONDS


def follow_time(duration: float, gaps: list[tuple[float, float]], motion_end: float | None,
                position: float = 0.) -> float | None:
    """表情传 None，只有肢体动作需要在首动作后留白。"""
    if duration < MIN_SECONDS:
        return None
    latest = latest_follow_time(duration, gaps)
    earliest = max(4., min(4.5, duration * .30), position)
    if motion_end is not None:
        earliest = max(earliest, motion_end + 1.5)
    return next((b for a, b in gaps if (motion_end is None or a >= motion_end + .25) and
                 earliest <= b <= latest), None)
