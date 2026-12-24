"""主聊天末尾的临时任务指示器，与聊天正文和存档分离。"""
from __future__ import annotations

import math
from time import monotonic

from PyQt5.QtCore import QRectF, Qt, QTimer
from PyQt5.QtGui import QColor, QPainter, QPixmap
from PyQt5.QtWidgets import QWidget

from live2d_download.hosted.catalog import APP_ROOT, BANDS
from ui_constants import char_info_json, tool_name_chi_mapping


BAND_BY_MEMBER = {member: band for band, _, members in BANDS if band != "others" for member in members}


def logo_pose(seconds: float, working: bool) -> tuple[float, float]:
    """按时间计算起跳高度和转角。起落用抛物线，旋转在腾空中段加速、落地前减速。"""
    period, flight, height = (1.35, .94, 10.) if working else (2.35, 1.28, 7.)
    u = min(1., (seconds % period) / flight)
    return height * 4 * u * (1 - u), 180 * (1 - math.cos(math.pi * u))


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
    """在聊天末尾绘制状态文字，仅为乐队成员播放对应标志动画。"""

    def __init__(self, display):
        """绑定视口和文档尺寸，动画只重绘标志所在的小区域。"""
        super().__init__(display.viewport())
        self.display = display
        self.placeholder = ""
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.logo = QPixmap()
        self.timer = QTimer(self)
        self.timer.setInterval(33)
        self.timer.timeout.connect(lambda: self.update(0, 0, self.icon_width(), self.height()))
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
        if self.isVisible() and not self.logo.isNull():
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
        self.update()

    def logo_size(self) -> int:
        """用当前聊天字体的一枚汉字作基准，Qt 已将系统缩放计入逻辑尺寸。"""
        metrics = self.display.fontMetrics()
        return round(max(metrics.horizontalAdvance("思"), metrics.height() * .8) * 1.08)

    def icon_width(self) -> int:
        """给旋转中的对角线和文字间距留出空间，纯文字模式不缩进。"""
        return 0 if self.logo.isNull() else math.ceil(self.logo_size() * 1.55) + 2

    def row_height(self):
        """按字号预留文字高度，有图标时补足腾空和旋转空间。"""
        text_height = self.display.fontMetrics().height()
        return text_height + 10 if self.logo.isNull() else max(text_height, math.ceil(self.logo_size() * 1.84)) + 4

    def reposition(self, *_):
        """用末块的实际排版位置锚定状态行，滚出视口即暂停。"""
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
        """仅在控件实际可见时启动动画。"""
        super().showEvent(event)
        if not self.logo.isNull():
            self.timer.start()

    def hideEvent(self, event):
        """窗口隐藏或任务结束后停止定时器。"""
        self.timer.stop()
        super().hideEvent(event)

    def paintEvent(self, event):
        """保持文字静止，围绕标志中心旋转，等比绘制不同宽高的原始小图。"""
        p = QPainter(self)
        p.setFont(self.display.font())
        p.setPen(QColor(self.display._theme_palette.text_secondary))
        rect = self.rect().adjusted(self.icon_width(), 0, -3, 0)
        p.drawText(rect, Qt.AlignVCenter | Qt.AlignLeft,
                   p.fontMetrics().elidedText(self.accessibleName(), Qt.ElideRight, max(0, rect.width())))
        if self.logo.isNull():
            return
        p.setRenderHint(QPainter.SmoothPixmapTransform)
        jump, angle = logo_pose(monotonic() - self.origin, bool(self.tool))
        side = self.logo_size()
        p.translate(self.icon_width() / 2 - 1, self.height() / 2 + (5 - jump) * side / 24)
        p.rotate(angle)
        size = self.logo.size().scaled(side, side, Qt.KeepAspectRatio)
        w, h = size.width(), size.height()
        p.drawPixmap(QRectF(-w / 2, -h / 2, w, h), self.logo, QRectF(self.logo.rect()))
