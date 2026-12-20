"""素材说明的本地单文件目录。磁盘文件和非空描述缺一不可。"""
from __future__ import annotations

import json
import re
import shutil
from functools import lru_cache
from pathlib import Path

from PIL import Image
import soundfile as sf

from live2d_support.multi_char_scene import background_path, background_root
from runtime.conversation_storage import conversation_lock, write_document
from .directions import DATA

ROOT = background_root().parent
GROUPS = ("backgrounds", "bgm")


def _described(entry: object) -> bool:
    """检查条目是否含有非空文字描述，排除只有文件名或空白说明的素材。"""
    return (isinstance(entry, dict) and isinstance(entry.get("description"), str)
            and bool(entry["description"].strip()))


def _terms(text: str) -> set[str]:
    """按中日文相邻双字及完整英文词做简单相关性排序。"""
    terms = set()
    for word in re.findall(r"[a-z0-9]+|[一-鿿ぁ-ヿ]+", text.lower()):
        if word.isascii() or len(word) <= 2:
            terms.add(word)
        else:
            terms.update(word[i:i + 2] for i in range(len(word) - 1))
    return terms


def enabled(entry):
    """旧清单没有 enabled 字段时按描述推断，空白描述永远不能启用。"""
    return _described(entry) and entry.get("enabled", True) is True


def signature(path):
    """标识文件版本，防止排队期间同名文件被替换。"""
    stat = path.stat()
    return stat.st_size, stat.st_mtime_ns, stat.st_ino


@lru_cache(maxsize=2048)
def inspect_media(path, version):
    """按文件版本缓存解码结果，既检查文件头也实际解码，避免反复读取大型素材。"""
    if path.suffix.lower() in (".png", ".jpg"):
        with Image.open(path, formats=["PNG", "JPEG"]) as image:
            image.verify()
        with Image.open(path) as image:
            image.load()
            return f"{image.width} × {image.height}"
    with sf.SoundFile(path) as audio:
        if audio.format not in ("MP3", "WAV", "WAVEX", "RF64") or not audio.frames:
            raise ValueError("音频格式无效")
        frames = sum(len(block) for block in audio.blocks(blocksize=65536, dtype="int16"))
        if frames < audio.frames:
            raise ValueError("音频不完整")
        seconds = frames // audio.samplerate
        return f"{seconds // 60:02d}:{seconds % 60:02d}"


