"""小剧场素材库。管理和选择共用界面，试听不会改变舞台的播放列表。"""
from functools import partial
from pathlib import Path

from PyQt5.QtCore import QSize, Qt, QThreadPool, QUrl, QTimer
from PyQt5.QtGui import QDesktopServices, QPixmap
from PyQt5.QtMultimedia import QMediaContent, QMediaPlayer
from PyQt5.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QDialog, QFileDialog, QFrame, QHBoxLayout, QLabel,
    QLineEdit, QListWidget, QListWidgetItem, QMessageBox, QPlainTextEdit, QSizePolicy,
    QSlider, QStackedWidget, QVBoxLayout, QWidget,
)
from qfluentwidgets import FluentIcon

from qconfig import d_sakiko_config as settings
from theater_generation.assets import AssetCatalog, GROUPS, enabled
from theater_generation.image_annotation import model_choices
from .asset_jobs import Work, annotations, scan
from .generation import generation_style, button, downloader_button, label
from .generation_progress import StatusIcon
from .multi_char_style import editor_font


def open_asset_library(parent, stage):
    """从主界面或编排器管理素材，试听期间临时静音舞台 BGM。"""
    dialog = AssetLibrary(parent)
    muted = stage.isMuted()
    dialog.music.player.stateChanged.connect(
        lambda state: stage.setMuted(muted or state == QMediaPlayer.PlayingState))
    try:
        dialog.exec_()
    finally:
        stage.setMuted(muted)
        dialog.deleteLater()


def row(*widgets):
    """水平排列控件，None 表示弹性空白。"""
    layout = QHBoxLayout()
    for widget in widgets:
        if widget is None:
            layout.addStretch()
        else:
            layout.addWidget(widget)
    return layout


def clock(ms):
    """把毫秒转换为播放器分秒。"""
    return f"{ms // 60000:02d}:{ms // 1000 % 60:02d}"


class MusicPreview(QWidget):
    """独立试听播放器，进度和音量只作用于当前预览。"""

    def __init__(self, previous, following):
        """创建曲目切换、播放、拖动和音量控件。"""
        super().__init__()
        self.player = QMediaPlayer(self)
        self.play = button("播放", "primary", self.toggle)
        self.seek = QSlider(Qt.Horizontal)
        self.volume = QSlider(Qt.Horizontal)
        self.volume.setRange(0, 100)
        self.volume.valueChanged.connect(self.player.setVolume)
        self.volume.setValue(35)
        self.time = label("00:00 / 00:00", "hint")
        layout = QVBoxLayout(self)
        layout.addStretch()
        layout.addWidget(self.seek)
        layout.addWidget(self.time, 0, Qt.AlignCenter)
        layout.addLayout(row(None, button("上一首", "", previous), self.play,
                             button("下一首", "", following), None))
        layout.addLayout(row(label("试听音量", "hint"), self.volume))
        layout.addStretch()
        self.player.durationChanged.connect(self.seek.setMaximum)
        self.player.durationChanged.connect(lambda _: self.position(self.player.position()))
        self.player.positionChanged.connect(self.position)
        self.seek.sliderMoved.connect(self.player.setPosition)
        self.player.stateChanged.connect(lambda state: self.play.setText(
            "暂停" if state == QMediaPlayer.PlayingState else "播放"))
        self.player.error.connect(lambda _: self.time.setText("无法试听，请检查文件或播放设备"))

    def position(self, ms):
        """播放期间同步滑块，保留用户拖动位置。"""
        if not self.seek.isSliderDown():
            self.seek.setValue(ms)
        self.time.setText(f"{clock(ms)} / {clock(self.player.duration())}")

    def toggle(self):
        """切换播放与暂停。"""
        if self.player.state() == QMediaPlayer.PlayingState:
            self.player.pause()
        else:
            self.player.play()

    def load(self, path=None):
        """切换曲目时释放旧文件，选中不会自动播放。"""
        self.player.stop()
        self.time.setText("00:00 / 00:00")
        self.player.setMedia(QMediaContent(QUrl.fromLocalFile(str(path))) if path else QMediaContent())
        self.play.setEnabled(bool(path))


