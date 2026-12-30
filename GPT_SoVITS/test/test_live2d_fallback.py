from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

script_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if script_dir not in sys.path:
    sys.path.insert(0, script_dir)

from character import CharacterAttributes
from live2d_module import Live2DModule as SingleLive2DModule
from live2d_support.runtime_adapter import NullLive2DModel
from multi_char_live2d_module import Live2DModule as TheaterLive2DModule


class NullLive2DModelTestCase(unittest.TestCase):
    """测试普通对话渲染器使用的空模型。"""

    def test_null_model_absorbs_render_calls_and_rejects_actions(self) -> None:
        """验证空模型不绘制内容，动作与能力查询均返回空结果。"""
        model = NullLive2DModel()

        model.Resize(800, 800)
        model.Update()
        model.Draw()
        model.SetAutoBlinkEnable(True)
        model.SetAutoBreathEnable(True)
        model.dispose()
        model.dispose()

        self.assertFalse(model.StartRandomMotion("IDLE"))
        self.assertFalse(model.StartMotion("IDLE", 0, 3))
        self.assertFalse(model.SetSemanticExpression("idle"))
        self.assertFalse(model.set_parameter_value("mouth_open_y", 1.0))
        self.assertEqual(model.motion_capabilities().supported_positions_by_group, {})


class SingleLive2DTargetTestCase(unittest.TestCase):
    """测试普通对话渲染器的可空模型目标语义。"""

    def setUp(self) -> None:
        """创建一个没有默认 Live2D 模型的角色。"""
        self.character = CharacterAttributes()
        self.character.character_folder_name = "uika"
        self.character.character_name = "三角初华"
        self.module = SingleLive2DModule()
        self.module.character_list = [self.character]
        self.module.character_by_name = {self.character.character_name: self.character}
        self.module.character_by_folder = {
            self.character.character_folder_name: self.character,
        }

    def test_explicit_missing_path_is_preserved_but_none_stays_unconfigured(self) -> None:
        """验证显式失效路径不回退默认模型，空目标保持正常未配置。"""
        missing_path = "/missing/uika.model3.json"

        self.assertEqual(
            self.module.switch_live2d_target(
                self.character.character_name,
                missing_path,
                character_folder_name="uika",
                use_default=False,
            ),
            missing_path,
        )
        self.assertIsNone(
            self.module.switch_live2d_target(
                self.character.character_name,
                None,
                character_folder_name="uika",
                use_default=False,
            )
        )


