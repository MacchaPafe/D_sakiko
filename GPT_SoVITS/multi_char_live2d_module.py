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


class TextOverlay:
    def __init__(self, window_size:tuple,char_names:list):
        self.win_w, self.win_h = window_size
        self.texture_id = glGenTextures(1)

        # === 1. 动态计算画布尺寸 (基于窗口大小) ===
        self.surface_w = int(self.win_w * 0.8)  # 宽度占窗口 90%
        self.surface_h = int(self.win_h * 0.15)  # 高度占窗口 35%

        self.rect_surface = pygame.Surface((self.surface_w, self.surface_h), pygame.SRCALPHA)

        # === 2. 动态计算字体大小 (基于画布高度) ===
        # 设定字号为画布高度的 14% (主文本) 和 12% (名字)
        # max(12, ...) 是为了防止窗口太小时字号变为 0 或太小看不清
        self.font_size_main = max(12, int(self.surface_h * 0.14))
        self.font_size_name = max(10, int(self.surface_h * 0.15))

        # macOS 下常见问题：找不到“微软雅黑”导致回退字体不含中文，显示成方块
        self.main_font = _load_cjk_font(self.font_size_main, bold=True)
        self.name_font = _load_cjk_font(self.font_size_name, bold=True)

        # === 3. 动态计算 UI 元素的尺寸参数 ===
        # 名字框高度：占画布高度的 22%
        self.ui_name_box_h = int(self.surface_h * 0.22)
        # 名字框圆角
        self.ui_name_radius = self.ui_name_box_h // 2

        # 主框圆角
        self.ui_main_radius = int(self.surface_h * 0.15)
        # 边框粗细：至少 2 像素
        self.ui_border_thick = max(3, int(self.surface_h * 0.015))

        # 文本边距
        self.ui_padding_x = int(self.surface_w * 0.02)

        # === 颜色定义 ===
        self.COLOR_WHITE_BG = (255, 255, 255, 220)
        self.COLOR_BLACK_BORDER = (0, 0, 0, 48)
        self.COLOR_PINK_BG = (255, 59, 113, 255)
        self.COLOR_TEXT_MAIN = (60, 60, 60)
        self.COLOR_TEXT_NAME = (255, 255, 255)

        # === OpenGL 坐标 ===
        bottom_y = -0.95
        # 动态计算上边界：根据 surface_h 在 win_h 中的占比推算
        # OpenGL 坐标系高度是 2.0 (-1 到 1)
        top_y = bottom_y + (self.surface_h / self.win_h) * 2 * 0.95

        self.quad_vertices = [
            -0.8, top_y, 0.0,
            0.8, top_y, 0.0,
            0.8, bottom_y, 0.0,
            -0.8, bottom_y, 0.0
        ]

        # === 【新增】打字机效果所需的状态变量 ===
        self.full_text = ""  # 完整的目标文本
        self.current_text = ""  # 当前屏幕上显示的文本
        self.char_pointer = 0.0  # 当前显示到的字符索引 (用浮点数以支持非整数速度)
        self.typing_speed = 2  # 打字速度：每帧显示的字符数
        self.current_char_name = ""  # 当前角色名 (用于重绘)
        self.is_typing = False  # 是否正在打字中
        self.subtitle_mode = "both"
        self.content = ("", "", None)  # 姓名、原文或系统提示、译文；None 标记系统提示。

        try:
            raw_star = pygame.image.load('./icons/star.png').convert_alpha()
            # 动态缩放：让星星的大小等于主字体的大小 (或者稍微大一点，比如 1.2倍)
            star_size = int(self.font_size_main * 1.0)
            self.star_img = pygame.transform.smoothscale(raw_star, (star_size, star_size))
        except Exception:
            logger.exception("星星图标加载失败")
            self.star_img = None  # 标记为 None，防止后面报错
        if len(char_names)==1:
            self.set_text(char_names[0], "...")
        else:
            self.set_text(f"{char_names[0]} & {char_names[1]}", "...")

    def set_text(self, char_name, text, translation=None):
        """设置打字目标；提供译文时按字幕偏好组合，否则作为系统提示显示。"""
        self.content = (char_name, text, translation)
        if translation is not None:
            if self.subtitle_mode == "original":
                text = text.strip()
            elif self.subtitle_mode == "translation":
                text = translation.strip() or text.strip()
            else:
                text = "\n".join(part.strip() for part in (text, translation) if part.strip())
        # 如果文本没变，就不重置（防止重复调用导致闪烁）
        if text == self.full_text and char_name == self.current_char_name:
            return

        self.current_char_name = char_name
        self.full_text = text
        self.char_pointer = 0.0  # 重置指针
        self.current_text = ""  # 清空当前显示
        self.is_typing = True  # 开始打字状态

        # 立即渲染第一帧（空的或者只有名字），避免黑屏
        self._render_texture()

    def set_subtitle_mode(self, mode):
        """切换显示偏好；当前台词完整重绘，系统提示不受影响。"""
        if mode not in ("original", "translation", "both") or mode == self.subtitle_mode:
            return
        self.subtitle_mode = mode
        if self.content[2] is not None:
            self.set_text(*self.content)
            self.current_text = self.full_text
            self.char_pointer = float(len(self.full_text))
            self.is_typing = False
            self._render_texture()

    def update(self):
        """
        【新增】需要在 Pygame 主循环中每帧调用
        负责计算当前应该显示多少个字
        """
        if not self.is_typing:
            return

        # 1. 增加指针
        if self.char_pointer < len(self.full_text):
            self.char_pointer += self.typing_speed

            # 2. 截取当前应该显示的文本
            # int() 向下取整，保证索引是整数
            display_count = int(self.char_pointer)

            # 防越界处理
            if display_count > len(self.full_text):
                display_count = len(self.full_text)

            new_slice = self.full_text[:display_count]

            # 3. 只有当显示的文字真的变多了，才重新生成纹理 (节省性能)
            if new_slice != self.current_text:
                self.current_text = new_slice
                self._render_texture()  # 调用绘图逻辑

            # 检查是否打完了
            if display_count >= len(self.full_text):
                self.is_typing = False
        else:
            self.is_typing = False

    def _render_texture(self):
        """重绘字幕纹理，无角色消息收起姓名区域而不保留空行。"""
        char_name = self.current_char_name
        text = self.current_text  # <--- 关键：画的是截取后的部分文本
        self.rect_surface.fill((0, 0, 0, 0))

        # === 使用 __init__ 里计算好的动态参数 ===

        # 1. 布局定位
        # 主框向下偏移，给名字框留出位置（正好等于名字框高度）
        main_box_offset_y = self.ui_name_box_h if char_name else self.ui_border_thick // 2

        main_rect = pygame.Rect(
            self.ui_border_thick // 2,
            main_box_offset_y,
            self.surface_w - self.ui_border_thick,
            self.surface_h - main_box_offset_y - self.ui_border_thick // 2
        )

        # 2. 绘制主对话框
        pygame.draw.rect(self.rect_surface, self.COLOR_WHITE_BG, main_rect, border_radius=self.ui_main_radius)
        pygame.draw.rect(self.rect_surface, self.COLOR_BLACK_BORDER, main_rect, width=self.ui_border_thick,
                         border_radius=self.ui_main_radius)

        # 3. 绘制名字框
        name_w, _ = self.name_font.size(char_name)
        # 名字框宽度 = 文字宽 + 左右各 0.8倍字号的 padding
        name_box_width = int(self.surface_w * 0.15)
        # 位置：紧贴主框上沿 (main_box_offset_y - self.ui_name_box_h = 0)
        # x坐标：左边距
        # name_rect_x = int(self.surface_w * 0.05)
        name_rect = pygame.Rect(0, 0, name_box_width, self.ui_name_box_h)
        if char_name:
            pygame.draw.rect(self.rect_surface, self.COLOR_PINK_BG, name_rect, border_radius=self.ui_name_radius)
            # 名字框的白描边
            pygame.draw.rect(self.rect_surface, (255, 255, 255, 255), name_rect,
                             width=max(2, self.ui_border_thick // 2), border_radius=self.ui_name_radius)

            name_txt_img = self.name_font.render(char_name, True, self.COLOR_TEXT_NAME)
            name_txt_offset_x = name_rect.center[0]-name_box_width/2+self.font_size_name*len(char_name)/2
            name_txt_rect = name_txt_img.get_rect(center=name_rect.center)
            self.rect_surface.blit(name_txt_img, name_txt_rect)

        # 4. 绘制文本
        # 文本起始Y：主框偏移 + 名字框高度的一半作为 Padding
        text_start_y = main_box_offset_y + int(self.ui_name_box_h * 0.75)

        max_text_width = self.surface_w - (self.ui_padding_x * 2)
        lines = self.wrap_text(text, self.main_font, max_text_width)

        y_offset = text_start_y
        # 动态行距：字号的 1.5 倍
        line_spacing = int(self.font_size_main * 1.5)

        for line in lines:
            txt_img = self.main_font.render(line, True, self.COLOR_TEXT_MAIN)
            self.rect_surface.blit(txt_img, (self.ui_padding_x, y_offset))
            y_offset += line_spacing

        if self.star_img is not None:
            star_x = name_rect.center[0] + name_box_width / 2 - 2 * self.ui_name_radius
            star_y=name_rect.center[1]-self.ui_name_box_h/4
            #self.rect_surface.blit(self.star_img, (star_x, star_y))

        # 5. 生成纹理 (保持不变)
        texture_data = pygame.image.tostring(self.rect_surface, "RGBA", True)
        width, height = self.rect_surface.get_size()
        glBindTexture(GL_TEXTURE_2D, self.texture_id)
        glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, GL_LINEAR)
        glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, GL_LINEAR)
        glTexImage2D(GL_TEXTURE_2D, 0, GL_RGBA, width, height, 0, GL_RGBA, GL_UNSIGNED_BYTE, texture_data)
        glBindTexture(GL_TEXTURE_2D, 0)


    def draw(self):
        # 【关键修改2】保存之前的状态 (存档)
        # 这会保存深度测试、混合模式、剔除模式等所有状态
        glPushAttrib(GL_ALL_ATTRIB_BITS)

        # 【关键修改3】强制设置 UI 绘制所需的状态
        glUseProgram(0)  # 必加：切回固定管线，禁用Live2D shader
        # glBindBuffer(GL_ARRAY_BUFFER, 0)  # 解绑顶点缓冲区 !!!关键!!!
        # glBindBuffer(GL_ELEMENT_ARRAY_BUFFER, 0)  # 解绑索引缓冲区 !!!关键!!!
        # glBindVertexArray(0)  # 解绑 VAO (如果有)
        # glDisable(GL_DEPTH_TEST)  # 必加：关闭深度测试，让文字直接画在屏幕最前面
        # glDisable(GL_CULL_FACE)  # 必加：关闭面剔除，防止画反了看不见
        # glDisable(GL_LIGHTING)  # 关闭光照（如果有的话）
        # glMatrixMode(GL_PROJECTION)  # 切换到投影矩阵
        # glLoadIdentity()  # 重置为单位矩阵 (默认视口 -1 到 1)
        # glMatrixMode(GL_MODELVIEW)  # 切换到模型视图矩阵
        # glLoadIdentity()  # 重置
        # for i in range(5):
        #     glDisableVertexAttribArray(i)

            # 确保只使用 0号纹理单元
        glActiveTexture(GL_TEXTURE0)
        #

        glEnable(GL_BLEND)  # 开启混合
        glBlendFunc(GL_SRC_ALPHA, GL_ONE_MINUS_SRC_ALPHA)

        glEnable(GL_TEXTURE_2D)
        glBindTexture(GL_TEXTURE_2D, self.texture_id)

        # 重置绘制颜色为纯白，防止之前 Live2D 的颜色残留影响贴图颜色
        glColor4f(1, 1, 1, 1)

        glBegin(GL_QUADS)
        # 纹理坐标 (0,0) 通常对应左下，(0,1) 对应左上
        # 如果 tostring(..., True) 翻转了，这里的映射应该是直观的
        glTexCoord2f(0, 1)
        glVertex3f(self.quad_vertices[0], self.quad_vertices[1], self.quad_vertices[2])  # 左上
        glTexCoord2f(1, 1)
        glVertex3f(self.quad_vertices[3], self.quad_vertices[4], self.quad_vertices[5])  # 右上
        glTexCoord2f(1, 0)
        glVertex3f(self.quad_vertices[6], self.quad_vertices[7], self.quad_vertices[8])  # 右下
        glTexCoord2f(0, 0)
        glVertex3f(self.quad_vertices[9], self.quad_vertices[10], self.quad_vertices[11])  # 左下
        glEnd()

        # 【关键修改4】恢复之前的状态 (读档)
        glPopAttrib()

    def wrap_text(self, text, font,max_width):
        # ... (保持原来的换行代码不变) ...
        words = list(text)
        lines = []
        current_line = []
        for word in words:
            if word=='\n':
                lines.append(''.join(current_line))
                current_line = []
                continue
            test_line = ''.join(current_line + [word])
            w, h = font.size(test_line)
            if w < max_width:
                current_line.append(word)
            else:
                lines.append(''.join(current_line))
                current_line = [word]
        lines.append(''.join(current_line))
        return lines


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
        capsule_overlay = CapsuleOverlay(_load_cjk_font)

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
                overlay.draw()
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
                overlay.draw()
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
