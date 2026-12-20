"""内置方向和灵感卡按数据文件加载。"""
from __future__ import annotations

import json
import random
from pathlib import Path

DATA = Path(__file__).resolve().parent / "data"


class Directions:
    """管理创作方向和按双人、群像分类的灵感卡。"""

    def __init__(self, directory: Path = DATA):
        """读取两份配置，检查方向 ID、默认方向以及每张灵感卡的归属和分组。"""
        self.by_id = {}
        for item in json.loads((directory / "directions.json").read_text(encoding="utf-8")):
            key = item["id"]
            if not key.strip() or key in self.by_id or not item["label"].strip() or not item["prompt"].strip():
                raise ValueError(f"创作方向无效或重复：{key}")
            self.by_id[key] = item
        if "free" not in self.by_id:
            raise ValueError("缺少默认创作方向 free")
        self.cards = json.loads((directory / "inspirations.json").read_text(encoding="utf-8"))
        for card in self.cards:
            if (card["direction_id"] not in self.by_id or card["group"] not in ("duo", "ensemble")
                    or not card["text"].strip()):
                raise ValueError(f"灵感卡配置错误：{card}")

    def sample(self, direction_id: str, count: int, size: int = 4) -> list[str]:
        """按参演人数和创作方向随机抽取至多 size 张卡片，自由发挥可从所有方向抽取。"""
        group = "ensemble" if count >= 3 else "duo"
        pool = [item["text"] for item in self.cards if item["group"] == group
                and (direction_id == "free" or direction_id == item["direction_id"])]
        return random.sample(pool, min(size, len(pool)))
