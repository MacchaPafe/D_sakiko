from __future__ import annotations

import tempfile
import json
import unittest
from pathlib import Path

from tools.release.file_selection import FileSelectionRules, collect_selected_files, select_files


class ReleaseFileSelectionTest(unittest.TestCase):
    """验证更新与修复共用的文件规则求值语义。"""

    def test_migrated_ui_code_and_styles_ship_in_update_and_repair(self) -> None:
        """四个新 UI 包及编排 QSS 在两平台均纳入发布，缓存仍排除。"""
        from tools.build_diff_patch import (
            DEFAULT_IGNORE_PATTERNS, DEFAULT_HARD_EXCLUDE_PATTERNS,
            PLATFORM_IGNORE_PATTERNS, read_gitignore_patterns,
        )
        from tools.release.build_repair_manifest import load_profile

        root = Path(__file__).resolve().parents[1]
        profile_dir = root / "tools" / "release"
        profiles = json.loads((profile_dir / "update_patch_profiles.json").read_text(encoding="utf-8"))
        defaults = profiles["defaults"]
        paths = {
            path.relative_to(root).as_posix()
            for package in ("ui_fluent_widget", "ui_qt", "ui_motion_editor", "ui_small_theater")
            for path in (root / "GPT_SoVITS" / package).rglob("*")
            if path.is_file() and path.suffix in (".py", ".qss") and "__pycache__" not in path.parts
        }
        self.assertIn("GPT_SoVITS/ui_small_theater/styles/multi_char_editor.qss", paths)
        self.assertIn("GPT_SoVITS/ui_qt/components/message_input.py", paths)
        with tempfile.TemporaryDirectory() as temp_dir:
            fixture = Path(temp_dir)
            caches = {f"GPT_SoVITS/{package}/__pycache__/probe.pyc" for package in (
                "ui_fluent_widget", "ui_qt", "ui_motion_editor", "ui_small_theater")}
            # 按文件名强制纳入的启动脚本不能从本机验包目录再次进入候选包。
            caches.update({".scratch/staging/安装程序.command", ".scratch/staging/修复程序.bat"})
            for relative in paths | caches:
                target = fixture / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(b"fixture")
            for name in ("macos-arm64", "windows-x64"):
                profile = profiles["profiles"][name]
                update_rules = FileSelectionRules(
                    include=tuple(defaults["include"] + profile.get("include", [])),
                    exclude=tuple(DEFAULT_IGNORE_PATTERNS + PLATFORM_IGNORE_PATTERNS[profile["platform"]]
                                  + read_gitignore_patterns(root) + defaults["ignore"] + profile.get("ignore", [])),
                    hard_exclude=tuple(DEFAULT_HARD_EXCLUDE_PATTERNS + defaults["hard_exclude"]
                                       + profile.get("hard_exclude", [])),
                )
                for kind, rules in (("update", update_rules), ("repair", load_profile(
                        profile_dir / "repair_asset_profiles.json", name).rules)):
                    with self.subTest(profile=name, kind=kind):
                        result = select_files(fixture, paths | caches, rules, tracked_candidates=paths | caches)
                        self.assertEqual(result.selected, frozenset(paths))

    def test_default_profiles_ship_repair_choices_and_loader(self) -> None:
        """两平台的更新和修复规则都纳入修复入口资源及程序图标。"""
        from tools.build_diff_patch import DEFAULT_IGNORE_PATTERNS, PLATFORM_IGNORE_PATTERNS
        from tools.release.build_repair_manifest import load_profile

        repo_root = Path(__file__).resolve().parents[1]
        profile_dir = repo_root / "tools" / "release"
        profiles = json.loads((profile_dir / "update_patch_profiles.json").read_text(encoding="utf-8"))
        defaults = profiles["defaults"]
        paths = {"tools/repair.py", "tools/repair_versions.py", "tools/repair_versions.json"}
        paths.update({"launcher/assets/logo_thumb.svg", "launcher/assets/logo_thumb.png"})
        for name in ("macos-arm64", "windows-x64"):
            with self.subTest(profile=name):
                expected = paths.copy()
                if name == "macos-arm64":
                    expected.add("launcher/assets/logo_thumb_macos_dock.png")
                profile = profiles["profiles"][name]
                update_rules = FileSelectionRules(
                    include=tuple(defaults["include"] + profile.get("include", [])),
                    exclude=tuple(DEFAULT_IGNORE_PATTERNS + PLATFORM_IGNORE_PATTERNS[profile["platform"]]
                                  + defaults["ignore"] + profile.get("ignore", [])),
                    hard_exclude=tuple(defaults["hard_exclude"] + profile.get("hard_exclude", [])),
                )
                repair_rules = load_profile(profile_dir / "repair_asset_profiles.json", name).rules
                for rules in (update_rules, repair_rules):
                    result = select_files(repo_root, expected, rules, tracked_candidates=expected)
                    self.assertEqual(result.selected, frozenset(expected))

    def test_include_overrides_exclude_but_not_hard_exclude(self) -> None:
        """普通排除可被 include 覆盖，最终排除不可被覆盖。"""

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "kept.py").write_text("kept", encoding="utf-8")
            (root / "blocked.py").write_text("blocked", encoding="utf-8")
            rules = FileSelectionRules(
                include=("*.py",),
                exclude=("*.py",),
                hard_exclude=("blocked.py",),
            )

            result = select_files(root, {"kept.py", "blocked.py"}, rules)

        self.assertEqual(result.selected, frozenset({"kept.py"}))
        self.assertEqual(result.excluded_reasons["blocked.py"], "hard_exclude:blocked.py")

    def test_allow_limits_candidates_without_blocking_explicit_include(self) -> None:
        """allow 限制基础候选，但显式 include 仍可补充正式文件。"""

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "main.py").write_text("main", encoding="utf-8")
            (root / "run.bat").write_text("run", encoding="utf-8")
            (root / "notes.md").write_text("notes", encoding="utf-8")
            rules = FileSelectionRules(allow=("*.py",), include=("*.bat",))

            result = select_files(root, {"main.py", "run.bat", "notes.md"}, rules)

        self.assertEqual(result.selected, frozenset({"main.py", "run.bat"}))
        self.assertEqual(result.excluded_reasons["notes.md"], "not_allowed")

    def test_git_mode_reports_forced_untracked_include(self) -> None:
        """Git 模式应标记被 include 补充的未追踪文件。"""

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "tracked.py").write_text("tracked", encoding="utf-8")
            (root / "run.command").write_text("run", encoding="utf-8")
            rules = FileSelectionRules(allow=("*.py",), include=("*.command",))

            result = select_files(
                root,
                {"tracked.py"},
                rules,
                include_candidates={"run.command"},
                tracked_candidates={"tracked.py"},
            )

        self.assertEqual(result.selected, frozenset({"tracked.py", "run.command"}))
        self.assertEqual(result.forced_untracked, frozenset({"run.command"}))

    def test_directory_hard_exclude_applies_at_any_depth(self) -> None:
        """目录级 hard_exclude 应在任意深度阻止元数据文件。"""

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            nested = root / "GPT_SoVITS" / "__pycache__"
            nested.mkdir(parents=True)
            (nested / "main.pyc").write_bytes(b"cache")
            source = root / "GPT_SoVITS" / "main.py"
            source.write_text("main", encoding="utf-8")
            rules = FileSelectionRules(hard_exclude=("**/__pycache__/**",))

            result = collect_selected_files(root, rules, use_git_tracked=False)

        self.assertEqual(result.selected, frozenset({"GPT_SoVITS/main.py"}))


if __name__ == "__main__":
    unittest.main()
