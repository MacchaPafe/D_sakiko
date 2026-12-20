from __future__ import annotations

import sys, os,json,re,ast
from html import escape
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

script_dir = os.path.dirname(os.path.abspath(__file__))
project_root = os.path.dirname(script_dir)
if script_dir not in sys.path:
    sys.path.insert(0, script_dir)

if __name__ == "__main__":
    from maintenance.bootstrap import recover_before_startup
    recover_before_startup(Path(__file__).resolve().parents[1])

from PyQt5.QtCore import QTimer, QThread, pyqtSignal, QUrl, Qt, QSize, QVariantAnimation
from PyQt5.QtMultimedia import QMediaPlayer, QMediaPlaylist, QMediaContent

from qconfig import DEFAULT_MULTI_CHAR_BGM_PATH, d_sakiko_config
from ui_qt.components.custom_bgm_dialog import (
    BGM_DIRECTORY,
    SUPPORTED_BGM_SUFFIXES,
    CustomBGMDialog,
    validate_bgm_media_file,
)

import time,copy
import threading
import zipfile
import uuid

from PyQt5.QtWidgets import QWidget, QVBoxLayout, QLineEdit, QTextBrowser, QPushButton, QDesktopWidget, QHBoxLayout, \
    QFileDialog, QGridLayout, QApplication, QLabel, QGroupBox, QDialog, QMessageBox, QMenu, QFormLayout, QDialogButtonBox, \
    QToolButton, QStyle, QSlider, QListWidget, QListWidgetItem, QInputDialog, QComboBox, QTextEdit, QListView, QStyledItemDelegate, QCheckBox, QButtonGroup

from PyQt5.QtGui import QCloseEvent, QFontDatabase, QFont, QIcon, QTextCursor, QPalette

import faulthandler
import character
from chat.chat import ChatManager, Chat, ChatType, Message, SmallTheaterPromptGenerator, get_chat_manager
from chat.chat_meta import TheaterMeta
from log import get_logger, setup_logging, get_log_queue, shutdown_logging
from qtUI import ChangeL2DModelWindow
from live2d_support.model_catalog import Live2DModelOption
from live2d_support.character_forms import theater_default_model
from live2d_support.motion_capabilities import get_live2d_motion_capabilities
from live2d_support.model_normalizer import normalize_live2d_model_for_project
from live2d_support.runtime_adapter import detect_live2d_runtime_version
from live2d_support.theater_cast import TheaterCast, theater_opening_names
from ui_small_theater.multi_char_icons import set_button_icon, delete_message_icon, multi_char_icon
from ui_small_theater.multi_char_menu import fit_menu_to_contents
from ui_small_theater.multi_char_mode_bar import SceneModeBar
from ui_small_theater.multi_char_style import editor_font, mode_bar_stylesheet
from ui_small_theater.multi_char_playback_highlight import PlaybackHighlight
from ui_qt.components.change_ref_audio import ChangeReferenceAudioWindow
from ui_qt.app_icon import application_icon

logger = get_logger(__name__)
faulthandler.enable(open("faulthandler_log.txt", "w"), all_threads=True)


# 将你的主题色定义为变量，方便微调
THEME_COLOR = "#7799CC"        # 祥子蓝（主色）
THEME_COLOR_HOVER = "#88AADD"  # 悬停亮色
THEME_COLOR_PRESSED = "#5E7FA8"# 按下深色
BG_COLOR = "#F0F4F9"           # 模拟 Win11 Mica 材质的淡灰蓝背景（比之前的E6F2FF稍微灰一点，更耐看）
TEXT_COLOR = "#333333"         # 主要文字深灰
SUB_TEXT_COLOR = "#5F6368"     # 次要文字

fluent_css = f"""
/* ================= 1. 全局背景与字体 ================= */
QWidget {{
    background-color: {BG_COLOR};
    color: {TEXT_COLOR};
}}

QDialog {{
    background-color: {BG_COLOR};
    color: #7799CC;
}}
/* ================= 2. 卡片化容器 (GroupBox & Dialog) ================= */
/* Fluent 风格的核心：白色悬浮卡片 */
QGroupBox{{
    background-color: #FFFFFF; /* 纯白背景 */
    border: 1px solid #E5E5E5; /* 极细的灰色边框 */
    border-radius: 8px;        /* 较大的圆角 */
}}

QGroupBox {{
    margin-top: 24px; /* 留出标题空间 */
}}

QGroupBox::title {{
    subcontrol-origin: margin;
    subcontrol-position: top left;
    left: 10px;
    top: 5px;
    color: {THEME_COLOR};
    background-color: transparent;
}}

/* ================= 3. 输入框 (ChatDisplay & Messages) ================= */
/* 模拟 WinUI 输入框：底部有一条强调线 */
QTextBrowser, QLineEdit, QTextEdit, QPlainTextEdit {{
    background-color: #FFFFFF;
    border: 1px solid #E0E0E0;
    border-bottom: 2px solid #D1D1D1; /* 底部稍微深一点 */
    border-radius: 4px;
    padding: 8px;
    color: {TEXT_COLOR};
}}

/* 悬停状态：背景变灰白 */
QTextBrowser:hover, QLineEdit:hover, QTextEdit:hover, QPlainTextEdit:hover {{
    background-color: #FDFDFD;
    border-bottom: 2px solid {THEME_COLOR}; /* 悬停时底部变蓝 */
}}

/* 聚焦状态：全边框高亮 */
QTextBrowser:focus, QLineEdit:focus, QTextEdit:focus, QPlainTextEdit:focus {{
    background-color: #FFFFFF;
    border: 2px solid {THEME_COLOR}; /* 激活时全蓝 */
}}

QComboBox {{
    background-color: #FFFFFF;
    border: 1px solid #E0E0E0;
    border-bottom: 2px solid #D1D1D1;
    border-radius: 4px;
    color: {TEXT_COLOR};
    padding: 6px 28px 6px 10px;
    min-height: 24px;
}}

QComboBox:hover {{
    background-color: #FDFDFD;
    border-bottom: 2px solid {THEME_COLOR};
}}

QComboBox:focus {{
    background-color: #FFFFFF;
    border: 2px solid {THEME_COLOR};
}}

QComboBox::drop-down {{
    subcontrol-origin: padding;
    subcontrol-position: top right;
    width: 26px;
    border: none;
    background: transparent;
}}

QComboBox::down-arrow {{
    image: none;
    width: 0;
    height: 0;
    border-left: 5px solid transparent;
    border-right: 5px solid transparent;
    border-top: 6px solid #6D7B8D;
    margin-right: 8px;
}}

/* 下拉列表容器 */
QComboBox QAbstractItemView {{
    background-color: #FFFFFF;
    border: 1px solid #E0E0E0;
    border-radius: 4px;
    padding: 4px;
    outline: none; /* 去掉虚线框 */
    margin-top: 4px; /* 与输入框拉开一点距离 */
}}

/* 下拉列表项 */
QComboBox QAbstractItemView::item {{
    height: 32px; /* 增加高度 */
    border-radius: 4px; /* 圆角项 */
    padding-left: 8px;
    color: {TEXT_COLOR};
    background-color: transparent;
}}

/* 下拉列表项悬停/选中 */
QComboBox QAbstractItemView::item:hover, 
QComboBox QAbstractItemView::item:selected {{
    background-color: #E9F1FB; /* 浅蓝色背景 */
    color: {THEME_COLOR_PRESSED};
    border: none;
}}

/* ================= 4. 按钮 (普通次要按钮) ================= */
/* 模拟 WinUI Standard Button */
QPushButton {{
    background-color: #FFFFFF;
    border: 1px solid #D0D0D0;
    border-bottom: 1px solid #C0C0C0; /* 底部厚一点模拟立体感 */
    border-radius: 4px;
    color: {THEME_COLOR};
    padding: 5px 15px;
}}

QPushButton:hover {{
    background-color: #F9F9F9;
    border-color: #C0C0C0;
}}

QPushButton:pressed {{
    background-color: #F0F0F0;
    border-top: 1px solid #C0C0C0; /* 按下时阴影反转 */
    border-bottom: 1px solid #D0D0D0;
    color: {SUB_TEXT_COLOR};
}}

/* ================= 5. 强调按钮 (Primary Button) ================= */
QPushButton#PrimaryBtn {{
    background-color: {THEME_COLOR};
    color: #FFFFFF;
    border: 1px solid {THEME_COLOR};
    border-bottom: 1px solid {THEME_COLOR_PRESSED};
}}

QPushButton#PrimaryBtn:hover {{
    background-color: {THEME_COLOR_HOVER};
    border: 1px solid {THEME_COLOR_HOVER};
}}

QPushButton#PrimaryBtn:pressed {{
    background-color: {THEME_COLOR_PRESSED};
    border: 1px solid {THEME_COLOR_PRESSED};
    padding-top: 7px; /* 微妙的位移 */
}}

/* ================= 6. 工具栏按钮 (透明按钮) ================= */
QToolButton {{
    background-color: transparent;
    border: none;
    border-radius: 4px;
}}

QToolButton:hover {{
    background-color: rgba(0, 0, 0, 0.05); /* 极淡的灰色背景 */
}}

QToolButton:pressed {{
    background-color: rgba(0, 0, 0, 0.08);
}}

QPushButton:checked {{
    background-color: #7799CC; /* 变成主题色 */
    color: #FFFFFF;            /* 文字变白 */
    border: 1px solid #7799CC;
}}

/* 3. 选中状态下的悬停 (可选) */
/* 防止鼠标放上去时颜色变回去了，保持浅蓝色 */
QPushButton:checked:hover {{
    background-color: #88AADD; 
    border: 1px solid #88AADD;
}}

/* ================= 7. 滚动条 (模拟 Win11 细条) ================= */
QScrollBar:vertical {{
    border: none;
    background: transparent;
    width: 8px; /* 很细 */
    margin: 0px;
}}

QScrollBar::handle:vertical {{
    background: #C0C0C0;
    min-height: 20px;
    border-radius: 4px; /* 胶囊形状 */
}}

QScrollBar::handle:vertical:hover {{
    background: #A0A0A0;
}}

QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
    height: 0px; /* 隐藏上下箭头 */
}}

QScrollBar:horizontal {{
    border: none;
    background: transparent;
    height: 8px;
    margin: 0px;
}}

QScrollBar::handle:horizontal {{
    background: #C0C0C0;
    min-width: 20px;
    border-radius: 4px;
}}

QScrollBar::handle:horizontal:hover {{
    background: #A0A0A0;
}}

QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{
    width: 0px;
}}

QListWidget {{
    background-color: #FFFFFF;
    border: 1px solid #E0E0E0;
    border-radius: 6px;
    padding: 4px;
}}

QListWidget::item {{
    border: 1px solid transparent;
    border-radius: 6px;
    padding: 8px;
    margin: 2px 0px;
}}

QListWidget::item:hover {{
    background: #F3F7FC;
}}

QListWidget::item:selected {{
    background: #DDE9F8;
    border: 1px solid #B3D1F2;
    color: #2E4A6B;
}}

QMenu {{
    background: #FFFFFF;
    border: 1px solid #E0E0E0;
    padding: 4px;
}}

QMenu::item {{
    padding: 6px 16px;
    border-radius: 4px;
}}

QMenu::item:selected {{
    background: #E9F1FB;
}}

QLabel {{

background-color: transparent; /* 标签背景透明 */

border: none; /* 确保没有边框 */

padding: 5px 0; /* 增加内边距，使标签不显得拥挤 */

color:{THEME_COLOR}

}}

QSlider::groove:horizontal {{
    /* 滑槽背景 */
    border: 1px solid #B3D1F2;  /* 使用边框色作为滑槽边框 */
    height: 8px;
    background: #D0E2F0;       /* 使用浅色背景 */
    margin: 2px 0;
    border-radius: 4px;
}}

QSlider::handle:horizontal {{
    /* 滑块手柄 */
    background: #7FB2EB;       /* 使用按钮的亮蓝色 */
    border: 1px solid #4F80E0;
    width: 16px;
    margin: -4px 0;            /* 垂直方向上的偏移，使手柄在滑槽上居中 */
    border-radius: 8px;        /* 使手柄成为圆形 */
}}

QSlider::handle:horizontal:hover {{
    /* 鼠标悬停时的手柄颜色 */
    background: #3FB2EB;       /* 使用按钮的 hover 亮色 */
    border: 1px solid #3F60D0;
}}

QSlider::sub-page:horizontal {{
    /* 进度条（已滑过部分） */
    background: #AACCFF;       /* 使用一个中间的蓝色，比滑槽背景深，比手柄浅 */
    border-radius: 4px;
    margin: 2px 0;
}}

/* ================= 8.工具提示 ================= */
QToolTip {{
    background-color: #FFFFFF;
    color: {TEXT_COLOR};
    border: 1px solid #E0E0E0;
    border-radius: 4px;
    padding: 4px;
}}
"""

class CommunicateThreadMessages(QThread):
    message_signal=pyqtSignal(str)
    def __init__(self,message_queue):
        super().__init__()
        self.message=''
        self.message_queue=message_queue

    def run(self):
        while True:
            try:
                self.message=self.message_queue.get()
            except (ValueError, EOFError):
                # Queue closed
                break
            if self.message=='EXIT':
                break
            self.message_signal.emit(self.message)


class CommunicateThreadDP2QT(QThread):
    response_signal = pyqtSignal(str)

    def __init__(self, dp2qt_queue):
        super().__init__()
        self.dp2qt_queue = dp2qt_queue

    def run(self):
        while True:
            try:
                data = self.dp2qt_queue.get()
            except EOFError:
                break
            if data=='EXIT':
                break
            self.response_signal.emit(data)

class DisplayTalkText(QThread):
    talk_text_signal=pyqtSignal(dict)
    stage_closed = pyqtSignal()
    def __init__(self,tell_qt_this_turn_finish_queue):
        """建立唯一舞台回执消费者，区分正常消息和前台退出。"""
        super().__init__()
        self.tell_qt_this_turn_finish_queue=tell_qt_this_turn_finish_queue

    def run(self):
        """持续传回舞台事件，进程退出通知编辑器保留草稿。"""
        while True:
            x=self.tell_qt_this_turn_finish_queue.get()
            if x=='EXIT':
                self.stage_closed.emit()
                break
            self.talk_text_signal.emit(x)


def theater_voice_options(owner, character):
    """按稳定角色 ID 读取本窗口的最新合成设置，未设置时沿用合成器默认值。"""
    return getattr(owner, "_theater_voice_options", {}).get(character.character_folder_name, {})


class WaitUntilAudioGenModuleSynthesisComplete(QThread):
    synthesis_complete_signal = pyqtSignal(list)
    synthesis_failed_signal = pyqtSignal(str)
    def __init__(self, audio_gen_module, char_texts_list, character, sakiko_state, audio_language_choice,
                 char_emotions_list=None, generation_options=None):
        super().__init__()
        self.audio_gen_module = audio_gen_module
        self.char_texts_list = char_texts_list
        self.character = character
        self.sakiko_state = sakiko_state
        self.audio_language_choice = audio_language_choice
        self.char_emotions_list = char_emotions_list or []
        self.generation_options = dict(generation_options or {})

    def run(self):
        """合成角色台词并返回音频，异常时报告失败以保留旧剧本。"""
        try:
            self.synthesize()
        except Exception:
            logger.exception("小剧场语音合成失败")
            self.synthesis_failed_signal.emit("语音合成失败，原剧本已保留。")

    def synthesize(self):
        """依次合成角色台词，全部完成后发送结果。"""
        char_text_audio_path_list = []
        for index, text in enumerate(self.char_texts_list):
            emotion = self.char_emotions_list[index] if index < len(self.char_emotions_list) else None
            char_text_audio_path_list.append(
                self.audio_gen_module.generate_audio_for_character_sync(
                    text,
                    self.character,
                    self.sakiko_state,
                    self.audio_language_choice,
                    emotion=emotion,
                    generation_options=self.generation_options,
                )
            )
        self.synthesis_complete_signal.emit(char_text_audio_path_list)


class DragDropListWidget(QListWidget):
    """
    一个启用拖拽排序，且在拖拽后发出信号的 QListWidget 子类。
    """
    order_changed = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setDragDropMode(QListView.DragDropMode.InternalMove)

    def dropEvent(self, event):
        super().dropEvent(event)
        self.order_changed.emit()  # 在拖拽完成后发出信号