class CharacterBackgroundTestCase(unittest.TestCase):
    """在临时图片目录中验证普通模式的背景切换与保存。"""

    def setUp(self) -> None:
        """替代配置和图形设备，保留实际文件检查、角色选择及切换逻辑。"""
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.paths = [Path(folder.name) / name for name in ("教室.jpg", "默认.png", "舞台.png")]
        for path in self.paths:
            path.touch()
        self.cfg = MagicMock()
        self.cfg.__enter__.return_value = self.cfg
        self.cfg.set.side_effect = lambda item, value: setattr(item, "value", value)
        self.cfg.background_image_path.value = "../live2d_related/默认.png"
        self.cfg.character_backgrounds.value = {}
        self.render = MagicMock(side_effect=lambda surface: surface)
        for name, value in (
            ("d_sakiko_config", self.cfg), ("glActiveTexture", MagicMock()),
            ("glDeleteTextures", MagicMock()), ("BackgroundRen.render", self.render),
            ("pygame.image.load", MagicMock()),
        ):
            patcher = patch("live2d_module." + name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def new_module(self):
        """模拟启动时扫描背景并选中爱音。"""
        module = SingleLive2DModule()
        characters = []
        for folder, name in (("anon", "爱音"), ("sakiko", "祥子")):
            character = CharacterAttributes()
            character.character_folder_name = folder
            character.character_name = name
            characters.append(character)
        with patch("live2d_module.glob.glob", side_effect=[
            [str(p) for p in self.paths[1:]], [str(self.paths[0])],
        ]), patch.object(module, "_default_model_json_for_character", return_value=None):
            module.live2D_initialize(characters)
        return module

    def test_character_switch_and_restart(self):
        """旧配置作为固定默认值，各角色即时保存，重启后仍分别恢复。"""
        module = self.new_module()
        texture = module._load_background()
        self.assertEqual(module.back_img_index, 1)
        texture = module._load_background(texture, advance=True)
        self.assertEqual(self.cfg.character_backgrounds.value, {"anon": "舞台.png"})
        module.switch_live2d_target("祥子", None, use_default=False)
        texture = module._load_background(texture)
        self.assertEqual(module.back_img_index, 1)
        texture = module._load_background(texture, advance=True)
        texture = module._load_background(texture, advance=True)
        self.assertEqual(self.cfg.character_backgrounds.value, {"anon": "舞台.png", "sakiko": "教室.jpg"})
        module.switch_live2d_target("爱音", "other.model3.json", use_default=False)
        texture = module._load_background(texture)
        self.assertEqual(module.back_img_index, 2)
        self.render.reset_mock()
        module.switch_live2d_target("爱音", "costume.model3.json", use_default=False)
        self.assertIs(module._load_background(texture), texture)
        self.render.assert_not_called()
        module.save_l2d_json_paths()
        self.assertEqual(self.cfg.background_image_path.value, "../live2d_related/默认.png")
        restarted = self.new_module()
        restarted._load_background()
        self.assertEqual(restarted.back_img_index, 2)

    def test_missing_or_invalid_image_preserves_binding(self):
        """失效图片回退到默认图，再回退到可读图片，恢复后仍使用原绑定。"""
        self.cfg.character_backgrounds.value = {"anon": "舞台.png"}
        module = self.new_module()
        self.paths[2].unlink()
        texture = module._load_background()
        self.assertEqual(module.back_img_index, 1)
        self.paths[1].unlink()
        texture = module._load_background(texture)
        self.assertEqual(module.back_img_index, 0)
        self.paths[2].touch()
        with patch("live2d_module.pygame.image.load", side_effect=OSError("invalid image")):
            self.assertIs(module._load_background(texture, advance=True), texture)
        module._load_background(texture)
        self.assertEqual(module.back_img_index, 2)
        self.cfg.set.assert_not_called()


class TheaterLive2DFallbackPolicyTestCase(unittest.TestCase):
    """测试小剧场可空模型槽位的纯策略。"""

    def setUp(self) -> None:
        """创建不初始化 pygame 的小剧场策略对象。"""
        self.module = object.__new__(TheaterLive2DModule)

    def test_normalize_slots_accepts_zero_one_or_two_models(self) -> None:
        """验证两个角色槽位可以分别为空或配置模型。"""
        payload = [
            {"slot": 0, "character_name": "初华", "model_json_path": None},
            {"slot": 1, "character_name": "睦", "model_json_path": "mutsumi.model3.json"},
        ]
        with patch(
            "multi_char_live2d_module.detect_live2d_runtime_version",
            return_value="v3",
        ):
            normalized = self.module._normalize_slots_payload(payload)

        self.assertIsNone(normalized[0]["model_json_path"])
        self.assertIsNone(normalized[0]["model_version"])
        self.assertEqual(normalized[1]["model_version"], "v3")

    def test_broken_slot_does_not_reject_other_slot(self) -> None:
        """验证一个槽位模型损坏时，另一槽位仍保留可加载版本。"""
        payload = [
            {"slot": 0, "character_name": "初华", "model_json_path": "broken.model3.json"},
            {"slot": 1, "character_name": "睦", "model_json_path": "valid.model3.json"},
        ]

        def detect(path: str) -> str:
            """模拟一个损坏模型和一个有效 V3 模型。"""
            if path.startswith("broken"):
                raise ValueError("broken")
            return "v3"

        with patch("multi_char_live2d_module.detect_live2d_runtime_version", side_effect=detect):
            normalized = self.module._normalize_slots_payload(payload)

        self.assertIsNone(normalized[0]["model_version"])
        self.assertEqual(normalized[1]["model_version"], "v3")

    def test_slot_role_id_takes_precedence_over_legacy_sakiko_name(self) -> None:
        normalized = self.module._normalize_slots_payload([
            {"slot": 0, "character_name": "祥子", "character_folder_name": "other"},
            {"slot": 1, "character_name": "祥子", "sakiko_state": False},
        ])

        self.assertEqual(normalized[0]["character_folder_name"], "other")
        self.assertNotIn("sakiko_state", normalized[0])
        self.assertEqual(normalized[1]["character_folder_name"], "sakiko")
        self.assertFalse(normalized[1]["sakiko_state"])


if __name__ == "__main__":
    unittest.main()
