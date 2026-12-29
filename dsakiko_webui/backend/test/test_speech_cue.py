"""使用真实 WAV 验证新消息与历史回放共用的停顿数据。"""
import tempfile
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from GPT_SoVITS.runtime.speech_cue import speech_pauses
from dsakiko_webui.backend.runtime import HeadlessRuntime


class SpeechCueTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "voice.wav"
        self.runtime = HeadlessRuntime(assets=Mock(), uploads=Mock())
        self.runtime.assets.register_media.return_value = "test"
        self.message = SimpleNamespace(
            character_name="A", id="line", text="台词", translation="", attachments=[],
            emotion=Mock(), performance=None, audio_path=str(self.path),
        )
        self.chat = SimpleNamespace(meta=SimpleNamespace(extra={}), message_list=[self.message])

    def write_audio(self, length, pauses):
        """每毫秒 8 个采样，安静区间的边界用毫秒指定。"""
        data = bytearray(b"\x00\x10" * (length * 8))
        for start, end in pauses:
            data[start * 16:end * 16] = bytes((end - start) * 16)
        with wave.open(str(self.path), "wb") as wav:
            wav.setparams((1, 2, 8000, 0, "NONE", ""))
            wav.writeframes(data)

    def serialize(self):
        return self.runtime._serialize_message(self.chat, 0)

    def test_filters_gaps_and_invalidates_cache_after_regeneration(self):
        self.write_audio(12000, [(2000, 2400), (4200, 4300), (5000, 5400),
                                 (7600, 8000), (8800, 9200), (10000, 12000)])
        with patch("GPT_SoVITS.runtime.speech_cue.speech_pauses", wraps=speech_pauses) as analyze:
            cue = self.serialize()["speech_cue"]
            self.assertEqual(cue, {"duration": 12, "latest": 8, "pauses": [[5, 5.4], [7.6, 8]]})
            self.assertEqual(self.serialize()["speech_cue"], cue)
            self.assertEqual(analyze.call_count, 1)
            self.write_audio(9000, [(4500, 4900)])
            self.assertEqual(self.serialize()["speech_cue"]["pauses"], [[4.5, 4.9]])
            self.assertEqual(analyze.call_count, 2)

    def test_short_missing_or_unusable_audio_has_no_schedule(self):
        for duration, pauses in [(7800, [(4500, 4900)]), (10000, [])]:
            self.write_audio(duration, pauses)
            self.assertNotIn("speech_cue", self.serialize())
        self.path.write_bytes(b"invalid")
        self.assertNotIn("speech_cue", self.serialize())
        self.assertEqual(self.serialize()["audio_url"], "/api/v1/media/test")
        self.message.audio_path = "NO_AUDIO"
        self.assertNotIn("speech_cue", self.serialize())
