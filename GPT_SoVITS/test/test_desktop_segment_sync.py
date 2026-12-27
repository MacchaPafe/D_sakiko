"""验证桌面普通窗口与桌宠共享的逐段同步、长语音动作和失败降级。"""

from __future__ import annotations

from itertools import permutations
from unittest import TestCase
from unittest.mock import Mock, patch

from runtime.single_character_performance import SingleCharacterPerformance


class SegmentSyncTests(TestCase):
    def setUp(self):
        """用可控的声音设备、动作回调和时钟模拟跨帧演出。"""
        self.player = SingleCharacterPerformance()
        self.model = Mock(version="v2")
        self.model.is_motion_finished.return_value = False
        self.motions, self.events, self.subtitles = [], [], []
        self.model.StartRandomMotion.side_effect = self.start_motion
        self.model.motion_files_by_group = {"happiness": ("a.mtn", "b.mtn")}
        self.model.StartMotion.side_effect = lambda group, index, *args: self.start_motion(group, *args)
        self.model.apply_performance.side_effect = self.apply_performance
        self.player.on_event = self.events.append
        self.player.on_subtitle = self.subtitles.append
        self.sound = False
        self.audio = Mock(side_effect=self.start_audio)
        for target, kwargs in (
            ("time.time", {"return_value": 100.0}),
            ("time.monotonic", {"return_value": 100.0}),
        ):
            context = patch("runtime.single_character_performance." + target, **kwargs)
            clock = context.start()
            self.addCleanup(context.stop)
            if target.endswith("monotonic"):
                self.clock = clock
            else:
                self.wall = clock
        for name, kwargs in (
            ("audio_busy", {"side_effect": lambda: self.sound}),
            ("onStartCallback_emotion_version", {"side_effect": self.audio}),
            ("_get_audio_duration_seconds", {"return_value": 0.0}),
        ):
            context = patch.object(self.player, name, **kwargs)
            context.start()
            self.addCleanup(context.stop)
        self.player.wavHandler.Update = Mock(return_value=False)

    def start_audio(self, path):
        """模拟音频开始后持续播放，直到测试主动停止。"""
        self.sound = True

    def start_motion(self, group, priority, on_start, on_finish=None, **kwargs):
        """存储原生动作回调，由测试模拟下一帧启动及结束。"""
        self.motions.append((on_start, on_finish))
        return True

    def apply_performance(self, selection, emotion, **kwargs):
        """V3 独立动作沿用同一可控回调，并验证每段允许重新播放。"""
        self.assertTrue(kwargs["restart_motion"])
        return self.start_motion("v3", 3, kwargs["on_start"], kwargs["on_finish"])

    def advance(self, value):
        """推进两种时钟并运行一帧。"""
        self.clock.return_value = self.wall.return_value = value
        self.player.update_playback(self.model)

    def segment(self, number, **kwargs):
        """构造包含真实段落身份的演出请求。"""
        return dict(type="play_segment", chat_id="chat", turn_id="turn", segment_id=number,
                    text=f"text{number}", translation="", emotion="LABEL_0",
                    audio_path="voice.wav", **kwargs)

    def test_start_and_finish_barriers_in_every_completion_order(self):
        """三项任意顺序完成均需等齐，下一段文字绝不因提前合成而出现。"""
        for version in ("v2", "v3"):
            for order in permutations(("audio", "motion", "text")):
                with self.subTest(version=version, order=order):
                    self.player.stop()
                    self.motions.clear()
                    self.events.clear()
                    self.subtitles.clear()
                    self.audio.reset_mock()
                    self.sound = False
                    self.model.version = version
                    first = self.segment(1, wait_for_text=True)
                    self.player.command(first, self.model)
                    self.player.command(self.segment(2, wait_for_text=True), self.model)
                    self.advance(100.0)
                    self.audio.assert_not_called()
                    self.assertEqual(self.subtitles, [])
                    self.assertEqual(self.events, [])
                    self.motions[0][0]()
                    self.assertTrue(self.sound)
                    self.assertEqual(self.subtitles, ["text1"])
                    self.assertEqual([e["type"] for e in self.events], ["playback_started"])
                    for index, channel in enumerate(order):
                        if channel == "audio":
                            self.sound = False
                        elif channel == "motion":
                            self.motions[0][1]()
                        else:
                            self.player.command(dict(first, type="segment_text_complete"), self.model)
                        self.advance(101.0)
                        self.assertEqual(len(self.motions), 1)
                        if index < 2:
                            self.assertEqual(self.player.active_segment["segment_id"], 1)
                    self.assertIsNone(self.player.active_segment)
                    self.advance(101.1)
                    self.assertEqual(len(self.motions), 2)
                    self.assertEqual(self.subtitles, ["text1"])
                    self.motions[1][0]()
                    self.assertEqual(self.subtitles, ["text1", "text2"])
                    self.motions[0][1]()
                    self.player.command(dict(first, type="segment_text_complete"), self.model)
                    self.assertFalse(self.player.segment_motion_complete)
                    self.assertFalse(self.player.segment_text_complete)

    def test_live2d_dialogue_receives_both_fields_once_at_playback_start(self):
        self.player.on_dialogue = Mock()
        segment = dict(self.segment(1), text="一行目\n二行目", translation="第一行\n第二行")
        self.player.command(segment, self.model)
        self.advance(100.)
        self.player.on_dialogue.assert_not_called()
        self.motions[0][0]()
        self.advance(100.1)
        self.player.on_dialogue.assert_called_once_with(segment["text"], segment["translation"])
        self.audio.assert_called_once()

    @patch("runtime.single_character_performance.speech_pauses", return_value=(20., [(4.6, 5.), (8., 8.5)]))
    def test_v2_long_audio_repeats_once_without_restarting_audio_or_text(self, pauses):
        """固定等待期已过也必须等停顿；同组重复文件不能被再次选中。"""
        self.model.motion_files_by_group["happiness_C"] = ("a.mtn", "b.mtn", "a.mtn")
        self.player._get_audio_duration_seconds.return_value = 20.0
        self.player.command(self.segment(1), self.model)
        self.player.command(self.segment(2), self.model)
        self.advance(100.0)
        self.assertIsNotNone(self.player.v2_follow_candidates)
        self.motions[0][0]()
        self.motions[0][1]()
        self.advance(101.0)
        self.advance(103.9)
        self.assertEqual(len(self.motions), 1)
        self.advance(104.0)
        self.assertEqual(len(self.motions), 1)
        self.advance(105.0)
        pauses.assert_called_once_with("voice.wav")
        first, second = self.model.StartMotion.call_args_list
        self.assertEqual(first.args[0], "happiness_C")
        self.assertEqual(second.args[0], "happiness_C")
        files = self.model.motion_files_by_group["happiness_C"]
        self.assertNotEqual(files[first.args[1]], files[second.args[1]])
        self.assertEqual(len(self.motions), 2)
        self.motions[1][0]()
        self.audio.assert_called_once()
        self.assertEqual(self.subtitles, ["text1"])
        self.assertEqual([e["type"] for e in self.events], ["playback_started"])
        self.sound = False
        self.advance(107.0)
        self.assertEqual(self.player.active_segment["segment_id"], 1)
        self.motions[1][1]()
        self.advance(108.0)
        self.assertIsNone(self.player.active_segment)
        self.advance(108.1)
        self.assertEqual(self.player.active_segment["segment_id"], 2)

    def test_v2_single_distinct_motion_skips_even_with_pause(self):
        self.player._get_audio_duration_seconds.return_value = 15.
        self.model.motion_files_by_group["happiness"] = ("only.mtn",) * 6
        self.player.command(self.segment(1), self.model)
        self.advance(100.)
        self.motions[0][0]()
        self.motions[0][1]()
        with patch("runtime.single_character_performance.speech_pauses", return_value=(15., [(4., 5.)])) as pauses:
            self.advance(101.)
            self.advance(105.)
            pauses.assert_not_called()
        self.assertEqual(len(self.motions), 1)
        self.model.StartMotion.assert_not_called()

    @patch("runtime.single_character_performance.speech_pauses", return_value=(15., []))
    def test_v2_no_pause_never_falls_back_to_timer(self, pauses):
        self.player._get_audio_duration_seconds.return_value = 15.
        self.player.command(self.segment(1), self.model)
        self.advance(100.)
        self.motions[0][0]()
        self.motions[0][1]()
        self.advance(101.)
        self.advance(104.)
        self.advance(110.)
        pauses.assert_called_once()
        self.assertEqual(len(self.motions), 1)

    def test_v2_skip_repeat_near_end_without_blocking_next_segment(self):
        self.player._get_audio_duration_seconds.return_value = 9.
        self.player.command(self.segment(1), self.model)
        self.player.command(self.segment(2), self.model)
        self.advance(100.)
        self.motions[0][0]()
        self.motions[0][1]()
        with patch("runtime.single_character_performance.speech_pauses", return_value=(9., [(8., 8.5)])):
            self.advance(105.5)
            self.advance(108.5)
        self.assertEqual(len(self.motions), 1)
        self.sound = False
        self.advance(109.)
        self.assertEqual(self.events[-1]["type"], "playback_complete")
        self.advance(109.1)
        self.assertEqual(self.player.active_segment["segment_id"], 2)

    def test_v2_exclude_trailing_silence_from_repeat_budget(self):
        self.player._get_audio_duration_seconds.return_value = 8.1
        self.player.command(self.segment(1), self.model)
        self.advance(100.)
        self.motions[0][0]()
        self.motions[0][1]()
        with patch("runtime.single_character_performance.speech_pauses",
                   return_value=(8.1, [(5., 5.6), (7.52, 8.1)])):
            self.advance(102.3)
            self.advance(105.65)
        self.assertEqual(len(self.motions), 1)
        self.assertTrue(self.player.segment_motion_complete)

    def test_v3_late_frame_cannot_cross_tail_deadline(self):
        self.model.version = "v3"
        self.player.command(self.segment(1, performance={"follow_up": {"motion": "nod"}}), self.model)
        self.advance(100.)
        self.motions[0][0]()
        self.motions[0][1]()
        with patch("runtime.single_character_performance.speech_pauses",
                   return_value=(9., [(6., 6.46), (8.5, 9.)])):
            self.advance(102.)
            self.assertEqual(self.player.follow_at, 6.46)
            self.advance(106.56)
        self.model.apply_follow_up.assert_not_called()

    def test_v3_silence_overrides_motion_tail_each_frame_and_next_voice_resumes(self):
        self.model.version = "v3"
        self.player.wavHandler.Update.return_value = True
        self.player.wavHandler.GetRms = Mock(return_value=0.5)
        self.player.command(self.segment(1), self.model)
        self.advance(100.)
        self.motions[0][0]()
        self.advance(100.1)
        self.model.set_parameter_value.assert_called_with("mouth_open_y", 0.7)
        self.sound = False
        for frame in (101., 101.1, 101.2):
            self.model.set_parameter_value.reset_mock()
            self.advance(frame)
            self.model.set_parameter_value.assert_called_once_with("mouth_open_y", 0.0)
        self.motions[0][1]()
        self.advance(102.)
        self.model.set_parameter_value.reset_mock()
        self.advance(102.1)
        self.model.set_parameter_value.assert_called_with("mouth_open_y", 0.0)
        self.player.command(self.segment(2), self.model)
        self.advance(103.)
        self.motions[1][0]()
        self.advance(103.1)
        self.model.set_parameter_value.assert_called_with("mouth_open_y", 0.7)

    def test_v3_no_follow_never_repeats(self):
        """模型未指定续接时，无论长短都不自动重放原动作。"""
        self.model.version = "v3"
        self.player._get_audio_duration_seconds.return_value = 20.
        self.player.command(self.segment(1), self.model)
        self.advance(100.)
        self.motions[0][0]()
        self.motions[0][1]()
        self.advance(101.)
        self.advance(106.)
        self.assertEqual(len(self.motions), 1)
        self.model.apply_follow_up.assert_not_called()

    def test_follow_once_and_never_block(self):
        """主动作结束后择时切换，续接没有新的文字、声音或完成回执。"""
        self.model.version = "v3"
        selection = {"motion": "mtn_thinking01", "follow_up": {"expression": "exp_sad01"}}
        self.player.command(self.segment(1, performance=selection), self.model)
        self.advance(100.)
        self.motions[0][0]()
        self.motions[0][1]()
        with patch("runtime.single_character_performance.speech_pauses",
                   return_value=(13.81, [(3.34, 3.58), (6.22, 6.68)])):
            self.advance(102.55)
        self.advance(103.58)
        self.model.apply_follow_up.assert_not_called()
        self.advance(106.69)
        self.advance(108.)
        self.model.apply_follow_up.assert_called_once()
        self.audio.assert_called_once()
        self.assertEqual(self.subtitles, ["text1"])
        self.sound = False
        self.advance(114.)
        self.assertEqual([e["type"] for e in self.events], ["playback_started", "playback_complete"])

    def test_follow_expression_during_motion_then_motion_at_next_safe_gap(self):
        self.model.version = "v3"
        follow = {"motion": "nod", "expression": "sad"}
        self.player.command(self.segment(1, performance={"follow_up": follow}), self.model)
        self.advance(100.)
        self.motions[0][0]()
        with patch("runtime.single_character_performance.speech_pauses",
                   return_value=(12., [(3.76, 4.46), (5.84, 6.36), (7.5, 8.)])) as analyze:
            self.advance(101.)
            self.advance(104.47)
            first = self.model.apply_follow_up.call_args.args[0]
            self.assertEqual((first.follow_motion, first.follow_expression), (None, "sad"))
            self.assertFalse(self.player.segment_motion_complete)
            self.motions[0][1]()
            self.advance(106.02)
            self.advance(106.37)
            self.model.apply_follow_up.assert_called_once()
            self.advance(108.01)
            self.advance(109.)
            last = self.model.apply_follow_up.call_args.args[0]
            self.assertEqual((last.follow_motion, last.follow_expression), ("nod", None))
            self.assertEqual(self.model.apply_follow_up.call_count, 2)
            analyze.assert_called_once()

    def test_follow_same_gap_combines_channels(self):
        self.model.version = "v3"
        follow = {"motion": "nod", "expression": "sad"}
        self.player.command(self.segment(1, performance={"follow_up": follow}), self.model)
        self.advance(100.)
        self.motions[0][0]()
        self.motions[0][1]()
        with patch("runtime.single_character_performance.speech_pauses", return_value=(12., [(5., 5.5)])):
            self.advance(102.)
            self.advance(105.51)
            self.advance(106.)
        self.model.apply_follow_up.assert_called_once()
        self.assertEqual(self.model.apply_follow_up.call_args.args[0].as_dict()["follow_up"], follow)

    def test_cancel_discards_follow(self):
        """停止时取消已找到的切换点。"""
        self.model.version = "v3"
        segment = self.segment(1, performance={"follow_up": {"motion": "nod"}})
        self.player.command(segment, self.model)
        self.advance(100.)
        self.motions[0][0]()
        self.motions[0][1]()
        with patch("runtime.single_character_performance.speech_pauses", return_value=(12., [(5., 5.5)])):
            self.advance(102.)
        self.player.command(dict(segment, type="cancel_turn"), self.model)
        self.advance(105.5)
        self.model.apply_follow_up.assert_not_called()
        self.assertIsNone(self.player.follow_at)

    def test_switch_discards_follow(self):
        """换装后不能把旧台词的后半段动作应用到新模型。"""
        self.model.version = "v3"
        self.player.command(self.segment(1, performance={"follow_up": {"motion": "nod"}}), self.model)
        self.advance(100.)
        self.motions[0][0]()
        self.motions[0][1]()
        with patch("runtime.single_character_performance.speech_pauses", return_value=(12., [(5., 5.5)])):
            self.advance(102.)
        self.assertEqual(self.player.follow_at, 5.5)
        self.model = Mock(version="v3")
        self.advance(105.5)
        self.model.apply_follow_up.assert_not_called()
        self.assertIsNone(self.player.follow_at)

    @patch("runtime.single_character_performance.speech_pauses", return_value=(40., [(4., 4.5), (7., 8.)]))
    def test_repeat_limit_and_cancel_ignore_late_callbacks(self, pauses):
        """一次追加后不再循环，取消后的旧动作不能重播声音或结束新段。"""
        self.player._get_audio_duration_seconds.return_value = 40.0
        self.player.command(self.segment(1), self.model)
        self.advance(100.0)
        for index, value in enumerate((101.5, 105.0)):
            self.motions[index][0]()
            self.motions[index][1]()
            self.advance(value)
            self.advance(value + 3.0)
        self.assertEqual(len(self.motions), 2)
        self.advance(130.0)
        self.assertEqual(len(self.motions), 2)
        old = self.motions[-1]
        self.player.command(dict(type="cancel_turn", chat_id="chat", turn_id="turn"), self.model)
        self.sound = False
        self.player.command(dict(self.segment(1), turn_id="next"), self.model)
        self.advance(131.0)
        old[0]()
        old[1]()
        self.assertFalse(self.player.audio_started)
        self.assertFalse(self.player.segment_motion_complete)

    def test_missing_start_or_finish_callback_has_bounded_fallback(self):
        """动作漏发开始/结束回执仍能显示文字、播放声音并有界结束。"""
        self.player.command(self.segment(1), self.model)
        self.advance(100.0)
        self.advance(100.25)
        self.audio.assert_called_once()
        self.assertEqual(self.subtitles, ["text1"])
        self.sound = False
        self.advance(159.9)
        self.assertTrue(self.player.busy)
        self.advance(160.0)
        self.assertFalse(self.player.busy)
        self.assertEqual(self.events[-1]["type"], "playback_failed")

    def test_failed_audio_preserves_text_and_waits_for_motion(self):
        """声音失败留出阅读时间，动作仍未结束时不提前推进。"""
        self.audio.side_effect = lambda path: None
        self.player.command(self.segment(1), self.model)
        self.advance(100.0)
        self.motions[0][0]()
        self.assertTrue(self.player.audio_failed)
        self.advance(110.0)
        self.assertTrue(self.player.busy)
        self.motions[0][1]()
        self.advance(110.1)
        self.assertFalse(self.player.busy)
        self.assertEqual(self.events[-1]["type"], "playback_failed")
        self.assertEqual(self.subtitles, ["text1"])

    def test_model_replacement_releases_old_motion_but_preserves_audio(self):
        """模型失效/换装后旧动作等待被释放，当前声音继续完成。"""
        self.player.command(self.segment(1), self.model)
        self.advance(100.0)
        self.motions[0][0]()
        replacement = Mock(version="v2")
        self.player.update_playback(replacement)
        self.assertTrue(self.player.busy)
        self.assertTrue(self.player.segment_motion_complete)
        self.sound = False
        self.player.update_playback(replacement)
        self.assertFalse(self.player.busy)

    def test_silent_replay_waits_for_both_reading_and_motion(self) -> None:
        """无声回放在动作开始时显示，动作与阅读时间任一未完成都不能结束。"""
        for version in ("v2", "v3"):
            for motion_first in (True, False):
                with self.subTest(version=version, motion_first=motion_first):
                    self.player.stop()
                    self.model.version = version
                    self.motions.clear()
                    self.subtitles.clear()
                    self.events.clear()
                    self.clock.return_value = self.wall.return_value = 100.0
                    self.player.command(dict(self.segment(1), text="一二三四五六", translation="七八九十一二",
                                             audio_path="NO_AUDIO", wait_for_text=False), self.model)
                    self.advance(100.0)
                    self.assertEqual(self.subtitles, [])
                    self.motions[0][0]()
                    self.assertEqual(self.subtitles, ["一二三四五六\n七八九十一二"])
                    if motion_first:
                        self.motions[0][1]()
                        self.advance(101.9)
                    else:
                        self.advance(102.0)
                    self.assertTrue(self.player.busy)
                    if not motion_first:
                        self.motions[0][1]()
                    self.advance(102.0)
                    self.assertFalse(self.player.busy)
                    self.assertEqual([e["type"] for e in self.events], ["playback_started", "playback_complete"])
                    self.audio.assert_not_called()
