"""对话级角色形态和模型覆盖；渲染器只消费已解析的模型目标。"""

from pathlib import Path
from typing import Optional

SAKIKO_FORMS = ("black", "white")
FORM_LABELS = {"black": "黑祥", "white": "白祥"}


def character_form(meta, character_folder: str) -> Optional[str]:
    if character_folder != "sakiko":
        return None
    value = getattr(meta, "character_forms", {}).get("sakiko", "black")
    return value if value in SAKIKO_FORMS else "black"


def explicit_model(meta, character_name: str, character_folder: str,
                   form: Optional[str] = None) -> Optional[str]:
    if character_folder == "sakiko":
        selected = form or character_form(meta, character_folder)
        value = getattr(meta, "live2d_form_models", {}).get("sakiko", {}).get(selected)
        # 兼容尚未经过 ChatMeta 反序列化的旧对象。
        if value is None and selected == "white":
            value = getattr(meta, "live2d_models", {}).get(character_name)
    else:
        value = getattr(meta, "live2d_models", {}).get(character_name)
    return value.strip() if isinstance(value, str) and value.strip() else None


def set_model_override(meta, character_name: str, character_folder: str,
                       path: Optional[str], form: Optional[str] = None) -> None:
    if character_folder == "sakiko":
        selected = form or character_form(meta, character_folder)
        if selected not in SAKIKO_FORMS:
            raise ValueError("无效的祥子形态")
        models = meta.live2d_form_models.setdefault("sakiko", {})
        # 保存时迁移旧白祥选择，避免清除白祥覆盖后又读到旧项。
        legacy = meta.live2d_models.pop(character_name, None)
        if isinstance(legacy, str) and legacy.strip():
            models.setdefault("white", legacy.strip())
        if path:
            models[selected] = path.strip()
        else:
            models.pop(selected, None)
        if not models:
            meta.live2d_form_models.pop("sakiko", None)
    elif path:
        meta.live2d_models[character_name] = path.strip()
    else:
        meta.live2d_models.pop(character_name, None)


def default_form_model(form: str) -> Optional[str]:
    from .model_catalog import Live2DModelCatalog

    root = Path(__file__).resolve().parents[2]
    option = next((item for item in Live2DModelCatalog(root / "live2d_related", root)
                   .list_options("sakiko", form=form) if item.is_default), None)
    return str(option.model_json_path) if option else None


def theater_default_model(role: str, configured_path: Optional[str], form: Optional[str] = None) -> Optional[str]:
    """为小剧场自动选装。保留已有 V3 默认装，V2 角色优先使用可编排的额外 V3。"""
    from .model_catalog import Live2DModelCatalog
    from .performance_catalog import load_performance_catalog, read_config

    if not role:
        return configured_path
    if role != "sakiko" and configured_path:
        if isinstance(read_config(Path(configured_path)).get("FileReferences"), dict):
            return configured_path

    root = Path(__file__).resolve().parents[2] / "live2d_related"
    options = Live2DModelCatalog(root).list_options(role, form=form)
    fallback = configured_path
    if role == "sakiko":
        # 黑白祥各自的默认目录不同，不能将白祥的通用路径带入黑祥。
        fallback = next((str(item.model_json_path) for item in options if item.is_default), None)

    preferred_outfit = None
    if role == "sakiko":
        preferred_outfit = "演出服" if form == "black" else "春季常服"
    best_score = None
    selected = fallback
    for option in options:
        if not option.available or option.version != "v3":
            continue
        catalog = load_performance_catalog(option.model_json_path)
        if catalog.version != "v3":
            continue
        if option.is_default:
            return str(option.model_json_path)
        # 按导演能看到的逻辑动作计数，左右方向的同一动作仅计一次。
        resources = catalog.prompt_projection()
        score = (option.display_name == preferred_outfit, len(resources["motions"]), len(resources["expressions"]))
        if best_score is None or score > best_score:
            best_score = score
            selected = str(option.model_json_path)
    return selected