class AssetLibrary(QDialog):
    """管理全部素材，或为指定入口返回一个确认选用的文件路径。"""

    def __init__(self, parent=None, *, group=None, current_path=None, catalog=None):
        """选择模式仅显示对应类型，避免在背景入口误选音乐。"""
        super().__init__(parent)
        self.catalog = catalog or AssetCatalog()
        self.target = group
        self.group = group or "backgrounds"
        self.selected_path = None
        self.focus_key = (self.group, Path(current_path).name) if current_path else None
        self.current = None
        self.records = {}
        self.thumbs = {}
        self.cards = {}
        self.drafts = {}
        self.loading = False
        self.busy = False
        self.setWindowTitle("小剧场素材库")
        self.setWindowFlag(Qt.WindowContextHelpButtonHint, False)
        self.setObjectName("generation")
        self.setFont(editor_font(self))
        p = self.p = self.font().pixelSize()
        self.setStyleSheet(generation_style(p) + """
            QListWidget { background:white; border:none; outline:none; }
            QListWidget::item { background:#f5f8fd; border:1px solid #e4ebf6; border-radius:8px; }
            QListWidget::item:selected { background:#e7f0ff; border:2px solid #6695da; }
            QPushButton#primary:disabled { background:#e8eef7; color:#889eba; }
            QListWidget::item:hover { border-color:#91afe1; }
            QPushButton#annotate, QPushButton#batchAnnotate {
                background:#eeeaff; color:#5d40bd; border:1px solid #d6ccfb; font-weight:bold;
            }
            QPushButton#annotate { padding:3px 7px; }
            QPushButton#annotate:hover, QPushButton#batchAnnotate:hover {
                background:#e1d9ff; border-color:#aa94ec;
            }
            QPushButton#annotate:disabled { color:#756996; background:#f4f1fd; border-color:#e8e1fa; }
            QSlider::groove:horizontal { height:6px; background:#dce7f7; border-radius:3px; }
            QSlider::sub-page:horizontal { background:#82a8e3; border-radius:3px; }
            QSlider::handle:horizontal { background:#5484cf; width:14px; margin:-4px 0; border-radius:7px; }
        """)
        self.setAcceptDrops(True)
        main = QVBoxLayout(self)
        main.setContentsMargins(p, p, p, p)
        main.setSpacing(p)
        self.tabs = {}
        header = QHBoxLayout()
        for kind, icon in zip(GROUPS, (FluentIcon.PHOTO, FluentIcon.MUSIC)):
            tab = button("", "", partial(self.switch, kind), icon=icon, pixels=p)
            tab.setCheckable(True)
            tab.setVisible(not group or group == kind)
            self.tabs[kind] = tab
            header.addWidget(tab)
        header.addStretch()
        self.model_label = label("标注模型", "hint")
        header.addWidget(self.model_label)
        self.models = QComboBox()
        self.models.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.models.setMaximumWidth(19 * p)
        self.models.view().setMinimumWidth(22 * p)
        self.models.setToolTip("单张和批量标注共用此模型，不影响剧本生成")
        self.configs = model_choices(settings)
        for key, config in self.configs.items():
            self.models.addItem(f"{key} · {config.model.split('/')[-1]}", key)
        if not self.configs:
            self.models.addItem("请先配置视觉模型")
        self.models.setCurrentIndex(max(0, self.models.findData(settings.theater_image_provider.value)))
        self.models.activated.connect(lambda _: settings.set(settings.theater_image_provider, self.models.currentData()))
        header.addWidget(self.models, 1)
        self.bulk = self.annotation_button("批量标注", self.batch, bulk=True)
        self.bulk.setToolTip("按住 Ctrl 或 Shift 选择多张图片，仅补齐未标注项")
        header.addWidget(self.bulk)
        self.add_files = button("手动添加素材", "primary", self.import_files, icon=FluentIcon.ADD, pixels=p)
        header.addWidget(self.add_files)
        main.addLayout(header)
        body = QHBoxLayout()
        body.setSpacing(p)
        main.addLayout(body, 1)
        left = QFrame()
        left.setObjectName("card")
        body.addWidget(left, 3)
        browse = QVBoxLayout(left)
        self.search = QLineEdit()
        self.search.setPlaceholderText("搜索名称、文件名或描述")
        self.filter = QComboBox()
        self.filter.addItems(["全部状态", "已标注", "未标注", "AI 可选", "仅手动"])
        self.sort = QComboBox()
        self.sort.addItems(["名称升序", "名称降序", "文件名"])
        self.refresh_button = button("", callback=lambda: self.reload())
        self.refresh_button.setIcon(FluentIcon.SYNC.icon(color="#507BC1"))
        self.refresh_button.setIconSize(QSize(p, p))
        self.refresh_button.setStyleSheet("padding: 0;")
        self.refresh_button.setToolTip("重新扫描背景图片与背景音乐")
        self.refresh_button.setAccessibleName("刷新素材库")
        browse.addLayout(row(self.search, self.filter, self.sort, self.refresh_button))
        self.sort.ensurePolished()
        side = self.sort.sizeHint().height()
        self.refresh_button.setFixedSize(side, side)
        self.list = QListWidget()
        self.list.setAcceptDrops(False)
        self.list.setDragEnabled(False)
        self.list.setResizeMode(QListWidget.Adjust)
        self.list.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOn)
        self.list.setSpacing(p // 3)
        self.list.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.list.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.list.currentItemChanged.connect(self.select)
        self.list.itemDoubleClicked.connect(self.activate)
        browse.addWidget(self.list)
        self.empty = label("正在读取素材…", "hint")
        browse.addWidget(self.empty, 0, Qt.AlignCenter)
        self.details = QFrame()
        self.details.setObjectName("card")
        body.addWidget(self.details, 2)
        self.build_details()
        self.count = label("", "hint")
        self.use = button("使用此素材", "primary", self.apply_choice)
        self.use.setVisible(bool(group))
        main.addLayout(row(self.count, None, downloader_button(p), button("打开素材文件夹", "link", self.folder),
                           button("取消" if group else "关闭", "", self.reject), self.use))
        self.search.textChanged.connect(self.rebuild)
        self.filter.currentIndexChanged.connect(self.rebuild)
        self.sort.currentIndexChanged.connect(self.rebuild)
        annotations.changed.connect(self.annotation_changed)
        self.switch(self.group)
        area = self.screen().availableGeometry()
        self.resize(min(p * 76, int(area.width() * .95)), min(p * 46, int(area.height() * .92)))
        self.reload()

    def annotation_button(self, title, callback, *, bulk=False):
        """让图片卡片、详情和批量操作共用标注强调色。"""
        return button(title, "batchAnnotate" if bulk else "annotate", callback)

    def build_details(self):
        """预览与编辑共用相同的元数据控件，仅对图片展示视觉模型入口。"""
        p = self.p
        layout = QVBoxLayout(self.details)
        layout.setContentsMargins(p, p, p, p)
        self.filename = label("")
        self.filename.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.state = QCheckBox("允许 AI 选用")
        self.state.setCursor(Qt.PointingHandCursor)
        self.state.clicked.connect(lambda: self.toggle())
        title_row = row(self.filename, self.state)
        title_row.setStretch(0, 1)
        layout.addLayout(title_row)
        self.preview = QStackedWidget()
        self.picture = label("")
        self.picture.setAlignment(Qt.AlignCenter)
        self.picture.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        self.picture.setStyleSheet("background:#f0f4fa; border-radius:8px")
        self.music = MusicPreview(partial(self.navigate, -1), partial(self.navigate, 1))
        self.preview.addWidget(self.picture)
        self.preview.addWidget(self.music)
        self.preview.setMinimumHeight(p * 9)
        layout.addWidget(self.preview, 3)
        self.info = label("", "hint")
        layout.addWidget(self.info)
        self.title = QLineEdit()
        self.title.setPlaceholderText("未填写时显示文件名")
        layout.addWidget(label("素材名称"))
        layout.addWidget(self.title)
        self.ai = self.annotation_button("AI 标注", self.annotate)
        self.ai.setStyleSheet("QPushButton#annotate {padding: 5px 12px;}")
        self.spinner = StatusIcon(p)
        layout.addLayout(row(label("素材描述"), None, self.spinner, self.ai))
        self.description = QPlainTextEdit()
        self.description.setPlaceholderText("自由描述素材内容或适合的剧情…")
        self.description.setMinimumHeight(p * 4)
        layout.addWidget(self.description, 2)
        self.usage_hint = label("", "hint")
        self.usage_hint.setWordWrap(True)
        self.save = button("保存修改", "primary", self.save_current)
        self.save.setFixedWidth(7 * p)
        layout.addLayout(row(self.usage_hint, self.save))
        self.title.textChanged.connect(self.edit)
        self.description.textChanged.connect(self.edit)

    def reload(self, files=()):
        """扫描和复制均在后台执行，避免大量图片阻塞窗口。"""
        if self.busy:
            return
        self.busy = True
        self.add_files.setEnabled(False)
        self.refresh_button.setEnabled(False)
        self.count.setText("正在读取素材…")
        self.worker = Work(None, partial(scan, self.catalog, files))
        self.worker.signals.done.connect(self.loaded)
        QThreadPool.globalInstance().start(self.worker)

    def loaded(self, _, result, error):
        """刷新目录并定位最后导入的素材，汇总展示失败文件。"""
        self.busy = False
        self.add_files.setEnabled(True)
        self.refresh_button.setEnabled(True)
        if error:
            self.empty.setText("读取失败")
            self.count.setText("素材库读取失败")
            QMessageBox.warning(self, "无法读取素材库", str(error))
            return
        self.records, self.thumbs, added, failures = result
        if added:
            self.search.clear()
            self.filter.setCurrentIndex(0)
            self.focus_key = added[-1]
            self.switch(self.focus_key[0])
        else:
            self.rebuild()
        if failures:
            QMessageBox.warning(self, "部分素材未导入", "格式不支持或文件无法读取：\n" + "\n".join(failures))

    def switch(self, group):
        """切换图片网格和音乐列表，保留各素材编辑草稿。"""
        self.group = group
        images = group == "backgrounds"
        self.list.setViewMode(QListWidget.IconMode if images else QListWidget.ListMode)
        self.list.setMovement(QListWidget.Static)
        self.list.setWrapping(images)
        self.list.setSelectionMode(QAbstractItemView.ExtendedSelection if images else QAbstractItemView.SingleSelection)
        self.bulk.setVisible(images)
        self.model_label.setVisible(images)
        self.models.setVisible(images)
        self.preview.setCurrentIndex(0 if images else 1)
        self.rebuild()

    def rebuild(self):
        """搜索、排序或状态改变时重建当前视图，尽量保留原来焦点。"""
        focus = self.focus_key or self.current
        self.list.blockSignals(True)
        self.list.clear()
        self.cards.clear()
        query = self.search.text().strip().casefold()
        index = self.filter.currentIndex()
        rows = []
        for key, (entry, _, error) in self.records.items():
            if key[0] != self.group:
                continue
            title = entry.get("name") or key[1]
            description = entry.get("description", "")
            if query not in f"{title} {key[1]} {description}".casefold():
                continue
            marked = bool(description.strip())
            if (True, marked, not marked, enabled(entry) and not error, not enabled(entry) and not error)[index]:
                rows.append((key, title))
        rows.sort(key=lambda pair: (pair[0][1] if self.sort.currentIndex() == 2 else pair[1]).casefold(),
                  reverse=self.sort.currentIndex() == 1)
        selected = None
        for key, title in rows:
            item = QListWidgetItem(self.list)
            item.setData(Qt.UserRole, key)
            item.setSizeHint(QSize(self.p * 12, self.p * 10 if self.group == "backgrounds" else self.p * 4))
            self.list.setItemWidget(item, self.card(key, title))
            if key == focus:
                selected = item
        if self.records:
            self.focus_key = None
        self.fit_grid()
        self.list.blockSignals(False)
        self.list.setCurrentItem(selected or self.list.item(0))
        if selected:
            self.list.scrollToItem(selected)
        if not rows:
            self.select(None)
        self.empty.setVisible(not rows)
        self.empty.setText("正在读取素材…" if self.busy else "没有符合条件的素材")
        self.update_counts()

    def update_counts(self):
        """显示每种素材的总数与当前类型可用于自动编排的数量。"""
        for kind, text in zip(GROUPS, ("背景图片", "背景音乐")):
            entries = [entry for key, (entry, _, _) in self.records.items() if key[0] == kind]
            self.tabs[kind].setText(f"{text}  {len(entries)}")
            self.tabs[kind].setChecked(kind == self.group)
            if kind == self.group:
                self.count.setText(f"共 {len(entries)} 项  ·  {sum(map(enabled, entries))} 项可供 AI 使用")

    def card(self, key, title):
        """卡片只截断展示名称，完整文件和异常原因放入悬浮提示。"""
        p = self.p
        entry, info, error = self.records[key]
        widget = QWidget()
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(p // 2, p // 2, p // 2, p // 2)
        layout.setSpacing(2)
        images = key[0] == "backgrounds"
        if images:
            thumb = label(error, "hint")
            thumb.setAlignment(Qt.AlignCenter)
            thumb.setAttribute(Qt.WA_TransparentForMouseEvents)
            if key in self.thumbs:
                thumb.setPixmap(QPixmap.fromImage(self.thumbs[key]).scaled(
                    11 * p, 5 * p, Qt.KeepAspectRatio, Qt.SmoothTransformation))
            layout.addWidget(thumb, 1)
        elide = Qt.ElideRight if entry.get("name") else Qt.ElideMiddle
        name = label(self.fontMetrics().elidedText(title, elide, 11 * p if images else 16 * p))
        name.setAttribute(Qt.WA_TransparentForMouseEvents)
        widget.setToolTip(f"{title}\n{key[1]}\n{error or info}")
        status = button("", "", partial(self.toggle, key))
        mark = self.annotation_button("AI 标注", partial(self.annotate, key))
        spinner = StatusIcon(p)
        tag = label("", "hint")
        if images:
            layout.addWidget(name)
            layout.addLayout(row(tag, spinner, mark, None, status))
        else:
            track = row(name, None, label(error or info, "hint"), tag, spinner, mark, status)
            track.setSpacing(p // 2)
            layout.addLayout(track)
        self.cards[key] = status, mark, spinner, tag
        self.refresh_buttons(key)
        return widget

    def refresh_buttons(self, key):
        """卡片与详情使用同一队列状态，运行期间禁用重复提交。"""
        entry, _, error = self.records[key]
        marked = bool(entry.get("description", "").strip())
        active = enabled(entry)
        token = self.catalog.path, key[1]
        pending = token in annotations.pending
        failure = annotations.errors.get(token)
        buttons = []
        if key in self.cards:
            buttons.append(self.cards[key])
        if key == self.current:
            buttons.append((self.state, self.ai, self.spinner, None))
            self.usage_hint.setText("素材不可用" if error else
                                    "AI 编排时可选用此素材" if active else
                                    "仅可手动选用，AI 不会自动选用" if marked else
                                    "填写描述并保存后，AI 在写剧本时即可按需选用")
        for state, ai, spinner, tag in buttons:
            state.setEnabled(marked and not error)
            state.setToolTip(error or ("点击改为仅手动选用" if active else "点击允许 AI 自动选用" if marked
                                       else "填写描述并保存后，AI 在写剧本时即可按需选用"))
            if tag is None:
                state.setChecked(active and not error)
            else:
                state.setText("不可用" if error else "AI 编剧可选" if active else "AI 编剧不可选")
                state.setStyleSheet("background:#def5eb;color:#237757;border:none;padding:3px 8px;border-radius:10px"
                                    if active and not error else "background:#edf0f6;color:#657895;border:none;padding:3px 8px;border-radius:10px")
                tag.setText("已标注" if marked else "未标注")
                tag.setVisible(bool(error) or key[0] == "bgm" or (marked and not pending and not failure))
            show_ai = key[0] == "backgrounds" and not error and (tag is None or not marked or pending or failure)
            ai.setVisible(bool(show_ai))
            ai.setEnabled(not pending)
            ai.setText("标注中" if pending else "重试" if failure else "重新标注" if marked else "AI 标注")
            ai.setToolTip(failure or "使用所选视觉模型生成名称和描述")
            spinner.setVisible(pending)
            spinner.set_status("running" if pending else "pending")

    def select(self, item):
        """显示选中项及其未保存草稿，不因浏览而提交编辑。"""
        self.current = item.data(Qt.UserRole) if item else None
        self.details.setEnabled(bool(item))
        self.use.setEnabled(False)
        self.music.load()
        self.picture.clear()
        self.full_image = QPixmap()
        self.loading = True
        self.title.clear()
        self.description.clear()
        self.filename.clear()
        self.info.clear()
        self.loading = False
        if not item:
            self.usage_hint.clear()
            self.ai.hide()
            self.state.setChecked(False)
            self.spinner.hide()
            self.spinner.set_status("pending")
            return
        key = self.current
        entry, info, error = self.records[key]
        self.use.setEnabled(not error)
        self.filename.setText(self.fontMetrics().elidedText(key[1], Qt.ElideMiddle, self.p * 18))
        self.filename.setToolTip(key[1])
        self.info.setText(error or info)
        self.loading = True
        title, description = self.drafts.get(key, (entry.get("name", ""), entry.get("description", "")))
        self.title.setText(title)
        self.description.setPlainText(description)
        self.loading = False
        self.save.setEnabled(not error and key in self.drafts)
        self.title.setEnabled(not error)
        self.description.setEnabled(not error)
        self.refresh_buttons(key)
        if error:
            self.picture.setText(error)
        elif key[0] == "bgm":
            self.music.load(self.catalog.location(*key))
        else:
            self.fit_picture()

    def fit_picture(self):
        """按可用区域等比显示选中的图片。"""
        if self.current in self.thumbs:
            if self.full_image.isNull():
                self.full_image = QPixmap(str(self.catalog.location(*self.current)))
            self.picture.setPixmap(self.full_image.scaled(self.picture.size(), Qt.KeepAspectRatio, Qt.SmoothTransformation))

    def fit_grid(self):
        """按当前视口均分列宽，避免网格右侧出现半列空白。"""
        if self.group != "backgrounds":
            return
        width = self.list.viewport().width()
        gap = self.list.spacing()
        columns = max(1, (width - gap) // (self.p * 12 + gap))
        size = QSize(max(self.p * 10, (width - gap * 2) // columns - gap - 2), self.p * 10)
        for index in range(self.list.count()):
            item = self.list.item(index)
            if item.sizeHint() != size:
                item.setSizeHint(size)

    def resizeEvent(self, event):
        """等待布局调整完再重算预览尺寸。"""
        super().resizeEvent(event)
        QTimer.singleShot(0, self.fit_grid)
        if self.current in self.thumbs:
            QTimer.singleShot(0, self.fit_picture)

    def navigate(self, direction):
        """在筛选后的音乐列表内循环切换，正在试听时接着播放。"""
        if self.list.count():
            playing = self.music.player.state() == QMediaPlayer.PlayingState
            self.list.setCurrentRow((self.list.currentRow() + direction) % self.list.count())
            if playing:
                self.music.play.click()

    def edit(self):
        """按素材暂存草稿，防止后台结果覆盖用户刚输入的内容。"""
        if self.current and not self.loading:
            self.drafts[self.current] = self.title.text(), self.description.toPlainText()
            annotations.protect((self.catalog.path, self.current[1]))
            self.save.setEnabled(True)

    def save_current(self):
        """显式保存自由文本，更新启用状态和筛选结果。"""
        key = self.current
        if key in self.drafts:
            title, description = self.drafts[key]
            self.write(key, title=title, description=description)

    def toggle(self, key=None):
        """启停只影响 AI 候选，不改变手动选用权限。"""
        key = key or self.current
        if key:
            self.write(key, active=not enabled(self.records[key][0]))

    def write(self, key, **changes):
        """只更新目标记录，写入失败时保留草稿供重试。"""
        try:
            entry = self.catalog.update(*key, **changes)
        except Exception as exc:
            QMessageBox.warning(self, "无法保存素材", str(exc))
            self.reload()
            return
        if "description" in changes:
            self.drafts.pop(key, None)
            annotations.errors.pop((self.catalog.path, key[1]), None)
        self.records[key] = entry, *self.records[key][1:]
        self.rebuild()

    def annotate(self, key=None):
        """卡片和详情共用单张标注入口，已标注时先确认覆盖。"""
        key = key or self.current
        if not key:
            return
        if self.records[key][0].get("description", "").strip():
            if QMessageBox.question(self, "重新标注", "成功后将替换现有描述，是否继续？") != QMessageBox.Yes:
                return
        self.submit([key])

    def batch(self):
        """仅提交选中的未标注图片，去除失效、正在处理及含草稿的项目。"""
        self.submit([item.data(Qt.UserRole) for item in self.list.selectedItems()
                     if not self.records[item.data(Qt.UserRole)][0].get("description", "").strip()], True)

    def submit(self, keys, multiple=False):
        """提交前核对实际数量与服务商授权。没有模型时不影响手动标注。"""
        config = self.configs.get(self.models.currentData())
        if not config:
            QMessageBox.information(self, "AI 标注", "请先在大模型设置中配置支持图片输入的模型。")
            return
        keys = [key for key in keys if key not in self.drafts and not self.records[key][2]
                and (self.catalog.path, key[1]) not in annotations.pending]
        if not keys:
            QMessageBox.information(self, "AI 标注", "请先保存修改，或用 Ctrl 多选可标注的未标注图片。")
            return
        if multiple and QMessageBox.question(self, "批量标注", f"为选中的 {len(keys)} 张图片生成描述？") != QMessageBox.Yes:
            return
        provider = config.provider + "|" + config.base_url
        if settings.theater_image_consent.value != provider:
            message = (f"将向 {config.provider} 的 {config.model} 上传缩小后的图片，可能产生费用。"
                       "确认后会记住此服务商的选择。是否继续？")
            if QMessageBox.question(self, "图片上传确认", message, QMessageBox.Yes | QMessageBox.No,
                                    QMessageBox.No) != QMessageBox.Yes:
                return
            settings.set(settings.theater_image_consent, provider)
        for key in keys:
            try:
                annotations.enqueue(self.catalog, key[1], self.records[key][0], config)
            except (OSError, ValueError):
                self.reload()

    def annotation_changed(self, token):
        """按原图刷新，切换页签或关闭再打开也不会将结果写给别的素材。"""
        key = "backgrounds", token[1]
        if token[0] != self.catalog.path or key not in self.records:
            return
        if token in annotations.pending:
            self.refresh_buttons(key)
            return
        try:
            entry = self.catalog.load()["backgrounds"].get(key[1], {})
            info, error = self.catalog.check(*key)
            self.records[key] = entry, info, error
            if self.group == key[0]:
                self.rebuild()
        except Exception:
            self.reload()

    def folder(self):
        """打开当前类型所在的素材目录。"""
        path = self.catalog.backgrounds if self.group == "backgrounds" else self.catalog.bgm
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))

    def import_files(self):
        """多选导入；管理模式也可同时拖入两类文件。"""
        pattern = "图片 (*.png *.jpg)" if self.group == "backgrounds" else "音乐 (*.mp3 *.wav)"
        files, _ = QFileDialog.getOpenFileNames(self, "添加素材", "", pattern)
        if files:
            self.reload([Path(name) for name in files])

    def dragEnterEvent(self, event):
        """仅接受来自本机文件管理器的文件。"""
        if not self.busy and event.mimeData().hasUrls() and all(url.isLocalFile() for url in event.mimeData().urls()):
            event.acceptProposedAction()

    def dropEvent(self, event):
        """按入口限制拖入的媒体类型，交给后台校验后复制。"""
        files = [Path(url.toLocalFile()) for url in event.mimeData().urls() if url.isLocalFile()]
        if self.target:
            allowed = (".png", ".jpg") if self.target == "backgrounds" else (".mp3", ".wav")
            files = [path for path in files if path.suffix.lower() in allowed]
        if files:
            event.setDropAction(Qt.CopyAction)
            event.accept()
            self.reload(files)

    def activate(self, item):
        """选择模式双击确认，管理模式双击预览。"""
        if self.target:
            self.apply_choice()
        elif self.group == "bgm":
            self.music.play.click()
        elif self.current in self.thumbs:
            dialog = QDialog(self)
            dialog.setWindowTitle(self.current[1])
            area = self.screen().availableGeometry()
            view = QLabel(dialog)
            view.setPixmap(QPixmap(str(self.catalog.location(*self.current))).scaled(
                int(area.width() * .9), int(area.height() * .85), Qt.KeepAspectRatio, Qt.SmoothTransformation))
            QVBoxLayout(dialog).addWidget(view)
            dialog.exec_()
            dialog.deleteLater()

    def apply_choice(self):
        """再次校验实际文件，允许手选未标注或停用的有效素材。"""
        if not self.current or self.target != self.current[0]:
            return
        if self.catalog.check(*self.current)[1]:
            self.reload()
            return
        self.accept()

    def done(self, result):
        """关闭前保留用户选择权；标注队列独立运行，试听立即停止。"""
        if self.drafts and QMessageBox.question(
                self, "尚未保存", f"有 {len(self.drafts)} 项修改尚未保存，放弃修改并离开？",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
            return
        if result == QDialog.Accepted and self.current:
            self.selected_path = str(self.catalog.location(*self.current))
        self.music.load()
        super().done(result)
