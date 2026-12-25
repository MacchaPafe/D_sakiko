"""主聊天末尾的临时任务指示器，与聊天正文和存档分离。"""
from __future__ import annotations

import math
from time import monotonic

from PyQt5.QtCore import QPointF, QRectF, Qt, QTimer
from PyQt5.QtGui import QBrush, QColor, QLinearGradient, QPainter, QPen, QPixmap, QRadialGradient
from PyQt5.QtWidgets import QWidget

from live2d_download.hosted.catalog import APP_ROOT, BANDS
from ui_constants import char_info_json, tool_name_chi_mapping


BAND_BY_MEMBER = {member: band for band, _, members in BANDS if band != "others" for member in members}


def activity_motion(seconds: float, working: bool) -> dict[str, float | None]:
    """计算当前时刻的克制动效参数：思考态柔和呼吸，工具态叠加外圈细弧旋转与更明快的文字扫光。"""
    breath_period = 1.6 if working else 2.4
    breath = 0.5 - 0.5 * math.cos(2.0 * math.pi * (seconds % breath_period) / breath_period)
    scale = (0.98 + 0.03 * breath) if working else (0.96 + 0.07 * breath)
    opacity = (0.92 + 0.08 * breath) if working else (0.84 + 0.16 * breath)
    glow = (0.14 + 0.14 * breath) if working else (0.12 + 0.24 * breath)

    # 文字微光扫过：前段平滑从左向右掠过，后段短暂停顿形成呼吸感
    shimmer_period, sweep_duration = (1.5, 1.05) if working else (2.2, 1.45)
    phase = (seconds % shimmer_period) / sweep_duration
    if phase < 1.0:
        # 三次缓动让高光进入和离开更柔顺
        eased = phase * phase * (3.0 - 2.0 * phase)
        shimmer = -0.28 + 1.56 * eased
    else:
        shimmer = None

    ring_angle = (seconds * 220.0) % 360.0 if working else None
    return {
        "scale": scale,
        "opacity": opacity,
        "glow": glow,
        "shimmer": shimmer,
        "ring_angle": ring_angle,
    }


def _blend_color(source: QColor, target: QColor, ratio: float) -> QColor:
    """按比例在线性 RGB 空间混合两种颜色，用于生成适配主题的扫光高光色。"""
    ratio = max(0.0, min(1.0, ratio))
    inv = 1.0 - ratio
    return QColor(
        round(source.red() * inv + target.red() * ratio),
        round(source.green() * inv + target.green() * ratio),
        round(source.blue() * inv + target.blue() * ratio),
        round(source.alpha() * inv + target.alpha() * ratio),
    )


def tool_label(name: str) -> str:
    """只从工具名选择短文案，不把查询正文和文件路径带入聊天区。"""
    labels = {
        "get_current_datetime": "查询时间", "get_api_usage": "查询 API 额度",
        "get_system_hardware_status": "查看硬件状态", "set_reminder": "设置提醒",
        "fetch_all_live2d_models": "查询服装", "change_character_live2d": "换装",
        "web_search": "搜索网页", "start_lottery": "发起抽签",
        "grep_search_in_file": "检索文件", "list_directory": "浏览目录",
    }
    return labels.get(name, tool_name_chi_mapping.get(name, name or "工具调用"))


def group_title(rows: list[dict]) -> str:
    """折叠标题保留失败信息，不累加耗时。"""
    name = rows[0]["tool_name"]
    label = {"web_search": "网页查询", "get_weather": "天气查询",
             "read_url": "网页阅读", "start_lottery": "抽签"}.get(name, tool_label(name))
    total = str(len(rows)) + "次" + label
    errors = sum(row.get("ok") is False for row in rows)
    if errors == len(rows):
        return total + "均失败"
    return "已完成" + total + ("，不过有失败项" if errors else "")


