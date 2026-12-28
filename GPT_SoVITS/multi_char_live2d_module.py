from __future__ import annotations
from pathlib import Path

import contextlib
from live2d.utils.lipsync import WavHandler
from runtime.lip_sync import mouth_frame_interval
from OpenGL.GL import *
import glob, os,time
from random import randint
import sys
from queue import Empty

script_dir = os.path.dirname(os.path.abspath(__file__))
if script_dir not in sys.path:
    sys.path.insert(0, script_dir)

with open(os.devnull, 'w') as devnull:
    with contextlib.redirect_stdout(devnull):
        with contextlib.redirect_stderr(devnull):
            import pygame
            from pygame.locals import DOUBLEBUF, OPENGL


from log import get_logger
from ui_qt.app_icon import set_pygame_window_icon
from live2d_support.layout import (
    Live2DLayout,
    default_live2d_layout,
    get_live2d_layout,
    reset_live2d_layout,
    save_live2d_layout,
)
from live2d_support.runtime_adapter import (
    Live2DModelAdapter,
    MotionPosition,
    Live2DVersion,
    detect_live2d_runtime_version,
)
from live2d_support.motion_semantics import motion_group_for_emotion
from live2d_support.character_forms import theater_default_model
from live2d_support.runtime_session import Live2DRuntimeSession
from live2d_support.multi_char_window import StageWindowMode

logger = get_logger(__name__)


def _load_cjk_font(size: int, bold: bool = False) -> pygame.font.Font:
    """尽量加载支持中日韩(CJK)字符的字体。

    优先：项目内置 font/msyh.ttc
    其次：在系统字体里按候选列表匹配（Windows/macOS/Linux）

    说明：macOS 上原先写死的 "Microsoft YaHei" 往往不存在，
    pygame 会回退到不含中文的默认字体，从而显示为“方块”。
    """

    if not pygame.font.get_init():
        pygame.font.init()

    # 1) 项目内置字体（相对仓库根目录）
    script_dir = os.path.dirname(os.path.abspath(__file__))
    project_root = os.path.abspath(os.path.join(script_dir, ".."))
    bundled_font_path = os.path.join(project_root, "font", "msyh.ttc")
    if os.path.exists(bundled_font_path):
        font = pygame.font.Font(bundled_font_path, size)
        font.set_bold(bold)
        return font

    # 2) 系统字体候选（尽量覆盖 Win/macOS/Linux）
    candidates = [
        # Windows
        "Microsoft YaHei",
        "Microsoft YaHei UI",
        "SimHei",
        "SimSun",
        "MS Gothic",
        # macOS
        "PingFang SC",
        "Hiragino Sans GB",
        "Heiti SC",
        "STHeiti",
        # 常见跨平台/发行版字体
        "Noto Sans CJK SC",
        "Noto Sans SC",
        "WenQuanYi Micro Hei",
        "Arial Unicode MS",
    ]

    for name in candidates:
        try:
            matched_path = pygame.font.match_font(name)
        except Exception:
            matched_path = None
        if matched_path:
            font = pygame.font.Font(matched_path, size)
            font.set_bold(bold)
            return font

    # 3) 最后兜底：默认字体（可能不含中文，但避免崩溃）
    font = pygame.font.Font(None, size)
    font.set_bold(bold)
    return font


def _load_rounded_font(size: int) -> pygame.font.Font:
    """按实际渲染像素加载字幕和胶囊转场共用的资源圆体 Medium，加载失败时回退到默认中文字体。"""
    if not pygame.font.get_init():
        pygame.font.init()
    path = Path(script_dir).parent / "font" / "ResourceHanRoundedCN-Medium.ttf"
    try:
        return pygame.font.Font(str(path), size)
    except (OSError, pygame.error):
        logger.warning("无法加载资源圆体 %s，使用默认字体", path)
        return _load_cjk_font(size)