class AssetCatalog:
    """维护本地背景和音乐说明，按文件可用性及剧情相关性筛选导演候选素材。"""

    def __init__(self, path: Path = ROOT / "config" / "theater_asset_catalog.json",
                 backgrounds: Path = background_root(),
                 bgm: Path = ROOT / "reference_audio" / "small_theater_bgm"):
        """指定本地清单路径和两个素材目录，允许测试使用隔离的临时目录。"""
        self.path = Path(path).resolve()
        self.backgrounds = Path(backgrounds)
        self.bgm = Path(bgm).resolve()

    def _read(self) -> dict:
        """读取现有清单，文件缺失时返回空结构，格式损坏或版本未知时阻止覆盖。"""
        if not self.path.exists():
            return {"version": 1, "backgrounds": {}, "bgm": {}}
        data = json.loads(self.path.read_text(encoding="utf-8"))
        if (not isinstance(data, dict) or data.get("version", 1) != 1
                or any(not isinstance(data.get(group), dict) for group in GROUPS)):
            raise ValueError("素材清单格式或版本不支持，已保留原文件")
        for group in GROUPS:
            for entry in data[group].values():
                if not isinstance(entry, dict) or not all(
                        isinstance(entry.get(key, ""), str) for key in ("name", "description")):
                    raise ValueError("素材名称或描述格式错误，已保留原文件")
        return data

    def merge_entries(self, backgrounds: dict, bgm: dict) -> dict:
        """升级时仅补充缺失描述。保留本地已有的非空名称和标签。"""
        # 读取、判断是否缺描述和写入都在同一把锁内，避免同时升级时覆盖另一窗口刚保存的标注。
        with conversation_lock(self.path):
            data = self._read()
            changed = not self.path.exists()
            for group, incoming in zip(GROUPS, (backgrounds, bgm)):
                for filename, entry in incoming.items():
                    old = data[group].get(filename)
                    if _described(old) or not _described(entry) or (isinstance(old, dict) and old.get("cleared")):
                        continue
                    merged = dict(entry)
                    if isinstance(old, dict):
                        merged.update({k: v for k, v in old.items() if k != "description" and (v or k == "enabled")})
                    data[group][filename] = merged
                    changed = True
            if changed:
                write_document(self.path, data)
            return data

    def load(self) -> dict:
        """将内置说明补入本地清单并返回合并结果，已有描述优先。"""
        defaults = json.loads((DATA / "default_assets.json").read_text(encoding="utf-8"))
        return self.merge_entries(defaults["backgrounds"], defaults["bgm"])

    def location(self, group, name):
        """仅允许素材根目录内的合法文件名，拒绝路径穿越和指向目录外的链接。"""
        if group == "backgrounds":
            return background_path(name, self.backgrounds)
        if group != "bgm" or not name or any(c in name for c in "/\\:"):
            raise ValueError("无效素材名")
        path = (self.bgm / name).resolve()
        if path.parent != self.bgm or path.suffix.lower() not in (".wav", ".mp3"):
            raise ValueError("无效音乐路径")
        return path

    def check(self, group, name):
        """返回可展示的文件信息和错误提示；无法打开时不暴露本机路径。"""
        try:
            path = self.location(group, name)
            # 即使文件版本未变，权限或占用也可能已改变。
            with path.open("rb") as stream:
                if not stream.read(1):
                    raise ValueError("文件为空")
            version = signature(path)
            info = inspect_media(path, version)
            return f"{info}  ·  {path.suffix[1:].upper()}  ·  {version[0] / 1048576:.2f} MB", ""
        except FileNotFoundError:
            return "", "文件缺失"
        except Exception:
            return "", "文件损坏或无法读取"

    def disable_invalid(self, keys):
        """一次写回失效素材，保留原描述。校验期间若资源已恢复，不覆盖最新状态。"""
        if not keys:
            return
        with conversation_lock(self.path):
            data = self._read()
            changed = False
            for group, name in keys:
                entry = data[group].get(name)
                if isinstance(entry, dict) and entry.get("enabled") is not False and self.check(group, name)[1]:
                    entry["enabled"] = False
                    changed = True
            if changed:
                write_document(self.path, data)

    def inventory(self):
        """合并本地文件与清单；未标注文件可手选，缺失条目仍可查看原说明。"""
        data = self.load()
        invalid = []
        records = {}
        for group, directory, extensions in (
            ("backgrounds", self.backgrounds, (".png", ".jpg")), ("bgm", self.bgm, (".wav", ".mp3"))
        ):
            names = set(data[group])
            if directory.is_dir():
                names.update(p.name for p in directory.iterdir() if p.suffix.lower() in extensions and p.is_file())
            for name in sorted(names, key=str.casefold):
                entry = dict(data[group].get(name) or {})
                info, error = self.check(group, name)
                if error:
                    invalid.append((group, name))
                    entry["enabled"] = False
                records[group, name] = (entry, info, error)
        self.disable_invalid(invalid)
        return records

    def update(self, group, name, *, title=None, description=None, active=None, expected=None):
        """锁内重读并局部修改。AI 仅在描述和文件版本仍匹配时填入，尊重手动命名。"""
        with conversation_lock(self.path):
            data = self._read()
            entry = data[group].setdefault(name, {})
            error = self.check(group, name)[1]
            if error:
                entry["enabled"] = False
                write_document(self.path, data)
                raise ValueError(error)
            if expected is not None:
                if (entry.get("description", "") != expected[0]
                        or signature(self.location(group, name)) != expected[1]):
                    raise ValueError("素材已变化，未覆盖修改")
                if entry.get("name"):
                    title = None
            if title is not None:
                entry["name"] = title.strip()
            if description is not None:
                was_described = _described(entry)
                entry["description"] = description.strip()
                entry["cleared"] = not _described(entry)
                if not was_described or entry["cleared"]:
                    entry["enabled"] = not entry["cleared"]
            if active is not None:
                entry["enabled"] = bool(active and _described(entry))
            write_document(self.path, data)
            return dict(entry)

    def add(self, source):
        """按扩展名分流并验证，使用独占创建避免并发导入覆盖同名文件。"""
        source = Path(source).resolve()
        group = "backgrounds" if source.suffix.lower() in (".png", ".jpg") else "bgm"
        destination = self.location(group, source.name)
        inspect_media(source, signature(source))
        if source == destination:
            return group, source.name
        destination.parent.mkdir(parents=True, exist_ok=True)
        index = 1
        while True:
            name = source.name if index == 1 else f"{source.stem} ({index}){source.suffix}"
            target = self.location(group, name)
            try:
                stream = target.open("xb")
            except FileExistsError:
                index += 1
                continue
            try:
                with stream, source.open("rb") as original:
                    shutil.copyfileobj(original, stream)
                inspect_media(target, signature(target))
                if group == "backgrounds":
                    # 播放器按修改时间选默认图。记录本次复制时间，避免仅导入就改变开场。
                    with conversation_lock(self.path):
                        data = self._read()
                        entry = data[group].setdefault(name, {})
                        entry["imported_mtime_ns"] = target.stat().st_mtime_ns
                        write_document(self.path, data)
                return group, name
            except Exception:
                target.unlink(missing_ok=True)
                raise

    def opening_background(self):
        """沿用最新有效背景，排除只导入未选用的副本。外部再次更新文件后恢复原规则。"""
        try:
            metadata = self._read()["backgrounds"]
        except (ValueError, OSError):
            metadata = {}
        images = []
        for path in self.backgrounds.iterdir():
            if path.suffix.lower() not in (".png", ".jpg"):
                continue
            try:
                modified = path.stat().st_mtime_ns
            except OSError:
                continue
            entry = metadata.get(path.name) or {}
            images.append((modified != entry.get("imported_mtime_ns"), modified, path))
        for _, _, path in sorted(images, reverse=True):
            if not self.check("backgrounds", path.name)[1]:
                return path
        return None

    def available(self, entries: dict) -> dict:
        """导演请求前后检查实际文件和最新停用状态，不把内部管理字段发给模型。"""
        current = self._read()
        result = {group: {} for group in GROUPS}
        invalid = []
        for group in GROUPS:
            for name, entry in entries.get(group, {}).items():
                if self.check(group, name)[1]:
                    invalid.append((group, name))
                    continue
                latest = current[group].get(name, entry)
                if enabled(entry) and enabled(latest):
                    result[group][name] = {key: latest[key] for key in (
                        "name", "description", "scene", "time_of_day", "mood") if key in latest}
        self.disable_invalid(invalid)
        return result

    def candidates(self, script_text: str, entries: dict | None = None) -> dict:
        """按名称和自由描述匹配剧情，旧条目没有额外标签加权。"""
        result = self.available(self.load() if entries is None else entries)
        images = result["backgrounds"]
        if len(images) > 25:
            keywords = _terms(script_text)

            def score(name: str) -> int:
                """同等对待内置和用户标注，保留同分条目的原始顺序。"""
                entry = images[name]
                return len(keywords & _terms(f"{entry.get('name', '')} {entry['description']}"))

            result["backgrounds"] = {name: images[name] for name in sorted(images, key=score, reverse=True)[:25]}
        return result