class ChatActivity(QWidget):
    """在聊天末尾绘制带文字扫光的状态指示器，乐队成员额外展示柔和呼吸徽章与工具旋转环。"""

    def __init__(self, display):
        """绑定视口和文档尺寸，使用 60fps 定时器驱动微光扫过与徽章呼吸。"""
        super().__init__(display.viewport())
        self.display = display
        self.placeholder = ""
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.logo = QPixmap()
        self.timer = QTimer(self)
        self.timer.setInterval(16)
        self.timer.timeout.connect(self.update)
        self.name = self.tool = ""
        self.origin = monotonic()
        self.hide()
        display.verticalScrollBar().valueChanged.connect(self.reposition)
        display.document().documentLayout().documentSizeChanged.connect(self.reposition)

    def set_character(self, name: str, member_id: str | None = None):
        """优先采用实际角色目录，避免同名自定义角色误用乐队图标。"""
        if member_id is None:
            member_id = char_info_json.get(name, {}).get("romaji", "")
        band = BAND_BY_MEMBER.get(member_id)
        self.logo = QPixmap(str(APP_ROOT / "assets" / "band_logo" / f"{band}_small.png")) if band else QPixmap()
        self.timer.stop()
        self.origin = monotonic()
        self.set_state(name)
        if self.isVisible() and self.name:
            self.timer.start()

    def set_state(self, name="", tool=""):
        """切换思考、使用工具或空闲状态，保留用户上翻的位置。"""
        if (name, tool) != (self.name, self.tool):
            self.origin = monotonic()
        if name and not self.name:
            self.placeholder = self.display.placeholderText()
            self.display.setPlaceholderText("")
        elif self.name and not name:
            self.display.setPlaceholderText(self.placeholder)
        self.name, self.tool = name, tool
        if not name:
            self.logo = QPixmap()
            self.timer.stop()
        text = name + ("正在使用工具：" + tool_label(tool) if tool else "正在思考") if name else ""
        self.setAccessibleName(text)
        doc = self.display.document()
        frame = doc.rootFrame()
        fmt = frame.frameFormat()
        margin = doc.documentMargin() + (self.row_height() if name else 0)
        if fmt.bottomMargin() != margin:
            bar = self.display.verticalScrollBar()
            follow = bar.value() >= bar.maximum() - 1
            fmt.setBottomMargin(margin)
            frame.setFrameFormat(fmt)
            if follow:
                bar.setValue(bar.maximum())
        self.reposition()
        if self.isVisible() and self.name and not self.timer.isActive():
            self.timer.start()
        self.update()

    def logo_size(self) -> int:
        """用当前聊天字体的一枚汉字作基准，Qt 已将系统缩放计入逻辑尺寸。"""
        metrics = self.display.fontMetrics()
        return round(max(metrics.horizontalAdvance("思"), metrics.height() * 0.8) * 1.08)

    def icon_width(self) -> int:
        """给徽章外圈光晕/旋转环和文字留出舒适间距，纯文字模式不缩进。"""
        return 0 if self.logo.isNull() else math.ceil(self.logo_size() * 1.55) + 4

    def top_gap(self) -> int:
        """与上方最后一段聊天内容保持一个行间距的留白。"""
        return self.display.fontMetrics().lineSpacing()

    def row_height(self):
        """按字号预留顶部行间距与状态行高度，有图标时为呼吸光晕与工具旋转环留足上下边距。"""
        text_height = self.display.fontMetrics().height()
        content_height = text_height + 10 if self.logo.isNull() else max(text_height, math.ceil(self.logo_size() * 1.55)) + 6
        return self.top_gap() + content_height

    def reposition(self, *_):
        """用末块的实际排版位置锚定状态行，滚出视口即暂停动画。"""
        if not self.name:
            self.hide()
            return
        view = self.display
        doc = view.document()
        bottom = doc.documentLayout().blockBoundingRect(doc.lastBlock()).bottom()
        y = round(bottom) - view.verticalScrollBar().value()
        self.setGeometry(round(doc.documentMargin()), y, max(0, view.viewport().width() - 10), self.row_height())
        self.setVisible(self.geometry().intersects(view.viewport().rect()))

    def showEvent(self, event):
        """仅在控件实际可见且处于活动态时启动动画。"""
        super().showEvent(event)
        if self.name:
            self.timer.start()

    def hideEvent(self, event):
        """窗口隐藏或任务结束后停止定时器。"""
        self.timer.stop()
        super().hideEvent(event)

    def paintEvent(self, event):
        """绘制文字微光扫过，乐队成员额外在左侧绘制呼吸光晕徽章与工具态旋转细弧。"""
        if not self.name:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        palette = self.display._theme_palette
        motion = activity_motion(monotonic() - self.origin, bool(self.tool))
        accent = QColor(palette.accent)
        base_text = QColor(palette.text_secondary)
        surface = QColor(palette.surface)

        # 1. 绘制带柔和微光扫过（Shimmer）的状态文字（位于顶部行间距下方）
        content_top = self.top_gap()
        p.setFont(self.display.font())
        rect = self.rect().adjusted(self.icon_width(), content_top, -3, 0)
        text = p.fontMetrics().elidedText(self.accessibleName(), Qt.ElideRight, max(0, rect.width()))
        text_width = max(1, p.fontMetrics().horizontalAdvance(text))
        shimmer = motion["shimmer"]
        if shimmer is not None and text:
            # 浅色底向表面提亮出柔银高光，深色底向柔白提亮，保持克制通透
            is_light_surface = (surface.red() * 0.299 + surface.green() * 0.587 + surface.blue() * 0.114) >= 128
            highlight = _blend_color(base_text, surface if is_light_surface else QColor("#FFFFFF"), 0.62)
            band_half = max(26.0, text_width * 0.22)
            center_x = rect.left() + shimmer * text_width
            grad = QLinearGradient(center_x - band_half, 0.0, center_x + band_half, 0.0)
            grad.setColorAt(0.0, base_text)
            grad.setColorAt(0.5, highlight)
            grad.setColorAt(1.0, base_text)
            p.setPen(QPen(QBrush(grad), 0))
        else:
            p.setPen(base_text)
        p.drawText(rect, Qt.AlignVCenter | Qt.AlignLeft, text)

        if self.logo.isNull():
            return

        # 2. 绘制左侧乐队徽章：端正居中 + 主题色呼吸光晕 + 工具态外圈细弧旋转
        side = self.logo_size()
        cx = (self.icon_width() - 4) / 2.0
        cy = content_top + (self.height() - content_top) / 2.0
        center = QPointF(cx, cy)

        # 柔和主题色径向光晕
        glow_radius = side * 0.76
        radial = QRadialGradient(center, glow_radius)
        glow_color = QColor(accent)
        glow_color.setAlphaF(float(motion["glow"]))
        radial.setColorAt(0.0, glow_color)
        glow_mid = QColor(accent)
        glow_mid.setAlphaF(float(motion["glow"]) * 0.35)
        radial.setColorAt(0.55, glow_mid)
        glow_edge = QColor(accent)
        glow_edge.setAlphaF(0.0)
        radial.setColorAt(1.0, glow_edge)
        p.setPen(Qt.NoPen)
        p.setBrush(radial)
        p.drawEllipse(center, glow_radius, glow_radius)

        # 工具执行中：外圈细轨道 + 平滑旋转的主题色弧线
        ring_angle = motion["ring_angle"]
        if ring_angle is not None:
            ring_radius = side * 0.68
            ring_rect = QRectF(cx - ring_radius, cy - ring_radius, ring_radius * 2.0, ring_radius * 2.0)
            track_color = QColor(accent)
            track_color.setAlphaF(0.18)
            p.setBrush(Qt.NoBrush)
            p.setPen(QPen(track_color, 1.5, Qt.SolidLine, Qt.RoundCap))
            p.drawEllipse(ring_rect)
            arc_color = QColor(accent)
            arc_color.setAlphaF(0.88)
            p.setPen(QPen(arc_color, 1.6, Qt.SolidLine, Qt.RoundCap))
            # Qt 角度单位为 1/16 度，负值表示顺时针旋转
            p.drawArc(ring_rect, round(-ring_angle * 16), round(-105 * 16))

        # 端正绘制乐队徽章（微幅呼吸缩放 + 轻透明度呼吸，不旋转以保持小图边缘锐利）
        p.save()
        p.setRenderHint(QPainter.SmoothPixmapTransform)
        p.setOpacity(float(motion["opacity"]))
        scale = float(motion["scale"])
        p.translate(center)
        p.scale(scale, scale)
        size = self.logo.size().scaled(side, side, Qt.KeepAspectRatio)
        w, h = size.width(), size.height()
        p.drawPixmap(QRectF(-w / 2.0, -h / 2.0, w, h), self.logo, QRectF(self.logo.rect()))
        p.restore()