class TextOverlay:
    """主聊天和小剧场共用。按视口像素排整句，打字时仅更新新出现的文字区域。"""

    COLOR_PINK_BG = (255, 59, 113, 255)
    COLOR_TEXT_MAIN = (37, 41, 57)
    COLOR_TRANSLATION = (83, 91, 112)
    CHARS_PER_SECOND = 120
    MAX_ROWS = 9

    def __init__(self, window_size, char_names):
        """初始化视口、字体缓存和打字状态，首次绘制时再创建 OpenGL 纹理。"""
        self.viewport = window_size
        self.texture_id = 0
        self.subtitle_mode = "both"
        self.content = ("", "", None)
        self.full_text = self.current_text = ""
        self.is_typing = False
        self._font_cache = {}
        self._dirty = True
        self.set_text(" & ".join(char_names[:2]), "...")

    def set_text(self, char_name, text, translation=None):
        """保存原始台词供退出编辑时恢复，相同内容重复传入时保留打字进度。

        translation 为 None 表示不受字幕偏好影响的操作提示，空字符串表示台词暂无译文。
        """
        content = (char_name, text, translation)
        if content == self.content:
            return
        self.content = content
        self._prepare_text()

    def _prepare_text(self):
        """按字幕偏好组合主文和译文，重置打字计时，并标记下一帧需要重新排版。"""
        name, text, translation = self.content
        self.current_char_name = name
        self.secondary = ""
        if translation is not None:
            text, translation = text.strip(), translation.strip()
            if self.subtitle_mode == "translation":
                text = translation or text
            elif self.subtitle_mode == "both":
                if text:
                    self.secondary = translation
                else:
                    text = translation
        self.primary = text
        self.full_text = text + ("\n" + self.secondary if self.secondary else "")
        self.current_text = ""
        self.is_typing = bool(self.full_text)
        self._started = time.monotonic()
        self._dirty = True

    def set_subtitle_mode(self, mode):
        """切换原文、译文或双语模式，立即显示当前完整台词，保留操作提示的打字进度。"""
        if mode not in ("original", "translation", "both") or mode == self.subtitle_mode:
            return
        self.subtitle_mode = mode
        if self.content[2] is not None:
            self._prepare_text()
            self.current_text = self.full_text
            self.is_typing = False

    def update(self):
        """根据经过的时间推进可见字符数，使不同帧率下的打字速度一致。"""
        if self.is_typing:
            count = int((time.monotonic() - self._started) * self.CHARS_PER_SECOND)
            self.current_text = self.full_text[:count]
            self.is_typing = count < len(self.full_text)

    def _font(self, size):
        """正文和姓名共用项目内的资源圆体 Medium，按显示字号缓存两倍大小的字体。"""
        if size not in self._font_cache:
            self._font_cache[size] = _load_rounded_font(size * 2)
        return self._font_cache[size]

    @staticmethod
    def _lines(text, font, width):
        """按像素宽度折行，优先在标点后断句，最后两行尽量均衡。"""
        start = 0
        for paragraph in text.split("\n"):
            if not paragraph:
                yield start, ""
            while paragraph:
                n = 1
                while n < len(paragraph) and font.size(paragraph[:n + 1])[0] <= width:
                    n += 1
                if n < len(paragraph):
                    stops = "，。！？、；：,.!?"
                    forbidden = stops + "…」』）】"
                    while n > 1 and paragraph[n] in forbidden:
                        n -= 1
                    # 仅在余文能完整放入下一行时提前折行，避免为平衡行宽多占一行。
                    if len(paragraph) <= 3 * n:
                        choices = [i for i in range(max(1, n // 3), n + 1)
                                   if paragraph[i - 1] in stops and paragraph[i] not in forbidden
                                   and font.size(paragraph[i:])[0] <= width]
                        if choices:
                            n = min(choices, key=lambda i: abs(
                                font.size(paragraph[:i])[0] - font.size(paragraph[i:])[0]))
                yield start, paragraph[:n]
                start += n
                paragraph = paragraph[n:]
            start += 1

    def _layout(self):
        """根据视口排好完整台词，记录每行在全文中的起点、文本、字体和颜色。"""
        import re

        # 先按全文识别动作描写，折行后仍能按原始字符位置分色。
        self.actions = [m.span() for m in re.finditer(r"（[^（）\n]+）|\([^()\n]+\)", self.full_text)]
        width, height = self.viewport
        self.width = max(1, round(width * 0.8))
        self.padding = round(self.width * 0.031)
        self.scale = height / 1080
        self.rows = []
        parts = [(0, self.primary, 25, self.COLOR_TEXT_MAIN)]
        if self.secondary:
            parts.append((len(self.primary) + 1, self.secondary, 23, self.COLOR_TRANSLATION))
        for offset, text, size, color in parts:
            font = self._font(max(8, round(size * self.scale)))
            for start, line in self._lines(text, font, 2 * (self.width - 2 * self.padding)):
                self.rows.append((offset + start, line, font, color))
        # 以 1080p 下 42 像素为基准，行高至少容纳主字体。两倍字号的实际高度除以 2 后向上取整。
        self.line_height = max(round(42 * self.scale), (self.rows[0][2].get_height() + 1) // 2)
        self._dirty = False

    def _build_panel(self, first):
        """从第 first 行开始构建可见区域，上传底板和姓名框，缓存各行图像供逐字显示。

        面板高度由完整排版决定，超长台词滚动时保持姓名框和底边位置不变。
        """
        self.first = first
        rows = self.rows[first:first + self.MAX_ROWS]
        name = self.current_char_name
        unit = self.scale
        name_h = max(14, round(38 * unit)) if name else 0
        offset = name_h // 3
        inset = max(4, round(22 * unit))
        top = name_h + max(1, round(4 * unit)) if name else inset
        height = top + max(2, len(rows)) * self.line_height + inset
        w = self.width
        panel = pygame.Surface((2 * w, 2 * height), pygame.SRCALPHA)
        radius = round(36 * unit)
        pygame.draw.rect(panel, (28, 35, 55, 30), (0, 2 * offset + 4, 2 * w, 2 * (height - offset) - 4),
                         border_radius=radius)
        pygame.draw.rect(panel, (255, 251, 252, 235), (0, 2 * offset, 2 * w, 2 * (height - offset) - 4),
                         border_radius=radius)
        if name:
            label = self._font(max(8, round(22 * unit))).render(name, True, (255, 255, 255))
            left = round(w * 0.026)
            box_w = min(w - 2 * left, max(round(120 * unit), label.get_width() // 2 + name_h))
            border = max(2, round(4 * unit))
            box = pygame.Rect(2 * left, border, 2 * box_w, 2 * name_h)
            pygame.draw.rect(panel, (255, 255, 255), box.inflate(2 * border, 2 * border),
                             border_radius=round(24 * unit) + border)
            pygame.draw.rect(panel, self.COLOR_PINK_BG, box, border_radius=round(24 * unit))
            limit = max(1, box.width - name_h)
            if label.get_width() > limit:
                label = pygame.transform.smoothscale(label, (limit, label.get_height()))
            panel.blit(label, label.get_rect(center=box.center))
        self.surface = pygame.transform.smoothscale(panel, (w, height))
        self._uploaded = 0
        glTexImage2D(GL_TEXTURE_2D, 0, GL_RGBA, w, height, 0, GL_RGBA, GL_UNSIGNED_BYTE,
                     pygame.image.tostring(self.surface, "RGBA", True))
        # 完整行只光栅化一次，之后从合成结果逐段上传。
        self.strips = []
        for index, (start, line, font, color) in enumerate(rows):
            if not line:
                continue
            label = font.render(line, True, color)
            for begin, end in self.actions:
                lo, hi = max(0, begin - start), min(len(line), end - start)
                if lo < hi:
                    left = font.size(line[:lo])[0]
                    right = font.size(line[:hi])[0]
                    label.fill((130, 116, 136, 255), (left, 0, right - left, label.get_height()),
                               special_flags=pygame.BLEND_RGB_MAX)
            y = top + index * self.line_height + (self.line_height - label.get_height() // 2) // 2
            rect = panel.blit(label, (2 * self.padding, 2 * y))
            strip = pygame.Rect(self.padding, y, (rect.width + 1) // 2, (rect.height + 1) // 2)
            if strip.width and strip.height:
                image = pygame.transform.smoothscale(panel.subsurface(rect), strip.size)
                self.strips.append((start, line, font, strip, image))

    def _reveal(self, count):
        """显示全文的前 count 个字符，仅将本次新增的文字区域上传到字幕纹理。"""
        for start, line, font, strip, image in self.strips:
            if start >= count or start + len(line) <= self._uploaded:
                continue
            def edge(n):
                """将全文已显示的字符数换算成本行图像内的横向像素边界。"""
                if n <= start:
                    return 0
                if n >= start + len(line):
                    return strip.width
                return min(strip.width, round(font.size(line[:n - start])[0] / 2))
            left, right = edge(self._uploaded), edge(count)
            if right <= left:
                continue
            rect = pygame.Rect(strip.x + left, strip.y, right - left, strip.height)
            pixels = pygame.image.tostring(image.subsurface((left, 0, rect.width, rect.height)), "RGBA", True)
            glTexSubImage2D(GL_TEXTURE_2D, 0, rect.x, self.surface.get_height() - rect.bottom,
                            rect.width, rect.height, GL_RGBA, GL_UNSIGNED_BYTE, pixels)
        self._uploaded = count

    def draw(self, viewport=None):
        """在视口底部居中绘制字幕，尺寸变化时重新排版并恢复当前打字进度。"""
        from live2d_support.multi_char_stage_render import draw_quad
        if not self.full_text and not self.current_char_name:
            return
        if viewport and self.viewport != viewport:
            self.viewport = viewport
            self._font_cache.clear()
            self._dirty = True
        width, height = self.viewport
        if min(width, height) < 32:
            return
        count = len(self.current_text)
        if self._dirty or self._uploaded != count:
            glActiveTexture(GL_TEXTURE0)
            if not self.texture_id:
                self.texture_id = glGenTextures(1)
            glBindTexture(GL_TEXTURE_2D, self.texture_id)
            if self._dirty:
                glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, GL_LINEAR)
                glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, GL_LINEAR)
                self._layout()
                self.first = -1
            shown = sum(start < count for start, *_ in self.rows)
            first = max(0, shown - self.MAX_ROWS)
            if first != self.first:
                self._build_panel(first)
            self._reveal(count)
            glBindTexture(GL_TEXTURE_2D, 0)
        left = (width - self.width) // 2
        bottom = round(height * 0.025)
        draw_quad(self.texture_id, bounds=(2 * left / width - 1, 2 * bottom / height - 1,
                                           2 * (left + self.width) / width - 1,
                                           2 * (bottom + self.surface.get_height()) / height - 1))

    def dispose(self):
        """在 OpenGL 上下文关闭前释放字幕纹理，允许重复调用。"""
        if self.texture_id:
            glDeleteTextures([self.texture_id])
            self.texture_id = 0


class ModelLoadNoticeOverlay:
    """绘制加载失败槽位的持续提示，支持单角色和小剧场。"""

    def __init__(self, window_size: tuple[int, int], slot_count: int = 2) -> None:
        """初始化槽位错误提示的字体、尺寸和纹理缓存。"""
        self.slot_count = slot_count
        self.win_w, self.win_h = window_size
        self.surface_w = int(self.win_w * 0.42)
        self.surface_h = int(self.win_h * 0.13)
        self.title_font = _load_cjk_font(max(16, int(self.win_h * 0.035)), bold=True)
        self.detail_font = _load_cjk_font(max(12, int(self.win_h * 0.022)), bold=False)
        self.texture_ids: dict[int, object] = {}
        self.messages: dict[int, tuple[str, str]] = {}

    def clear(self) -> None:
        """清空所有隐藏槽位提示并释放纹理。"""
        self.dispose()
        self.messages.clear()

    def dispose(self) -> None:
        """释放提示纹理。"""
        for texture_id in self.texture_ids.values():
            try:
                glDeleteTextures([texture_id])
            except Exception:
                pass
        self.texture_ids.clear()

    def set_failed_slots(self, failed_slots: set[int]) -> None:
        """仅对加载失败的槽位显示提示，主动无模型时不显示。"""
        next_messages = {
            slot: ("模型加载失败", "请检查模型或重新选择")
            for slot in failed_slots
        }

        for slot in tuple(self.messages):
            if slot not in next_messages:
                self._delete_slot_texture(slot)

        for slot, message in next_messages.items():
            if self.messages.get(slot) != message:
                self.messages[slot] = message
                self._render_slot_texture(slot, message[0], message[1])

        self.messages = next_messages

    def _delete_slot_texture(self, slot: int) -> None:
        """删除指定槽位的提示纹理。"""
        texture_id = self.texture_ids.pop(slot, None)
        if texture_id is None:
            return
        try:
            glDeleteTextures([texture_id])
        except Exception:
            pass

    def _render_slot_texture(self, slot: int, title: str, detail: str) -> None:
        """把指定槽位的提示文字渲染成 OpenGL 纹理。"""
        surface = pygame.Surface((self.surface_w, self.surface_h), pygame.SRCALPHA)
        surface.fill((0, 0, 0, 0))
        rect = surface.get_rect()
        pygame.draw.rect(surface, (24, 28, 34, 188), rect, border_radius=max(8, self.surface_h // 8))
        pygame.draw.rect(surface, (255, 255, 255, 118), rect, width=2, border_radius=max(8, self.surface_h // 8))

        self._draw_centered_lines(
            surface,
            [title],
            self.title_font,
            (255, 255, 255),
            int(self.surface_h * 0.32),
        )
        self._draw_centered_lines(
            surface,
            detail.splitlines() or [detail],
            self.detail_font,
            (232, 238, 246),
            int(self.surface_h * 0.72),
        )

        texture_id = self.texture_ids.get(slot)
        if texture_id is None:
            texture_id = glGenTextures(1)
            self.texture_ids[slot] = texture_id

        texture_data = pygame.image.tostring(surface, "RGBA", True)
        glActiveTexture(GL_TEXTURE0)
        glBindTexture(GL_TEXTURE_2D, texture_id)
        glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, GL_LINEAR)
        glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, GL_LINEAR)
        glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_S, GL_CLAMP_TO_EDGE)
        glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_T, GL_CLAMP_TO_EDGE)
        glTexImage2D(GL_TEXTURE_2D, 0, GL_RGBA, self.surface_w, self.surface_h, 0, GL_RGBA, GL_UNSIGNED_BYTE, texture_data)
        glBindTexture(GL_TEXTURE_2D, 0)

    def _draw_centered_lines(
            self,
            surface: pygame.Surface,
            lines: list[str],
            font: pygame.font.Font,
            color: tuple[int, int, int],
            center_y: int,
    ) -> None:
        """在提示纹理上按换行逐行居中绘制文字。"""
        line_spacing = int(font.get_linesize() * 1.05)
        total_height = line_spacing * max(0, len(lines) - 1) + font.get_height()
        y = center_y - total_height // 2
        for line in lines:
            line_image = font.render(line, True, color)
            line_rect = line_image.get_rect(center=(self.surface_w // 2, y + font.get_height() // 2))
            surface.blit(line_image, line_rect)
            y += line_spacing

    def draw(self) -> None:
        """绘制隐藏半边遮罩和提示文字。"""
        if not self.messages:
            return

        glPushAttrib(GL_ALL_ATTRIB_BITS)
        glUseProgram(0)
        glActiveTexture(GL_TEXTURE0)
        glDisable(GL_DEPTH_TEST)
        glDisable(GL_CULL_FACE)
        glDisable(GL_SCISSOR_TEST)
        glDisable(GL_ALPHA_TEST)
        glEnable(GL_BLEND)
        glBlendFunc(GL_SRC_ALPHA, GL_ONE_MINUS_SRC_ALPHA)
        glDisable(GL_TEXTURE_2D)

        for slot in self.messages:
            left = -1.0 + 2.0 * slot / self.slot_count
            right = -1.0 + 2.0 * (slot + 1) / self.slot_count
            glColor4f(0.0, 0.0, 0.0, 0.28)
            glBegin(GL_QUADS)
            glVertex3f(left, 1.0, 0.0)
            glVertex3f(right, 1.0, 0.0)
            glVertex3f(right, -1.0, 0.0)
            glVertex3f(left, -1.0, 0.0)
            glEnd()

        glEnable(GL_TEXTURE_2D)
        glTexEnvi(GL_TEXTURE_ENV, GL_TEXTURE_ENV_MODE, GL_MODULATE)
        glColor4f(1.0, 1.0, 1.0, 1.0)
        for slot in self.messages:
            texture_id = self.texture_ids.get(slot)
            if texture_id is None:
                continue
            center_x = -1.0 + (2.0 * slot + 1.0) / self.slot_count
            center_y = 0.38
            half_w = (self.surface_w / self.win_w)
            half_h = (self.surface_h / self.win_h)
            left = center_x - half_w
            right = center_x + half_w
            top = center_y + half_h
            bottom = center_y - half_h

            glBindTexture(GL_TEXTURE_2D, texture_id)
            glBegin(GL_QUADS)
            glTexCoord2f(0, 1)
            glVertex3f(left, top, 0.0)
            glTexCoord2f(1, 1)
            glVertex3f(right, top, 0.0)
            glTexCoord2f(1, 0)
            glVertex3f(right, bottom, 0.0)
            glTexCoord2f(0, 0)
            glVertex3f(left, bottom, 0.0)
            glEnd()
        glBindTexture(GL_TEXTURE_2D, 0)
        glPopAttrib()


class BackgroundRen(object):

    @staticmethod
    def render(surface: pygame.SurfaceType) -> object:
        texture_data = pygame.image.tostring(surface, "RGBA", True)
        id: object = glGenTextures(1)
        glBindTexture(GL_TEXTURE_2D, id)
        glTexImage2D(
            GL_TEXTURE_2D,
            0,
            GL_RGBA,
            surface.get_width(),
            surface.get_height(),
            0,
            GL_RGBA,
            GL_UNSIGNED_BYTE,
            texture_data
        )
        glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, GL_LINEAR)
        glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, GL_LINEAR)
        glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_S, GL_CLAMP_TO_EDGE)
        glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_T, GL_CLAMP_TO_EDGE)
        return id

    @staticmethod
    def blit(*args: tuple[tuple[int, int, int], tuple[int, int, int], tuple[int, int, int], tuple[int, int, int]]) -> None:
        glBegin(GL_QUADS)
        glTexCoord2f(0, 0)
        glVertex3f(*args[3])
        glTexCoord2f(1, 0)
        glVertex3f(*args[1])
        glTexCoord2f(1, 1)
        glVertex3f(*args[2])
        glTexCoord2f(0, 1)
        glVertex3f(*args[0])
        glEnd()


idle_recover_timer = time.time()


class Live2DModule:
    def __init__(self,characters):
        self.BACK_IMAGE = None
        self.BACKGROUND_POSITION = ((-1.0, 1.0, 0), (1.0, -1.0, 0), (1.0, 1.0, 0), (-1.0, -1.0, 0))
        self.run = True
        # self.sakiko_state = True
        # self.if_sakiko = False
        # self.if_mask = True
        self.character_list = []
        # 当前渲染的两个对话角色
        # 每个元素是一个 dict，包含 "slot"（0 或 1，对应左侧/右侧渲染的角色）、"character_name"（字符串）和 "model_json_path"（字符串）三个键
        self.active_slots: list[dict[str, object]] = []
        self.live2D_initialize(characters)
        self.model_pos_offset=[(-0.4,0),(0.4,0)]  #两个模型的位置偏移设置
        self.model_scale = 0.8
        self.wavHandler = WavHandler()
        self.lipSyncN: float = 1.4
        self.motion_is_over=True
        self.last_motion_model = None
        self.force_eyes_open = False
        self.motion_finished_at = 0.0

        # 所有需要播放的对话内容组成的列表
        self.playlist=[]
        # 当前播放到播放列表的哪个位置
        self.playlist_pointer=0
        self.performance_round = 0

    def _start_turn_audio(self, audio_file_path: str) -> bool:
        """播放当前句音频并启动口型同步，返回是否存在有效音频。"""
        self.motion_is_over = False
        if not audio_file_path or not os.path.exists(audio_file_path):
            self.motion_is_over = True
            return False

        try:
            pygame.mixer.music.load(audio_file_path)
            pygame.mixer.music.play()
        except Exception:
            self.motion_is_over = True
            return False

        if audio_file_path != '../reference_audio/silent_audio/silence.wav':
            try:
                self.wavHandler.Start(audio_file_path)
            except Exception:
                logger.debug("小剧场口型同步读取音频失败，已跳过：%s", audio_file_path, exc_info=True)
        return True

    def _try_start_emotion_motion(
            self,
            model: Live2DModelAdapter | None,
            emotion: str,
            position: MotionPosition,
            performance: object = None,
            context: object = None,
    ) -> bool:
        """尝试根据情绪触发可见模型动作，动作缺失时安静失败。"""
        if model is None:
            self.last_motion_model = None
            self.force_eyes_open = False
            self.motion_is_over = True
            return False

        group_name = motion_group_for_emotion(str(emotion), default="IDLE")
        self.last_motion_model = model
        self.force_eyes_open = False

        if model.version == "v3":
            self.motion_is_over = False
            return model.apply_performance(performance, emotion, position, context, self.onFinishCallback_motion)

        started = model.StartRandomMotion(group_name, 3, None, self.onFinishCallback_motion, position=position)
        if not started:
            # logger.warning("Live2D 动作组不存在或启动失败，已跳过：%s", group_name)
            self.motion_is_over = True
            return False
        return True

    @staticmethod
    def _motion_position_for_slot(
            slot: int | None,
            versions: list[Live2DVersion | None],
            facing_mode: str,
    ) -> MotionPosition:
        """根据小剧场槽位、模型版本和朝向模式选择动作位置。"""
        if facing_mode == "face_to_face" and slot in (0, 1) and versions[slot] == "v3":
            if slot == 0:
                return "L"
            if slot == 1:
                return "R"
        return "C"

    def _build_default_active_slots(self) -> list[dict[str, object]]:
        """从角色列表前两位构建默认槽位配置。

        槽位约定：
        - slot=0：左侧显示的模型
        - slot=1：右侧显示的模型
        """
        slots = []
        for index, actor in enumerate(self.character_list[:2]):
            role = getattr(actor, "character_folder_name", None)
            slots.append({
                "slot": index,
                "character_name": actor.character_name,
                "character_folder_name": role,
                "model_json_path": theater_default_model(role, actor.live2d_json, "black"),
            })
        return self._normalize_slots_payload(slots)

    def _normalize_slots_payload(self, slots_payload: object) -> list[dict[str, object]]:
        """校验并标准化 `set_active_slots` 的输入内容。

        设计目的：
        - 强制要求两个待更新模型信息（0/1）都存在，防止半更新状态。
        - 校验 `character_name` 与 `model_json_path` 的合法性。
        - 最终返回固定顺序（0,1）的槽位列表，便于后续直接索引。
        """
        if not isinstance(slots_payload, list) or len(slots_payload) != 2:
            raise ValueError("set_active_slots 需要提供两个槽位")

        normalized: list[dict[str, object]] = []
        for expected_slot in (0, 1):
            slot_data = None
            for item in slots_payload:
                # 允许前端传入任意顺序，这里按 slot 值找到对应项
                if isinstance(item, dict) and item.get("slot") == expected_slot:
                    slot_data = item
                    break

            if slot_data is None:
                raise ValueError(f"缺少 slot={expected_slot} 的配置")

            character_name = str(slot_data.get("character_name", "")).strip()
            raw_model_json_path = slot_data.get("model_json_path")
            model_json_path = (
                raw_model_json_path.strip()
                if isinstance(raw_model_json_path, str) and raw_model_json_path.strip()
                else None
            )

            if not character_name and not slot_data.get("empty"):
                raise ValueError(f"slot={expected_slot} 缺少 character_name")

            model_version: Live2DVersion | None = None
            if model_json_path is not None:
                try:
                    model_version = detect_live2d_runtime_version(model_json_path)
                except Exception:
                    logger.exception(
                        "小剧场 slot=%d Live2D 模型目标无法识别，将使用空模型槽位：%s",
                        expected_slot,
                        model_json_path,
                    )

            normalized.append({
                "slot": expected_slot,
                "character_name": character_name,
                "model_json_path": model_json_path,
                "model_version": model_version,
            })
            role = slot_data.get("character_folder_name")
            if role:
                normalized[-1]["character_folder_name"] = role
            if role == "sakiko" or (not role and character_name == "祥子"):
                normalized[-1]["character_folder_name"] = "sakiko"
                normalized[-1]["sakiko_state"] = bool(slot_data.get("sakiko_state", True))

        return normalized

    def _slot_offset(self, slot: int, layout: Live2DLayout) -> tuple[float, float]:
        """横向偏移以左席为基准，两侧正值都向舞台中央靠近。"""
        x, y = self.model_pos_offset[slot]
        return x + (layout.offset_x if slot == 0 else -layout.offset_x), y + layout.offset_y

    def _apply_model_common_setup(
            self,
            model: Live2DModelAdapter,
            win_w_and_h: int,
            slot: int | None = None,
            layout: Live2DLayout | None = None,
    ) -> None:
        """应用模型加载后的通用初始化参数，包含缩放、自动眨眼、自动呼吸等。"""
        model.Resize(int(win_w_and_h * 1.33), win_w_and_h)
        model.SetAutoBlinkEnable(True)
        model.SetAutoBreathEnable(True)
        if slot in (0, 1):
            applied_layout = layout if layout is not None else Live2DLayout(
                scale=self.model_scale,
                offset_x=0.0,
                offset_y=0.0,
            )
            model.SetOffset(*self._slot_offset(slot, applied_layout))
            model.SetScale(applied_layout.scale)

    def _draw_layout_edit_selection_mask(self, selected_slot: int) -> None:
        """在小剧场布局编辑时绘制当前选中槽位的半屏提示。"""
        selected_left = -1.0 if selected_slot == 0 else 0.0
        selected_right = 0.0 if selected_slot == 0 else 1.0
        masked_left = 0.0 if selected_slot == 0 else -1.0
        masked_right = 1.0 if selected_slot == 0 else 0.0

        glPushAttrib(GL_ALL_ATTRIB_BITS)
        glUseProgram(0)
        glDisable(GL_TEXTURE_2D)
        glEnable(GL_BLEND)
        glBlendFunc(GL_SRC_ALPHA, GL_ONE_MINUS_SRC_ALPHA)

        glColor4f(0.0, 0.0, 0.0, 0.18)
        glBegin(GL_QUADS)
        glVertex3f(masked_left, 1.0, 0.0)
        glVertex3f(masked_right, 1.0, 0.0)
        glVertex3f(masked_right, -1.0, 0.0)
        glVertex3f(masked_left, -1.0, 0.0)
        glEnd()

        glLineWidth(3.0)
        glColor4f(0.50, 0.70, 0.95, 0.90)
        glBegin(GL_LINE_LOOP)
        glVertex3f(selected_left, 1.0, 0.0)
        glVertex3f(selected_right, 1.0, 0.0)
        glVertex3f(selected_right, -1.0, 0.0)
        glVertex3f(selected_left, -1.0, 0.0)
        glEnd()

        glPopAttrib()

    def _force_model_eyes_open(self, model: Live2DModelAdapter) -> None:
        """只恢复眼睛开合参数，保留动作尾帧的身体和表情姿势。"""
        try:
            model.set_parameter_value("eye_l_open", 1.0)
            model.set_parameter_value("eye_r_open", 1.0)
        except Exception:
            logger.debug("Live2D 模型不支持标准眼睛开合参数，跳过眼睛恢复", exc_info=True)

    def _clear_eye_reopen_state(self):
        self.last_motion_model = None
        self.force_eyes_open = False

    def _active_character_names(self) -> list[str]:
        """返回当前两个正在渲染的角色名，供 Overlay 等 UI 展示使用。"""
        if len(self.active_slots) < 2:
            # 理论上不应该发生，除非 qt 那边传了错误数据导致初始化失败。这里做个兜底，避免崩溃。
            return ["角色A", "角色B"]
        return [
            str(self.active_slots[0]["character_name"]),
            str(self.active_slots[1]["character_name"]),
        ]

    def _active_model_paths(self) -> list[str | None]:
        """返回当前两个槽位的目标模型路径。"""
        return [
            self.active_slots[0]["model_json_path"]
            if isinstance(self.active_slots[0].get("model_json_path"), str)
            else None,
            self.active_slots[1]["model_json_path"]
            if isinstance(self.active_slots[1].get("model_json_path"), str)
            else None,
        ]

    def _active_model_versions(self) -> list[Live2DVersion | None]:
        """返回当前两个槽位已经解析的可选 Live2D runtime 版本。"""
        return [
            version if version in ("v2", "v3") else None
            for version in (
                self.active_slots[0].get("model_version"),
                self.active_slots[1].get("model_version"),
            )
        ]

    def _dispose_model_group(self, model_group: list[Live2DModelAdapter | None]) -> None:
        """释放当前两个渲染槽位中的模型。"""
        for index, model in enumerate(model_group):
            if model is not None:
                try:
                    model.dispose()
                except Exception:
                    logger.debug("释放小剧场 Live2D 模型失败", exc_info=True)
            model_group[index] = None

    def _load_models(
            self,
            model_group: list[Live2DModelAdapter | None],
            model_layouts: list[Live2DLayout],
            win_w_and_h: int,
            slots: set[int],
            session: Live2DRuntimeSession,
    ) -> None:
        """独立加载已清空的槽位，失败不影响其他角色。"""
        for slot in sorted(slots):
            model_path = self.active_slots[slot].get("model_json_path")
            if not isinstance(model_path, str):
                continue
            model: Live2DModelAdapter | None = None
            try:
                model = session.create_model(model_path)
                model_layouts[slot] = get_live2d_layout(model_path, model.version, "theater", "desktop")
                self._apply_model_common_setup(model, win_w_and_h, slot, model_layouts[slot])
                model_group[slot] = model
            except Exception:
                if model is not None:
                    model.dispose()
                logger.exception("小剧场 slot=%d 模型加载失败：%s", slot, model_path)

    def live2D_initialize(self, characters):
        """准备双角色身份及应用背景目录中的默认背景。"""
        if len(characters)<2:
            raise ValueError("至少需要两个角色...")
        self.character_list = characters
        self.active_slots = self._build_default_active_slots()

        from theater_generation.assets import AssetCatalog
        self.BACK_IMAGE = AssetCatalog().opening_background()
        if self.BACK_IMAGE is None:
            raise FileNotFoundError("没有找到可读取的背景图片（.png/.jpg）")
        # print("Live2D初始化...OK")

    def onStartCallback_emotion_version(self,audio_file_path):
        self.motion_is_over=False
        # 播放音频。
        # 这里只负责“尝试播放当前句音频”，不负责“何时播放下一句”。
        # 下一句的调度时机统一由 play_live2d 主循环中的状态机控制。

        if not audio_file_path or not os.path.exists(audio_file_path):
            return

        try:
            pygame.mixer.music.load(audio_file_path)
            pygame.mixer.music.play()
        except Exception:
            return
        # 处理口型同步
        if audio_file_path!='../reference_audio/silent_audio/silence.wav':  #该函数无法处理无声音频
            self.wavHandler.Start(audio_file_path)

    def onFinishCallback_motion(self, *args):
        self.motion_is_over=True
        self.force_eyes_open = False
        self.motion_finished_at = time.time()

    def play_live2d(self,
                    change_char_queue,
                    to_live2d_module_queue,
                    tell_qt_this_turn_finish_queue, playback_idle_value=None):
        """运行独立双模型舞台，统一处理正式播放、编排预览和窗口命令。"""

        # print("正在开启Live2D模块")
        # 只在 Windows 下处理高DPI问题，因为 MacOS 下 PyQt 根本就没有模糊问题
        # 还有获得窗口位置的 api 是 Windows 特有的，MacOS 不能用
        if sys.platform == "win32":
            import ctypes

            # 1. 【关键】开启高DPI感知，解决模糊问题
            try:
                ctypes.windll.shcore.SetProcessDpiAwareness(1)
            except Exception:
                ctypes.windll.user32.SetProcessDPIAware()

            # 2. 直接用 ctypes 获取真实分辨率，不再需要 tkinter
            user32 = ctypes.windll.user32
            desktop_w = user32.GetSystemMetrics(0)
            desktop_h = user32.GetSystemMetrics(1)
            win_w_and_h = int(0.7 * desktop_h)  # 根据显示器分辨率定义窗口大小，保证每个人看到的效果相同
            pygame_win_pos_w, pygame_win_pos_h = int(0.55 * desktop_w - 1.33*win_w_and_h), int(
                0.5 * desktop_h - 0.5 * win_w_and_h)
            # 以上设置后，会差出一个恶心的标题栏高度，因此还要加上一个标题栏高度
            caption_height = (ctypes.windll.user32.GetSystemMetrics(4)
                              + ctypes.windll.user32.GetSystemMetrics(33)
                              + ctypes.windll.user32.GetSystemMetrics(92))  # 标题栏高度+厚度
            os.environ['SDL_VIDEO_WINDOW_POS'] = f"{pygame_win_pos_w},{pygame_win_pos_h + caption_height}"  # 设置窗口位置，与qt窗口对齐
        else:
            # MacOS / Linux 适配方案
            # 提前初始化 display 模块以获取屏幕信息
            if not pygame.display.get_init():
                pygame.display.init()
            
            info = pygame.display.Info()
            desktop_w = info.current_w
            desktop_h = info.current_h
            
            # 保持与 Windows 相同的窗口大小比例 (屏幕高度的 70%)
            win_w_and_h = int(0.7 * desktop_h)
            
            # 计算窗口位置 (保持相对位置逻辑一致)
            pygame_win_pos_w = int(0.55 * desktop_w - 1.33 * win_w_and_h)
            pygame_win_pos_h = int(0.5 * desktop_h - 0.5 * win_w_and_h)
            
            # 设置窗口位置环境变量
            # MacOS/Linux 不需要像 Windows 那样复杂的标题栏高度补偿，或者难以精确获取，直接使用计算出的位置
            os.environ['SDL_VIDEO_WINDOW_POS'] = f"{pygame_win_pos_w},{pygame_win_pos_h}"

        pygame.init()

        display = (int(win_w_and_h*1.33), win_w_and_h)
        # 工作区通过原生窗口 API 缩放和恢复舞台；固定尺寸 SDL 窗口会拒绝这些请求。
        # 保留同一 OpenGL 上下文，实际画面由每帧的等比 viewport 适配。
        pygame.display.set_mode(display, DOUBLEBUF | OPENGL | pygame.RESIZABLE)
        session = Live2DRuntimeSession()
        frame_clock = pygame.time.Clock()
        target_fps = 60
        mouth_update_interval = mouth_frame_interval(target_fps)
        is_update_mouth_sync = 0
        mouth_keep_open_value = 0.0
        mouth_source = None
        set_pygame_window_icon()
        window_caption = "数字小祥 小剧场"
        pygame.display.set_caption(window_caption)
        model_layouts = [
            Live2DLayout(scale=self.model_scale, offset_x=0.0, offset_y=0.0),
            Live2DLayout(scale=self.model_scale, offset_x=0.0, offset_y=0.0),
        ]
        model_group: list[Live2DModelAdapter | None] = [None, None]
        self._load_models(model_group, model_layouts, win_w_and_h, {0, 1}, session)

        overlay = TextOverlay((int(win_w_and_h*1.33), win_w_and_h), self._active_character_names())
        from qconfig import d_sakiko_config
        overlay.set_subtitle_mode(d_sakiko_config.multi_char_subtitle_mode.value)
        from live2d_support.multi_char_playback import PLAYBACK_HELP_TEXT
        overlay.set_text("", PLAYBACK_HELP_TEXT)
        model_notice_overlay = ModelLoadNoticeOverlay(display)
        # if self.if_sakiko:
        #     model.SetExpression('serious')
        glEnable(GL_TEXTURE_2D)

        # texture_thinking=BackgroundRen.render(pygame.image.load('X:\\D_Sakiko2.0\\live2d_related\\costumeBG.png').convert_alpha())    #想做背景切换功能，但无论如何都会有bug
        from live2d_support.multi_char_stage_render import StageBackgrounds, ActorCompositor, CapsuleOverlay, draw_quad
        backgrounds = StageBackgrounds(Path(self.BACK_IMAGE).name, display)
        actor_compositor = ActorCompositor()
        capsule_overlay = CapsuleOverlay(_load_rounded_font)

        global idle_recover_timer

        logger.info("当前 Live2D 界面渲染硬件：%s", glGetString(GL_RENDERER).decode())
        this_turn_model: Live2DModelAdapter | None = None
        lip_sync_model: Live2DModelAdapter | None = None
        # 台词时钟由 performance 统一管理，句前阶段由 stage 独立管理。
        # 此时间仅供播完后的待机恢复使用，不参与下一句调度。
        next_turn_earliest_start_at = 0.0
        transition_preview = False
        active_motion_facing_mode = "screen"
        layout_editing = False
        layout_dragging = False
        layout_selected_slot = 0
        layout_dirty_slots: set[int] = set()
        layout_last_mouse_pos: tuple[int, int] | None = None
        layout_dialogue = None
        editor_dialogue = None
        space_held = False

        def clear_stage():
            # 模型淡入淡出可能修改 GL 清屏色，留边必须保持黑色。
            glClearColor(0, 0, 0, 1)
            glClear(GL_COLOR_BUFFER_BIT)

        def stage_viewport():
            """绘制和鼠标拖动共用等比视口，窗口缩放后仍以实际画面像素定位。"""
            width, height = pygame.display.get_window_size()
            ratio = min(width / display[0], height / display[1])
            viewport_width = max(1, round(display[0] * ratio))
            viewport_height = max(1, round(display[1] * ratio))
            return ((width - viewport_width) // 2, (height - viewport_height) // 2,
                    viewport_width, viewport_height)

        def on_stage(pos):
            left, bottom, width, height = stage_viewport()
            # OpenGL 从下方起算，奇数像素留边时上下会相差一像素。
            top = pygame.display.get_window_size()[1] - bottom - height
            return left <= pos[0] < left + width and top <= pos[1] < top + height

        def slot_from_mouse_x(mouse_x=None) -> int:
            """单人居中时窗口两侧均选中唯一在场的角色。"""
            visible = stage.state["visible_characters"]
            if len(visible) == 1:
                return next((i for i, slot in enumerate(self.active_slots)
                             if slot["character_name"] == visible[0]), -1)
            if mouse_x is None:
                return layout_selected_slot
            return 0 if mouse_x < pygame.display.get_window_size()[0] / 2 else 1

        def apply_slot_layout(slot: int) -> None:
            """将指定槽位当前布局应用到对应模型。"""
            model = model_group[slot]
            if model is not None:
                model.SetScale(model_layouts[slot].scale)
                stage.actors = stage.actor_targets(stage.state)

        def refresh_model_notice() -> None:
            """根据实际加载结果刷新槽位错误提示。"""
            model_notice_overlay.set_failed_slots({
                slot for slot in (0, 1)
                if self.active_slots[slot].get("model_json_path") and model_group[slot] is None
            })

        def present_models() -> None:
            """提交当前槽位画面，加载前让旧模型立即从窗口消失。"""
            clear_stage()
            glViewport(*stage_viewport())
            backgrounds.draw()
            draw_stage_actors()
            if not stage.capsule:
                model_notice_overlay.draw()
                overlay.draw(stage_viewport()[2:])
            if stage.black > 0:
                draw_quad(alpha=stage.black)
            if stage.capsule is not None:
                capsule_overlay.draw(*stage.capsule, stage_viewport()[2:])
            glUseProgram(0)
            pygame.display.flip()

        def is_dialogue_idle() -> bool:
            """待播也是空闲；句前阶段、临时回放及编辑预约均视为占用。"""
            return playback.idle

        def apply_idle_facing_motion_if_dialogue_idle(slots: set[int] | None = None) -> None:
            """空闲时立即把两个可见模型切到当前朝向对应的 IDLE 动作。"""
            if not is_dialogue_idle():
                return

            versions = self._active_model_versions()
            for slot, model in enumerate(model_group):
                if slots is not None and slot not in slots:
                    continue
                if model is None:
                    continue
                position = self._motion_position_for_slot(slot, versions, active_motion_facing_mode)
                started = model.StartRandomMotion("IDLE", 3, position=position)
                if not started:
                    model.SetSemanticExpression("idle")

        def apply_slots_payload(payload: dict[str, object], stage_change=False) -> None:
            """以角色和模型目标复用仍在场的模型，互换仅转移对象和原布局。"""
            nonlocal active_motion_facing_mode, this_turn_model, lip_sync_model
            normalized_slots = self._normalize_slots_payload(payload.get("slots"))
            names_changed = [slot["character_name"] for slot in normalized_slots] != self._active_character_names()
            changed_slot = payload.get("changed_slot")
            facing = payload.get("motion_facing_mode")
            old_facing = active_motion_facing_mode
            active_motion_facing_mode = facing if facing in ("screen", "face_to_face") else "screen"
            if stage_change and normalized_slots == self.active_slots and old_facing == active_motion_facing_mode:
                return
            retained = {}
            available = {0, 1}
            for slot, target in enumerate(normalized_slots):
                if slot == changed_slot:
                    continue
                key = (target.get("character_folder_name", target["character_name"]), target["model_json_path"])
                source = next((index for index in sorted(available)
                               if key == (self.active_slots[index].get("character_folder_name",
                                                                       self.active_slots[index]["character_name"]),
                                          self.active_slots[index]["model_json_path"])
                               and self.active_slots[index].get("sakiko_state") == target.get("sakiko_state")), None)
                if source is not None:
                    retained[slot] = source
                    available.remove(source)
            old_models = list(model_group)
            old_layouts = list(model_layouts)
            for slot in available:
                previous = old_models[slot]
                if previous is not None:
                    if this_turn_model is previous:
                        this_turn_model = None
                    if lip_sync_model is previous:
                        lip_sync_model = None
                    if self.last_motion_model is previous:
                        self._clear_eye_reopen_state()
                    performance.refreshed_playback.discard(previous)
                    previous.dispose()
            for slot in (0, 1):
                source = retained.get(slot)
                model_group[slot] = old_models[source] if source is not None else None
                model_layouts[slot] = (old_layouts[source] if source is not None else
                                       Live2DLayout(scale=self.model_scale, offset_x=0, offset_y=0))
            self.active_slots = normalized_slots
            loading = set(range(2)) - retained.keys()
            model_notice_overlay.set_failed_slots({
                slot for slot in retained
                if self.active_slots[slot].get("model_json_path") and model_group[slot] is None
            })
            if any(self.active_slots[slot]["model_json_path"] for slot in loading):
                present_models()
                self._load_models(model_group, model_layouts, win_w_and_h, loading, session)
            if not stage_change:
                if stage.opening_slots is not None:
                    stage.opening_slots = {"slots": payload["slots"], "motion_facing_mode": facing}
                if names_changed:
                    stage.show(stage.base_state())
                elif loading:
                    if stage.opening_slots is not None:
                        stage.state["slots"] = stage.opening_slots
                    stage.actors = stage.actor_targets(stage.state)
            refresh_model_notice()
            if not stage_change:
                apply_idle_facing_motion_if_dialogue_idle(
                    None if old_facing != active_motion_facing_mode else loading)

        def refresh_script_models(payload):
            """将全局朝向及开场角色换装应用到实际阵容和后续台词。"""
            scenes = [turn for turn in playback.messages if "stage_slots" in turn]
            current = stage.state.get("slots")
            if not scenes or current is None:
                return False
            overrides = {slot["character_folder_name"]: slot for slot in payload["slots"]
                         if slot.get("character_folder_name")}

            def updated(target, facing):
                slots = []
                for slot in target["slots"]:
                    override = overrides.get(slot.get("character_folder_name"))
                    if override is not None:
                        slot = dict(slot, model_json_path=override["model_json_path"],
                                    sakiko_state=override.get("sakiko_state", True))
                    slots.append(slot)
                return {"slots": slots, "motion_facing_mode": facing}

            facing = payload.get("configured_facing", payload.get("motion_facing_mode"))
            for turn in scenes:
                turn["stage_slots"] = updated(turn["stage_slots"], facing)
            if stage.opening_slots is not None:
                stage.opening_slots = updated(stage.opening_slots, payload.get("motion_facing_mode"))
            stage.show(dict(stage.state, slots=updated(current, facing)))
            return True

        def show_layout_edit_overlay() -> None:
            """刷新小剧场布局编辑模式下的提示文本。"""
            slot_data = self.active_slots[layout_selected_slot]
            character_name = str(slot_data.get("character_name", f"slot{layout_selected_slot}"))
            solo = len(stage.state["visible_characters"]) == 1
            drag = "单人居中，左键上下拖动" if solo else "左键拖动"
            reset = "R重置高度和缩放" if solo else "R重置"
            overlay.set_text(character_name, f"布局编辑中：{drag}，滚轮缩放，{reset}，Esc/Q保存并退出")

        def show_hidden_slot_overlay(slot: int) -> None:
            """提示用户当前槽位为何无法编辑模型布局。"""
            slot_data = self.active_slots[slot]
            character_name = str(slot_data.get("character_name", f"slot{slot}"))
            if slot_data.get("model_version") is None:
                overlay.set_text(character_name, "当前角色未配置可用 Live2D 模型，无法编辑布局。")
            else:
                overlay.set_text(character_name, "模型加载失败，请检查模型或重新选择。")

        def save_dirty_layouts() -> None:
            """保存所有已修改槽位对应模型的小剧场布局。"""
            for slot in tuple(layout_dirty_slots):
                model_path = self.active_slots[slot].get("model_json_path")
                if not isinstance(model_path, str):
                    continue
                try:
                    save_live2d_layout(model_path, "theater", model_layouts[slot], "desktop")
                except Exception:
                    logger.exception("保存小剧场 Live2D 布局配置失败")
            layout_dirty_slots.clear()

        def enter_layout_edit_mode(selected_slot: int) -> None:
            """进入小剧场 Live2D 布局编辑模式。"""
            nonlocal layout_editing, layout_dragging, layout_selected_slot, layout_last_mouse_pos, layout_dialogue
            if stage.busy or expression_preview.session_id:
                return
            if performance.preview:
                # 编排器持有播放预约，暂停定位后 playing 也可能仍为真。
                if (performance.playing and not performance.paused) or playback.blocks:
                    return
            elif not playback.idle:
                return
            if selected_slot < 0 or not stage.visible(self.active_slots[selected_slot]["character_name"]):
                return
            if model_group[selected_slot] is None:
                show_hidden_slot_overlay(selected_slot)
                return
            playback.cancel_hint()
            layout_editing = True
            layout_dialogue = overlay.content
            layout_dragging = False
            layout_selected_slot = selected_slot
            layout_last_mouse_pos = None
            pygame.display.set_caption(f"{window_caption} - 布局编辑中")
            show_layout_edit_overlay()

        def exit_layout_edit_mode() -> None:
            """退出小剧场 Live2D 布局编辑模式，并保存已修改布局。"""
            nonlocal layout_editing, layout_dragging, layout_last_mouse_pos, layout_dialogue
            save_dirty_layouts()
            layout_editing = False
            layout_dragging = False
            layout_last_mouse_pos = None
            pygame.display.set_caption(window_caption)
            stage.actors = stage.actor_targets(stage.state)
            if layout_dialogue is not None:
                overlay.set_text(*layout_dialogue)
                layout_dialogue = None

        def reset_selected_layout() -> None:
            """重置当前选中模型的小剧场布局。"""
            if model_group[layout_selected_slot] is None:
                show_hidden_slot_overlay(layout_selected_slot)
                return
            model_path = self.active_slots[layout_selected_slot].get("model_json_path")
            selected_model = model_group[layout_selected_slot]
            if not isinstance(model_path, str) or selected_model is None:
                return
            if len(stage.state["visible_characters"]) == 1:
                # 单人只重置当前可调的两项，不覆盖该模型在双人场景中的横向偏移。
                default = default_live2d_layout(selected_model.version, "theater")
                x = model_layouts[layout_selected_slot].offset_x
                model_layouts[layout_selected_slot] = Live2DLayout(default.scale, x, default.offset_y)
                layout_dirty_slots.add(layout_selected_slot)
            else:
                try:
                    reset_live2d_layout(model_path, "theater", "desktop")
                except Exception:
                    logger.exception("重置小剧场 Live2D 布局配置失败")
                model_layouts[layout_selected_slot] = get_live2d_layout(
                    model_path, selected_model.version, "theater", "desktop")
                layout_dirty_slots.discard(layout_selected_slot)
            apply_slot_layout(layout_selected_slot)
            show_layout_edit_overlay()

        from live2d_support.multi_char_performance import MultiCharPerformance
        from live2d_support.expression_preview import ExpressionPreviewSession
        def timeline_direction(name):
            """按当前槽位和面对面设置选择编排动作方向。"""
            slot = next((index for index, value in enumerate(self.active_slots)
                         if value["character_name"] == name), 0)
            return self._motion_position_for_slot(slot, self._active_model_versions(), active_motion_facing_mode)

        performance = MultiCharPerformance(
            lambda: model_group, lambda: self.active_slots,
            tell_qt_this_turn_finish_queue.put, pygame.mixer.music, timeline_direction,
        )
        from live2d_support.multi_char_stage import MultiCharStage

        def stage_offsets():
            """读取双人原始布局，独立于上下场的临时居中和位移动画。"""
            return {
                value["character_name"]: self._slot_offset(index, model_layouts[index])
                for index, value in enumerate(self.active_slots)
            }

        def report_scene_error(message):
            """把背景加载失败告知控制台，编排中仅显示提示而不修改播放状态。"""
            if performance.preview:
                tell_qt_this_turn_finish_queue.put({
                    "type": "multi_char_preview", "session": performance.session,
                    "sequence": performance.sequence, "notice": message,
                })
            else:
                tell_qt_this_turn_finish_queue.put({"type": "multi_char_scene_error", "error": message})

        stage = MultiCharStage(self._active_character_names, stage_offsets, backgrounds,
                               performance.reset, report_scene_error,
                               bind_cast=lambda slots: apply_slots_payload(slots, stage_change=True))
        performance.visible = stage.visible

        def draw_stage_actors():
            """编辑和播放共用舞台站位及显隐，单人始终居中。"""
            for index, model in enumerate(model_group):
                if model is None:
                    continue
                name = self.active_slots[index]["character_name"]
                opacity, x, y = stage.actors.get(name, (0.0, 0.0, 0.0))
                model.SetOffset(x, y)
                actor_compositor.draw(model, opacity)

        def show_preview_scene(command):
            """定位目标句的完整舞台；普通预览跳过句前阶段，专用入口演示过渡。"""
            nonlocal transition_preview
            context = command.get("scene_context") or {}
            messages = context.get("messages") or [command.get("turn", {})]
            index = context.get("index", 0)
            opening = context.get("opening_slots")
            action = command.get("action")
            transition_preview = False
            if action == "swap":
                target = stage.resolve(messages, index, opening_slots=opening)
                source = dict(target, slots=command["previous_slots"],
                              visible_characters=stage.slot_names(command["previous_slots"]))
                if stage.state != source:
                    stage.show(source)
                stage.begin(target, None, walk=True)
                transition_preview = stage.busy
                tell_qt_this_turn_finish_queue.put({
                    "type": "multi_char_transition", "session": performance.session,
                    "sequence": performance.sequence, "playing": transition_preview,
                })
            elif action == "transition":
                from live2d_support.multi_char_scene import resolve_bgm
                bgm = resolve_bgm(messages, index)
                if bgm:
                    tell_qt_this_turn_finish_queue.put({
                        "type": "multi_char_bgm", "session": playback.session, "revision": playback.revision,
                        "preview_session": performance.session, "config": bgm, "entry": False,
                    })
                stage.show(stage.resolve(messages, index - 1, opening_slots=opening))
                target = stage.resolve(messages, index, opening_slots=opening)
                stage.begin(target, messages[index].get("scene_before"), first=index == 0)
                transition_preview = stage.busy
                tell_qt_this_turn_finish_queue.put({
                    "type": "multi_char_transition", "session": performance.session,
                    "sequence": performance.sequence, "playing": transition_preview,
                })
            else:
                stage.show(stage.resolve(messages, index, opening_slots=opening))
                turn = command.get("turn") or messages[index]
                overlay.set_text(str(turn.get("character_name") or ""),
                                 str(turn.get("text") or ""), str(turn.get("translation") or ""))

        def reset_playback_round():
            """新正式起点或临时回放复位双人，不在普通句间清理姿态。"""
            self.performance_round += 1
            performance.reset_all()
            performance.managed.clear()
            self._clear_eye_reopen_state()

        def begin_sentence(turn):
            """在句前阶段结束后启动语音、字幕与句内时钟，空角色不借用口型。"""
            nonlocal lip_sync_model, this_turn_model, next_turn_earliest_start_at
            speaker = str(turn.get("character_name") or "")
            speaker_slot = next((index for index, value in enumerate(self.active_slots)
                                 if value["character_name"] == speaker), None)
            this_turn_model = model_group[speaker_slot] if speaker_slot is not None else None
            if not stage.visible(speaker):
                this_turn_model = None
            lip_sync_model = this_turn_model if not turn.get("muted") else None
            if not turn.get("muted"):
                self._start_turn_audio(str(turn.get("audio_path") or ""))
            else:
                pygame.mixer.music.stop()
            performance.begin(turn)
            if turn.get("performance_timeline") is not None:
                self._clear_eye_reopen_state()
            elif this_turn_model is not None:
                if speaker in performance.managed:
                    performance.reset(speaker)
                    performance.managed.discard(speaker)
                self._try_start_emotion_motion(
                    model=this_turn_model, emotion=str(turn.get("emotion") or "normal"),
                    performance=turn.get("performance"), context=self.performance_round,
                    position=timeline_direction(speaker),
                )
            next_turn_earliest_start_at = time.time() + performance.span.duration_ms / 1000
            tell_qt_this_turn_finish_queue.put({
                "type": "multi_char_playback_turn", "session": playback.session,
                "revision": playback.revision, "index": playback.current_index,
                "single": playback.single, "turn": turn,
            })
            overlay.set_text(speaker, str(turn.get("text") or ""), str(turn.get("translation") or ""))
            self.playlist_pointer = playback.pending_index

        expression_preview = ExpressionPreviewSession()
        from live2d_support.multi_char_playback import MultiCharPlayback

        def playback_occupied():
            return performance.preview or layout_editing or bool(expression_preview.session_id)

        playback = MultiCharPlayback(
            stage, performance, pygame.mixer.music, begin_sentence, reset_playback_round,
            tell_qt_this_turn_finish_queue.put, playback_occupied,
            show_hint=lambda: overlay.set_text("", PLAYBACK_HELP_TEXT),
        )
        from pygame._sdl2.video import Window
        stage_window = Window.from_display_module()
        window_mode = StageWindowMode(stage_window, pygame.display.get_wm_info().get("window"))
        held_window_keys = set()
        stage_geometry = None
        refresh_model_notice()

        while self.run:
            # 先消化同一控制队列，避免点击抢在换剧本或编辑预约前执行。
            try:
                x = change_char_queue.get_nowait()
            except Empty:
                x = None
            if x is not None:
                if x == "EXIT":
                    if layout_editing:
                        exit_layout_edit_mode()
                    self.run = False
                    tell_qt_this_turn_finish_queue.put('EXIT')
                    continue

                if not isinstance(x, dict):
                    logger.warning("忽略不支持的 change_char_queue 消息：%s", x)
                    continue

                message_type = x.get("type")

                # preserve_playback=True 的语义是“切换模型但保留当前播放列表”，False 则是“切换模型并停止当前播放列表（如果有）”
                # 目前在切换不同角色的模型时停止播放列表，在切换同角色的不同模型时保留播放列表
                should_stop_current_playlist = (
                    message_type == "set_active_slots"
                    and not bool(x.get("preserve_playback", False))
                )
                if layout_editing and message_type == "set_active_slots":
                    exit_layout_edit_mode()
                if should_stop_current_playlist:
                    playback.stop()

                try:
                    # 统一按 type 分发，避免旧字符串协议带来的解析歧义
                    if message_type == "multi_char_playback":
                        if (layout_editing and x.get("action") in ("single", "auto_from", "reserve_editor", "block")
                                and playback.matches(x.get("session"), x.get("revision"))):
                            exit_layout_edit_mode()
                        if x.get("action") == "load" and playback.accepts_load(x):
                            if layout_editing:
                                exit_layout_edit_mode()
                            if performance.preview:
                                performance.command({"action": "exit", "session": performance.session})
                                stage.exit_editor()
                                transition_preview = False
                            expression_preview.close()
                            # 装载和模型目标按同一消息原子处理，旧版本不会换模型。
                            slots_payload = x.get("slots_payload")
                            if isinstance(slots_payload, dict):
                                playback.stop()
                                performance.resources.clear()
                                apply_slots_payload(slots_payload)
                            if isinstance(x.get("cast_opening"), dict):
                                stage.opening_slots = x["cast_opening"]
                            if not x.get("preserve_scene", False) and playback.revision >= 0:
                                overlay.set_text("", "")
                        playback.command(x)
                    elif message_type == "multi_char_preview":
                        action = x.get("action")
                        if (x.get("script_session") is not None and not playback.matches(
                                x.get("script_session"), x.get("script_revision"))):
                            continue
                        valid_session = performance.preview and x.get("session") == performance.session
                        # 切句会重新 enter。必须在恢复快照、换人或重绑模型之前保存旧槽位。
                        if layout_editing and (action == "enter" or (valid_session and action in (
                                "play", "seek", "resume", "resource", "scene", "transition", "swap", "stop", "exit"))):
                            exit_layout_edit_mode()
                        if action == "enter":
                            # 编排器原位切句会重建预览 session，既有预约继续覆盖整个会话。
                            if (playback.active or playback.auto or playback.blocks or layout_editing
                                    or (expression_preview.session_id and not performance.preview)):
                                tell_qt_this_turn_finish_queue.put({
                                    "type": "multi_char_preview", "session": x.get("session"),
                                    "error": "请等待当前播放结束", "playing": False,
                                })
                                continue
                            if not performance.preview:
                                # 编排器只能记录并接管普通窗口，切句时不重复恢复。
                                window_mode.leave()
                                stage_geometry = (stage_window.position, stage_window.size)
                                editor_dialogue = overlay.content
                            playback.cancel_hint()
                            stage.enter_editor()
                        elif valid_session and action == "window_geometry":
                            px, py, width, height = x["geometry"]
                            stage_window.position = (px, py)
                            stage_window.size = (width, height)
                        elif valid_session and action == "window_minimize":
                            if x.get("minimized"):
                                stage_window.minimize()
                            else:
                                stage_window.restore()
                        elif valid_session and action == "exit":
                            expression_preview.close()
                            if sys.platform != "win32" and stage_geometry:
                                stage_window.position, stage_window.size = stage_geometry
                        if valid_session and action in ("play", "seek", "resource"):
                            show_preview_scene(x)
                        performance.command(x)
                        if action == "enter" or valid_session:
                            if action in ("enter", "scene", "transition", "swap"):
                                show_preview_scene(x)
                            elif action == "stop":
                                transition_preview = False
                                if "scene_context" in x:
                                    show_preview_scene(x)
                                else:
                                    stage.show(stage.state)
                            elif action == "exit":
                                transition_preview = False
                                stage.exit_editor()
                                if editor_dialogue is not None:
                                    overlay.set_text(*editor_dialogue)
                                    editor_dialogue = None
                        if action == "enter":
                            self._clear_eye_reopen_state()
                            lip_sync_model = None
                            tell_qt_this_turn_finish_queue.put({
                                "type": "multi_char_window", "session": x.get("session"),
                                "handle": pygame.display.get_wm_info().get("window"),
                                "geometry": list(stage_window.position) + list(stage_window.size),
                            })
                    elif message_type == "expression_editor":
                        if layout_editing and x.get("action") == "begin":
                            exit_layout_edit_mode()
                        if x.get("action") == "begin" and not performance.preview and not playback.idle:
                            tell_qt_this_turn_finish_queue.put({
                                "type": "expression_editor", "session_id": x.get("session_id"),
                                "sequence": x.get("sequence"), "action": "begin", "ok": False,
                                "message": "请等待当前播放结束",
                            })
                            continue
                        character_name = x.get("character")
                        model = performance.bindings().get(character_name)
                        tell_qt_this_turn_finish_queue.put(expression_preview.execute(model, x))
                        if expression_preview.session_id:
                            playback.cancel_hint()
                    elif message_type == "set_script_role_model":
                        if playback.matches(x["session"], x["revision"]):
                            if layout_editing:
                                exit_layout_edit_mode()
                            performance.resources.clear()
                            stage.update_extra_model(playback.messages, x["role"], x["model_json_path"])
                    elif message_type == "set_active_slots":
                        expression_preview.close()
                        performance.resources.clear()
                        if performance.preview:
                            performance.command({"action": "stop", "session": performance.session})
                        stage.cancel()
                        if not refresh_script_models(x):
                            apply_slots_payload(x)
                    elif message_type == "mask_action":
                        from live2d_support.mask_actions import mask_actions
                        action = x.get("action")
                        for slot, slot_data in enumerate(self.active_slots):
                            if slot_data.get("character_folder_name") != "sakiko" or not slot_data.get("sakiko_state", True):
                                continue
                            model = model_group[slot]
                            if model is not None:
                                file = mask_actions(model.model_json_path).get(action)
                                if file:
                                    model.StartMotionFile(str(Path(model.model_json_path).resolve().parent / file), 3,
                                                          on_finish=self.onFinishCallback_motion, auto_expression=False)
                    elif message_type == "set_subtitle_mode":
                        overlay.set_subtitle_mode(x.get("mode"))
                    elif message_type == "switch_l2d_fps":
                        fps = int(x.get("fps"))
                        if fps in (30, 60, 120):
                            target_fps = fps
                            mouth_update_interval = mouth_frame_interval(fps)
                            is_update_mouth_sync = 0
                            logger.info("已切换小剧场 Live2D 渲染帧率为 %d fps", target_fps)
                        else:
                            logger.warning("忽略不支持的小剧场 Live2D 帧率：%s", fps)
                    elif message_type == "toggle_stage_fullscreen":
                        if not (performance.preview or layout_dragging):
                            window_mode.toggle(focus=True)
                    elif message_type == "toggle_l2d_layout_edit":
                        if layout_editing:
                            exit_layout_edit_mode()
                        else:
                            enter_layout_edit_mode(slot_from_mouse_x())
                    else:
                        logger.warning("忽略未知消息类型：%s", message_type)
                except Exception:
                    logger.exception("处理 change_char_queue 消息失败")
                    if message_type == "multi_char_preview":
                        tell_qt_this_turn_finish_queue.put({
                            "type": "multi_char_preview", "session": x.get("session"),
                            "error": "预览命令执行失败，请检查模型或音频。", "playing": False,
                        })
                    elif message_type == "multi_char_playback":
                        error = "播放操作失败，请检查模型或音频。"
                        if x.get("action") == "load":
                            playback.fail_load(x, error)
                        else:
                            playback.report(action=x.get("action"), request_id=x.get("request_id"),
                                            accepted=False, error=error)
                playback.report()
                if playback_idle_value is not None:
                    playback_idle_value.value = is_dialogue_idle()
                continue

            for event in pygame.event.get():  # 退出程序逻辑
                if event.type == pygame.QUIT:
                    if layout_editing:
                        exit_layout_edit_mode()
                    self.run = False
                    break
                elif event.type == getattr(pygame, "WINDOWFOCUSLOST", -1):
                    space_held = False
                    held_window_keys.clear()
                    layout_dragging = False
                    layout_last_mouse_pos = None
                elif event.type == pygame.KEYUP and event.key in (pygame.K_F11, pygame.K_ESCAPE):
                    held_window_keys.discard(event.key)
                elif event.type == pygame.KEYDOWN and event.key in (pygame.K_F11, pygame.K_ESCAPE):
                    if event.key in held_window_keys or getattr(event, "repeat", False):
                        continue
                    held_window_keys.add(event.key)
                    if event.key == pygame.K_ESCAPE and layout_editing:
                        exit_layout_edit_mode()
                    elif not (performance.preview or layout_dragging):
                        try:
                            if event.key == pygame.K_F11:
                                window_mode.toggle()
                            else:
                                window_mode.leave()
                        except Exception:
                            logger.exception("小剧场全屏切换失败")
                elif event.type == pygame.KEYUP and event.key == pygame.K_SPACE:
                    space_held = False
                elif event.type == pygame.KEYDOWN and event.key == pygame.K_SPACE:
                    was_held = space_held
                    space_held = True
                    if not was_held and not getattr(event, "repeat", False) and pygame.key.get_focused():
                        if performance.preview:
                            tell_qt_this_turn_finish_queue.put({
                                "type": "multi_char_preview", "session": performance.session,
                                "action": "toggle_play",
                            })
                        else:
                            playback.toggle_auto()
                elif event.type == pygame.KEYDOWN and layout_editing:
                    if event.key == pygame.K_q:
                        exit_layout_edit_mode()
                    elif event.key == pygame.K_r:
                        reset_selected_layout()
                elif event.type == pygame.MOUSEBUTTONDOWN:
                    if not on_stage(event.pos):
                        continue
                    if event.button == 3:
                        if layout_editing:
                            exit_layout_edit_mode()
                        else:
                            enter_layout_edit_mode(slot_from_mouse_x(event.pos[0]))
                    elif layout_editing and event.button == 1:
                        clicked_slot = slot_from_mouse_x(event.pos[0])
                        if clicked_slot < 0:
                            continue
                        if model_group[clicked_slot] is None:
                            show_hidden_slot_overlay(clicked_slot)
                            continue
                        layout_selected_slot = clicked_slot
                        layout_dragging = True
                        layout_last_mouse_pos = event.pos
                        show_layout_edit_overlay()
                    elif layout_editing and event.button in (4, 5):
                        model_layouts[layout_selected_slot] = model_layouts[layout_selected_slot].zoomed(
                            1 if event.button == 4 else -1
                        )
                        apply_slot_layout(layout_selected_slot)
                        layout_dirty_slots.add(layout_selected_slot)
                        show_layout_edit_overlay()
                    elif event.button == 1 and pygame.key.get_focused():
                        playback.click()
                elif event.type == pygame.MOUSEBUTTONUP and layout_editing and event.button == 1:
                    layout_dragging = False
                    layout_last_mouse_pos = None
                elif event.type == pygame.MOUSEMOTION and layout_editing and layout_dragging:
                    current_pos = event.pos if on_stage(event.pos) else None
                    if current_pos is not None and layout_last_mouse_pos is not None:
                        last_x, last_y = layout_last_mouse_pos
                        current_x, current_y = event.pos
                        _, _, viewport_width, viewport_height = stage_viewport()
                        dx = current_x - last_x
                        if len(stage.state["visible_characters"]) == 1:
                            dx = 0
                        elif layout_selected_slot == 1:
                            dx = -dx
                        model_layouts[layout_selected_slot] = model_layouts[layout_selected_slot].moved_by_pixels(
                            dx,
                            current_y - last_y,
                            viewport_width,
                            viewport_height,
                        )
                        apply_slot_layout(layout_selected_slot)
                        layout_dirty_slots.add(layout_selected_slot)
                        show_layout_edit_overlay()
                    layout_last_mouse_pos = current_pos
                elif event.type == pygame.MOUSEWHEEL and layout_editing and on_stage(pygame.mouse.get_pos()):
                    model_layouts[layout_selected_slot] = model_layouts[layout_selected_slot].zoomed(int(event.y))
                    apply_slot_layout(layout_selected_slot)
                    layout_dirty_slots.add(layout_selected_slot)
                    show_layout_edit_overlay()
                else:
                    pass

            stage.tick()
            performance.tick()
            if transition_preview and not stage.busy:
                transition_preview = False
                tell_qt_this_turn_finish_queue.put({
                    "type": "multi_char_transition", "session": performance.session,
                    "sequence": performance.sequence, "playing": False,
                })

            # 旧播放队列只保留停止兼容；旧快照不得自动排队抢占正式播放。
            if not performance.preview and not to_live2d_module_queue.empty():
                data = to_live2d_module_queue.get()
                if data == "STOP":
                    playback.stop()
                else:
                    logger.warning("忽略旧播放队列消息，请使用 multi_char_playback 协议")
            playback.tick()
            self.playlist = playback.messages
            self.playlist_pointer = playback.pending_index
            audio_is_playing = pygame.mixer.music.get_busy()

            if (not performance.preview and not performance.playing
                    and self.playlist and self.playlist_pointer >= len(self.playlist)
                    and not audio_is_playing
                    and time.time() > max(idle_recover_timer, next_turn_earliest_start_at) + 2.5):
                # 编排角色保持尾帧；后续非空编排或显式预览复位再接管。
                for slot_index, idle_model in enumerate(model_group):
                    if (idle_model is not None and not performance.is_managed_model(idle_model)
                            and idle_model.performance_state is not None):
                        idle_model.reset_performance()
                        idle_model.StartRandomMotion(
                            "idle_motion", 3,
                            position=self._motion_position_for_slot(slot_index, self._active_model_versions(), active_motion_facing_mode),
                        )

            if (
                self.motion_is_over
                and self.last_motion_model is not None
                and not self.last_motion_model.performance_expression_active
                and not self.force_eyes_open
                and time.time() - self.motion_finished_at > 0.5
            ):
                self.force_eyes_open = True

            clear_stage()

            for model in model_group:
                if model is not None:
                    frozen = performance.preview and performance.paused
                    frozen = frozen or (expression_preview.static and expression_preview.model is model)
                    if frozen:
                        model._last_update_time = time.perf_counter()
                    else:
                        model.Update()
                    # 先闭合无声角色的嘴，后续仅由说话者的音量覆盖。编辑器预览保留原参数。
                    if getattr(model, "version", None) == "v3" and model is not expression_preview.model:
                        model.set_parameter_value("mouth_open_y", 0.0)
            expression_preview.after_update()
            if self.force_eyes_open and self.last_motion_model is not None:
                self._force_model_eyes_open(self.last_motion_model)
                self._clear_eye_reopen_state()
            # 编辑工作区改变窗口尺寸时，整个舞台等比缩放并留边，不拉伸角色。
            glViewport(*stage_viewport())
            # 渲染背景图片
            # 强制恢复OpenGL状态，确保背景和UI的渲染不受Live2D的影响
            # 因为多模型下，不知道为什么，live2d-py 库渲染模型时会修改 OpenGL 上下文，抢走了纹理的绑定。
            backgrounds.draw()
            mouth_restore = None
            mouth_model = None
            preview_mouth = performance.mouth()
            if preview_mouth is not None:
                mouth_model, rms = preview_mouth
            elif not performance.preview and audio_is_playing and self.wavHandler.Update() and lip_sync_model is not None:
                mouth_model, rms = lip_sync_model, self.wavHandler.GetRms()
                idle_recover_timer = time.time()
            if mouth_model is not None:
                source = (id(mouth_model), performance.started, performance.preview)
                if source != mouth_source:  # 换句、定位或恢复预览后立即取新嘴型。
                    mouth_source = source
                    is_update_mouth_sync = 0
                if is_update_mouth_sync % mouth_update_interval == 0:
                    mouth_keep_open_value = rms * self.lipSyncN
                is_update_mouth_sync += 1
                mouth_restore = (mouth_model, mouth_model.get_parameter_value("mouth_open_y", 0.0))
                mouth_model.set_parameter_value("mouth_open_y", mouth_keep_open_value)
            else:
                mouth_source = None
                is_update_mouth_sync = 0
                mouth_keep_open_value = 0.0

            draw_stage_actors()

            if mouth_restore is not None:
                mouth_restore[0].set_parameter_value("mouth_open_y", mouth_restore[1])
            if layout_editing:
                show_layout_edit_overlay()
                if len(stage.state["visible_characters"]) == 2:
                    self._draw_layout_edit_selection_mask(layout_selected_slot)
            overlay.update()
            if not (stage.timing and stage.timing.capsule_hold_ms):
                model_notice_overlay.draw()
                overlay.draw(stage_viewport()[2:])
            if stage.black > 0:
                draw_quad(alpha=stage.black)
            if stage.capsule is not None:
                capsule_overlay.draw(*stage.capsule, stage_viewport()[2:])
            glUseProgram(0)
            # 4、pygame刷新
            pygame.display.flip()
            if playback_idle_value is not None:
                playback_idle_value.value = is_dialogue_idle()
            frame_clock.tick(target_fps)

        try:
            if layout_editing:
                exit_layout_edit_mode()
            else:
                save_dirty_layouts()
        except Exception:
            logger.exception("退出小剧场 Live2D 布局编辑模式失败")
        try:
            pygame.mixer.music.stop()
        except Exception:
            pass
        try:
            self._dispose_model_group(model_group)
        except Exception:
            pass
        try:
            overlay.dispose()
            model_notice_overlay.dispose()
        except Exception:
            pass
        try:
            actor_compositor.dispose()
            capsule_overlay.dispose()
            backgrounds.dispose()
        except Exception:
            pass
        session.close()
        # 结束pygame
        try:
            pygame.mixer.quit()
        except Exception:
            pass
        pygame.quit()
        tell_qt_this_turn_finish_queue.put("EXIT")


def run_live2d_process(change_char_queue, to_live2d_module_queue, tell_qt_this_turn_finish_queue, logging_queue, playback_idle_value=None):
    """Live2D 子进程入口。

    注意：该函数必须在模块顶层定义，才能在 Windows/macOS 的 spawn 模式下被 pickle。
    """
    from log import setup_worker_logging

    setup_worker_logging(logging_queue)
    script_dir = os.path.dirname(os.path.abspath(__file__))
    if script_dir not in sys.path:
        sys.path.insert(0, script_dir)

    import character
    from multi_char_live2d_module import Live2DModule

    get_char_attr = character.GetCharacterAttributes()
    live2d_player = Live2DModule(get_char_attr.character_class_list)
    live2d_player.play_live2d(change_char_queue, to_live2d_module_queue, tell_qt_this_turn_finish_queue, playback_idle_value)


if __name__ == "__main__":
    import sys
    from queue import Queue
    script_dir = os.path.dirname(os.path.abspath(__file__))
    if script_dir not in sys.path:
        sys.path.insert(0, script_dir)
    import character

    motion_queue = Queue()
    change_char_queue = Queue()
    char_getter = character.GetCharacterAttributes()
    live2d_module = Live2DModule(char_getter.character_class_list)
    live2d_module.play_live2d(motion_queue, change_char_queue,motion_queue)