class MoreInfoDialog(QDialog):
    """编辑小剧场场景和角色细节配置的对话框。"""

    info_committed = pyqtSignal(dict)

    def __init__(self, char_name_0: str, char_name_1: str, initial_meta: Dict[str, Any], parent=None, replacing=False):
        """展示设定副本，只有开始生成才提交；取消不改变设定或剧本。"""
        super().__init__(parent)
        self.setWindowTitle("写一些细节信息，引导大模型生成更符合预期的剧本吧（也可以都不填")
        self.screen = QDesktopWidget().screenGeometry()
        self.resize(int(0.35 * self.screen.width()), int(0.5 * self.screen.height()))

        # 主布局，增加更大的内边距
        main_layout = QVBoxLayout()
        main_layout.setContentsMargins(25, 20, 25, 25)
        main_layout.setSpacing(15)

        # --- 角色 0 配置块 ---
        group_0 = QGroupBox(f" 关于角色：{char_name_0} ")
        layout_0 = QVBoxLayout(group_0)
        layout_0.setContentsMargins(20, 30, 20, 20)

        # 说话风格
        h_layout_0_1 = QHBoxLayout()
        h_layout_0_1.addWidget(QLabel("说话风格:"), 1)
        self.char_0_talk_style = QLineEdit()
        self.char_0_talk_style.setPlaceholderText(f"如：素世面对爱音时带点不耐烦，但很关心")
        h_layout_0_1.addWidget(self.char_0_talk_style, 4)
        layout_0.addLayout(h_layout_0_1)

        # 互动细节
        h_layout_0_2 = QHBoxLayout()
        h_layout_0_2.addWidget(QLabel("互动细节:"), 1)
        self.char_0_inter_details = QLineEdit()
        self.char_0_inter_details.setPlaceholderText(f"如：称爱音为'あのんちゃん'（小爱音）")
        h_layout_0_2.addWidget(self.char_0_inter_details, 4)
        layout_0.addLayout(h_layout_0_2)

        main_layout.addWidget(group_0)

        # --- 角色 1 配置块 ---
        group_1 = QGroupBox(f" 关于角色：{char_name_1} ")
        layout_1 = QVBoxLayout(group_1)
        layout_1.setContentsMargins(20, 30, 20, 20)

        h_layout_1_1 = QHBoxLayout()
        h_layout_1_1.addWidget(QLabel("说话风格:"), 1)
        self.char_1_talk_style = QLineEdit()
        self.char_1_talk_style.setPlaceholderText("如：活泼开朗，有元气")
        h_layout_1_1.addWidget(self.char_1_talk_style, 4)
        layout_1.addLayout(h_layout_1_1)

        h_layout_1_2 = QHBoxLayout()
        h_layout_1_2.addWidget(QLabel("互动细节:"), 1)
        self.char_1_inter_details = QLineEdit()
        self.char_1_inter_details.setPlaceholderText(f"如：叫素世为'そよりん'（soyorin）")
        h_layout_1_2.addWidget(self.char_1_inter_details, 4)
        layout_1.addLayout(h_layout_1_2)

        main_layout.addWidget(group_1)

        # --- 情境配置 ---
        group_sit = QGroupBox(" 对话发生的情境/话题 ")
        layout_sit = QVBoxLayout(group_sit)
        self.situation_input = QLineEdit()
        self.situation_input.setPlaceholderText("比如：傍晚乐队练习结束，两人一起走在回家的路上...")
        layout_sit.addWidget(self.situation_input)
        main_layout.addWidget(group_sit)

        if replacing:
            warning = QLabel("生成成功后将替换当前剧本，包括音频与演出编排。\n点击左下角取消或生成失败会保留原剧本。")
            warning.setWordWrap(True)
            warning.setStyleSheet("color: #D9534F;")
            main_layout.addWidget(warning)
        self.auto_synthesize_audio = QCheckBox("拿到剧本后立即合成所有音频")
        self.auto_synthesize_audio.setToolTip("勾选后将花费更多时间来进行语音合成，一步到位。\n如果不勾选，将直接展示无声的剧本，之后你也能够一键补全所有未合成的音频。")
        self.auto_synthesize_audio.setStyleSheet("color: #7799CC")
        self.auto_synthesize_audio.setChecked(True)
        main_layout.addWidget(self.auto_synthesize_audio)
        buttons = QHBoxLayout()
        cancel_btn = QPushButton("取消")
        cancel_btn.clicked.connect(self.reject)
        buttons.addWidget(cancel_btn)
        self.commit_btn = QPushButton("开始生成！")
        self.commit_btn.setToolTip("约消耗 1.2w-1.5w token")
        self.commit_btn.clicked.connect(self.commit_info)
        self.commit_btn.setObjectName("PrimaryBtn")
        buttons.addWidget(self.commit_btn)
        main_layout.addLayout(buttons)

        self.setLayout(main_layout)

        # 针对性的 QSS 美化
        self.setStyleSheet(fluent_css)
        self.initial_meta = copy.deepcopy(initial_meta) if isinstance(initial_meta, dict) else {}
        character_0 = self.initial_meta.get("character_0", {})
        character_1 = self.initial_meta.get("character_1", {})

        self.char_0_talk_style.setText(character_0.get("talk_style", ""))
        self.char_0_inter_details.setText(character_0.get("interaction_details", ""))
        self.char_1_talk_style.setText(character_1.get("talk_style", ""))
        self.char_1_inter_details.setText(character_1.get("interaction_details", ""))
        self.situation_input.setText(self.initial_meta.get("situation", ""))

    def commit_info(self) -> None:
        """仅提交草稿；主界面保存并成功投递请求后才关闭窗口。"""
        if not self.commit_btn.isEnabled():
            return
        self.commit_btn.setEnabled(False)
        payload = {
            "character_0": {
                "talk_style": self.char_0_talk_style.text(),
                "interaction_details": self.char_0_inter_details.text(),
            },
            "character_1": {
                "talk_style": self.char_1_talk_style.text(),
                "interaction_details": self.char_1_inter_details.text(),
            },
            "situation": self.situation_input.text(),
        }
        self.info_committed.emit(payload)


class ElementEditorDialog(QDialog):
    def __init__(self, data_dict, parent=None):
        super().__init__(parent)
        self.setWindowTitle("修改对话数据")
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowContextHelpButtonHint)
        self.data = data_dict  # 引用传递，直接改这个字典

        layout = QFormLayout(self)

        # === 创建输入框 ===
        self.char_name_edit = QLineEdit(self.data.get('character_name', ''))
        self.char_name_edit.setEnabled(False)
        self.text_edit = QLineEdit(self.data.get('text', ''))
        self.translation_edit = QLineEdit(self.data.get('translation', ''))
        self.emotion_edit=QLineEdit(self.data.get('emotion', ''))
        self.emotion_edit.setEnabled(False)


        layout.addRow("角色名:", self.char_name_edit)
        layout.addRow("文本内容:", self.text_edit)
        layout.addRow("翻译:", self.translation_edit)
        layout.addRow("情感标签:", self.emotion_edit)

        # === 确认/取消按钮 ===
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addRow(buttons)

    def get_new_data(self):
        """返回修改后的字典"""
        return {
            **self.data,
            "character_name": self.data.get('character_name', ''),
            "text": self.text_edit.text(),
            "emotion": self.emotion_edit.text(),
            "translation": self.translation_edit.text(),
            "audio_path": self.data.get("audio_path", "")
        }


class InteractiveChatBrowser(QTextBrowser):
    # 定义一个信号：当用户点击"编辑"时，发送该链接对应的索引号
    edit_signal = pyqtSignal(int)
    regenerate_signal=pyqtSignal(int)
    performance_signal = pyqtSignal(int)
    auto_from_signal = pyqtSignal(int)
    delete_signal = pyqtSignal(int)
    insert_signal = pyqtSignal(int, bool)

    def __init__(self, parent=None):
        """菜单打开和命令执行各自检查舞台状态，避免旧菜单绕过互斥。"""
        super().__init__(parent)
        self.playback_available = lambda: False

    def contextMenuEvent(self, event):
        """为台词链接提供播放、语音重生成、编排及增删入口。"""
        # 1. 获取鼠标位置下的链接地址
        # anchorAt 是 Qt 5.10+ 引入的，非常方便
        link = self.anchorAt(event.pos())

        # 2. 如果鼠标底下有链接，且是我们定义的 "replay:" 格式
        if link and link.startswith("replay:"):
            # 创建右键菜单
            menu = QMenu(self)

            auto_action = menu.addAction(multi_char_icon("play"), "从此句自动播放")
            auto_action.setEnabled(self.playback_available())

            performance_action = menu.addAction(multi_char_icon("clapperboard"), "演出编排")

            # 添加 "重新播放" 动作 (可选)
            regen_action = menu.addAction(multi_char_icon("audio"), "重新生成这条音频")
            insert_menu = menu.addMenu(multi_char_icon("add"), "添加台词")
            insert_menu.setEnabled(self.playback_available())
            insert_before = insert_menu.addAction(multi_char_icon("previous"), "本句之前")
            insert_after = insert_menu.addAction(multi_char_icon("next"), "本句之后")
            menu.addSeparator()
            delete_action = menu.addAction(delete_message_icon(), "删除本句")
            delete_action.setEnabled(self.playback_available())

            # 显示菜单并等待用户选择
            fit_menu_to_contents(menu)
            action = menu.exec_(self.mapToGlobal(event.pos()))

            # 解析索引 ID
            try:
                index = int(link.split(":")[1])

                if action == regen_action:
                    self.regenerate_signal.emit(index)
                elif action == performance_action:
                    self.performance_signal.emit(index)
                elif action == auto_action:
                    self.auto_from_signal.emit(index)
                elif action == delete_action:
                    self.delete_signal.emit(index)
                elif action == insert_before or action == insert_after:
                    self.insert_signal.emit(index, action == insert_after)

            except ValueError:
                pass
        else:
            # 如果点的不是链接，就显示默认的菜单（复制、全选等）
            super().contextMenuEvent(event)


class NewTheaterChatDialog(QDialog):
    def __init__(self, character_list, parent=None):
        super().__init__(parent)
        self.setWindowTitle("新建小剧场对话")
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowContextHelpButtonHint)
        self.character_list = character_list

        screen = QDesktopWidget().screenGeometry()
        self.resize(int(screen.width() * 0.28), int(screen.height() * 0.34))

        layout = QVBoxLayout(self)

        form = QFormLayout()
        self.chat_name_edit = QLineEdit()
        self.chat_name_edit.setPlaceholderText("可选，例如：雨夜车站偶遇")

        # 一个角色的下拉选择框，列出所有角色供选择
        self.char_0_combo = QComboBox()
        self.char_1_combo = QComboBox()

        #修复 macOS 下原生弹窗样式问题（Windows 下不存在此问题，但该修复也不会有负面作用）
        # 设置 QListView 作为视图，强制使用 Qt 自绘而非 macOS 原生弹窗
        self.char_0_combo.setView(QListView())
        self.char_1_combo.setView(QListView())

        # 设置 ItemDelegate 可以让项高度等样式生效更稳定（可选，但推荐）
        self.char_0_combo.setItemDelegate(QStyledItemDelegate())
        self.char_1_combo.setItemDelegate(QStyledItemDelegate())

        for char_obj in self.character_list:
            self.char_0_combo.addItem(char_obj.character_name)
            self.char_1_combo.addItem(char_obj.character_name)
        if self.char_1_combo.count() > 1:
            self.char_1_combo.setCurrentIndex(1)

        self.scene_edit = QTextEdit()
        self.scene_edit.setPlaceholderText("请输入本次小剧场的场景设定（可选）")
        self.scene_edit.setMinimumHeight(int(screen.height() * 0.11))

        form.addRow("对话名称", self.chat_name_edit)
        form.addRow("角色 A", self.char_0_combo)
        form.addRow("角色 B", self.char_1_combo)
        form.addRow("场景设定", self.scene_edit)
        layout.addLayout(form)

        button_box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        button_box.button(QDialogButtonBox.Ok).setText("创建")
        button_box.button(QDialogButtonBox.Cancel).setText("取消")
        button_box.accepted.connect(self._try_accept)
        button_box.rejected.connect(self.reject)
        layout.addWidget(button_box)

        self.setStyleSheet(fluent_css)

    def _try_accept(self):
        if self.char_0_combo.currentText() == self.char_1_combo.currentText():
            QMessageBox.warning(self, "提示", "请为小剧场选择两名不同角色")
            return
        self.accept()

    def get_payload(self):
        char_0 = self.char_0_combo.currentText()
        char_1 = self.char_1_combo.currentText()
        scene = self.scene_edit.toPlainText().strip()
        name = self.chat_name_edit.text().strip() or f"{char_0}与{char_1}的对话"
        return {
            "name": name,
            "characters": [char_0, char_1],
            "scene": scene,
        }


