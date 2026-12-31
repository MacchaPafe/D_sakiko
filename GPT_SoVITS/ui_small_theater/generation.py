"""小剧场生成配置页。各模式持有独立草稿，仅在提交时组装生成请求。"""
from dataclasses import replace
from html import escape
from pathlib import Path
from typing import Optional

from PyQt5.QtCore import QPropertyAnimation, QSize, Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QColor, QIcon, QTextCursor
from PyQt5.QtWidgets import (
    QAbstractItemView, QButtonGroup, QCheckBox, QComboBox, QDialog, QFrame, QGridLayout,
    QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMenu, QMessageBox, QPlainTextEdit,
    QPushButton, QScrollArea, QSizePolicy, QStackedWidget, QTableWidget, QTableWidgetItem,
    QGraphicsOpacityEffect, QTextEdit, QToolButton, QVBoxLayout, QWidget,
)

from qfluentwidgets import FluentIcon

from chat.theater_script_store import ScriptEdit
from live2d_support.character_forms import SAKIKO_FORMS, explicit_model, theater_default_model
from live2d_support.performance_catalog import load_performance_catalog
from theater_generation.context import prepare_context
from theater_generation.directions import Directions
from theater_generation.types import (CreationDraft, CreateScriptRequest, ContinueScriptRequest,
                                      RewriteSegmentRequest, LENGTH_RANGES)
from ui_constants import char_info_json
from .multi_char_icons import color_dot_icon, set_generation_icon
from .multi_char_insert_dialog import FlowLayout, role_button
from .multi_char_menu import fit_menu_to_contents
from .multi_char_mode_bar import SceneModeBar
from .multi_char_style import editor_font, mode_bar_stylesheet


DIRECTION_STYLES = {
    # 图标、浅色底、文字、选中底色。新方向沿用通用蓝色。
    "daily": (FluentIcon.CAFE, "#E7F6EE", "#287259", "#348364"),
    "drama": (FluentIcon.HEART, "#FCEAF0", "#A34469", "#B74D75"),
    "band": (FluentIcon.MUSIC, "#E6EFFF", "#3865AE", "#4D77C3"),
    "comedy": ("smile", "#FFF1D9", "#955915", "#AE6413"),
    "free": (FluentIcon.PALETTE, "#F0EBFF", "#7251AC", "#8060BA"),
}


def generation_style(pixels):
    """让配置、生成进度和独立配音窗口共用同一套字号与配色。"""
    path = Path(__file__).parent / "styles" / "generation.qss"
    style = path.read_text(encoding="utf8")
    check_icon = Path(__file__).parents[1] / "icons" / "multi_char_check.svg"
    style = style.replace("@CHECK_ICON@", check_icon.as_posix())
    style = style.replace("@ARROW@", check_icon.with_name("multi_char_chevron_down.svg").as_posix())
    for key, value in {"FONT": pixels, "SMALL": round(pixels * .91),
                       "X": round(pixels * .75), "Y": round(pixels * .4),
                       "RADIUS": (pixels + 6) // 2}.items():
        style = style.replace(f"@{key}@", str(value))
    return style + mode_bar_stylesheet(pixels)


def button(text, name="", callback=None, *, icon=None, pixels=None):
    """创建不会在输入框回车时自动提交的表单按钮。"""
    widget = QPushButton(text)
    widget.setObjectName(name)
    widget.setAutoDefault(False)
    widget.setCursor(Qt.PointingHandCursor)
    if icon is not None:
        color = "#FFFFFF" if name == "primary" else "#507BC1"
        set_generation_icon(widget, icon, pixels, color)
    if callback:
        widget.clicked.connect(callback)
    return widget


def downloader_button(pixels):
    """剧本创作和素材库共用主程序的独立资源下载器入口。"""
    def open_downloader():
        from qtUI import MoreFunctionWindow
        MoreFunctionWindow.open_live2d_downloader()

    return button("打开资源下载器", "link", open_downloader, icon=FluentIcon.DOWNLOAD, pixels=pixels)


def label(text, name="heading"):
    """用纯文本展示标题和来自剧本的提示，避免误解释为 HTML。"""
    widget = QLabel()
    widget.setTextFormat(Qt.PlainText)
    widget.setText(text)
    widget.setObjectName(name)
    return widget


def segments(options, selected, *, pixels=None):
    """沿用编排器的滑动分段条，保留易于读取的业务值。"""
    group = QButtonGroup()
    bar = SceneModeBar(group)
    group.setParent(bar)
    bar.setObjectName("multiCharSubtitleModes")
    mode_icons = {"continue": FluentIcon.PENCIL_INK, "rewrite": FluentIcon.CUT, "create": FluentIcon.SYNC}
    for key, text in options:
        item = QToolButton()
        item.setObjectName("multiCharSubtitleMode")
        item.setText(text)
        if key in mode_icons:
            item.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
            set_generation_icon(item, mode_icons[key], pixels, "#6884AA", "#315EB1")
        item.setProperty("key", key)
        item.setCheckable(True)
        item.setCursor(Qt.PointingHandCursor)
        bar.layout().addWidget(item)
        group.addButton(item)
        item.setChecked(key == selected)
    return bar


def render_script(reader, lines, pixels):
    """两处只读预览共用角色色点，正文按纯文本转义并保留换行。"""
    paragraphs = []
    for name, text in lines:
        color = char_info_json.get(name, {}).get("theme_color", "#91A6C6")
        body = escape(text or "").replace("\n", "<br>")
        paragraphs.append(
            f'<p style="margin:0 0 {pixels // 2}px 0">'
            f'<span style="color:{color}">●</span> <b>{escape(name or "旁白")}</b>　{body}</p>'
        )
    reader.setHtml("".join(paragraphs))


class ScriptPreview(QTextEdit):
    """布局变化时让正在读末句的用户仍能看到末句，保留手动回看的位置。"""

    def resizeEvent(self, event):
        bar = self.verticalScrollBar()
        at_end = bar.value() == bar.maximum()
        super().resizeEvent(event)
        if at_end:
            bar.setValue(bar.maximum())


class IdeaCard(QLabel):
    """支持自动换行、鼠标和键盘选用的灵感卡。"""

    picked = pyqtSignal(str)

    def __init__(self, pixels):
        """让两列卡片平分宽度，并在文字增长时向下扩展。"""
        super().__init__()
        self.setProperty("idea", True)
        self.setWordWrap(True)
        self.setTextFormat(Qt.PlainText)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setCursor(Qt.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Minimum)
        self.check = QLabel(self)
        self.check.setObjectName("ideaCheck")
        self.check.setFixedSize(pixels, pixels)
        self.check.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.check.hide()

    def resizeEvent(self, event):
        """让对勾始终贴在右上角，避免选中时改变文本布局。"""
        super().resizeEvent(event)
        inset = max(2, self.check.width() // 5)
        self.check.move(self.width() - self.check.width() - inset, inset)

    def set_selected(self, selected):
        """仅在选中状态变化时更新边框与对勾。"""
        if bool(self.property("selected")) == selected:
            return
        self.setProperty("selected", selected)
        self.check.setVisible(selected)
        self.style().unpolish(self)
        self.style().polish(self)
        self.update()

    def mouseReleaseEvent(self, event):
        """释放鼠标时仍在卡片范围内才填入文字。"""
        if event.button() == Qt.LeftButton and self.rect().contains(event.pos()):
            self.picked.emit(self.text())

    def keyPressEvent(self, event):
        """允许键盘用户用回车或空格选择卡片。"""
        if event.key() in (Qt.Key_Return, Qt.Key_Enter, Qt.Key_Space):
            self.picked.emit(self.text())
        else:
            super().keyPressEvent(event)


def mentions_character(text, name):
    """按显示名和日文别名匹配，同一角色的多种写法只算一次。"""
    if not name:
        return False
    aliases = char_info_json.get(name, {}).get("jp_aliases", ())
    return name in text or any(alias in text for alias in aliases)


class IdeaEdit(QPlainTextEdit):
    """跟踪输入法预编辑状态，避免角色提醒打断选字。"""

    composition_finished = pyqtSignal()

    def __init__(self):
        """普通键盘输入无需等待输入法提交。"""
        super().__init__()
        self.composing = False

    def inputMethodEvent(self, event):
        """交给 Qt 处理候选词，在上屏或取消后恢复角色检查。"""
        was_composing = self.composing
        self.composing = bool(event.preeditString())
        super().inputMethodEvent(event)
        # 取消拼音时正文可能没有变化，仍需补做预编辑期间跳过的检查。
        if was_composing and not self.composing:
            self.composition_finished.emit()


class GenerationForm(QWidget):
    """从同一剧本快照构建一种模式的配置，切换页签时保留输入。"""

    def __init__(self, dialog, kind):
        """按模式组合参演名单、区间、创意与演出设置。"""
        super().__init__()
        self.setObjectName("sheet")
        self.dialog = dialog
        self.kind = kind
        self.roster = dialog.roster
        self.roles = self.roster.role_ids()
        self.direction = self.roster.meta.direction_id
        self.draft = dialog.draft
        if self.draft:
            if dialog.edit.creating:
                # 主程序的新档尚未落盘，前两位也允许撤换，不能自动塞入占位角色。
                self.roles = []
                self.direction = "free"
            for role in self.draft.characters:
                if role in self.roster.characters and role not in self.roles:
                    self.roles.append(role)
            if self.draft.direction_id in dialog.directions.by_id:
                self.direction = self.draft.direction_id
        if self.direction not in dialog.directions.by_id:
            self.direction = "free"
        self.px = dialog.px
        self.body = QVBoxLayout(self)
        self.body.setContentsMargins(self.px, 4, self.px, self.px)
        self.body.setSpacing(round(self.px * .8))
        self.body.setAlignment(Qt.AlignTop)
        self.cards = []
        self.styles = {}
        self.motion_preference = True
        self.role_buttons = {}
        if kind is RewriteSegmentRequest:
            self.build_range()
        self.build_cast()
        self.build_idea()
        self.build_options()
        if self.draft:
            self.idea.setPlainText(self.draft.idea)
        self.refresh_roles()

    def card(self):
        """在配置页增加一个内容高度自适应的白色分组。"""
        frame = QFrame()
        frame.setObjectName("card")
        layout = QVBoxLayout(frame)
        vertical = round(self.px * .75) if self.kind is CreateScriptRequest else self.px
        layout.setContentsMargins(self.px, vertical, self.px, vertical)
        layout.setSpacing(round(vertical * .68))
        self.body.addWidget(frame)
        return layout

    def guide(self, text):
        """新打开的页签也跟随本次弹窗的帮助开关，不改动表单草稿。"""
        note = label(text, "guide")
        note.setWordWrap(True)
        note.setVisible(self.dialog.help_toggle.isChecked())
        self.dialog.help_toggle.toggled.connect(note.setVisible)
        return note

    def heading(self, title, symbol, explanation=None):
        """组合分组标题与主题图标，图文间距随字号变化。"""
        line = QHBoxLayout()
        line.setSpacing(round(self.px * .42))
        icon = QLabel()
        size = round(self.px * 1.12)
        icon.setPixmap(symbol.icon(color="#678CC6").pixmap(size, size))
        line.addWidget(icon)
        line.addWidget(label(title))
        if explanation:
            line.addWidget(self.guide(explanation), 1)
        return line

    def actor_dot(self, name):
        """为台词和详细设定提供与角色胶囊一致的识别色。"""
        color = char_info_json.get(name, {}).get("theme_color", "#91A6C6")
        diameter = round(self.px * .56)
        icon = color_dot_icon(color, diameter)
        # 两种状态使用同一份位图，避免 Qt 给选中的角色染色或改变圆点大小。
        pixmap = icon.pixmap(self.px, self.px)
        result = QIcon(pixmap)
        result.addPixmap(pixmap, QIcon.Selected)
        return result

    def build_range(self):
        """按序号、说话人和台词摘要选择连续的改戏区间。"""
        box = self.card()
        self.body.setStretchFactor(box.parentWidget(), 1)
        top = self.heading("重写范围", FluentIcon.DOCUMENT, "拖选你要改的台词。")
        self.range_label = label("", "hint")
        top.addStretch()
        top.addWidget(self.range_label)
        box.addLayout(top)
        lines = self.roster.chat.message_list
        table = self.lines = QTableWidget(len(lines), 3)
        table.setSelectionBehavior(QAbstractItemView.SelectRows)
        table.setSelectionMode(QAbstractItemView.ContiguousSelection)
        table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        table.setShowGrid(False)
        table.setWordWrap(False)
        table.verticalHeader().hide()
        table.horizontalHeader().hide()
        table.verticalHeader().setDefaultSectionSize(round(self.px * 2.1))
        table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        table.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        table.setIconSize(QSize(self.px, self.px))
        table.setMinimumHeight(14 * self.px)
        for index, message in enumerate(lines):
            text = message.translation or message.text
            name = self.roster.label(message.speaker_id) if message.speaker_id else message.character_name
            values = (f"#{index + 1}", name or "旁白", " ".join(text.split()))
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setToolTip(text)
                if column == 0 or (column == 1 and not name):
                    item.setForeground(QColor("#788EAB"))
                elif column == 1:
                    item.setIcon(self.actor_dot(name))
                table.setItem(index, column, item)
        table.itemSelectionChanged.connect(self.update_range)
        self.update_range()
        box.addWidget(table, 1)

    def update_range(self):
        """同步展示实际选区，未选择时给出操作提示。"""
        ranges = self.lines.selectedRanges()
        if not ranges:
            self.range_label.setText("拖动或按住 Shift 连选台词")
            return
        span = ranges[0]
        self.range_label.setText(f"第 {span.topRow()+1} – {span.bottomRow()+1} 句，共 {span.rowCount()} 句")

    def build_cast(self):
        """标题和角色都只修改当前页的草稿，已有存档保留原来的基础双人。"""
        box = self.card()
        title_row = self.heading("剧本标题", FluentIcon.DOCUMENT)
        self.title_edit = QLineEdit()
        self.title_edit.setPlaceholderText("可选，留空时自动拟题" if self.dialog.edit.creating else "留空沿用原标题")
        if self.dialog.edit.creating:
            self.title_edit.setText(self.draft.title)
        else:
            self.title_edit.setText(self.roster.chat.name)
        title_row.addWidget(self.title_edit, 1)
        box.addLayout(title_row)
        cast_help = "前两位是开场角色。点「添加角色」扩充阵容"
        if self.dialog.edit.creating:
            cast_help = "至少选择两位角色，前两位为默认左右站位。点击角色可移除"
        elif self.kind is not CreateScriptRequest:
            cast_help = "沿用原剧本阵容。点「添加角色」可加人"
        actors = self.heading("参演角色", FluentIcon.PEOPLE, cast_help)
        actors.addStretch()
        box.addLayout(actors)
        gap = round(self.px * .42)
        self.cast_flow = FlowLayout(h_spacing=gap, v_spacing=gap)
        box.addLayout(self.cast_flow)
        if self.draft:
            self.form_row = QWidget()
            form_layout = QHBoxLayout(self.form_row)
            form_layout.setContentsMargins(0, 0, 0, 0)
            form_layout.addWidget(label("祥子形态"))
            selected = self.draft.sakiko_form
            if selected not in SAKIKO_FORMS:
                selected = self.roster.chat.get_character_form()
            self.sakiko = segments([("black", "黑祥"), ("white", "白祥")], selected)
            self.sakiko.group.buttonClicked.connect(self.refresh_roles)
            form_layout.addWidget(self.sakiko)
            form_layout.addStretch()
            box.addWidget(self.form_row)
        self.add_button = button("添加角色", "add", self.choose_role, icon=FluentIcon.ADD, pixels=self.px)
        self.cast_flow.addWidget(self.add_button)
        if self.kind is RewriteSegmentRequest:
            return
        box.addSpacing(self.px // 3)
        directions = self.heading("创作方向", FluentIcon.FLAG, "选一种故事风格，没想好的话可选「自由发挥」")
        directions.addStretch()
        box.addLayout(directions)
        flow = FlowLayout(h_spacing=gap, v_spacing=gap)
        box.addLayout(flow)
        self.directions = QButtonGroup(self)
        for key, spec in self.dialog.directions.by_id.items():
            item = button(spec["label"])
            item.setCheckable(True)
            item.setProperty("key", key)
            symbol, background, ink, active = DIRECTION_STYLES.get(
                key, (FluentIcon.BRUSH, "#EDF3FE", "#506D98", "#547FCA"))
            set_generation_icon(item, symbol, self.px, ink, "#FFFFFF")
            item.setStyleSheet(
                f"QPushButton {{ background: {background}; color: {ink}; border-color: {background}; }}"
                f"QPushButton:hover {{ border-color: {active}; }}"
                f"QPushButton:checked {{ background: {active}; color: white; border-color: {active}; }}"
            )
            self.directions.addButton(item)
            flow.addWidget(item)
            item.setChecked(key == self.direction)
        self.directions.buttonClicked.connect(self.change_direction)

    def change_direction(self, item):
        """更换卡池时保留已编辑的灵感。"""
        self.direction = item.property("key")
        self.shuffle()

    def choose_role(self):
        """仅列出已安装且尚未加入草稿的角色。"""
        menu = QMenu(self)
        for role in self.roster.characters:
            if role not in self.roles:
                name = self.roster.label(role)
                color = char_info_json.get(name, {}).get("theme_color", "#7799CC")
                menu.addAction(color_dot_icon(color), name).setData(role)
        fit_menu_to_contents(menu)
        action = menu.exec_(self.add_button.mapToGlobal(self.add_button.rect().bottomLeft()))
        if action:
            self.add_role(action.data())
        menu.deleteLater()

    def add_role(self, role):
        """增补角色并刷新群像卡池、资源与提示。"""
        if role not in self.roles and role in self.roster.characters:
            self.roles.append(role)
            self.refresh_roles()

    def removable(self, role):
        """新档可自由调整，完全重写保留基础双人，续写和局部重写保留全体原演员。"""
        if self.dialog.edit.creating:
            return True
        fixed = self.roster.opening if self.kind is CreateScriptRequest else self.roster.role_ids()
        return role not in fixed

    def remove_role(self, role):
        """续写和片段改写仅允许撤回本次新增的角色。"""
        if role in self.roles and self.removable(role):
            self.roles.remove(role)
            self.refresh_roles()

    def refresh_roles(self):
        """重建角色胶囊，保留每位演员独立的风格草稿。"""
        while self.cast_flow.count() > 1:
            widget = self.cast_flow.takeAt(0).widget()
            widget.hide()
            widget.deleteLater()
        self.role_buttons.clear()
        for index, role in enumerate(self.roles):
            pill = role_button(self.roster, role, active=True)
            pill.setAutoDefault(False)
            if self.removable(role):
                pill.setText(pill.text() + "  ×")
                pill.setToolTip("从本次生成中移除")
                pill.clicked.connect(lambda checked=False, key=role: self.remove_role(key))
            else:
                pill.setFocusPolicy(Qt.NoFocus)
                pill.setCursor(Qt.ArrowCursor)
            self.cast_flow.insertWidget(index, pill)
            self.role_buttons[role] = pill
            pill.show()
        self.add_button.setVisible(bool(self.roster.characters.keys() - set(self.roles)))
        self.cast_flow.invalidate()
        if self.kind is CreateScriptRequest:
            self.refresh_styles()
            self.shuffle()
        selected_form = None
        if self.draft:
            self.form_row.setVisible(self.can_choose_form())
            if self.can_choose_form():
                selected_form = self.sakiko.group.checkedButton().property("key")
        supported = []
        for key in self.roles:
            if self.dialog.supports_motion(key, selected_form if key == "sakiko" else None):
                supported.append(self.roster.label(key))
        self.motion.setEnabled(bool(supported))
        self.motion.setChecked(bool(supported) and self.motion_preference)
        names = "、".join(supported) or "暂无"
        tip = f"仅适配 Live2D V3 模型。当前可适配以下角色：{names}。\n其余角色将仍沿用旧版的动作组机制进行动作编排。"
        self.help.setToolTip(tip)
        self.motion.setToolTip(tip)
        self.refresh_mentions()
        self.refresh_hint()

    def build_idea(self):
        """不同模式共享本地提及检查，全新创作额外展示灵感卡。"""
        box = self.card()
        titles = {
            CreateScriptRequest: ("一句话灵感", FluentIcon.BRIGHTNESS, "点卡片填入预设灵感，也可以自己写一句，或者留空"),
            ContinueScriptRequest: ("续写方向", FluentIcon.EDIT, "留空时，AI 会接着结尾写"),
            RewriteSegmentRequest: ("改戏方向", FluentIcon.EDIT, "描述希望选中片段发生的变化，比如调整语气或篇幅"),
        }
        top = self.heading(*titles[self.kind])
        top.addStretch()
        if self.kind is not ContinueScriptRequest:
            box.addLayout(top)
        self.idea = IdeaEdit()
        self.idea.setMinimumHeight(self.px * 5)
        if self.kind is not ContinueScriptRequest:
            self.idea.setMaximumHeight(self.px * 5)
        if self.kind is CreateScriptRequest:
            top.addWidget(button("换一批", "link", self.shuffle, icon=FluentIcon.SYNC, pixels=self.px))
            panel = QWidget()
            grid = QGridLayout(panel)
            grid.setContentsMargins(0, 0, 0, 0)
            box.addWidget(panel)
            # 整批卡片共用动画，输入框和正在输入的文本不参与淡入。
            opacity = QGraphicsOpacityEffect(panel)
            opacity.setOpacity(1.0)
            panel.setGraphicsEffect(opacity)
            self.fade = QPropertyAnimation(opacity, b"opacity", panel)
            self.fade.setDuration(150)
            self.fade.setStartValue(0.0)
            self.fade.setEndValue(1.0)
            for i in range(4):
                tile = IdeaCard(self.px)
                tile.picked.connect(self.pick_idea)
                grid.addWidget(tile, i // 2, i % 2)
                self.cards.append(tile)
            self.idea.setPlainText(self.roster.meta.situation or self.roster.chat.start_message or "")
            self.idea.textChanged.connect(self.sync_cards)
            self.idea.setPlaceholderText("例如，排练室里多了一封没有署名的挑战书。")
        elif self.kind is ContinueScriptRequest:
            self.idea.setPlaceholderText("例如，第二天排练时，大家都默契地避开了昨天的话题。")
            self.build_continuation(box, top)
        else:
            self.idea.setPlaceholderText("例如，让这段争吵更克制，缩短到三句。")
        if self.kind is not ContinueScriptRequest:
            box.addWidget(self.idea, 1)
        self.mentions = QVBoxLayout()
        self.mention_matches = []
        box.addLayout(self.mentions)
        self.scan = QTimer(self)
        self.scan.setSingleShot(True)
        self.scan.setInterval(180)
        self.scan.timeout.connect(self.refresh_mentions)
        self.idea.textChanged.connect(self.scan.start)
        self.idea.composition_finished.connect(self.scan.start)

    def build_continuation(self, box, top):
        """在原卡片内平分输入区与只读剧本，两栏各自滚动。"""
        grid = QGridLayout()
        grid.setHorizontalSpacing(self.px)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)
        grid.addLayout(top, 0, 0)
        grid.addWidget(self.idea, 1, 0)
        messages = self.roster.chat.message_list
        heading = self.heading("原剧本", FluentIcon.DOCUMENT)
        heading.addStretch()
        heading.addWidget(label(f"共 {len(messages)} 句", "hint"))
        grid.addLayout(heading, 0, 1)
        self.script = ScriptPreview()
        self.script.setReadOnly(True)
        self.script.setObjectName("scriptPreview")
        self.script.setMinimumHeight(self.px * 7)
        grid.addWidget(self.script, 1, 1)
        box.addLayout(grid, 1)

        lines = [(self.roster.label(msg.speaker_id) if msg.speaker_id else msg.character_name,
                  msg.translation or msg.text) for msg in messages]
        render_script(self.script, lines, self.px)
        self.script.moveCursor(QTextCursor.End)
        # 首次布局完成后定位到末句，之后切换页签保留用户的阅读位置。
        QTimer.singleShot(0, self.show_script_end)

    def show_script_end(self):
        """滚到剧本末尾，不抢走续写输入框的焦点。"""
        bar = self.script.verticalScrollBar()
        bar.setValue(bar.maximum())

    def pick_idea(self, text):
        """将整次替换作为一步编辑，点卡片后可直接按 Ctrl+Z 恢复草稿。"""
        self.idea.setFocus()
        if text == self.idea.toPlainText():
            return
        cursor = self.idea.textCursor()
        cursor.beginEditBlock()
        cursor.select(QTextCursor.Document)
        cursor.insertText(text)
        cursor.endEditBlock()
        self.idea.setTextCursor(cursor)

    def sync_cards(self):
        """按正文同步卡片高亮，兼顾手动修改、撤销和换批。"""
        text = self.idea.toPlainText()
        for tile in self.cards:
            tile.set_selected(bool(text) and tile.text() == text)

    def shuffle(self):
        """按方向和人数抽取灵感，有其他候选时尽量更换本批内容。"""
        if not self.cards:
            return
        previous = {card.text() for card in self.cards}
        pool = self.dialog.directions.sample(self.direction, len(self.roles), size=len(self.dialog.directions.cards))
        fresh = [text for text in pool if text not in previous]
        choices = fresh + [text for text in pool if text in previous]
        for index, tile in enumerate(self.cards):
            tile.setVisible(index < len(choices))
            if index < len(choices):
                tile.setText(choices[index])
        self.sync_cards()
        if self.isVisible():
            self.fade.stop()
            self.fade.start()

    def refresh_mentions(self):
        """先提示可直接加入的角色，再提示仅在官方角色表中命中的名字。"""
        # 前一个字触发的定时器可能在下一段拼音输入期间到期。
        if self.idea.composing:
            return
        text = self.idea.toPlainText()
        installed = self.roster.characters
        matches = [(self.roster.label(key), key) for key in installed
                   if key not in self.roles and mentions_character(text, self.roster.label(key))]
        if not matches:
            known = {self.roster.label(key) for key in set(installed) | set(self.roles)}
            matches = [(name, None) for name, info in char_info_json.items()
                       if name not in known and info.get("romaji") not in installed
                       and mentions_character(text, name)]
        # 继续输入正文时保留已有提示行，避免反复改变输入框附近的布局。
        if matches == self.mention_matches:
            return
        self.mention_matches = matches
        while self.mentions.count():
            row = self.mentions.takeAt(0).widget()
            row.hide()
            row.deleteLater()
        for name, role in matches:
            row = QWidget()
            line = QHBoxLayout(row)
            row.setObjectName("mention")
            line.setContentsMargins(self.px // 2, self.px // 4, self.px // 2, self.px // 4)
            marker = QLabel()
            marker.setPixmap(FluentIcon.INFO.icon(color="#678CC6").pixmap(self.px, self.px))
            line.addWidget(marker)
            if role:
                notice = f"可能提到了还没加入剧本的角色「{name}」"
                action = button("一键加入", "link", lambda checked=False, key=role: self.add_role(key),
                                icon=FluentIcon.ADD, pixels=self.px)
            else:
                notice = f"角色「{name}」尚未加入软件包，可从数字小祥资源下载器安装后重启小剧场。"
                action = downloader_button(self.px)
            message = label(notice, "hint")
            message.setWordWrap(True)
            line.addWidget(message, 1)
            line.addWidget(action)
            self.mentions.addWidget(row)

    def build_options(self):
        """篇幅和演出偏好，局部改写由选区和指令决定句数。"""
        box = self.card()
        if self.kind is not RewriteSegmentRequest:
            row = QHBoxLayout()
            row.addLayout(self.heading("篇幅", FluentIcon.DOCUMENT))
            row.setSpacing(self.px)
            default = "short" if self.kind is ContinueScriptRequest else "standard"
            if self.draft and self.draft.length in LENGTH_RANGES:
                default = self.draft.length
            self.length = segments([("short", "短篇 · 约15句"), ("standard", "标准 · 约20句"),
                                    ("long", "长篇 · 约30句")], default)
            self.length.group.buttonClicked.connect(self.refresh_hint)
            row.addWidget(self.length)
            row.addStretch()
            box.addLayout(row)
        motion_row = QHBoxLayout()
        self.motion = QCheckBox("为角色搭配 Live2D 动作与表情")
        set_generation_icon(self.motion, FluentIcon.MOVIE, self.px, "#678CC6")
        self.motion.clicked.connect(self.remember_motion)
        self.help = label("?", "help")
        self.help.setAlignment(Qt.AlignCenter)
        self.help.setFixedSize(self.px + 6, self.px + 6)
        self.help.setCursor(Qt.WhatsThisCursor)
        motion_row.addWidget(self.motion)
        motion_row.addWidget(self.help)
        motion_row.addStretch()
        box.addLayout(motion_row)
        box.addWidget(self.guide("勾选后自动为支持的角色挑选动作和表情。悬停在问号上可查看名单。"))
        audio_text = {CreateScriptRequest: "拿到剧本后立即合成所有音频",
                      ContinueScriptRequest: "立即合成续写部分的音频",
                      RewriteSegmentRequest: "立即重新合成重写片段音频"}
        self.audio = QCheckBox(audio_text[self.kind], self)
        set_generation_icon(self.audio, FluentIcon.MICROPHONE, self.px, "#678CC6")
        self.audio.setChecked(self.dialog.audio_default)
        self.audio.setToolTip("保存后仅为本次生成的台词配音。缺少语音模型的角色会跳过。")
        self.audio.clicked.connect(self.dialog.remember_audio)
        self.audio.toggled.connect(self.refresh_hint)
        if self.draft:
            self.audio.hide()
        else:
            box.addWidget(self.audio)
            box.addWidget(self.guide(self.audio.toolTip()))
        if self.kind is CreateScriptRequest:
            self.build_details(box)
        self.hint = label("", "hint")
        self.hint.setWordWrap(True)
        self.body.addWidget(self.hint)

    def build_details(self, box):
        """折叠区只容纳逐个角色的说话风格和互动设定。"""
        self.toggle = button("更多细节设定", "link", icon=FluentIcon.CHEVRON_RIGHT_MED, pixels=self.px)
        self.toggle.setCheckable(True)
        detail_row = QHBoxLayout()
        detail_row.addWidget(self.toggle, 0, Qt.AlignLeft)
        detail_row.addWidget(self.guide("展开后可设置所有人的具体说话风格和互动细节"), 1)
        box.addLayout(detail_row)
        details = QWidget()
        details.hide()
        box.addWidget(details)
        self.toggle.toggled.connect(details.setVisible)
        self.toggle.toggled.connect(self.toggle_details)
        fields = QVBoxLayout(details)
        fields.setContentsMargins(0, 0, 0, 0)
        fields.setSpacing(self.px // 2)
        self.actor = QComboBox()
        self.actor.setIconSize(QSize(self.px, self.px))
        fields.addWidget(self.actor)
        self.style_pages = QStackedWidget()
        self.actor.currentIndexChanged.connect(self.style_pages.setCurrentIndex)
        fields.addWidget(self.style_pages)

    def toggle_details(self, expanded):
        """展开后把角色输入项滚动到可编辑位置。"""
        arrow = FluentIcon.CHEVRON_DOWN_MED if expanded else FluentIcon.CHEVRON_RIGHT_MED
        set_generation_icon(self.toggle, arrow, self.px, "#507BC1")
        if expanded:
            QTimer.singleShot(30, self.show_options)

    def show_options(self):
        """等待折叠区完成布局后滚动配置页。"""
        scroll = self.dialog.pages.currentWidget()
        if scroll.widget() is self:
            scroll.verticalScrollBar().setValue(scroll.verticalScrollBar().maximum())

    def remember_motion(self, checked):
        """区分手动关闭与因没有适配角色而临时禁用。"""
        self.motion_preference = checked

    def refresh_styles(self):
        """以稳定 ID 绑定角色表单，暂时移除后重新加入也能恢复输入。"""
        current = self.actor.currentData()
        meta = self.roster.meta
        settings = dict(meta.extra_character_settings)
        settings.update(zip(self.roster.opening, (meta.character_0, meta.character_1)))
        self.actor.clear()
        while self.style_pages.count():
            self.style_pages.removeWidget(self.style_pages.widget(0))
        for key in self.roles:
            if key not in self.styles:
                page = QWidget()
                grid = QGridLayout(page)
                grid.setContentsMargins(0, 0, 0, 0)
                style = QLineEdit()
                interaction = QLineEdit()
                setting = settings.get(key)
                if setting:
                    style.setText(setting.talk_style)
                    interaction.setText(setting.interaction_details)
                for i, (title, field) in enumerate([("说话风格", style), ("互动细节", interaction)]):
                    grid.addWidget(label(title, "hint"), i, 0)
                    grid.addWidget(field, i, 1)
                self.styles[key] = (page, style, interaction)
            self.style_pages.addWidget(self.styles[key][0])
            name = self.roster.label(key)
            self.actor.addItem(self.actor_dot(name), name, key)
        self.actor.setCurrentIndex(max(0, self.actor.findData(current)))

    def refresh_hint(self):
        """人数和配音耗时仅提示，不阻止用户继续。"""
        text = ""
        if self.kind is not RewriteSegmentRequest:
            long_story = self.length.group.checkedButton().property("key") == "long"
            if long_story and self.audio.isChecked():
                text = "长篇语音合成耗时可能较长。你也可以先看完剧本，再在主界面中“一键补齐音频”。"
            elif not long_story and len(self.roles) > 4:
                text = "人物众多，建议选择长篇，给每位角色留出更多戏份。"
        if self.draft:
            missing = [self.roster.label(key) for key in self.roles if key not in self.roster.characters]
            if missing:
                text = "、".join(missing) + " 未安装，可能缺少角色描述、演出或配音。"
        self.hint.setText(text)
        self.hint.setVisible(bool(text))

    def can_choose_form(self):
        """已有祥子的剧本沿用整剧形态，首次加入时才接受预填或用户选择。"""
        return bool(self.draft and "sakiko" in self.roles and
                    (self.dialog.edit.creating or "sakiko" not in self.roster.role_ids()))

    def build_request(self, background, music):
        """组装独立请求，校验区间和配置，原剧本仅在后续提交成功时更新。"""
        text = self.idea.toPlainText().strip()
        if self.kind is RewriteSegmentRequest:
            ranges = self.lines.selectedRanges()
            if len(ranges) != 1:
                raise ValueError("请先选择一段连续的台词。")
            if not text:
                raise ValueError("需要填写改戏指令。")
            span = ranges[0]
            options = dict(instruction=text, start_index=span.topRow(), end_index=span.bottomRow())
        else:
            options = dict(idea=text, length=self.length.group.checkedButton().property("key"))
        title = self.title_edit.text().strip()
        if not title and self.dialog.edit.creating:
            names = "与".join(self.roster.label(role) for role in self.roles[:2])
            title = names + " · " + (" ".join(text.split())[:16] or "小剧场")
        if self.can_choose_form():
            options["sakiko_form"] = self.sakiko.group.checkedButton().property("key")
        request = self.dialog.edit.request(
            self.kind, list(self.roster.characters.values()), background=background, music=music,
            role_ids=self.roles, title=title, direction_id=self.direction, enable_v3_performance=self.motion.isChecked(),
            **options,
        )
        for index, role in enumerate(request.roles):
            if role.character_id in self.styles:
                _, style, interaction = self.styles[role.character_id]
                updated = replace(role, talk_style=style.text().strip(), interaction_details=interaction.text().strip())
                request.roles[index] = updated
                if role.character_id in request.installed_roles:
                    request.installed_roles[role.character_id] = updated
        prepare_context(request)
        return request


class GenerationDialog(QDialog):
    """在同一模态窗口切换配置与进度，保留各模式的独立草稿。"""

    def __init__(self, parent, roster, *, background, music, audio_default=False,
                 service_factory=None, manager=None, archive=None, save_audio_preference=None,
                 draft: Optional[CreationDraft] = None):
        """独立生成按剧本内容选择页签。主聊天仅显示申请的表单，确认后返回请求。"""
        super().__init__(parent)
        self.setWindowTitle("剧本生成")
        self.setWindowFlag(Qt.WindowMinimizeButtonHint, True)
        self.service_factory = service_factory
        self.manager = manager
        self.archive = archive
        self.saved = None
        self.progress = None
        self.setWindowFlag(Qt.WindowContextHelpButtonHint, False)
        self.roster = roster
        # draft 模式只返回参数和目标快照，不创建进度页，也不在 UI 进程发起生成。
        self.draft = draft
        self.confirmed_request = None
        if draft and draft.mode not in ("create", "continue"):
            raise ValueError("主聊天仅支持新建和续写")
        creating = bool(draft and draft.mode == "create")
        if creating and roster.chat.message_list:
            raise ValueError("主聊天新建需要独立的空白剧本")
        self.edit = ScriptEdit.begin(roster.chat, creating=creating)
        self.background = background
        self.music = music
        self.audio_default = False if draft else audio_default
        self.save_audio_preference = save_audio_preference
        self.directions = Directions()
        self.supported = {}
        self.forms = {}
        self.has_script = bool(roster.chat.message_list)
        self.setObjectName("generation")
        self.setFont(editor_font(self))
        self.px = self.font().pixelSize()
        self.setStyleSheet(generation_style(self.px))
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        self.stack = QStackedWidget()
        root.addWidget(self.stack)
        self.config_page = QWidget()
        self.stack.addWidget(self.config_page)
        layout = QVBoxLayout(self.config_page)
        layout.setContentsMargins(0, self.px, 0, 0)
        layout.setSpacing(self.px)
        self.pages = QStackedWidget()
        self.modes = None
        if self.has_script and not draft:
            self.modes = segments([("continue", "续写下一段"), ("rewrite", "局部重写"),
                                   ("create", "完全重写")], "continue", pixels=self.px)
            self.modes.group.buttonClicked.connect(self.select_mode)
            layout.addWidget(self.modes, 0, Qt.AlignHCenter)
        layout.addWidget(self.pages, 1)
        footer = QFrame()
        footer.setObjectName("footer")
        row = QHBoxLayout(footer)
        row.setContentsMargins(self.px, self.px // 2, self.px, self.px // 2)
        self.help_toggle = button("显示帮助", "link", pixels=self.px)
        self.help_toggle.setCheckable(True)
        self.help_toggle.toggled.connect(self.update_help_button)
        row.addWidget(self.help_toggle)
        row.addSpacing(self.px // 2)
        self.info = label("", "hint")
        self.info.setWordWrap(True)
        row.addWidget(self.info, 1)
        row.addWidget(button("关闭窗口", callback=self.reject))
        self.submit = button("生成剧本", "primary", self.validate_form,
                              pixels=self.px)
        row.addWidget(self.submit)
        layout.addWidget(footer)
        if draft:
            self.setWindowTitle("确认创作小剧场" if creating else "确认续写小剧场")
            self.show_mode(draft.mode)
        else:
            self.show_mode("continue" if self.has_script else "create")
        screen = self.screen().availableGeometry()
        self.resize(min(self.px * 48, int(screen.width() * .94)), min(self.px * 54, int(screen.height() * .90)))

    def remember_audio(self, checked):
        """所有模式共享立即配音偏好，未打开的页签创建时直接读取新值。"""
        self.audio_default = checked
        for scroll in self.forms.values():
            scroll.widget().audio.setChecked(checked)
        if self.save_audio_preference:
            try:
                self.save_audio_preference(checked)
            except Exception:
                self.info.setText("配音偏好保存失败，本次选择仍然有效。")

    def update_help_button(self, visible):
        """按钮始终显示下一次点击将执行的操作。"""
        self.help_toggle.setText("隐藏帮助" if visible else "显示帮助")

    def select_mode(self, item):
        """切换到用户选择的配置页。"""
        self.show_mode(item.property("key"))

    def show_mode(self, key):
        """保留页签独立的草稿、选区和滚动位置。"""
        if self.draft and key != self.draft.mode:
            raise ValueError("不能切换已申请的创作模式")
        if key not in self.forms:
            kinds = {"create": CreateScriptRequest, "continue": ContinueScriptRequest, "rewrite": RewriteSegmentRequest}
            form = GenerationForm(self, kinds[key])
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
            scroll.setWidget(form)
            self.pages.addWidget(scroll)
            self.forms[key] = scroll
        self.pages.setCurrentWidget(self.forms[key])
        if self.draft:
            self.submit.setText("开始创作" if self.edit.creating else "开始续写")
            self.info.setText("将消耗模型额度，完成后保存至小剧场。")
            return
        replacing = key == "create" and self.has_script
        self.submit.setText({"create": "重新生成剧本" if replacing else "生成剧本",
                             "continue": "开始续写", "rewrite": "重写选中片段"}[key])
        self.info.setStyleSheet("color: #C43E45;" if replacing else "")
        self.info.setText("完全重写会替换现有台词、编排和音频引用。" if replacing else "")

    def supports_motion(self, role, form=None):
        """按选装和草稿形态缓存动作能力，切换黑白祥时不改动原存档。"""
        key = (role, form) if form else role
        if key not in self.supported:
            if form and role in self.roster.characters:
                path = explicit_model(self.roster.chat.meta, self.roster.label(role), role, form)
                if not path:
                    path = theater_default_model(role, getattr(self.roster.characters[role], "live2d_json", None), form)
            else:
                path = self.roster.payload((role, None))["slots"][0]["model_json_path"]
            self.supported[key] = False
            if path:
                try:
                    catalog = load_performance_catalog(path)
                    projection = catalog.prompt_projection()
                    self.supported[key] = catalog.version == "v3" and bool(
                        projection["motions"] or projection["expressions"])
                except (OSError, ValueError, TypeError, KeyError, RuntimeError):
                    self.supported[role] = False
        return self.supported[key]

    def validate_form(self):
        """校验后，主聊天只取回确认的请求，独立生成继续检查覆盖、连接与存档。"""
        if self.stack.currentWidget() is not self.config_page:
            return
        form = self.pages.currentWidget().widget()
        try:
            request = form.build_request(self.background, self.music)
        except ValueError as exc:
            self.info.setText(str(exc))
            return
        if self.draft:
            self.confirmed_request = request
            self.accept()
            return
        if self.has_script and form.kind is CreateScriptRequest:
            answer = QMessageBox.question(
                self, "确认完全重写", "新剧本保存成功后将替换原有台词、编排和音频引用。确定完全重写吗？",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if answer != QMessageBox.Yes:
                return
        if not self.service_factory or self.manager is None or self.archive is None:
            self.info.setText("未连接生成服务或剧本存档。")
            return
        if self.manager.storage_error:
            self.info.setText(self.manager.storage_error)
            return
        try:
            service = self.service_factory()
        except Exception as exc:
            self.info.setText(f"请检查模型配置。{exc}")
            return
        from .generation_progress import GenerationProgress
        self.progress = GenerationProgress(self, service, request)
        self.stack.addWidget(self.progress)
        self.stack.setCurrentWidget(self.progress)
        self.progress.start()

    def return_to_form(self):
        """仅丢弃本轮进度，保留草稿、区间选择和滚动位置。"""
        self.stack.setCurrentWidget(self.config_page)
        self.stack.removeWidget(self.progress)
        self.progress.deleteLater()
        self.progress = None

    def reject(self):
        """Esc 与关闭按钮遵循相同的生成、保存及完成规则。"""
        if self.progress:
            self.progress.request_close()
        else:
            super().reject()