class SettingsDialog(QDialog):
    def __init__(self, parent, character_names: List[str], screen_geo, audio_gen_module, *, editor=None):
        """构建主界面和编排器共用的小剧场设置。"""
        super().__init__(editor.resource_window if editor is not None else parent)
        self.setObjectName("multiCharSettingsDialog")
        self.setWindowTitle("小剧场设置")
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowContextHelpButtonHint)
        font = editor_font(parent)
        self.setFont(font)
        font_pixels = font.pixelSize()
        self.editor = editor
        self.audio_gen_module = audio_gen_module
        # 当前小剧场使用的角色列表（字符串列表）
        self.character_names = character_names
        # 所有的角色信息
        self.all_characters = character.GetCharacterAttributes().character_class_list if editor is None else ()
        if screen_geo:
            self.resize(int(screen_geo.width() * 0.3), int(screen_geo.height() * 0.35))
        else:
            self.resize(400, 300)

        # 引用父窗口
        self.parent_gui = parent

        # Qt 样式会重置子控件的继承字体，因此在面板范围内同时指定字号。
        self.setStyleSheet(fluent_css + "\n"
                           "QDialog#multiCharSettingsDialog, QDialog#multiCharSettingsDialog QWidget "
                           f"{{ font-size: {font_pixels}px; }}")

        layout = QVBoxLayout()

        btn_h = int(screen_geo.height() * 0.04) if screen_geo else 35
        self.model_button_height = btn_h
        self.sakiko_group = QGroupBox("祥子的状态")
        sakiko_layout = QGridLayout()

        self.btn_sakiko_state = QPushButton("切换黑/白祥")
        self.btn_sakiko_state.setMinimumHeight(btn_h)

        self.btn_sakiko_model = QPushButton("面具")
        self.btn_sakiko_model.setMinimumHeight(btn_h)

        sakiko_layout.addWidget(self.btn_sakiko_state, 0, 0)
        sakiko_layout.addWidget(self.btn_sakiko_model, 0, 1)
        self.sakiko_group.setLayout(sakiko_layout)
        layout.addWidget(self.sakiko_group)

        self.live2d_group = QGroupBox("Live2D 模型切换")
        self.model_layout = QGridLayout(self.live2d_group)
        layout.addWidget(self.live2d_group)

        live2d_render_group = QGroupBox("Live2D 设置", self)
        live2d_render_layout_top = QVBoxLayout(live2d_render_group)
        live2d_render_layout = QHBoxLayout()
        current_fps = self.parent_gui.get_current_l2d_fps() if self.parent_gui else 60
        self.btn_live2d_fps = QPushButton(f"Live2D渲染帧率：{current_fps}")
        self.btn_live2d_fps.setMinimumHeight(btn_h)
        self.label_model_move_info=QLabel("Tip: 右键点击角色模型可进行移动/缩放操作")
        self.btn_set_bgm = QPushButton("设置背景音乐")
        self.btn_set_bgm.setMinimumHeight(btn_h)
        self.btn_motion_facing = QPushButton(self.parent_gui.motion_facing_mode_button_text() if self.parent_gui else "对话朝向：正常")
        self.btn_motion_facing.setMinimumHeight(btn_h)
        live2d_render_layout.addWidget(self.btn_live2d_fps)
        live2d_render_layout.addWidget(self.btn_motion_facing)
        live2d_render_layout_top.addLayout(live2d_render_layout)
        subtitle_layout = QHBoxLayout()
        subtitle_label = QLabel("字幕显示", live2d_render_group)
        row_spacing = max(8, round(font_pixels * 0.6))
        live2d_render_layout_top.setSpacing(row_spacing)
        subtitle_layout.setSpacing(row_spacing)
        subtitle_layout.addWidget(subtitle_label)
        self.subtitle_mode_group = QButtonGroup(self)
        self.subtitle_modes = SceneModeBar(self.subtitle_mode_group)
        self.subtitle_modes.setObjectName("multiCharSubtitleModes")
        self.subtitle_buttons = {}
        for label, mode in (("仅原文", "original"), ("仅翻译", "translation"), ("原文与翻译", "both")):
            button = QToolButton()
            button.setObjectName("multiCharSubtitleMode")
            button.setText(label)
            button.setCheckable(True)
            button.setCursor(Qt.PointingHandCursor)
            button.setProperty("subtitleMode", mode)
            self.subtitle_mode_group.addButton(button)
            self.subtitle_buttons[mode] = button
            self.subtitle_modes.layout().addWidget(button)
        subtitle_mode = d_sakiko_config.multi_char_subtitle_mode.value
        self.subtitle_buttons.get(subtitle_mode, self.subtitle_buttons["both"]).setChecked(True)
        self.subtitle_mode_group.buttonClicked.connect(self.change_subtitle_mode)
        subtitle_layout.addWidget(self.subtitle_modes)
        subtitle_layout.addStretch()
        live2d_render_layout_top.addLayout(subtitle_layout)
        live2d_render_layout_top.addWidget(self.label_model_move_info)
        layout.addWidget(live2d_render_group)

        self.voice_group = QGroupBox("语音合成管理")
        self.voice_layout = QHBoxLayout(self.voice_group)
        if not hasattr(parent, "_theater_voice_options"):
            parent._theater_voice_options = {}
        self.role_entries = None
        layout.addWidget(self.voice_group)

        more_function_group=QGroupBox("更多高级设置")
        more_function_layout=QVBoxLayout()
        btn_open_global_settings=QPushButton("大模型/启动参数配置")
        btn_open_motion_editor=QPushButton("编辑角色的动作表情")
        btn_open_global_settings.clicked.connect(self.open_global_settings)
        btn_open_motion_editor.clicked.connect(self.open_motion_editor)
        more_function_layout.addWidget(btn_open_global_settings)
        more_function_layout.addWidget(btn_open_motion_editor)
        more_function_group.setLayout(more_function_layout)
        layout.addWidget(more_function_group)

        bgm_volume_layout=QHBoxLayout()
        self.bgm_volume_label=QLabel(f"BGM音量调节：{self.parent_gui._bgm_volume}")
        self.bgm_volume_slider=QSlider(Qt.Horizontal)
        self.bgm_volume_slider.setRange(0,100)
        self.bgm_volume_slider.setValue(self.parent_gui._bgm_volume)
        self.bgm_volume_slider.valueChanged.connect(self.change_bgm_volume)
        bgm_volume_layout.addWidget(self.bgm_volume_label)
        bgm_volume_layout.addWidget(self.bgm_volume_slider)
        bgm_volume_layout.addWidget(self.btn_set_bgm)
        layout.addLayout(bgm_volume_layout)

        self.setLayout(layout)
        subtitle_style = mode_bar_stylesheet(font_pixels, text_color=THEME_COLOR)
        self.subtitle_modes.setStyleSheet(subtitle_style)
        # 白色滑块使用同一套规则，覆盖设置面板继承的通用底色。
        self.subtitle_modes.highlight.setStyleSheet(subtitle_style)

        self.btn_sakiko_state.clicked.connect(parent.convert_sakiko_state)
        self.btn_live2d_fps.clicked.connect(self.change_l2d_fps)
        self.btn_set_bgm.clicked.connect(parent.set_bgm)
        self.btn_motion_facing.clicked.connect(self.change_motion_facing_mode)
        if editor is None:
            self.btn_sakiko_model.setMenu(parent.create_mask_menu())
        else:
            for button in (self.btn_sakiko_state, self.btn_sakiko_model, self.btn_motion_facing, self.btn_set_bgm):
                button.setEnabled(False)
                button.setToolTip("退出编排后可调整")
                button.setStyleSheet("QPushButton:disabled { color: #A6B3C7; }")
            self.btn_set_bgm.setToolTip("在编排器场景配置中切换 BGM")
        self.refresh_roles()

    def refresh_roles(self):
        """主界面允许全剧换装，编排器和语音卡沿用当前两席。"""
        editor = self.editor
        if editor is not None and editor.roster is not None:
            roster = editor.roster
            cast = editor.current_cast()
        elif editor is None and hasattr(self.parent_gui, "theater_cast") and self.parent_gui.current_chat is not None:
            roster = self.parent_gui.theater_cast(self.parent_gui.current_chat)
            cast = roster.opening
        else:
            roster = None
        if roster is not None:
            entries = [(role, roster.label(role), roster.characters.get(role)) for role in cast if role]
        else:
            by_name = {char.character_name: char for char in self.all_characters}
            entries = [(by_name[name].character_folder_name, name, by_name[name])
                       for name in self.character_names if name in by_name]
        models = entries
        if editor is None and roster is not None:
            models = [(role, roster.label(role), roster.characters.get(role)) for role in roster.model_role_ids()]
        if (models, entries) == self.role_entries:
            return
        self.role_entries = (models, entries)

        for layout in (self.model_layout, self.voice_layout):
            while layout.count():
                widget = layout.takeAt(0).widget()
                widget.hide()
                widget.deleteLater()
        self.model_buttons = {}
        self.voice_cards = {}
        columns = 2 if len(models) in (2, 4) else 3
        for index, (role, name, character_info) in enumerate(models):
            button = QPushButton(name)
            button.setMinimumHeight(self.model_button_height)
            button.setEnabled(character_info is not None)
            if character_info is None:
                button.setToolTip("本机未安装此角色")
            else:
                button.clicked.connect(lambda checked=False, target=role, label=name: self.change_live2d_model(target, label))
            self.model_buttons[role] = button
            self.model_layout.addWidget(button, index // columns, index % columns)
        for role, name, voice in entries:
            if voice is not None:
                card = self.build_voice_card(name, voice)
                self.voice_cards[role] = card
                self.voice_layout.addWidget(card, 1)
        self.live2d_group.setVisible(bool(self.model_buttons))
        self.voice_group.setVisible(bool(self.voice_cards))
        self.sakiko_group.setVisible("sakiko" in self.voice_cards)
        self.refresh_motion_facing_button()

    def build_voice_card(self, name, voice_character):
        """让同一角色在切句或换位后继续使用当前会话的合成参数。"""
        options = self.parent_gui._theater_voice_options.setdefault(
            voice_character.character_folder_name,
            {
                "speed_factor": self.audio_gen_module.speed,
                "fragment_interval": self.audio_gen_module.pause_second,
            },
        )
        card = QGroupBox(name, self)
        card_layout = QVBoxLayout(card)
        parameters = (
            (
                "语速", "speed_factor", 60, 140, "",
                "调整角色说话的语速，数值越大语速越快。",
            ),
            (
                "句间停顿时间", "fragment_interval", 10, 80, " s",
                "控制一次合成音频中，语气间的停顿时长。",
            ),
        )
        for title, key, minimum, maximum, unit, tooltip in parameters:
            label = QLabel(card)
            slider = QSlider(Qt.Horizontal, card)
            slider.setRange(minimum, maximum)
            slider.setValue(round(options[key] * 100))
            label.setText(f"{title}：{slider.value() / 100:.2f}{unit}")
            label.setToolTip(tooltip)
            slider.setToolTip(tooltip)
            # 固定当前角色和参数，避免循环闭包把两张卡片绑定到同一项。
            slider.valueChanged.connect(
                lambda value, target=options, field=key: target.__setitem__(field, value / 100)
            )
            slider.valueChanged.connect(
                lambda value, target=label, text=title, suffix=unit: target.setText(
                    f"{text}：{value / 100:.2f}{suffix}"
                )
            )
            card_layout.addWidget(label)
            card_layout.addWidget(slider)
        reference_button = QPushButton("配置参考音频", card)
        reference_button.clicked.connect(lambda: self.configure_reference_audio(voice_character))
        card_layout.addWidget(reference_button)
        return card

    def configure_reference_audio(self, voice):
        dialog = ChangeReferenceAudioWindow(
            voice, self.audio_gen_module, QWidget.screen(self).availableGeometry(), parent=self,
        )
        dialog.exec_()
        dialog.deleteLater()

    def open_global_settings(self) -> None:
        """启动大模型和启动参数配置界面，并关闭小剧场设置窗口。"""
        import subprocess

        try:
            subprocess.Popen([sys.executable, "dsakiko_configuration.py", "DSakikoConfigArea"])
        except Exception:
            logger.exception("启动配置窗口失败")
        self.close()

    def open_motion_editor(self) -> None:
        """启动角色动作表情编辑器，并关闭小剧场设置窗口。"""
        import subprocess

        try:
            subprocess.Popen([sys.executable, "live2d_viewer.py"])
        except Exception:
            logger.exception("启动 Live2D 动作编辑器失败")
        self.close()

    def refresh_motion_facing_button(self) -> None:
        """根据当前模型组合刷新动作朝向按钮的显隐和文案。"""
        self.btn_motion_facing.setText(self.parent_gui.motion_facing_mode_button_text())
        self.btn_motion_facing.setVisible(
            self.parent_gui.is_motion_facing_mode_available() if self.editor is None else len(self.model_buttons) == 2
        )

    def change_live2d_model(self, role, name):
        """打开指定演员的模型选择窗口，将结果绑定到打开时的剧本和形态。"""
        chat = self.editor.chat if self.editor is not None else self.parent_gui.current_chat
        if chat is None:
            return
        form = chat.get_character_form(role)
        dialog = ChangeL2DModelWindow(
            role,
            lambda option: self.parent_gui._on_live2d_model_changed(
                role, name, option, chat=chat, form=form, editor=self.editor),
            form=form,
        )
        dialog.setParent(self, dialog.windowFlags())
        dialog.exec_()
        dialog.deleteLater()

    def change_bgm_volume(self):
        value=self.bgm_volume_slider.value()
        self.parent_gui.set_bgm_volume(value)
        self.bgm_volume_label.setText(f"BGM音量调节：{value}")

    def change_subtitle_mode(self, button):
        """保存显示偏好，并通知舞台立即刷新字幕。"""
        mode = button.property("subtitleMode")
        if mode == d_sakiko_config.multi_char_subtitle_mode.value:
            return
        d_sakiko_config.set(d_sakiko_config.multi_char_subtitle_mode, mode)
        if self.parent_gui is not None:
            self.parent_gui.to_live2d_change_character_queue.put({
                "type": "set_subtitle_mode", "mode": mode,
            })

    def change_l2d_fps(self):
        if not self.parent_gui:
            return
        self.parent_gui.switch_l2d_fps()
        self.btn_live2d_fps.setText(f"Live2D渲染帧率：{self.parent_gui.get_current_l2d_fps()}")

    def change_motion_facing_mode(self) -> None:
        """切换小剧场 Live2D 动作朝向模式。"""
        if not self.parent_gui:
            return
        self.parent_gui.toggle_motion_facing_mode()
        self.btn_motion_facing.setText(self.parent_gui.motion_facing_mode_button_text())


class ViewerGUI(QWidget):
    def __init__(self,
                 characters,

                 qt2dp_queue,
                 message_queue,
                 dp2qt_queue,
                 audio_gen_module,
                 to_live2d_module_queue,
                 to_live2d_change_character_queue,
                 tell_qt_this_turn_finish_queue,
                 playback_idle_value=None,
                 ):
        """构建小剧场控制台、消息通道及共享舞台编排入口。"""
        super().__init__()
        self.playback_idle_value = playback_idle_value
        self._playback_revision = 0
        self._playback_session = ""
        self._playback_status = {"busy": True}
        self._playback_pending = set()
        self._playback_stage_available = True
        self._playback_blocked_reasons = set()
        self._editor_request = None

        self.setWindowTitle("数字小祥 小剧场")
        self.setWindowIcon(application_icon())
        self.screen = QDesktopWidget().screenGeometry()
        self.scr_w = self.screen.width()
        self.scr_h = self.screen.height()
        self.resize(int(0.4 * self.screen.width()), int(0.7 * self.screen.height()))
        self.l2d_fps_dict = {
            "current_fps": 1,
            "all_fps": [30, 60, 120],
        }

        self.chat_display = InteractiveChatBrowser()
        self._playback_highlight = PlaybackHighlight(self.chat_display)
        self.add_first_sentence_btn = QPushButton("＋ 添加第一句台词")
        self.add_first_sentence_btn.setCursor(Qt.PointingHandCursor)
        self.add_first_sentence_btn.setStyleSheet("""
            QPushButton { background: transparent; border: none; border-radius: 6px;
                          color: #7799CC; padding: 12px 20px; }
            QPushButton:hover { background: #D0E2F0; }
        """)
        self.add_first_sentence_btn.clicked.connect(lambda: self.insert_sentence(0, False))
        empty_layout = QVBoxLayout(self.chat_display.viewport())
        empty_layout.addWidget(self.add_first_sentence_btn, 0, Qt.AlignCenter)
        self.chat_display.setOpenExternalLinks(False)  # 禁止自动打开浏览器
        self.chat_display.setOpenLinks(False)
        self.chat_display.anchorClicked.connect(self.on_link_clicked)  # 绑定点击信号
        self.chat_display.edit_signal.connect(self.open_editor) #右键
        self.chat_display.regenerate_signal.connect(self.regenerate_audio)
        self.chat_display.performance_signal.connect(self.open_performance_editor)
        self.chat_display.auto_from_signal.connect(self.start_playback_from)
        self.chat_display.delete_signal.connect(self.delete_sentence)
        self.chat_display.insert_signal.connect(self.insert_sentence)
        self.chat_display.playback_available = self.playback_available
        self.performance_editor = None
        self._audio_regeneration = None
        self._audio_fill = None
        self._generation_context = None

        # 消息框高度自适应 (屏幕高度的 6%)
        self.messages_box = QTextBrowser()
        self.messages_box.setPlaceholderText("这里是消息提示框...")
        self.messages_box.setMaximumHeight(int(0.05 * self.scr_h))
        # 消息框样式微调：去掉边框，融入背景
        self.messages_box.setStyleSheet("""
                    QTextBrowser {
                        background: transparent; 
                        border: none; 
                        color: #7799CC; 
                        padding-left: 0px;
                        font-weight: bold;
                    }
                """)

        # === 2. 顶部工具栏 (Tool Bar) ===
        self.top_layout = QHBoxLayout()

        # 动态计算图标按钮大小 (屏幕高度的 4%)
        icon_btn_size = int(self.scr_h * 0.04)

        # 创建工具按钮的辅助函数
        def create_tool_btn(tooltip, callback):
            """创建沿用顶部工具栏尺寸和悬停样式的图标入口。"""
            btn = QToolButton()

            btn.setToolTip(tooltip)
            btn.clicked.connect(callback)
            btn.setFixedSize(icon_btn_size, icon_btn_size)
            btn.setIconSize(QSize(int(icon_btn_size * 0.6), int(icon_btn_size * 0.6)))  # 图标本身的大小
            # 工具栏按钮样式：平时透明，鼠标悬停变浅蓝
            btn.setStyleSheet("""
                        QToolButton { 
                            border: none; 
                            background: transparent; 
                            border-radius: 4px;
                        } 
                        QToolButton:hover { 
                            background-color: #D0E2F0; 
                        }
                        QToolButton:pressed {
                            background-color: #B3D1F2;
                        }
                    """)
            return btn

        self.play_bgm_btn=create_tool_btn("播放/暂停bgm",self.toggle_bgm)
        self.play_bgm_btn.setIcon(QIcon('./icons/music.png'))
        self.btn_save = create_tool_btn( "保存对话记录", self.save_history_data)
        self.btn_save.setIcon(QIcon('./icons/save.png'))
        self.btn_settings = create_tool_btn( "设置", self.open_settings_dialog)
        self.btn_settings.setIcon(QIcon('./icons/setting.png'))
        self.btn_toggle_chat_panel = create_tool_btn("收起对话列表", self.toggle_chat_manage_panel)
        self.btn_toggle_chat_panel.setIcon(QIcon('./icons/chat_list.png'))
        self.btn_close = create_tool_btn( "退出小剧场", self.close_program)
        self.btn_close.setIcon(QIcon('./icons/exit.png'))

        # 布局：左边是消息框，中间弹簧，右边是三个按钮
        self.top_layout.addWidget(self.messages_box,1)
        self.top_layout.addWidget(self.play_bgm_btn,0)
        self.top_layout.addWidget(self.btn_save,0)
        self.top_layout.addWidget(self.btn_settings,0)
        self.top_layout.addWidget(self.btn_toggle_chat_panel,0)
        self.top_layout.addWidget(self.btn_close,0)

        # === 3. 底部大按钮 (Generate Button) ===
        self.edit_script_btn = QPushButton("进入剧本编排")
        #set_button_icon(self.edit_script_btn, "clapperboard", self)
        self.edit_script_btn.setCursor(Qt.PointingHandCursor)
        self.edit_script_btn.clicked.connect(lambda: self.open_performance_editor(0))

        self.fill_audio_btn = QPushButton("补全未合成的音频")
        self.fill_audio_btn.clicked.connect(self.fill_missing_audio)

        self.generate_btn = QPushButton("▶ 剧本生成")
        self.generate_btn.setCursor(Qt.PointingHandCursor)
        self.generate_btn.clicked.connect(self.start_generation)

        # 【关键步骤】设置 ObjectName，对应 CSS 中的 #PrimaryBtn
        self.generate_btn.setObjectName("PrimaryBtn")

        # 动态计算大按钮高度
        gen_btn_height = int(self.scr_h * 0.03)
        self.edit_script_btn.setMinimumHeight(gen_btn_height)
        self.fill_audio_btn.setMinimumHeight(gen_btn_height)
        self.generate_btn.setMinimumHeight(gen_btn_height)

        bottom_action_layout = QHBoxLayout()
        bottom_action_layout.setSpacing(int(self.scr_w * 0.01))
        bottom_action_layout.addWidget(self.edit_script_btn, 1)
        bottom_action_layout.addWidget(self.fill_audio_btn, 1)
        bottom_action_layout.addWidget(self.generate_btn, 1)

        # 不需要再手动 setStyleSheet 了！
        # 因为上面的 CSS 里的 #PrimaryBtn 已经接管了一切
        # 字体大小可以通过 setFont 设置，或者依然保留一小段 font-size 的 style

        # === 4. 整体布局（右侧对话管理） ===
        content_layout = QVBoxLayout()
        content_layout.addLayout(self.top_layout)
        content_layout.addWidget(self.chat_display)
        content_layout.addSpacing(int(self.scr_h * 0.01))
        content_layout.addLayout(bottom_action_layout)

        self.btn_new_chat = QPushButton("+ 新建对话")
        self.btn_new_chat.setObjectName("PrimaryBtn")
        self.btn_new_chat.clicked.connect(self.create_new_chat)

        self.btn_delete_chat = QPushButton("删除对话")
        self.btn_delete_chat.clicked.connect(self.delete_current_chat)

        self.chat_list = DragDropListWidget()
        self.chat_list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.chat_list.customContextMenuRequested.connect(self.show_chat_list_menu)
        self.chat_list.itemClicked.connect(self.on_chat_item_clicked)
        self.chat_list.order_changed.connect(self.on_chat_list_order_changed)

        self.chat_manage_panel = QGroupBox("对话列表")
        chat_manage_layout = QVBoxLayout()
        chat_manage_layout.addWidget(self.btn_new_chat)
        chat_manage_layout.addWidget(self.btn_delete_chat)
        import_button = QPushButton("导入对话…")
        import_button.clicked.connect(self.import_theater_archive)
        chat_manage_layout.addWidget(import_button)
        chat_manage_layout.addWidget(self.chat_list, 1)
        self.chat_manage_panel.setLayout(chat_manage_layout)
        self.chat_manage_panel.setMinimumWidth(int(self.scr_w * 0.18))
        self.chat_manage_panel.setMaximumWidth(int(self.scr_w * 0.24))

        root_layout = QHBoxLayout()
        root_layout.addLayout(content_layout, 4)
        root_layout.addWidget(self.chat_manage_panel, 2)

        margin = int(self.scr_w * 0.015)
        root_layout.setContentsMargins(margin, margin, margin, margin)

        self.setLayout(root_layout)

        self.setStyleSheet(fluent_css)

        self.qt2dp_queue = qt2dp_queue
        self.message_queue = message_queue
        self.dp2qt_queue = dp2qt_queue
        self.audio_gen_module = audio_gen_module    #这个没办法，只能把整个实例传进来
        self.audio_gen_module.speed=0.94
        self.audio_gen_module.pause_second=0.6
        self.audio_gen_module.if_small_theater_mode=True
        self.to_live2d_module_queue=to_live2d_module_queue
        self.to_live2d_change_character_queue=to_live2d_change_character_queue
        self.tell_qt_this_turn_finish_queue=tell_qt_this_turn_finish_queue
        self.display_text_thread = DisplayTalkText(self.tell_qt_this_turn_finish_queue)
        self.display_text_thread.talk_text_signal.connect(self.display_this_turn_text)
        self.display_text_thread.stage_closed.connect(self.on_stage_closed)
        self.display_text_thread.start()
        self.mes_thread=CommunicateThreadMessages(self.message_queue)
        self.mes_thread.message_signal.connect(self.handle_messages)
        self.mes_thread.start()
        self.response_thread=CommunicateThreadDP2QT(self.dp2qt_queue)
        self.response_thread.response_signal.connect(self.handle_response)
        self.response_thread.start()

        self.character_list = characters
        self.current_char_index = [0, 1]
        self.original_response = []
        self.char_0_talk_texts = []
        self.char_0_audio_path_list = []
        self.char_talk_texts_match_original_response_indices = []
        self.char_1_talk_texts = []
        self.char_1_audio_path_list = []
        self.chat_manager: ChatManager = get_chat_manager(write_scope=ChatType.SMALL_THEATER)
        self.chat_manager.storage_notice = self.message_queue.put
        for notice in self.chat_manager.storage_notices:
            self.message_queue.put(notice)
        self.current_chat: Optional[Chat] = None
        self.sakiko_state=True  #黑祥
        # 当前对话是否可以生成音频（即当前对话中，两个角色是否都有语音模型）
        self.can_generate_audio_for_current_chat = True
        self.pending_turn_uids: set[str] = set()
        self._generation_serial = 0
        self.settings_dialog: Optional[SettingsDialog] = None
        self.ensure_theater_chat_exists()
        if self.current_chat is not None:
            self.sakiko_state = self.current_chat.get_character_form() == "black"
        self.refresh_chat_list()

        self.two_char_names=[]
        self.set_two_char_names()
        self.messages_box.setText(f"当前角色：{self.two_char_names[0]} 和 {self.two_char_names[1]} ")
        self.display_timer = QTimer()
        self.display_timer.timeout.connect(self.display_timer_timeout)

        # === BGM 播放模块 ===
        self.bgm_player = QMediaPlayer()
        self.bgm_playlist = QMediaPlaylist()
        self.bgm_playlist.setPlaybackMode(QMediaPlaylist.CurrentItemInLoop)
        self.bgm_player.setPlaylist(self.bgm_playlist)
        self.bgm_player.setVolume(30)  # 音量 0-100 (Pygame是0.0-1.0，注意区别)
        self._bgm_volume = 30
        self._bgm_factor = 1.0
        self._bgm_phase = ""
        self._bgm_target = None
        self._bgm_scene_controlled = False
        self.bgm_fade = QVariantAnimation(self)
        self.bgm_fade.valueChanged.connect(self._set_bgm_factor)
        self.bgm_fade.finished.connect(self._finish_bgm_fade)
        self.bgm_player.stateChanged.connect(self._try_bgm_fade_in)
        self.bgm_player.error.connect(self._handle_bgm_error)
        self.bgm_player.mediaStatusChanged.connect(self._handle_bgm_media_status)
        self._current_bgm_path: Optional[str] = None
        self._recovering_bgm_error = False
        initial_bgm = d_sakiko_config.multi_char_background_music_path.value
        if not self._load_bgm(initial_bgm):
            self._recover_bgm_after_failure(initial_bgm, "文件不存在或无法载入")

        self.update_chat_panel_toggle_button()
        self.update_script_button_visibility()

    def update_chat_panel_toggle_button(self) -> None:
        """同步更新右侧面板显隐按钮的图标与提示文案。"""
        if self.chat_manage_panel.isVisible():
            self.btn_toggle_chat_panel.setToolTip("收起对话列表")
        else:
            self.btn_toggle_chat_panel.setToolTip("展开对话列表")

    def toggle_chat_manage_panel(self) -> None:
        """切换右侧对话列表面板的显示状态。"""
        self.chat_manage_panel.setVisible(not self.chat_manage_panel.isVisible())
        self.update_chat_panel_toggle_button()

    def update_script_button_visibility(self) -> None:
        """当前对话有剧本时显示编排入口，正式播放由舞台输入启动。"""
        has_messages = self.current_chat is not None and len(self.current_chat.message_list) > 0
        self.add_first_sentence_btn.setVisible(self.current_chat is not None and not has_messages)
        self.edit_script_btn.setVisible(has_messages)
        if hasattr(self, "fill_audio_btn"):
            self.fill_audio_btn.setEnabled(has_messages and getattr(self, "_audio_fill", None) is None)
            self.fill_audio_btn.setVisible(has_messages and getattr(self, "_audio_fill", None) is None)


    def theater_chats(self) -> List[Chat]:
        """返回全部小剧场模式对话。"""
        return [chat for chat in self.chat_manager.chat_list if chat.type == ChatType.SMALL_THEATER]

    def ensure_theater_chat_exists(self) -> None:
        """确保至少存在一个小剧场对话，没有则创建默认对话。"""
        chats = self.theater_chats()
        if chats:
            self.switch_chat(chats[0])
            return

        indices = self.current_char_index if None not in self.current_char_index else [0, 1]
        char_0, char_1 = (self.character_list[index].character_name for index in indices)
        new_chat = Chat(
            name=f"{char_0}与{char_1}的对话",
            prompt_generator=SmallTheaterPromptGenerator([char_0, char_1]),
            type_=ChatType.SMALL_THEATER,
            start_message="",
            message_list=[]
        )
        self.chat_manager.chat_list.append(new_chat)
        self.switch_chat(new_chat)

    def _preview_text(self, chat: Chat) -> str:
        """
        生成一个对话的预览内容，截取最后一条消息的文本，限制在24字符以内，并去掉换行符。
        如果没有消息，则显示"(暂无消息)"。
        """
        if not chat.message_list:
            return "(暂无消息)"
        last_message = chat.message_list[-1]
        if last_message.translation:
            text = last_message.translation.strip().replace("\n", " ")
        else:
            text = last_message.text.strip().replace("\n", " ")
        return text[:24] + ("..." if len(text) > 24 else "")

    def refresh_chat_list(self) -> None:
        """
        刷新对话列表显示，保持当前对话高亮。每个列表项显示对话名称和最后一条消息的预览。
        """
        chats = self.theater_chats()
        # 在生成列表项时暂时阻止信号，以免触发 on_chat_item_clicked 导致不必要的切换
        self.chat_list.blockSignals(True)
        self.chat_list.clear()
        active_row = 0

        for row, chat in enumerate(chats):
            title = chat.name
            preview = self._preview_text(chat)
            item = QListWidgetItem(f"{title}\n{preview}")
            # 存储 chat 对象在 item 的 UserRole 中，方便点击时获取
            item.setData(Qt.UserRole, chat)
            item.setSizeHint(QSize(220, 52))
            self.chat_list.addItem(item)
            # 如果当前对话是这个 chat，就记录它的行号，稍后设置为当前行
            if self.current_chat is chat:
                active_row = row

        if chats:
            self.chat_list.setCurrentRow(active_row)

        self.chat_list.blockSignals(False)

    def on_chat_item_clicked(self, item: QListWidgetItem) -> None:
        """
        在对话列表中点击一个对话时，切换到那个对话。
        """
        # 从 item 的 UserRole 中获取对应的 chat 对象
        chat = item.data(Qt.UserRole)
        if chat is None:
            return
        self.switch_chat(chat)

    def on_chat_list_order_changed(self) -> None:
        """
        当用户拖拽对话列表改变顺序时，更新 ChatManager 中 chat_list 的顺序以保持一致。
        """
        ordered_chat_ids = []
        for i in range(self.chat_list.count()):
            item = self.chat_list.item(i)
            if isinstance(item, QListWidgetItem):
                chat = item.data(Qt.UserRole)
                if chat is not None:
                    ordered_chat_ids.append(chat.chat_id)

        self.chat_manager.reorder_chats_by_type(ChatType.SMALL_THEATER, ordered_chat_ids)
        if not self._save_chat():
            return

    def import_theater_archive(self) -> None:
        """从通用归档或旧 Python 归档中导入小剧场。"""
        selected, _ = QFileDialog.getOpenFileName(self, "导入小剧场", "", "对话归档 (*.zip *.json)")
        if not selected:
            return
        try:
            result = self.chat_manager.import_chats_from_backup(selected)
            if not self._save_chat():
                return
            self.refresh_chat_list()
            QMessageBox.information(self, "导入对话", "\n".join([
                f"已导入 {result.imported_chat_count} 个小剧场。", *result.warnings,
            ]))
        except (OSError, ValueError, KeyError, zipfile.BadZipFile) as error:
            QMessageBox.warning(self, "导入失败", str(error))

    def export_theater_archive(self, chat: Chat) -> None:
        """保存选择的小剧场及其历史语音。"""
        selected, _ = QFileDialog.getSaveFileName(self, "导出小剧场", "小剧场.dsakiko-chat.zip", "对话归档 (*.zip)")
        if not selected:
            return
        try:
            result = self.chat_manager.export_chats_to_backup([chat.chat_id], selected)
            QMessageBox.information(self, "导出对话", "\n".join(["已导出小剧场。", *result.warnings]))
        except (OSError, ValueError) as error:
            QMessageBox.warning(self, "导出失败", str(error))

    def show_chat_list_menu(self, pos) -> None:
        """
        在对话列表项上右键时显示菜单，复制仅在正式演出空闲时允许。
        """
        item = self.chat_list.itemAt(pos)
        if item is None:
            return

        menu = QMenu(self)
        export_action = menu.addAction("导出此对话…")
        rename_action = menu.addAction("重命名")
        clone_action = menu.addAction("复制剧本")
        clone_action.setEnabled(self.playback_available())
        delete_action = menu.addAction("删除")
        fit_menu_to_contents(menu)
        selected_action = menu.exec_(self.chat_list.mapToGlobal(pos))

        if selected_action == export_action:
            self.export_theater_archive(item.data(Qt.UserRole))
        elif selected_action == rename_action:
            self.rename_chat(item)
        elif selected_action == clone_action:
            self.clone_theater_chat(item.data(Qt.UserRole))
        elif selected_action == delete_action:
            self.chat_list.setCurrentItem(item)
            self.delete_current_chat()

    def clone_theater_chat(self, source: Chat) -> None:
        """预留空闲舞台后再复制，防止保存和切换副本期间启动播放。"""
        if (not any(chat is source for chat in self.chat_manager.chat_list)
                or source.type != ChatType.SMALL_THEATER or not self.playback_available()):
            return
        request_id = self.send_playback_command("reserve_editor")
        self._editor_request = {"kind": "clone", "request_id": request_id, "chat": source,
                                "active_chat": self.current_chat,
                                "session": self._playback_session, "revision": self._playback_revision}
        QTimer.singleShot(10000, lambda: self._expire_editor_request(request_id))

    def _clone_reserved_chat(self, request: dict) -> None:
        """复用 ChatManager 复制及命名；保存成功才切换，失败撤回新增对话。"""
        try:
            worker = getattr(self, "generate_thread", None)
            source = request["chat"]
            if (not self._playback_stage_available
                    or self._playback_session != request["session"]
                    or self._playback_revision != request["revision"]
                    or self.current_chat is not request["active_chat"]
                    or not any(chat is source for chat in self.chat_manager.chat_list)
                    or self._generation_context is not None or self._audio_regeneration is not None
                    or self._playback_blocked_reasons or self.performance_editor is not None
                    or (worker is not None and worker.isRunning())):
                return
            original_chats = list(self.chat_manager.chat_list)
            saved = False
            try:
                cloned = self.chat_manager.clone_chat(source.chat_id)
                saved = bool(self._save_chat())
            except Exception:
                logger.exception("复制小剧场剧本失败")
                QMessageBox.warning(self, "复制失败", "复制剧本失败，原剧本已保留。")
            finally:
                if not saved:
                    self.chat_manager.chat_list[:] = original_chats
            if saved:
                self.switch_chat(cloned)
                self.messages_box.setText(f"已复制剧本：{cloned.name}")
        finally:
            self.send_playback_command("release_editor", reservation_id=request["request_id"])

    def rename_chat(self, item: QListWidgetItem) -> None:
        chat = item.data(Qt.UserRole)
        if chat is None:
            return

        dialog = QInputDialog(self)
        dialog.setWindowTitle("重命名对话")
        dialog.setLabelText("请输入新的对话名称：")
        dialog.setTextValue(chat.name)
        dialog.setOkButtonText("确定")
        dialog.setCancelButtonText("取消")

        if dialog.exec_() != QDialog.Accepted:
            return
        new_name = dialog.textValue().strip()
        if not new_name:
            QMessageBox.warning(self, "提示", "对话名称不能为空")
            return
        chat.name = new_name
        self.refresh_chat_list()
        self.messages_box.setText("已重命名当前对话")

    def create_new_chat(self) -> None:
        if getattr(self, "_audio_fill", None) is not None:
            return
        dialog = NewTheaterChatDialog(self.character_list, self)
        if dialog.exec_() != QDialog.Accepted:
            return

        payload = dialog.get_payload()
        new_chat = Chat(
            name=payload["name"],
            prompt_generator=SmallTheaterPromptGenerator(payload["characters"]),
            type_=ChatType.SMALL_THEATER,
            start_message=payload["scene"],
            message_list=[]
        )
        new_chat.update_theater_meta({"situation": payload["scene"]})
        theater = new_chat.get_theater_meta()
        for setting, name in zip((theater.character_0, theater.character_1), payload["characters"]):
            character = self._find_character_by_name(name)
            if character is not None:
                setting.character_id = character.character_folder_name
        self.chat_manager.chat_list.append(new_chat)
        self.switch_chat(new_chat)
        self.refresh_chat_list()
        self.messages_box.setText(f"已创建新对话：{payload['name']}")
        # 在创建/删除/改变对话顺序后，都自动保存一次
        if not self._save_chat():
            return

    def delete_current_chat(self) -> None:
        if getattr(self, "_audio_fill", None) is not None:
            return
        if self.current_chat is None:
            return

        box = QMessageBox(QMessageBox.Question, "删除确认", f"确定删除对话“{self.current_chat.name}”吗？", QMessageBox.No | QMessageBox.Yes, self)
        box.setEscapeButton(QMessageBox.No)
        box.button(QMessageBox.Yes).setText("确定")
        box.button(QMessageBox.No).setText("取消")
        reply = box.exec_()
        if reply != QMessageBox.Yes:
            return

        try:
            self.chat_manager.chat_list.remove(self.current_chat)
        except ValueError:
            return

        chats = self.theater_chats()
        if not chats:
            self.current_chat = None
            self.ensure_theater_chat_exists()
        else:
            self.switch_chat(chats[0])

        self.refresh_chat_list()
        self.messages_box.setText("已删除对话")
        if not self._save_chat():
            return

    @staticmethod
    def _turn_dict_from_message(msg: Message) -> Dict[str, Any]:
        """将 Message 转换为通信字典格式（与 Message.as_dict 一致）。"""
        return msg.as_dict()

    @staticmethod
    def _message_from_turn_dict(turn_data: Dict[str, Any]) -> Message:
        """恢复完整台词数据，运行时场景上下文不进入消息存档。"""
        return Message.from_dict({
            "character_name": turn_data.get("character_name", ""),
            "speaker_id": turn_data.get("speaker_id", ""),
            "text": turn_data.get("text", ""),
            "translation": turn_data.get("translation", ""),
            "emotion": turn_data.get("emotion", "normal"),
            "audio_path": turn_data.get("audio_path", ""),
            "performance": turn_data.get("performance"),
            "performance_timeline": turn_data.get("performance_timeline"),
            "scene_before": turn_data.get("scene_before"),
            "muted": turn_data.get("muted", False),
            "attachments": turn_data.get("attachments", []),
            "worldbook_snapshot": turn_data.get("worldbook_snapshot"),
        })

    def _chat_character_names(self, chat: Chat) -> List[str]:
        return theater_opening_names(chat)

    def _ensure_current_chat_theater_meta(self) -> TheaterMeta:
        """确保当前对话包含可用的小剧场配置结构。"""
        if self.current_chat is None:
            return TheaterMeta()
        return self.current_chat.get_theater_meta()

    def _build_dp_user_input(self) -> Dict[str, Any]:
        """从当前 Chat 的 theater meta 组装给 dp 模块的输入数据。"""
        return copy.deepcopy(self._ensure_current_chat_theater_meta().to_dict())

    def _character_name_from_index(self, char_index: int) -> str:
        """根据角色索引获取角色名，越界时返回兜底值。"""
        if 0 <= char_index < len(self.character_list):
            return self.character_list[char_index].character_name
        return "未知角色"

    def _find_character_by_name(self, character_name: str):
        """按非空角色名精确匹配角色；无角色消息不绑定占位声线。"""
        if not character_name:
            return None
        for char in self.character_list:
            if char.character_name == character_name:
                return char
        return None

    def theater_cast(self, chat):
        """为当前剧本提供共用的角色名单和舞台投影。"""
        return TheaterCast(chat, self._chat_character_names(chat), self.character_list,
                           str(d_sakiko_config.multi_char_motion_facing_mode.value))

    def _playback_messages(self, chat):
        """所有点播及合成回放都使用与正式装载相同的阵容投影。"""
        if hasattr(self, "theater_cast"):
            return self.theater_cast(chat).messages()
        return [message.as_dict() for message in chat.message_list]

    def _voice_character(self, message):
        """稳定说话身份优先。旧消息缺少身份时按原名称解析。"""
        if getattr(message, "speaker_id", ""):
            return next((character for character in getattr(self, "character_list", ())
                         if character.character_folder_name == message.speaker_id), None)
        return self._find_character_by_name(message.character_name)

    def configure_sentence_reference_audio(self, message, parent):
        """打开本句说话人的参考音频配置，与重新合成共用角色解析。"""
        character = self._voice_character(message)
        if character is None:
            QMessageBox.information(parent, "无法配置参考音频", "未找到本句说话人。")
            return
        screen = QWidget.screen(parent)
        dialog = ChangeReferenceAudioWindow(
            character, self.audio_gen_module, screen.availableGeometry(), parent=parent,
        )
        dialog.exec_()
        dialog.deleteLater()

    def _default_model_path_from_index(self, char_index: int) -> Optional[str]:
        """根据角色索引获取可选默认 Live2D 模型路径。"""
        if 0 <= char_index < len(self.character_list):
            actor = self.character_list[char_index]
            return theater_default_model(actor.character_folder_name, actor.live2d_json,
                                         "black" if self.sakiko_state else "white")
        return None

    def _prepare_live2d_model_for_switch(self, model_path: str, action_label: str) -> bool:
        """在小剧场切换或加载 Live2D 模型前完成项目规范化。"""
        result = normalize_live2d_model_for_project(model_path)
        if not result.ok:
            self.message_queue.put(f"{action_label}失败，检查 Live2D 配置文件时出错。")
            logger.error(
                "%s失败，检查 Live2D 配置文件时出错：%s；%s",
                action_label,
                model_path,
                result.error_message,
            )
            return False
        if result.converted_old_model:
            logger.info("成功转换旧版 Live2D 配置文件：%s", model_path)
        if result.normalized_model3:
            self.message_queue.put("已自动修复 Live2D V3 模型动作组配置")
            logger.info("已自动修复 Live2D V3 模型动作组配置：%s", model_path)
        return True

    def _next_turn_uid(self, turn_index: int) -> str:
        """为本轮生成的每一句对话分配唯一序号，用于去重。"""
        return f"{self._generation_serial}:{turn_index}"

    @staticmethod
    def _message_signature_from_dict(turn_data: Dict[str, Any]) -> Tuple[Any, ...]:
        """用于回放场景去重的稳定签名。"""
        return (
            turn_data.get("character_name", ""),
            turn_data.get("text", ""),
            turn_data.get("translation", ""),
            turn_data.get("emotion", ""),
            turn_data.get("audio_path", ""),
        )

    def _safe_get_audio_path(self, audio_list: List[str], pointer: int) -> Optional[str]:
        """安全读取语音路径，越界时返回 None。"""
        if 0 <= pointer < len(audio_list):
            return audio_list[pointer]
        return None

    def _build_playlist_queue(self, indices=None) -> List[Dict[str, Any]]:
        """将模型返回的原始对话与音频结果组装为播放列表。"""
        indices = self.current_char_index if indices is None else indices
        char_0_text_pointer = 0
        char_1_text_pointer = 0
        playlist_queue: List[Dict[str, Any]] = []

        for i, turn in enumerate(self.original_response):
            emotion = turn.get("emotion", "normal")
            translation = turn.get("translation", "")
            turn_uid = self._next_turn_uid(i)

            if self.char_talk_texts_match_original_response_indices[i] == 'char_0':
                text = self.char_0_talk_texts[char_0_text_pointer]
                audio_path = self._safe_get_audio_path(self.char_0_audio_path_list, char_0_text_pointer)
                char_0_text_pointer += 1
                char_name = self.character_list[indices[0]].character_name
            elif self.char_talk_texts_match_original_response_indices[i] == 'char_1':
                text = self.char_1_talk_texts[char_1_text_pointer]
                audio_path = self._safe_get_audio_path(self.char_1_audio_path_list, char_1_text_pointer)
                char_1_text_pointer += 1
                char_name = self.character_list[indices[1]].character_name
            else:
                text = turn.get('text', '')
                audio_path = None
                char_name = turn.get('speaker', '未知角色')

            one_turn = Message.from_dict({
                "character_name": char_name,
                "text": text,
                "translation": translation,
                "emotion": emotion,
                "audio_path": audio_path,
                "performance": turn.get("performance"),
            }).as_dict()
            one_turn["turn_uid"] = turn_uid
            playlist_queue.append(one_turn)

        return playlist_queue

    def _build_active_slots_payload(
            self,
            indices: list[int] | None = None,
            override_paths: dict[int, str] | None = None,
            preserve_playback: bool = False,
            changed_slot: int | None = None,
    ) -> dict[str, object]:
        """构建发送给 Live2D 子进程的 `set_active_slots` payload。

        模型路径优先级：
        1) `override_paths`（本次显式指定）
        2) 当前对话里保存的自定义模型路径
        3) 角色默认模型路径
        """
        override_paths = override_paths or {}
        if indices is None and self.current_chat is not None and hasattr(self, "theater_cast"):
            roster = self.theater_cast(self.current_chat)
            slots = roster.payload(roster.opening)["slots"]
            for slot, path in override_paths.items():
                if slot in (0, 1) and roster.opening[slot] in roster.characters:
                    slots[slot]["model_json_path"] = path
        else:
            active_indices = indices if indices is not None else self.current_char_index
            if len(active_indices) < 2:
                raise ValueError("至少需要两个角色索引来构造 active_slots")

            slots: list[dict[str, object]] = []

            for slot in (0, 1):
                char_index = active_indices[slot]
                char_name = self._character_name_from_index(char_index)

                # 允许仅覆盖某一个槽位，未覆盖槽位按“对话自定义 -> 默认模型”回退到已有的值
                model_path: str | None = override_paths.get(slot)
                if slot not in override_paths and self.current_chat is not None:
                    model_path = self.current_chat.get_custom_live2d_model_meta(char_name)
                if slot not in override_paths and self.current_chat is None:
                    model_path = self._default_model_path_from_index(char_index)

                slots.append({
                    "slot": slot,
                    "character_name": char_name,
                    "character_folder_name": self.character_list[char_index].character_folder_name,
                    "model_json_path": model_path,
                    "sakiko_state": self.sakiko_state,
                })

        model_paths = [slot["model_json_path"] for slot in slots if slot["model_json_path"]]
        motion_facing_mode = str(d_sakiko_config.multi_char_motion_facing_mode.value)
        if motion_facing_mode == "face_to_face" and not self._model_paths_support_motion_facing(model_paths):
            motion_facing_mode = "screen"
        payload: dict[str, object] = {
            "type": "set_active_slots",
            "slots": slots,
            "motion_facing_mode": motion_facing_mode,
            # True: 仅切模型，不打断当前对话播放；False: 切模型时可中断当前播放
            "preserve_playback": preserve_playback,
        }
        if changed_slot in (0, 1):
            payload["changed_slot"] = changed_slot
        return payload

    def _refresh_open_settings_dialog(self) -> None:
        """刷新当前打开的小剧场设置面板中依赖模型能力的控件。"""
        if self.settings_dialog is None:
            return
        self.settings_dialog.refresh_roles()
        self.settings_dialog.refresh_motion_facing_button()

    def sync_live2d_active_slots(
            self,
            indices: Optional[List[int]] = None,
            override_paths: Optional[Dict[int, str]] = None,
            preserve_playback: bool = False,
            changed_slot: Optional[int] = None,
    ) -> None:
        """将双模型状态同步到 Live2D 子进程。"""
        payload = self._build_active_slots_payload(
            indices=indices,
            override_paths=override_paths,
            preserve_playback=preserve_playback,
            changed_slot=changed_slot,
        )
        payload["configured_facing"] = str(d_sakiko_config.multi_char_motion_facing_mode.value)
        for slot in payload["slots"]:
            path = slot.get("model_json_path")
            if path:
                self._prepare_live2d_model_for_switch(path, "加载小剧场 Live2D 模型")
        self.to_live2d_change_character_queue.put(payload)
        self._refresh_open_settings_dialog()

    def display_live2d_message(self, msg: list[dict], preserve_playback: bool = False) -> None:
        """兼容旧调用入口，正式剧本以已保存消息为准，装载后等待用户启动。"""
        self.load_playback_script()

    def send_playback_command(self, action: str, **payload) -> str:
        """通过同一控制通道有序发送命令；明确回执前不放行新的播放操作。"""
        request_id = uuid.uuid4().hex
        if not self._playback_stage_available:
            return ""
        self._playback_pending.add(request_id)
        self.to_live2d_change_character_queue.put(dict(
            payload, type="multi_char_playback", action=action,
            session=self._playback_session, revision=self._playback_revision,
            request_id=request_id,
        ))
        return request_id

    def load_playback_script(self, preserve_scene: bool = False) -> None:
        """原子同步角色和最新剧本，旧回执失效；编辑退出仅更新待播起点。"""
        highlight = getattr(self, "_playback_highlight", None)
        if highlight is not None:
            highlight.reset()
        self._playback_revision += 1
        self._playback_session = self.current_chat.chat_id if self.current_chat else ""
        self._playback_pending.clear()
        self._editor_request = None
        self._playback_status = {"busy": True}
        messages = [message.as_dict() for message in self.current_chat.message_list] if self.current_chat else []
        payload = {"messages": messages, "preserve_scene": preserve_scene,
                   "blocked_reasons": sorted(self._playback_blocked_reasons)}
        roster = self.theater_cast(self.current_chat) if self.current_chat and hasattr(self, "theater_cast") else None
        if roster is not None:
            payload["messages"] = roster.messages()
            payload["cast_opening"] = ViewerGUI._theater_opening_payload(self, roster)
        if not preserve_scene and self.current_chat is not None:
            slots = payload.get("cast_opening") or self._build_active_slots_payload(preserve_playback=True)
            for slot in slots["slots"]:
                path = slot.get("model_json_path")
                if path:
                    self._prepare_live2d_model_for_switch(path, "加载小剧场 Live2D 模型")
            payload["slots_payload"] = slots
        self.send_playback_command("load", **payload)

    def _theater_opening_payload(self, roster):
        opening = roster.payload(roster.opening)
        paths = [slot["model_json_path"] for slot in opening["slots"] if slot["model_json_path"]]
        if opening["motion_facing_mode"] == "face_to_face" and not self._model_paths_support_motion_facing(paths):
            opening["motion_facing_mode"] = "screen"
        return opening

    def set_playback_block(self, reason: str, blocked: bool) -> None:
        """生成或合成期间阻止舞台启动正式播放，换剧本时仍保留占用原因。"""
        if blocked:
            self._playback_blocked_reasons.add(reason)
        else:
            self._playback_blocked_reasons.discard(reason)
        self.send_playback_command("block" if blocked else "unblock", reason=reason)

    def playback_available(self) -> bool:
        """待播也可操作；本地任务、在途请求及舞台实际忙碌分别校验。"""
        worker = getattr(self, "generate_thread", None)
        return bool(
            self._playback_stage_available
            and not self._playback_pending
            and not self._playback_blocked_reasons
            and not self._playback_status.get("busy", True)
            and not self._playback_status.get("auto", False)
            and self.performance_editor is None
            and self._editor_request is None
            and self._generation_context is None
            and self._audio_regeneration is None
            and getattr(self, "_audio_fill", None) is None
            and not (worker is not None and worker.isRunning())
            and (self.playback_idle_value is None or self.playback_idle_value.value)
        )

    def request_sentence_playback(self, index: int, automatic: bool = False) -> bool:
        """空闲时执行指定句操作；不把忙碌请求排队到本句结束后。"""
        if self.current_chat is None or not 0 <= index < len(self.current_chat.message_list):
            return False
        if not self.playback_available():
            self.message_queue.put("需要等待当前播放结束" if self._playback_stage_available else "演出窗口已关闭，无法播放。")
            return False
        self.send_playback_command(
            "auto_from" if automatic else "single", index=index,
            messages=ViewerGUI._playback_messages(self, self.current_chat),
        )
        return True

    def start_playback_from(self, index: int) -> None:
        """台词右键入口：从所选句建立一轮新的自动演出。"""
        self.request_sentence_playback(index, automatic=True)

    def receive_playback_state(self, result: dict) -> None:
        """接收当前剧本版本的状态和回执，预约成功后继续对应的编辑操作。"""
        if (result.get("session") != self._playback_session
                or result.get("revision") != self._playback_revision):
            return
        self._playback_pending.discard(result.get("request_id"))
        if result.get("auto", False) != self._playback_status.get("auto", False):
            self.message_queue.put("自动播放已开启" if result.get("auto") else "自动播放已关闭")
        self._playback_status = result
        self.update_bgm_controls()
        highlight = getattr(self, "_playback_highlight", None)
        if highlight is not None:
            highlight.update_state(result)
        if result.get("error"):
            self.message_queue.put(result["error"])
        if result.get("action") != "reserve_editor":
            return
        request = self._editor_request
        if request is None or result.get("request_id") != request["request_id"]:
            if result.get("accepted"):
                self.send_playback_command("release_editor", reservation_id=result.get("request_id"))
            return
        self._editor_request = None
        if not result.get("accepted"):
            return
        if request.get("kind") == "delete":
            self._delete_reserved_sentence(request)
        elif request.get("kind") == "insert":
            self._insert_reserved_sentence(request)
        elif request.get("kind") == "clone":
            self._clone_reserved_chat(request)
        else:
            self._open_reserved_editor(request)

    def performance_editor_finished(self, chat: Chat) -> None:
        """关闭编辑器后重建最新剧本，恢复的舞台保持到用户正式启动为止。"""
        if self.current_chat is chat:
            self.load_playback_script(preserve_scene=True)
        self.update_bgm_controls()

    def _on_live2d_model_changed(
        self,
        role: str,
        character_name: str,
        option: Live2DModelOption,
        *, chat: Chat, form=None, editor=None,
    ) -> None:
        """按角色保存剧本模型覆盖，再更新当前活动的舞台。"""
        if chat is not self.current_chat or form != chat.get_character_form(role) or editor is not self.performance_editor:
            self.message_queue.put("对话或形态已变化，请重新打开模型窗口。")
            return
        roster = editor.roster if editor is not None else self.theater_cast(chat)
        roles = editor.current_cast() if editor is not None else roster.model_role_ids()
        if role not in roles:
            self.message_queue.put("出场角色已变化，请重新选择模型。")
            return
        from live2d_support.character_forms import set_model_override
        model_path = str(option.model_json_path)
        if not self._prepare_live2d_model_for_switch(model_path, "切换小剧场 Live2D 模型"):
            return
        previous_models = dict(chat.meta.live2d_models)
        previous_forms = copy.deepcopy(chat.meta.live2d_form_models)
        # 用户主动点选原装 V2 也属于明确选择。只有与自动选装一致时才清除覆盖。
        automatic = roster.default_model(role) if option.is_default else None
        follows_default = automatic and Path(automatic).resolve() == Path(model_path).resolve()
        set_model_override(chat.meta, character_name, role, None if follows_default else model_path, form)
        if not self._save_chat():
            chat.meta.live2d_models = previous_models
            chat.meta.live2d_form_models = previous_forms
            return
        if editor is not None:
            editor.refresh_model_preview(self._theater_opening_payload(editor.roster))
            return
        if role not in roster.opening:
            # 额外演员可能尚未登场，不能用开场左右槽位作为其身份。
            self.to_live2d_change_character_queue.put({
                "type": "set_script_role_model", "session": self._playback_session,
                "revision": self._playback_revision, "role": role,
                "model_json_path": roster.payload((role, None))["slots"][0]["model_json_path"],
            })
            return
        char_index = roster.opening.index(role)
        self.sync_live2d_active_slots(
            override_paths={char_index: model_path},
            preserve_playback=True,
            changed_slot=char_index,
        )

    @staticmethod
    def render_message_html(index: int, msg: Message) -> Tuple[str, str]:
        """渲染可回放的原文与翻译；无角色台词直接显示文本。"""
        name_prefix = f"★{escape(msg.character_name)}：" if msg.character_name else ""
        original = escape(msg.text).replace("\n", "<br>")
        text_html = (
            f'<a href="replay:{index}" style="text-decoration: none; color: #7799CC;">'
            f'{name_prefix}{original}'
            "</a>"
        )
        translation = escape(msg.translation).replace("\n", "<br>")
        translation_html = (
            f'<span style="color: #B3D1F2; font-style: italic;">{translation}</span><br>'
        ) if translation else ""
        return text_html, translation_html

    def switch_chat(self, chat: Chat) -> None:
        """切换当前对话，并同步文本渲染与 Live2D 角色。"""
        if getattr(self, "_audio_fill", None) is not None:
            return
        self.current_chat = chat
        self.sakiko_state = chat.get_character_form() == "black"
        self._ensure_current_chat_theater_meta()

        roster = self.theater_cast(chat)
        indices = {character.character_folder_name: index for index, character in enumerate(self.character_list)}
        self.current_char_index = [indices.get(role) for role in roster.opening]
        self.refresh_chat_display()
        self.refresh_chat_list()

        self.can_generate_audio_for_current_chat = all(
            index is not None and self.character_list[index].has_valid_voice_model()
            for index in self.current_char_index
        )
        if 'dp_module' in globals():
            setattr(dp_module, "if_generate_audio", self.can_generate_audio_for_current_chat)

        self.load_playback_script()
        self._refresh_open_settings_dialog()
        self.set_two_char_names()
        missing = [roster.label(role) for role in roster.opening if role and role not in roster.characters]
        note = f"（未安装：{'、'.join(missing)}）" if missing else ""
        self.messages_box.setText(f"当前对话：{chat.name}{note}")

        self.update_script_button_visibility()

    def display_timer_timeout(self):
        self.set_two_char_names()
        self.messages_box.setText(f"当前角色：{self.two_char_names[0]} 和 {self.two_char_names[1]}")

    def open_settings_dialog(self, *, editor=None):
        """从当前可操作窗口打开设置，同一入口复用一个非模态面板。"""
        if getattr(self, "_audio_fill", None) is not None or editor is not self.performance_editor:
            return
        if self.settings_dialog is not None and self.settings_dialog.editor is editor:
            self.settings_dialog.showNormal()
            self.settings_dialog.raise_()
            self.settings_dialog.activateWindow()
            self.settings_dialog.refresh_roles()
            self.settings_dialog.refresh_motion_facing_button()
            self.update_bgm_controls()
            return
        if self.settings_dialog is not None:
            self.settings_dialog.close()

        character_names = self._chat_character_names(self.current_chat) if editor is None and self.current_chat else []
        dialog = SettingsDialog(self, character_names, self.screen, self.audio_gen_module, editor=editor)
        self.settings_dialog = dialog
        dialog.setAttribute(Qt.WA_DeleteOnClose)
        dialog.finished.connect(lambda result: self._on_settings_dialog_finished(dialog))
        dialog.show()
        self.update_bgm_controls()

    def _on_settings_dialog_finished(self, dialog: SettingsDialog) -> None:
        """在设置面板关闭后清理窗口引用。"""
        if self.settings_dialog is dialog:
            self.settings_dialog = None

    def toggle_bgm(self) -> None:
        """切换背景音乐的播放和暂停状态。"""
        if not self.bgm_controls_available():
            return
        if self.bgm_player.state()==QMediaPlayer.PlayingState:
            self.bgm_player.pause()
        else:
            self.bgm_player.play()

    def bgm_controls_available(self) -> bool:
        playing = self._playback_stage_available and (
            self._playback_status.get("auto") or self._playback_status.get("phase") in ("transition", "playing"))
        return not (self._bgm_phase or self._playback_pending or self.performance_editor
                    or playing)

    def update_bgm_controls(self) -> None:
        enabled = self.bgm_controls_available()
        self.play_bgm_btn.setEnabled(enabled)
        if self.settings_dialog is not None:
            self.settings_dialog.btn_set_bgm.setEnabled(enabled)

    def set_bgm_volume(self, value: int) -> None:
        self._bgm_volume = value
        self._set_bgm_factor(self._bgm_factor)

    def _set_bgm_factor(self, value) -> None:
        self._bgm_factor = float(value)
        self.bgm_player.setVolume(round(self._bgm_volume * self._bgm_factor))

    def apply_scene_bgm(self, config: dict, entry: bool = False) -> None:
        """起点同曲续播；其余切换按顺序淡出、换曲、淡入，不阻塞舞台。"""
        same = (config["action"] == "play" and self.bgm_player.state() == QMediaPlayer.PlayingState
                and os.path.abspath(str(BGM_DIRECTORY / config["file"])) == self._current_bgm_path)
        self._bgm_scene_controlled = True
        if entry and same and self._bgm_phase == "in":
            return
        self.bgm_fade.stop()
        self._bgm_target = dict(config)
        if entry:
            self._bgm_target.update(fade_out_ms=200, fade_in_ms=200)
            if same:
                self._bgm_target = None
                if self._bgm_factor < 1.0:
                    self._fade_bgm_to(1.0, 200, "in")
                else:
                    self._bgm_phase = ""
                    self.update_bgm_controls()
                return
        if self.bgm_player.state() == QMediaPlayer.PlayingState and self._bgm_factor > 0:
            self._fade_bgm_to(0.0, self._bgm_target.get("fade_out_ms", 500), "out")
        else:
            self._switch_scene_bgm()

    def _fade_bgm_to(self, factor: float, milliseconds: int, phase: str) -> None:
        self._bgm_phase = phase
        self.update_bgm_controls()
        if milliseconds == 0:
            self._set_bgm_factor(factor)
            self._finish_bgm_fade()
            return
        self.bgm_fade.blockSignals(True)
        self.bgm_fade.setDuration(milliseconds)
        self.bgm_fade.setStartValue(self._bgm_factor)
        self.bgm_fade.setEndValue(factor)
        self.bgm_fade.setCurrentTime(0)
        self.bgm_fade.blockSignals(False)
        self.bgm_fade.start()

    def _finish_bgm_fade(self) -> None:
        if self._bgm_phase == "out":
            self._switch_scene_bgm()
        else:
            self._bgm_target = None
            self._bgm_phase = ""
            self.update_bgm_controls()

    def _switch_scene_bgm(self) -> None:
        config = self._bgm_target
        if config["action"] == "stop":
            self.bgm_player.stop()
            self._bgm_phase = ""
            self._bgm_target = None
            self._set_bgm_factor(1.0)
            self.update_bgm_controls()
            return
        self._bgm_phase = "loading"
        self._set_bgm_factor(0.0)
        self.update_bgm_controls()
        if not self._load_bgm(str(BGM_DIRECTORY / config["file"])):
            self._fail_scene_bgm("文件不存在或无法载入")
            return
        if self._bgm_target is not None:
            self.bgm_player.play()
            self._try_bgm_fade_in()

    def _try_bgm_fade_in(self, *_args) -> None:
        if (self._bgm_phase == "loading" and self.bgm_player.state() == QMediaPlayer.PlayingState
                and self.bgm_player.mediaStatus() in (QMediaPlayer.LoadedMedia, QMediaPlayer.BufferedMedia)):
            self._fade_bgm_to(1.0, self._bgm_target.get("fade_in_ms", 500), "in")

    def _fail_scene_bgm(self, reason: str) -> None:
        if self._bgm_target is None and self._current_bgm_path is None:
            return
        filename = (self._bgm_target or {}).get("file") or os.path.basename(self._current_bgm_path or "")
        self.bgm_fade.stop()
        self._bgm_target = None
        self._bgm_phase = ""
        self._current_bgm_path = None
        self.bgm_player.stop()
        self.bgm_playlist.clear()
        self._set_bgm_factor(1.0)
        self.update_bgm_controls()
        self.message_queue.put(f"背景音乐 {filename} 播放失败：{reason}")


    def handle_messages(self,msg):
        self.messages_box.setText(msg)
        if (msg not in ['调用大模型生成剧本中...']) and ('整理语言' not in msg):
            try:
                self.display_timer.setSingleShot(True)
                self.display_timer.start(2500)
            except Exception as e:
                self.display_timer=QTimer()
                self.display_timer.setSingleShot(True)
                self.display_timer.start(2500)


    def _handle_bgm_error(self, error: QMediaPlayer.Error) -> None:
        """处理 Qt 媒体后端报告的背景音乐播放错误。"""
        if error == QMediaPlayer.NoError:
            return

        message = self.bgm_player.errorString() or f"错误代码 {error}"
        if self._bgm_scene_controlled:
            self._fail_scene_bgm(message)
            return
        logger.error(
            "背景音乐播放失败：error=%s, message=%s",
            error,
            message,
        )
        failed_path = (
            self._current_bgm_path
            or d_sakiko_config.multi_char_background_music_path.value
        )
        self._recover_bgm_after_failure(failed_path, message)

    def _handle_bgm_media_status(
        self, status: QMediaPlayer.MediaStatus
    ) -> None:
        """处理 Qt 异步报告的无效背景音乐状态。"""
        if status != QMediaPlayer.InvalidMedia:
            self._try_bgm_fade_in()
            return

        message = self.bgm_player.errorString() or "媒体无效或无法解码"
        if self._bgm_scene_controlled:
            self._fail_scene_bgm(message)
            return
        logger.error("背景音乐媒体无效：%s", message)
        failed_path = (
            self._current_bgm_path
            or d_sakiko_config.multi_char_background_music_path.value
        )
        self._recover_bgm_after_failure(failed_path, message)

    def _load_bgm(self, bgm_path: str) -> bool:
        """将背景音乐载入现有播放列表，并显式选中新增条目。"""
        absolute_path = os.path.abspath(bgm_path)
        if not os.path.isfile(absolute_path):
            logger.error("背景音乐文件不存在：%s", absolute_path)
            return False

        self.bgm_player.stop()
        self.bgm_playlist.clear()
        url = QUrl.fromLocalFile(absolute_path)
        if not self.bgm_playlist.addMedia(QMediaContent(url)):
            logger.error(
                "背景音乐无法加入播放列表：path=%s, message=%s",
                absolute_path,
                self.bgm_playlist.errorString(),
            )
            self._current_bgm_path = None
            return False

        # clear() 会把 currentIndex 重置为 -1，addMedia() 不会自动恢复。
        self.bgm_playlist.setCurrentIndex(0)
        self._current_bgm_path = absolute_path
        return True

    def _candidate_bgm_paths(
        self,
        failed_path: str,
        preferred_path: Optional[str] = None,
    ) -> List[str]:
        """按优先级列出可用于回退的背景音乐候选路径。"""
        failed_absolute_path = os.path.abspath(failed_path)
        candidates: List[str] = []

        for candidate in (preferred_path, DEFAULT_MULTI_CHAR_BGM_PATH):
            if candidate is None:
                continue
            candidate_path = os.path.abspath(candidate)
            if (
                candidate_path != failed_absolute_path
                and candidate_path not in candidates
            ):
                candidates.append(candidate_path)

        try:
            bgm_files = sorted(
                (
                    path.resolve()
                    for path in BGM_DIRECTORY.iterdir()
                    if path.is_file()
                    and path.suffix.lower() in SUPPORTED_BGM_SUFFIXES
                ),
                key=lambda path: path.name.casefold(),
            )
        except OSError:
            logger.exception("背景音乐文件夹读取失败：%s", BGM_DIRECTORY)
            bgm_files = []

        for bgm_file in bgm_files:
            candidate_path = os.path.abspath(str(bgm_file))
            if (
                candidate_path != failed_absolute_path
                and candidate_path not in candidates
            ):
                candidates.append(candidate_path)

        return candidates

    def _show_bgm_failure_message(self, message: str) -> None:
        """在界面上提示背景音乐失败原因和处理结果。"""
        QTimer.singleShot(
            0,
            lambda: QMessageBox.warning(self, "背景音乐播放失败", message),
        )

    def _recover_bgm_after_failure(
        self,
        failed_path: str,
        reason: str,
        preferred_fallback: Optional[str] = None,
    ) -> bool:
        """当前背景音乐失效时自动切换到可播放的备用音乐。"""
        if self._recovering_bgm_error:
            return False

        self._recovering_bgm_error = True
        was_playing = self.bgm_player.state() == QMediaPlayer.PlayingState
        self.bgm_player.stop()

        try:
            for candidate_path in self._candidate_bgm_paths(
                failed_path,
                preferred_fallback,
            ):
                validation_error = validate_bgm_media_file(Path(candidate_path))
                if validation_error is not None:
                    logger.error(
                        "备用背景音乐不可用：path=%s, reason=%s",
                        candidate_path,
                        validation_error,
                    )
                    continue

                if not self._load_bgm(candidate_path):
                    continue

                d_sakiko_config.set(
                    d_sakiko_config.multi_char_background_music_path,
                    candidate_path,
                )
                if was_playing:
                    self.bgm_player.play()
                self._show_bgm_failure_message(
                    "当前背景音乐播放失败："
                    f"{reason}\n已自动切换到：{os.path.basename(candidate_path)}"
                )
                return True

            self.bgm_playlist.clear()
            self._current_bgm_path = None
            self._show_bgm_failure_message(
                f"当前背景音乐播放失败：{reason}\n没有找到可用的备用背景音乐。"
            )
            return False
        finally:
            self._recovering_bgm_error = False

    def set_bgm(self) -> None:
        """打开背景音乐选择窗口，并在关闭后应用新的音乐。"""
        if not self.bgm_controls_available():
            return
        old_bgm = self._current_bgm_path or d_sakiko_config.multi_char_background_music_path.value
        was_playing = self.bgm_player.state() == QMediaPlayer.PlayingState
        if was_playing:
            self.bgm_player.pause()

        dialog = CustomBGMDialog(parent=self, current_path=old_bgm)
        dialog.exec_()
        new_bgm = dialog.selected_path
        if new_bgm is None:
            if was_playing:
                self.bgm_player.play()
            return
        self._bgm_scene_controlled = False

        if new_bgm != old_bgm:
            loaded = self._load_bgm(new_bgm)
            recovered_from_failure = False
            if not loaded:
                logger.error("新背景音乐载入失败，尝试恢复原背景音乐：%s", old_bgm)
                loaded = self._recover_bgm_after_failure(
                    new_bgm,
                    "文件不存在或无法载入",
                    old_bgm,
                )
                recovered_from_failure = loaded
            if loaded and was_playing and not recovered_from_failure:
                self.bgm_player.play()
        elif was_playing:
            self.bgm_player.play()

    def set_two_char_names(self):
        if self.current_chat is None:
            self.two_char_names = ["空槽", "空槽"]
            return
        roster = self.theater_cast(self.current_chat)
        form_label = "黑祥" if self.sakiko_state else "白祥"
        self.two_char_names = []
        for role in roster.opening:
            if not role:
                self.two_char_names.append("空槽")
            elif role not in roster.characters:
                self.two_char_names.append(f"{roster.label(role)}（未安装）")
            else:
                name = roster.label(role)
                self.two_char_names.append(f"{name}（{form_label}）" if role == "sakiko" else name)

    def convert_sakiko_state(self):
        if self.current_chat is None or not any(self.character_list[index].character_folder_name == "sakiko"
                                                for index in self.current_char_index if index is not None):
            self.message_queue.put("祥子好像不在…")
            return
        if not self.playback_available():
            self.message_queue.put("请等待生成和播放完成后切换形态。")
            return
        previous = self.current_chat.get_character_form()
        stored_form = self.current_chat.meta.character_forms.get("sakiko")
        self.current_chat.set_character_form("white" if previous == "black" else "black")
        if not self._save_chat():
            if stored_form is None:
                self.current_chat.meta.character_forms.pop("sakiko", None)
            else:
                self.current_chat.set_character_form(stored_form)
            return
        self.sakiko_state = self.current_chat.get_character_form() == "black"
        self.set_two_char_names()
        self.audio_gen_module.sakiko_which_state = self.sakiko_state
        self.load_playback_script()
        self.message_queue.put(f"当前角色：{self.two_char_names[0]} 和 {self.two_char_names[1]}")

    def create_mask_menu(self):
        from live2d_support.mask_actions import mask_actions
        menu = QMenu(self)
        for key, label in (("on", "戴上面具"), ("off", "摘下面具")):
            action = menu.addAction(label)
            action.setData(key)
            action.triggered.connect(lambda checked=False, value=key: self.to_live2d_change_character_queue.put({"type": "mask_action", "action": value}))
        def refresh():
            present = any(self.character_list[index].character_folder_name == "sakiko"
                          for index in self.current_char_index if index is not None)
            bindings = mask_actions(self.current_chat.get_custom_live2d_model_meta("祥子")) if self.current_chat and present and self.sakiko_state else {}
            for action in menu.actions():
                action.setEnabled(action.data() in bindings and self.generate_btn.isEnabled() and not self.pending_turn_uids and (self.playback_idle_value is None or self.playback_idle_value.value))
        menu.aboutToShow.connect(refresh)
        return menu

    def switch_l2d_fps(self):
        self.l2d_fps_dict["current_fps"] = (
            self.l2d_fps_dict["current_fps"] + 1
        ) % len(self.l2d_fps_dict["all_fps"])
        self.to_live2d_change_character_queue.put({
            "type": "switch_l2d_fps",
            "fps": self.get_current_l2d_fps(),
        })

    def get_current_l2d_fps(self):
        return self.l2d_fps_dict["all_fps"][self.l2d_fps_dict["current_fps"]]

    def current_live2d_model_paths(self) -> list[str]:
        """返回当前小剧场两个槽位使用的 Live2D 模型路径。"""
        payload = self._build_active_slots_payload(preserve_playback=True)
        slots = payload.get("slots", [])
        if not isinstance(slots, list):
            return []
        model_paths: list[str] = []
        for slot in slots:
            if not isinstance(slot, dict):
                continue
            model_path = slot.get("model_json_path", "")
            if isinstance(model_path, str) and model_path:
                model_paths.append(model_path)
        return model_paths

    def is_motion_facing_mode_available(self) -> bool:
        """判断当前小剧场模型组合是否支持动作朝向模式。"""
        model_paths = self.current_live2d_model_paths()
        return self._model_paths_support_motion_facing(model_paths)

    @staticmethod
    def _model_paths_support_motion_facing(model_paths: Sequence[str]) -> bool:
        """判断两个模型路径是否共同支持小剧场面对面动作朝向。"""
        if len(model_paths) != 2:
            return False
        try:
            if not all(detect_live2d_runtime_version(model_path) == "v3" for model_path in model_paths):
                return False
            left_capabilities = get_live2d_motion_capabilities(model_paths[0])
            right_capabilities = get_live2d_motion_capabilities(model_paths[1])
            return left_capabilities.supports_position("L") and right_capabilities.supports_position("R")
        except Exception:
            logger.debug("检测小剧场 Live2D 动作朝向能力失败，隐藏动作朝向设置", exc_info=True)
            return False

    def motion_facing_mode_button_text(self) -> str:
        """返回小剧场动作朝向按钮文案。"""
        mode = str(d_sakiko_config.multi_char_motion_facing_mode.value)
        label = "面对面" if mode == "face_to_face" else "正常"
        return f"对话朝向：{label}"

    def toggle_motion_facing_mode(self) -> None:
        """切换并保存小剧场动作朝向模式。"""
        current_mode = str(d_sakiko_config.multi_char_motion_facing_mode.value)
        next_mode = "screen" if current_mode == "face_to_face" else "face_to_face"
        d_sakiko_config.set(d_sakiko_config.multi_char_motion_facing_mode, next_mode)
        self.sync_live2d_active_slots(preserve_playback=True)


    def start_generation(self) -> None:
        """主页生成入口只打开设定副本，不清空剧本或发送请求。"""
        if getattr(self, "_audio_fill", None) is not None:
            return
        if self.current_chat is None or self._generation_context is not None:
            return
        chat = self.current_chat
        indices = list(self.current_char_index)
        if None in indices:
            self.messages_box.setText("请先安装开场角色，再生成剧本。")
            return
        meta = copy.deepcopy(chat.meta.theater.to_dict())
        if not meta.get("situation"):
            meta["situation"] = chat.start_message or ""
        dialog = MoreInfoDialog(
            self.character_list[indices[0]].character_name,
            self.character_list[indices[1]].character_name,
            meta, self, replacing=bool(chat.message_list),
        )
        dialog.info_committed.connect(lambda data: self.submit_generation(dialog, chat, indices, data))
        dialog.exec_()
        dialog.deleteLater()

    def submit_generation(self, dialog, chat, indices, data) -> None:
        """设定窗口唯一提交入口，保存设定后绑定原对话发送 LLM 请求。"""
        storage_error = getattr(self.chat_manager, "storage_error", None)
        if isinstance(storage_error, str) and storage_error:
            QMessageBox.warning(self, "保存失败", storage_error)
            dialog.commit_btn.setEnabled(True)
            return
        if self._generation_context is not None or getattr(self, "_audio_fill", None) is not None:
            dialog.commit_btn.setEnabled(True)
            return
        old_meta = copy.deepcopy(chat.meta.theater)
        old_start = chat.start_message
        chat.update_theater_meta(data)
        if not self._save_chat():
            chat.meta.theater = old_meta
            chat.start_message = old_start
            dialog.commit_btn.setEnabled(True)
            return
        self._generation_context = {
            "chat": chat, "indices": list(indices), "sakiko_state": self.sakiko_state,
            "audio": self.can_generate_audio_for_current_chat,
            "auto_audio": dialog.auto_synthesize_audio.isChecked(),
        }
        self.set_playback_block("generation", True)
        self.generate_btn.setEnabled(False)
        temporary_input = copy.deepcopy(data)
        # 这里必须用原始角色名判断，不能用 two_char_names（可能带“黑祥/白祥”后缀）。
        char_0_name = self.character_list[indices[0]].character_name
        char_1_name = self.character_list[indices[1]].character_name
        sakiko_suffix = "（此时祥子为黑祥）" if self.sakiko_state else "（此时祥子为白祥）"

        if char_0_name == "祥子":
            temporary_input["character_0"]["talk_style"] = (
                temporary_input["character_0"]["talk_style"] + sakiko_suffix
            )
            self.audio_gen_module.sakiko_which_state = self.sakiko_state
        elif char_1_name == "祥子":
            temporary_input["character_1"]["talk_style"] = (
                temporary_input["character_1"]["talk_style"] + sakiko_suffix
            )
            self.audio_gen_module.sakiko_which_state = self.sakiko_state

        request = {
            "char_index": indices,
            "user_input": temporary_input,
            "performance_models": {
                str(slot.get("character_name")): slot.get("model_json_path")
                for slot in self._build_active_slots_payload().get("slots", [])
                if isinstance(slot, dict)
            },
        }
        try:
            self.qt2dp_queue.put(request)
        except (OSError, ValueError) as error:
            self.generation_failed(f"请求未能发送，原剧本已保留：{error}")
            dialog.commit_btn.setEnabled(True)
            return
        dialog.accept()

    def generation_failed(self, message) -> None:
        """生成或解析失败时释放入口，保留当前与原目标对话的全部消息。"""
        self._generation_context = None
        self.set_playback_block("generation", False)
        self.generate_btn.setEnabled(True)
        self.messages_box.setText(message)

    def handle_response(self,response):
        """验证整份生成结果后进入合成，失败时保留旧剧本并释放生成入口。"""
        if self._generation_context is None:
            return
        if response=='error':
            self.generation_failed("生成失败，原剧本已保留。")
            return

        parsed = self.robust_json_parse(response) if isinstance(response, str) else None
        if isinstance(parsed, dict) and parsed.get("kind") == "llm-result":
            from llm.types import LLMResult
            result = LLMResult(**parsed["result"])
            self._generation_context["llm_result"] = result
            from chat.archive import legacy_turn
            target = self._generation_context["chat"]
            target.turns.append(legacy_turn())
            target.record_model_response(result)
            if not self._save_chat():
                self.generation_failed("响应保留在内存中，保存成功后才能继续生成。")
                return
            response = result.text
        self.original_response = self.robust_json_parse(response) if isinstance(response, str) else []
        # self.display_timer.setSingleShot(True)
        # self.display_timer.start(1000)
        if (not isinstance(self.original_response, list) or not self.original_response
                or any(not isinstance(turn, dict) or not isinstance(turn.get("speaker"), str)
                       or not isinstance(turn.get("text"), str) or not turn["text"].strip()
                       for turn in self.original_response)):
            self.generation_failed("生成结果格式无效，原剧本已保留。")
            return
        self.char_0_talk_texts=[]
        self.char_0_talk_emotions=[]
        self.char_0_audio_path_list=[]
        self.char_talk_texts_match_original_response_indices=[]
        self.char_1_talk_texts=[]
        self.char_1_talk_emotions=[]
        self.char_1_audio_path_list=[]
        idx_0, idx_1 = self._generation_context["indices"]
        for i,turn in enumerate(self.original_response):
            speaker_name_from_llm = turn.get('speaker', '').strip()  # 去除首尾空格
            text = turn.get('text', '')
            emotion = str(turn.get('emotion') or "happiness")

            # === 【关键修改】使用智能匹配 ===
            matched_idx = self.match_speaker_index(speaker_name_from_llm, [idx_0, idx_1])

            if matched_idx == idx_0:
                self.char_0_talk_texts.append(text)
                self.char_0_talk_emotions.append(emotion)
                self.char_talk_texts_match_original_response_indices.append('char_0')
            elif matched_idx == idx_1:
                self.char_1_talk_texts.append(text)
                self.char_1_talk_emotions.append(emotion)
                self.char_talk_texts_match_original_response_indices.append('char_1')
            else:
                # 两个都没匹配上（比如大模型突然输出了“旁白”或者幻觉出了第三个人）
                self.char_talk_texts_match_original_response_indices.append('skipped')
                logger.warning("无法识别说话人 '%s'，已跳过该句，内容：%s", speaker_name_from_llm, text)
                self.generation_failed("生成结果含未知角色，原剧本已保留。")
                return

        self._generation_serial += 1
        self.audio_gen_module.audio_language_choice="日英混合"

        if not self._generation_context["audio"] or not self._generation_context["auto_audio"]:
            self.char_0_audio_path_list = []
            self.char_1_audio_path_list = []
            self.messages_box.setText("缺少语音模型，跳过语音生成，直接展示文本"
                                      if self._generation_context["auto_audio"]
                                      else "已关闭自动合成音频，直接展示文本")
            self.final_handle_response([])
            return

        self.handle_response_continue()

    def handle_response_continue(self):
        """使用提交时绑定的第一名角色合成，避免切换对话后角色串位。"""
        context = self._generation_context
        self.messages_box.setText(f"生成 {self.character_list[context['indices'][0]].character_name} 的语音..")
        self.audio_gen_generate_audio_thread_0 = WaitUntilAudioGenModuleSynthesisComplete(
            self.audio_gen_module,
            self.char_0_talk_texts,
            self.character_list[context["indices"][0]],
            context["sakiko_state"],
            self.audio_gen_module.audio_language_choice,
            self.char_0_talk_emotions,
            generation_options=theater_voice_options(self, self.character_list[context["indices"][0]]),
        )
        self.audio_gen_generate_audio_thread_0.synthesis_complete_signal.connect(self.handle_response_continue_1)
        self.audio_gen_generate_audio_thread_0.synthesis_failed_signal.connect(self.generation_failed)
        self.audio_gen_generate_audio_thread_0.start()

    def handle_response_continue_1(self,char_0_audio_path_list):
        """接收第一名角色音频并继续合成第二名角色。"""
        self.char_0_audio_path_list=char_0_audio_path_list
        self.handle_response_continue_2()

    def handle_response_continue_2(self):
        """使用提交时绑定的第二名角色完成语音合成。"""
        context = self._generation_context
        self.messages_box.setText(f"生成 {self.character_list[context['indices'][1]].character_name} 的语音..")
        self.audio_gen_generate_audio_thread_1 = WaitUntilAudioGenModuleSynthesisComplete(
            self.audio_gen_module,
            self.char_1_talk_texts,
            self.character_list[context["indices"][1]],
            context["sakiko_state"],
            self.audio_gen_module.audio_language_choice,
            self.char_1_talk_emotions,
            generation_options=theater_voice_options(self, self.character_list[context["indices"][1]]),
        )
        self.audio_gen_generate_audio_thread_1.synthesis_complete_signal.connect(self.final_handle_response)
        self.audio_gen_generate_audio_thread_1.synthesis_failed_signal.connect(self.generation_failed)
        self.audio_gen_generate_audio_thread_1.start()
    def final_handle_response(self,char_1_audio_path_list=None):
        """整份结果可用后一次替换原目标剧本；保存失败回滚，不污染其他对话。"""
        context = self._generation_context
        if context is None:
            return
        target = context["chat"]
        if not any(chat is target for chat in self.chat_manager.chat_list):
            self.generation_failed("原对话已删除，生成结果未写入其他对话。")
            return
        self.char_1_audio_path_list = char_1_audio_path_list or []
        try:
            playlist = self._build_playlist_queue(context["indices"])
            messages = [self._message_from_turn_dict(turn) for turn in playlist]
        except (ValueError, TypeError, KeyError) as error:
            logger.warning("生成结果转换失败：%s", error)
            self.generation_failed("生成结果无效，原剧本已保留。")
            return
        target.message_list = []
        target.clear_message_list()
        result = context.get("llm_result")
        if result is not None:
            target.record_model_response(result)
        for message in messages:
            target.add_message(message)
            binding = getattr(message, "_archive_binding", None)
            if binding:
                timeline, identifier = binding
                entry = next(item[2] for item in timeline.entries() if item[2]["id"] == identifier)
                entry["spoken"]["language"] = "ja"
        if not self._save_chat():
            self.generation_failed("新剧本保留在内存中，保存成功后才能继续操作。")
            return
        self._generation_context = None
        self.set_playback_block("generation", False)
        self.messages_box.setText(f"对话生成完毕")
        self.display_timer.setSingleShot(True)
        self.display_timer.start(1000)
        self.generate_btn.setEnabled(True)

        # 已整份保存，不再通过舞台逐句回执追加消息。
        self.pending_turn_uids.clear()
        self.refresh_chat_list()
        if self.current_chat is target:
            self.playlist_queue = playlist
            self.refresh_chat_display()
            self.load_playback_script()

    def display_this_turn_text(self,this_turn_elements):
        """分发舞台状态和预览回执，正式回放不再通过回执追加存档。"""
        if this_turn_elements.get("type") == "multi_char_bgm":
            if (this_turn_elements.get("session") == self._playback_session
                    and this_turn_elements.get("revision") == self._playback_revision):
                preview = this_turn_elements.get("preview_session")
                if preview is None or (self.performance_editor is not None
                                       and preview == self.performance_editor.session_id):
                    self.apply_scene_bgm(this_turn_elements["config"], this_turn_elements.get("entry", False))
            return
        if this_turn_elements.get("type") == "multi_char_playback":
            self.receive_playback_state(this_turn_elements)
            return
        if this_turn_elements.get("type") == "multi_char_playback_turn":
            return
        if this_turn_elements.get("type") == "multi_char_scene_error":
            self.message_queue.put(this_turn_elements.get("error", "场景加载失败。"))
            return
        if this_turn_elements.get("type") in (
                "multi_char_preview", "multi_char_transition", "multi_char_window", "expression_editor"):
            if self.performance_editor is not None:
                self.performance_editor.receive(this_turn_elements)
            return
        # 剧本已在生成成功时整份保存，旧播放进程的裸台词回执也不能写入当前对话。

    def on_link_clicked(self, url: QUrl) -> None:
        """处理聊天区链接点击：支持单条消息回放。"""
        if self.current_chat is None:
            return

        url_str = url.toString()
        if not url_str.startswith("replay:"):
            return

        try:
            index = int(url_str.split(":", 1)[1])
        except ValueError:
            return

        if not (0 <= index < len(self.current_chat.message_list)):
            return

        self.request_sentence_playback(index)

    def _single_replay_payload(self, index: int) -> Dict[str, Any]:
        """携带整段场景配置，单句回放可从默认舞台解析到目标句。"""
        messages = ViewerGUI._playback_messages(self, self.current_chat)
        # 当前句与上下文使用独立字典，避免形成递归引用或写入消息存档。
        turn = dict(messages[index])
        turn["scene_context"] = {"messages": messages, "index": index}
        return turn

    def on_stage_closed(self) -> None:
        """Live2D 退出时保留编排草稿，让用户仍可保存或放弃。"""
        highlight = getattr(self, "_playback_highlight", None)
        if highlight is not None:
            highlight.reset()
        self._playback_stage_available = False
        self._playback_pending.clear()
        self._editor_request = None
        self.update_bgm_controls()
        if self.performance_editor is not None:
            self.performance_editor.stage_closed()

    def open_performance_editor(self, index: int) -> None:
        """先由舞台确认空闲并占用输入，再创建编排窗口。"""
        if self.performance_editor is not None:
            self.performance_editor.resource_window.raise_()
            return
        if self.current_chat is None or not 0 <= index < len(self.current_chat.message_list):
            return
        if not self.playback_available():
            QMessageBox.information(self, "演出编排", "请等待生成、合成或当前播放结束后再进入编排。")
            return
        request_id = self.send_playback_command("reserve_editor")
        self._editor_request = {"request_id": request_id, "chat": self.current_chat,
                                "message": self.current_chat.message_list[index]}
        QTimer.singleShot(10000, lambda: self._expire_editor_request(request_id))

    def _expire_editor_request(self, request_id: str) -> None:
        """舞台未确认时取消占用申请，迟到确认不能执行失效的编辑操作。"""
        request = self._editor_request
        if request is not None and request["request_id"] == request_id:
            self._editor_request = None
            self._playback_pending.discard(request_id)
            self.send_playback_command("release_editor", reservation_id=request_id)
            operation = {"delete": "删除本句", "insert": "添加台词", "clone": "复制剧本"}.get(request.get("kind"), "进入编排")
            self.message_queue.put(f"演出窗口未响应，请稍后重试{operation}。")

    def delete_sentence(self, index: int) -> None:
        """删除前预留空闲舞台，确认期间也不允许正式播放启动。"""
        if self.current_chat is None or not 0 <= index < len(self.current_chat.message_list):
            return
        if not self.playback_available():
            self.message_queue.put("请等待生成、合成或当前播放结束后再删除台词。")
            return
        request_id = self.send_playback_command("reserve_editor")
        self._editor_request = {"request_id": request_id, "kind": "delete",
                                "chat": self.current_chat,
                                "message": self.current_chat.message_list[index],
                                "session": self._playback_session, "revision": self._playback_revision}
        QTimer.singleShot(10000, lambda: self._expire_editor_request(request_id))

    def _delete_reserved_sentence(self, request: dict) -> None:
        """确认并持久删除原消息，只有成功保存才重建正式剧本。"""
        from ui_small_theater.multi_char_message_edit import confirm_message_deletion, delete_saved_message

        chat, message = request["chat"], request["message"]

        def still_current():
            """模态确认也会处理事件，保存前再次验证原聊天和任务状态。"""
            worker = getattr(self, "generate_thread", None)
            return (self._playback_stage_available
                    and self._playback_session == request["session"]
                    and self._playback_revision == request["revision"]
                    and self.current_chat is chat
                    and any(item is message for item in chat.message_list)
                    and self._generation_context is None and self._audio_regeneration is None
                    and self.performance_editor is None
                    and not self._playback_blocked_reasons
                    and not (worker is not None and worker.isRunning()))

        try:
            if not still_current() or not confirm_message_deletion(self, message):
                return
            if not still_current():
                return
            roster = self.theater_cast(chat) if hasattr(self, "theater_cast") else None
            if not delete_saved_message(chat, message, self._save_chat, roster=roster):
                return
            # 先刷新运行时身份，再渲染文本；渲染可能处理迟到的 Qt 回执。
            self.load_playback_script(preserve_scene=True)
            self.refresh_chat_display()
            self.refresh_chat_list()
        except Exception as error:
            QMessageBox.warning(self, "无法删除本句", str(error))
        finally:
            self.send_playback_command("release_editor", reservation_id=request["request_id"])

    def insert_sentence(self, index: int, after: bool) -> None:
        """添加首句或在所选句前后插句；填写表单前先预约空闲舞台。"""
        if self.current_chat is None or (self.current_chat.message_list
                                        and not 0 <= index < len(self.current_chat.message_list)):
            return
        if not self.playback_available():
            self.message_queue.put("请等待生成、合成或当前播放结束后再添加台词。")
            return
        request_id = self.send_playback_command("reserve_editor")
        self._editor_request = {"request_id": request_id, "kind": "insert", "after": after,
                                "chat": self.current_chat,
                                "message": self.current_chat.message_list[index] if self.current_chat.message_list else None,
                                "session": self._playback_session, "revision": self._playback_revision}
        QTimer.singleShot(10000, lambda: self._expire_editor_request(request_id))

    def _insert_reserved_sentence(self, request: dict) -> None:
        """复用编排器填写表单与新句初始化，保存成功后重建正式待播剧本。"""
        from live2d_support.multi_char_resources import TheaterResources, initial_message_timeline
        from ui_small_theater.multi_char_insert_dialog import MultiCharInsertDialog
        from ui_small_theater.multi_char_message_edit import insert_saved_message
        from ui_constants import char_info_json

        chat, anchor = request["chat"], request["message"]

        def still_current():
            """表单处理事件期间可能换剧本或启动其他任务，不能再沿用旧目标。"""
            worker = getattr(self, "generate_thread", None)
            return (self._playback_stage_available
                    and self._playback_session == request["session"]
                    and self._playback_revision == request["revision"]
                    and self.current_chat is chat
                    and (not chat.message_list if anchor is None else any(item is anchor for item in chat.message_list))
                    and self._generation_context is None and self._audio_regeneration is None
                    and self.performance_editor is None
                    and not self._playback_blocked_reasons
                    and not (worker is not None and worker.isRunning()))

        try:
            if not still_current():
                return
            payload = self._build_active_slots_payload(preserve_playback=True)
            slots = payload["slots"]
            names = [slot["character_name"] for slot in slots]
            roster = self.theater_cast(chat) if hasattr(self, "theater_cast") else None
            if roster is not None:
                index = (next(index for index, item in enumerate(chat.message_list) if item is anchor)
                         + int(request["after"])) if anchor is not None else 0
                previous = roster.casts()[index - 1] if index else roster.opening
                dialog = MultiCharInsertDialog(names, anchor.character_name if anchor is not None else names[0],
                                               self, roster=roster, previous=previous, save=self._save_chat)
            else:
                dialog = MultiCharInsertDialog(names, anchor.character_name if anchor is not None else names[0], self)
            try:
                if dialog.exec_() != QDialog.Accepted:
                    return
                data = dialog.message_data()
                cast = dialog.selected_cast() if roster is not None else None
            finally:
                dialog.deleteLater()
            if not still_current() or not data["text"].strip():
                return
            target = Message.from_dict(data)
            if roster is not None:
                payload = roster.payload(cast)
                slots = payload["slots"]
                names = [slot["character_name"] for slot in slots if slot["character_name"]]
            resources = {}
            for index, slot in enumerate(slots):
                direction = ("L" if index == 0 else "R") if payload.get("motion_facing_mode") == "face_to_face" else "C"
                if slot["character_name"]:
                    resources[slot["character_name"]] = TheaterResources(slot.get("model_json_path"), direction)
            palette = [item["theme_color"] for item in char_info_json.values() if item.get("theme_color")]
            target.performance_timeline = initial_message_timeline(target, names, resources, palette)
            if roster is not None:
                target.performance_timeline = roster.timeline(target.performance_timeline, for_storage=True)
            if not insert_saved_message(chat, anchor, target, request["after"], self._save_chat, roster=roster, cast=cast):
                return
            self.load_playback_script(preserve_scene=True)
            self.refresh_chat_display()
            self.refresh_chat_list()
        except Exception as error:
            QMessageBox.warning(self, "无法添加台词", str(error))
        finally:
            self.send_playback_command("release_editor", reservation_id=request["request_id"])

    def _open_reserved_editor(self, request: dict) -> None:
        """使用申请时绑定的消息对象，初始化失败时释放舞台占用。"""
        chat, message = request["chat"], request["message"]
        if (self.current_chat is not chat or not any(item is message for item in chat.message_list)
                or self._generation_context is not None or self._audio_regeneration is not None):
            self.send_playback_command("release_editor", reservation_id=request["request_id"])
            return
        from ui_small_theater.multi_char_editor import MultiCharEditor
        payload = self._build_active_slots_payload(preserve_playback=True)
        try:
            cast_options = {"roster": self.theater_cast(chat)} if hasattr(self, "theater_cast") else {}
            self.performance_editor = MultiCharEditor(
                self, chat, message,
                payload["slots"], payload["motion_facing_mode"],
                **cast_options,
            )
            settings = getattr(self, "settings_dialog", None)
            if settings is not None:
                settings.close()
        except (OSError, ValueError, RuntimeError) as error:
            self.setEnabled(True)
            self.send_playback_command("release_editor", reservation_id=request["request_id"])
            QMessageBox.warning(self, "无法进入编排", str(error))

    def open_editor(self, index: int) -> None:
        """打开编辑器，修改当前对话中的指定消息。"""
        if getattr(self, "_audio_fill", None) is not None:
            return
        if self.current_chat is None or not (0 <= index < len(self.current_chat.message_list)):
            return

        current_data = self._turn_dict_from_message(self.current_chat.message_list[index])
        dialog = ElementEditorDialog(current_data, self)
        if dialog.exec_() != QDialog.Accepted:
            return

        new_data = dialog.get_new_data()
        # 台词编辑保留原编排；正常无声只在演出编辑器保存时清理越界。
        self.current_chat.message_list[index] = self._message_from_turn_dict(new_data)
        self._save_chat()
        self.refresh_chat_display()
        self.refresh_chat_list()

    def refresh_chat_display(self) -> None:
        """基于当前 Chat 对象重新渲染 QTextBrowser，保留滚动位置。"""
        scroll_bar = self.chat_display.verticalScrollBar()
        saved_position = scroll_bar.value()
        was_at_bottom = saved_position == scroll_bar.maximum()

        highlight = getattr(self, "_playback_highlight", None)
        chat_id = self.current_chat.chat_id if self.current_chat else None
        ranges = []
        if highlight is not None:
            highlight.set_ranges([], chat_id)

        self.chat_display.clear()

        if self.current_chat is not None:
            for index, msg in enumerate(self.current_chat.message_list):
                # 必须分两次添加，先添加文本再添加翻译，才能正确显示换行
                # 一次添加时，即使文本-翻译之间有换行，文本和翻译也会被挤在一起显示，无法区分
                text_html, translation_html = self.render_message_html(index, msg)
                document = self.chat_display.document()
                start = document.characterCount() - 1 + int(not document.isEmpty())
                self.chat_display.append(text_html)
                if translation_html.strip():
                    self.chat_display.append(translation_html)
                ranges.append((start, document.characterCount() - 1))

        QApplication.processEvents()

        if was_at_bottom:
            scroll_bar.setValue(scroll_bar.maximum())
        else:
            scroll_bar.setValue(saved_position)

        self.update_script_button_visibility()
        if highlight is not None:
            highlight.set_ranges(ranges, chat_id)

    def fill_missing_audio(self) -> None:
        """确认缺失范围后逐句复用单句合成，已有音频不覆盖。"""
        if self.current_chat is None or not self.current_chat.message_list or not self.playback_available():
            return
        from live2d_support.multi_char_resources import audio_span
        chat = self.current_chat
        pending, existing, skipped = [], 0, 0
        for message in chat.message_list:
            if audio_span(message.audio_path or "", message.text).path:
                existing += 1
                continue
            character = ViewerGUI._voice_character(self, message)
            if message.muted or not message.text.strip() or character is None or not character.has_valid_voice_model():
                skipped += 1
            else:
                pending.append(message)
        summary = f"待补齐 {len(pending)} 句，已有音频 {existing} 句，跳过 {skipped} 句。"
        if not pending:
            QMessageBox.information(self, "补齐音频", summary + "\n没有可补齐的音频。")
            return
        snapshot = [(message, message.as_dict()) for message in chat.message_list]
        box = QMessageBox(QMessageBox.Question, "补齐音频", summary +
                          "\n无角色、静音或缺少可用语音模型的台词会跳过。是否开始？",
                          QMessageBox.Yes | QMessageBox.No, self)
        box.button(QMessageBox.Yes).setText("开始补齐")
        box.button(QMessageBox.No).setText("取消")
        box.setDefaultButton(QMessageBox.No)
        if box.exec_() != QMessageBox.Yes:
            return
        if (self.current_chat is not chat or not self.playback_available()
                or len(snapshot) != len(chat.message_list)
                or any(old is not new or old.as_dict() != data
                       for (old, data), new in zip(snapshot, chat.message_list))):
            return
        widgets = [self.fill_audio_btn, self.generate_btn, self.edit_script_btn,
                   self.chat_manage_panel, self.chat_display, self.btn_settings]
        if self.settings_dialog is not None:
            widgets.append(self.settings_dialog)
        task = {"chat": chat, "pending": pending, "success": 0, "failed": 0,
                "skipped": skipped, "stop": False,
                "widgets": [(widget, widget.isEnabled()) for widget in widgets]}
        self._audio_fill = task
        self.display_timer.stop()
        self.set_playback_block("audio_fill", True)
        for widget, _ in task["widgets"]:
            widget.setEnabled(False)
        self._advance_audio_fill(task)

    def _advance_audio_fill(self, task) -> None:
        """上一句线程退出后再启动下一句，整批期间保持播放占用。"""
        if task is not self._audio_fill:
            return
        if not task["pending"] or task["stop"]:
            self._finish_audio_fill(task)
            return
        message = task["pending"].pop(0)
        task["thread_finished"] = False
        index = next((i for i, item in enumerate(task["chat"].message_list) if item is message), -1)
        try:
            started = self.regenerate_audio(index,
                lambda success, reason: self._record_audio_fill(task, success),
                autoplay=False, batch_task=task)
        except Exception:
            logger.exception("启动补齐音频失败")
            task["stop"] = True
            started = False
        if not started:
            if self._audio_regeneration is not None:
                self.finish_audio_regeneration(self._audio_regeneration, False, "未能启动音频合成。")
            else:
                task["failed"] += 1
            self._finish_audio_fill(task)

    def _audio_fill_thread_finished(self, task) -> None:
        """保存失败弹框可能先收到线程退出；等待该句回填完成再继续。"""
        if task is self._audio_fill:
            task["thread_finished"] = True
            if self._audio_regeneration is None:
                self._advance_audio_fill(task)

    def _record_audio_fill(self, task, success) -> None:
        """只计数，下一句由线程 finished 信号调度。"""
        if task is self._audio_fill:
            task["success" if success else "failed"] += 1

    def _finish_audio_fill(self, task) -> None:
        """释放整批操作占用，重新装载已保存剧本并弹框汇总。"""
        if task is not self._audio_fill:
            return
        self.refresh_chat_display()
        self.load_playback_script(preserve_scene=True)
        self._audio_fill = None
        self.set_playback_block("audio_fill", False)
        for widget, enabled in task["widgets"]:
            widget.setEnabled(enabled)
        title = "音频补齐已停止" if task["pending"] or task["stop"] else "音频补齐完成"
        result = f"成功 {task['success']} 句，失败 {task['failed']} 句，跳过 {task['skipped']} 句。"
        if task["pending"]:
            result += f"\n剩余 {len(task['pending'])} 句未处理，可再次点击补齐音频。"
        self.messages_box.setText(title)
        QMessageBox.information(self, title, result)

    def regenerate_audio(self, index: int, on_complete=None, *, autoplay=True, batch_task=None) -> bool:
        """捕获原聊天、消息及输入快照，合成回填不使用当前聊天下标。"""
        batch = getattr(self, "_audio_fill", None)
        if batch is not None and batch_task is not batch:
            return False
        editor = self.performance_editor
        dialog_parent = editor.resource_window if editor is not None else self
        worker = getattr(self, "generate_thread", None)
        if worker is not None and worker.isRunning():
            QMessageBox.information(dialog_parent, "正在合成", "请等待当前音频生成完成。")
            return False
        if batch is None and self.performance_editor is None and not self.playback_available():
            self.message_queue.put("请等待当前播放结束")
            return False
        self.audio_gen_module.audio_language_choice = "日英混合"
        if self.current_chat is None or not (0 <= index < len(self.current_chat.message_list)):
            return False

        message = self.current_chat.message_list[index]
        if not message.character_name:
            QMessageBox.information(dialog_parent, "无法合成", "这句台词未选择语音角色，无法生成音频。")
            return False
        voice_character = ViewerGUI._voice_character(self, message)
        if voice_character is None or not voice_character.has_valid_voice_model():
            QMessageBox.information(dialog_parent, "无法合成", "请检查当前角色的语音模型、参考音频和参考文本配置。")
            return False
        self._audio_regeneration_callback = on_complete
        self._audio_regeneration_autoplay = autoplay
        self.regenerate_text = message.text
        self.regenerate_emotion = (
            message.emotion.as_string()
            if hasattr(message.emotion, "as_string")
            else str(message.emotion or "happiness")
        )
        self._audio_regeneration = (self.current_chat, message, message.text, message.audio_path, object())
        self.set_playback_block("audio", True)
        self.regenerate_character = voice_character
        self.regenerate_audio_continue()
        return True

    def regenerate_audio_continue(self):
        """启动已捕获消息的语音合成，并固定本次回填上下文。"""
        self.generate_thread = WaitUntilAudioGenModuleSynthesisComplete(
            self.audio_gen_module,
            [self.regenerate_text],
            self.regenerate_character,
            self.sakiko_state,
            self.audio_gen_module.audio_language_choice,
            [self.regenerate_emotion],
            generation_options=theater_voice_options(self, self.regenerate_character),
        )
        context = self._audio_regeneration
        self.generate_thread.synthesis_complete_signal.connect(
            lambda paths, target=context: self.replace_audio_path(paths, target)
        )
        self.generate_thread.synthesis_failed_signal.connect(
            lambda reason, target=context: self.finish_audio_regeneration(target, False, reason)
        )
        batch = getattr(self, "_audio_fill", None)
        if batch is not None:
            self.generate_thread.finished.connect(lambda target=batch: self._audio_fill_thread_finished(target))
        self.generate_thread.start()

    def finish_audio_regeneration(self, context, success, reason, *, stop_batch=False):
        """统一结束重生成任务，通知编排器解锁并保留失败前的数据。"""
        if context is not self._audio_regeneration:
            return
        callback = getattr(self, "_audio_regeneration_callback", None)
        self._audio_regeneration = None
        self._audio_regeneration_callback = None
        if stop_batch and getattr(self, "_audio_fill", None) is not None:
            self._audio_fill["stop"] = True
        self.set_playback_block("audio", False)
        self.message_queue.put(reason)
        if callback is not None:
            callback(success, reason)
        batch = getattr(self, "_audio_fill", None)
        if batch is not None and batch.get("thread_finished"):
            QTimer.singleShot(0, lambda target=batch: self._advance_audio_fill(target))

    def replace_audio_path(self, audio_path, context=None):
        """只替换有效原消息，持久保存新音频并校验全部角色轨道。"""
        if context is None or context is not self._audio_regeneration:
            return
        chat, message, text, previous_path, token = context
        if (not any(item is message for item in chat.message_list)
                or message.text != text or message.audio_path != previous_path):
            self.finish_audio_regeneration(context, False, "原消息已变化，未替换音频。")
            return
        from live2d_support.multi_char_resources import audio_span
        from performance_types import trim_timeline
        span = audio_span(str(audio_path[0] or "") if audio_path else "", text)
        if not span.path:
            self.finish_audio_regeneration(context, False, "音频生成失败，原音频与编排已保留")
            return
        old_timeline = message.performance_timeline
        new_timeline, removed = trim_timeline(old_timeline, span.duration_ms)
        message.audio_path = span.path
        message.performance_timeline = new_timeline
        if not self._save_chat():
            message.audio_path = previous_path
            message.performance_timeline = old_timeline
            self.finish_audio_regeneration(context, False, "音频保存失败，原音频与编排已保留", stop_batch=True)
            return
        autoplay = getattr(self, "_audio_regeneration_autoplay", True)
        self.finish_audio_regeneration(context, True,
                                       f"生成完毕；已移除 {removed} 个越界编排事件" if removed else "生成完毕")
        if autoplay and self.current_chat is chat and self.performance_editor is None:
            index = next(index for index, item in enumerate(chat.message_list) if item is message)
            # unblock 与 single 有序执行，使用保存后的快照并将播放位置设为本句。
            self.send_playback_command("single", index=index,
                                       messages=ViewerGUI._playback_messages(self, chat))

    def _save_chat(self) -> bool:
        """保存失败时提示用户，并让调用者停止后续成功流程。"""
        try:
            self.chat_manager.save()
            return True
        except Exception as exc:
            parent = self
            editor = getattr(self, "performance_editor", None)
            if editor is not None:
                window = QApplication.activeModalWidget() or editor.resource_window
                parent = window if window.isEnabled() else None
            QMessageBox.warning(parent, "保存失败", f"无法保存到磁盘，请重试。\n{exc}")
            return False

    def save_history_data(self):
        if not self._save_chat():
            return
        self.message_queue.put("已保存最新记录")


    def close_program(self) -> None:
        """退出按钮统一走窗口关闭时的保存确认。"""
        self.close()

    def closeEvent(self, event: QCloseEvent) -> None:
        """关闭前保存，失败时允许重试、放弃或继续留在程序中。"""
        if getattr(self, "_audio_fill", None) is not None:
            QMessageBox.information(self, "正在补齐音频", "请等待音频补齐完成后再退出。")
            event.ignore()
            return
        if self.performance_editor is not None:
            self.performance_editor.request_close()
            if self.performance_editor is not None:
                event.ignore()
                return
        from runtime.storage_ui import save_before_close
        if not save_before_close(self.chat_manager, self):
            event.ignore()
            return
        self.to_live2d_change_character_queue.put('EXIT')
        self.audio_gen_module.shutdown_worker()
        self.dp2qt_queue.put('EXIT')
        self.message_queue.put('EXIT')
        self.qt2dp_queue.put('EXIT')
        event.accept()

    def match_speaker_index(self, llm_name, candidate_indices):
        """
        智能匹配说话人。
        :param llm_name: 大模型输出的名字 (如 "愛音", "Role: 素世")
        :param candidate_indices: 当前场上的角色索引列表 [0, 1]
        :return: 匹配到的角色索引，如果都没匹配上返回 None
        """
        if not llm_name:
            return None

        best_match_idx = None
        max_score = 0

        # 转换为集合，方便做交集运算
        llm_name_set = set(llm_name)

        for idx in candidate_indices:
            local_name = self.character_list[idx].character_name
            local_name_set = set(local_name)

            # --- 策略 A: 完全相等 (得分最高) ---
            if llm_name == local_name:
                return idx

            # --- 策略 B: 包含关系 (得分次高) ---
            # 应对 "Role: 爱音" 或 "爱音(高兴)" 这种情况
            if local_name in llm_name:
                return idx

            # --- 策略 C: 字符交集 (解决繁体/错别字的关键) ---
            # 计算两个名字里有多少个字是相同的
            common_chars = llm_name_set & local_name_set
            score = len(common_chars)

            # 如果有重合的字，并且比之前的匹配度更高
            if score > 0 and score > max_score:
                max_score = score
                best_match_idx = idx

        # 这里可以加个阈值，比如至少重合1个字
        return best_match_idx

    def robust_json_parse(self,llm_output):
        """
        提高鲁棒性，防止大模型回传的 JSON 胡言乱语
        """
        #去掉可能会导致解析失败的特殊控制字符
        llm_output = llm_output.strip()
        #print(llm_output)

        # === 策略 A：直接尝试解析 ===
        try:
            return json.loads(llm_output)
        except json.JSONDecodeError:
            pass

        # === 策略 B：正则提取 (解决"外部多了字"的问题) ===
        # 寻找最外层的 [] 或 {}
        # re.DOTALL 让 . 也能匹配换行符
        match = re.search(r'(\[.*\]|\{.*\})', llm_output, re.DOTALL)

        json_str = ""
        if match:
            json_str = match.group(1)
        else:
            # 如果连括号都找不到，那真的没救了
            logger.warning("未在输出中找到 JSON 结构，重新生成一遍。")
            return []

        # === 策略 C：再次尝试标准解析 (针对提取后的字符串) ===
        try:
            return json.loads(json_str)
        except json.JSONDecodeError:
            pass  # 还是失败？可能是用了单引号

        # === 策略 D：AST 评估 (解决"单引号"或"Python风格字典"问题) ===
        # 大模型经常把 JSON 写成 Python 字典（比如用 ' 而不是 "）
        # ast.literal_eval 可以安全地把 Python 格式的字符串转成对象
        try:
            return ast.literal_eval(json_str)
        except (ValueError, SyntaxError):
            pass

        # === 策略 E：手动修补常见错误 (简单的漏逗号) ===
        # 这是一个比较暴力的修补：如果在 } 和 { 之间少了逗号，强行加一个
        try:
            # 把 "} {" 替换成 "}, {"
            fixed_str = re.sub(r'\}\s*\{', '}, {', json_str)
            return json.loads(fixed_str)
        except:
            pass

        logger.debug("解析彻底失败，原始内容：\n%s", llm_output)
        return []  # 返回空列表作为兜底




if __name__ == "__main__":
    import multiprocessing as mp
    from dp_local_multi_char import DSLocalAndVoiceGen
    from audio_generator import AudioGenerate
    from multi_char_live2d_module import run_live2d_process

    # Windows/macOS 下默认是 spawn；显式声明有助于一致性
    mp.freeze_support()
    ctx = mp.get_context("spawn")

    setup_logging()

    os.chdir(os.path.dirname(os.path.abspath(__file__)))

    from runtime.runtime_lock import RuntimeLockBusy, acquire_runtime_lock
    try:
        runtime_lease = acquire_runtime_lock(project_root, "theater")
        get_chat_manager(write_scope=ChatType.SMALL_THEATER)
    except (RuntimeLockBusy, RuntimeError, OSError) as exc:
        print(str(exc))
        raise SystemExit(1)

    get_char_attr = character.GetCharacterAttributes()

    dp_module = DSLocalAndVoiceGen(get_char_attr.character_class_list)
    audio_gen = AudioGenerate()
    audio_gen.if_small_theater_mode = True

    # === 进程/线程通信：统一用 multiprocessing 的 Queue（spawn 语义下可用）===
    # 重要：不要在启动 Live2D 子进程时传入 get_char_attr.character_class_list 这种大对象，
    # 以避免 Windows 进程启动参数大小限制（约 8-16KB）导致的失败。
    change_char_queue = ctx.Queue()
    qt2dp_queue = ctx.Queue()
    message_queue = ctx.Queue()
    dp2qt_queue = ctx.Queue()
    to_live2d_module_queue = ctx.Queue()
    tell_qt_this_turn_finish_queue = ctx.Queue()
    playback_idle_value = ctx.Value("b", True)

    audio_gen.initialize(get_char_attr.character_class_list, message_queue)

    # Live2D：必须在子进程的主线程里创建窗口（macOS NSWindow 限制）
    live2d_process = ctx.Process(
        target=run_live2d_process,
        args=(change_char_queue, to_live2d_module_queue, tell_qt_this_turn_finish_queue, 
              get_log_queue(), playback_idle_value),
        name="Live2DProcess",
    )

    dp_thread = threading.Thread(
        target=dp_module.text_generator,
        args=(dp2qt_queue, qt2dp_queue, message_queue),
        daemon=True,
    )
    app = QApplication(sys.argv)
    app.setWindowIcon(application_icon())

    window = ViewerGUI(
        get_char_attr.character_class_list,
        qt2dp_queue,
        message_queue,
        dp2qt_queue,
        audio_gen,
        to_live2d_module_queue,
        change_char_queue,
        tell_qt_this_turn_finish_queue,
        playback_idle_value,
    )
    font_path = os.path.join(project_root, "font", "msyh.ttc")
    font_id = QFontDatabase.addApplicationFont(os.path.abspath(font_path))  # 设置字体
    # 在成功加载后才使用该字体
    if font_id != -1:
        font_family = QFontDatabase.applicationFontFamilies(font_id)
        font = QFont(font_family[0], 12)
        app.setFont(font)

    from PyQt5.QtWidgets import QDesktopWidget  # 设置qt窗口位置，与live2d对齐

    screen_w_mid = int(0.55 * QDesktopWidget().screenGeometry().width())
    screen_h_mid = int(0.5 * QDesktopWidget().screenGeometry().height())
    window.move(screen_w_mid,
                int(screen_h_mid - 0.35 * QDesktopWidget().screenGeometry().height()))  # 因为窗口高度设置的是0.7倍桌面宽

    live2d_process.start()
    stage_monitor = QTimer(window)

    def check_stage_process():
        """原生渲染异常退出也解除在途请求，保留可保存的编排草稿。"""
        if live2d_process.exitcode is not None:
            stage_monitor.stop()
            tell_qt_this_turn_finish_queue.put("EXIT")

    stage_monitor.timeout.connect(check_stage_process)
    stage_monitor.start(1000)
    dp_thread.start()
    window.show()
    app.exec_()

    # 开始清理
    try:
        change_char_queue.put("EXIT", block=False)
    except Exception:
        pass
    try:
        tell_qt_this_turn_finish_queue.put("EXIT", block=False)
    except Exception:
        pass
    try:
        qt2dp_queue.put("EXIT", block=False)
    except Exception:
        pass

    dp_thread.join()
    try:
        audio_gen.shutdown_worker()
    except Exception:
        pass
    # 给子进程一点时间自我退出；否则强制 terminate 避免僵尸进程
    try:
        live2d_process.join(timeout=3)
    except Exception:
        pass
    if live2d_process.is_alive():
        try:
            live2d_process.terminate()
            live2d_process.join(timeout=3)
        except Exception:
            pass
    
    shutdown_logging()

'''
按钮改为图标式
'''
