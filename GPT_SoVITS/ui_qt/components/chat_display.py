from __future__ import annotations

import html
import json
import os
import re
from pathlib import Path
from urllib.parse import quote, unquote
from dataclasses import dataclass

from PyQt5.QtCore import QEvent, QPoint, QRectF, Qt, QTimer, QUrl, pyqtSignal
from PyQt5.QtGui import QColor, QFont, QContextMenuEvent, QDesktopServices, QImageReader, QPainter, QTextCharFormat, QTextCursor
from PyQt5.QtWidgets import QAction, QTextBrowser, QWidget

from chat.attachments import resolve_attachment_path
from chat.chat import Chat, Message, SingleCharacterPromptGenerator
from ui_qt.theme import ThemePalette
from ui_qt.components.chat_activity import ChatActivity, group_title, tool_label


TOOL_PREFIX = "› "


def tool_link_id(record: dict) -> str:
    """调用编号仅在轮次内唯一，链接和详情缓存使用同一个跨轮次键。"""
    call_id = str(record.get("tool_call_id") or "")
    turn = record.get("turn_id")
    if not turn:
        return call_id
    return str(turn).encode().hex() + "-" + call_id.encode().hex()


@dataclass(frozen=True)
class _MessageDisplayMeta:
    """记录一条已渲染消息在显示层需要使用的元数据。"""

    is_user_message: bool
    can_edit_message: bool
    can_edit_and_resend: bool
    can_rollback: bool
    can_regenerate_turn_reply: bool
    emotion_label: str = "happiness"


class ChatDisplay(QTextBrowser):
    """集成的聊天记录渲染模块，封装聊天记录的渲染、流式打印和交互事件。"""

    feedbackRequested = pyqtSignal(int, str)
    deleteMessageRequested = pyqtSignal(int)
    deleteTurnRequested = pyqtSignal(int)
    editMessageRequested = pyqtSignal(int)
    editAndResendRequested = pyqtSignal(int)
    rollbackRequested = pyqtSignal(int)
    regenerateTurnReplyRequested = pyqtSignal(int)
    regenerateAudioRequested = pyqtSignal(int)
    forkChatRequested = pyqtSignal(int)
    toolCallClicked = pyqtSignal(str)
    theaterOpenClicked = pyqtSignal(str)
    audioLinkClicked = pyqtSignal(QUrl)
    streamFinished = pyqtSignal()

    def __init__(self, palette: ThemePalette, parent: QWidget | None = None) -> None:
        """初始化聊天显示控件及其内部流式渲染状态。"""
        super().__init__(parent)
        self._theme_palette = palette
        self._user_persona_name: str | None = None
        # 每条消息的缓存信息：用于记录这条消息是否是用户消息
        # 消息索引 -> 消息显示元数据
        # 这个信息会用于决定右键菜单长什么样（是否有重新生成音频的选项）以及流式打印时是否先渲染消息头
        self._message_meta_by_index: dict[int, _MessageDisplayMeta] = {}
        self._feedback_message_indices: set[int] = set()
        self._pending_tools: dict[str, dict] = {}
        self._chat_id = None
        self._groups: dict[str, list[dict]] = {}
        self._expanded: set[str] = set()
        self._group_by_link: dict[str, str] = {}
        self._activity_turn = ""
        self._executing = ""
        self.activity = ChatActivity(self)
        self.streamFinished.connect(self._flush_pending_tools)
        self._stream_text = ""
        self._stream_translation = ""
        self._stream_anchor_href = ""
        self._stream_index = 0
        # 重绘时只恢复最后一次的位置。窗口销毁时 Qt 会同时撤销尚未触发的回调。
        self._scroll_position: int | None = None
        self._scroll_timer = QTimer(self)
        self._scroll_timer.setSingleShot(True)
        self._scroll_timer.timeout.connect(self._restore_scroll)
        self._stream_timer = QTimer(self)
        self._stream_timer.timeout.connect(self._stream_next_character)  # noqa

        self.setPlaceholderText("这里显示聊天记录...")
        self.setOpenExternalLinks(False)
        self.setOpenLinks(False)
        self.anchorClicked.connect(self._on_anchor_clicked)  # noqa

    def set_theme_palette(self, palette: ThemePalette) -> None:
        """设置后续消息渲染使用的角色语义色板。"""
        if not isinstance(palette, ThemePalette):
            raise TypeError("palette 必须是 ThemePalette")
        self._theme_palette = palette
        self.activity.update()

    def begin_activity(self, turn_id: str, name: str, member_id: str | None = None) -> None:
        """生成期间显示一个任务指示器，历史回放不启动。"""
        self._activity_turn = turn_id
        self._executing = ""
        self.activity.set_character(name, member_id)

    def tool_executing(self, payload):
        """声明不等于执行，只有工具实际开始才切换任务文字。"""
        if self._activity_turn and payload.get("turn_id") == self._activity_turn:
            self._executing = payload["tool_call_id"]
            self.activity.set_state(self.activity.name, payload["tool_name"])

    def begin_final_reply(self, chat, turn_id):
        """首句开播才收起本轮工具，后续段落不覆盖用户手动展开的选择。"""
        if turn_id == self._activity_turn:
            self.end_activity()
            self.fold_tools(chat.display_entries(), turn_id)

    def end_activity(self) -> None:
        """结束或停止时移除文档下方的动画空间。"""
        self._activity_turn = ""
        self._executing = ""
        self.activity.set_state()

    def changeEvent(self, event):
        """聊天字体变化时同步刷新标志和文档底部预留空间。"""
        super().changeEvent(event)
        if event.type() == QEvent.FontChange and hasattr(self, "activity"):
            self._space_tool_rows()
            if self.activity.name:
                self.activity.set_state(self.activity.name, self.activity.tool)

    def paintEvent(self, event):
        """在可见工具段落下方绘制连续底色，链接和选区仍由 QTextBrowser 绘制。"""
        painter = QPainter(self.viewport())
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor("#F3F4F6"))
        layout = self.document().documentLayout()
        scroll = self.verticalScrollBar().value()
        height = self.viewport().height()
        line = self.fontMetrics().height()
        pad, radius = line * .24, line * .28
        block = self.cursorForPosition(QPoint(0, 0)).block()
        while block.isValid():
            rect = layout.blockBoundingRect(block)
            if rect.top() - scroll > height + pad:
                break
            if self._is_tool_block(block):
                top = rect.top() - scroll - pad
                if self._is_tool_block(block.previous()):
                    top = min(top, -radius)
                while rect.bottom() - scroll < height + radius and self._is_tool_block(block.next()):
                    block = block.next()
                    rect = layout.blockBoundingRect(block)
                bottom = rect.bottom() - scroll + pad
                painter.drawRoundedRect(QRectF(4, top, self.viewport().width() - 8, bottom - top),
                                        radius, radius)
            block = block.next()
        painter.end()
        super().paintEvent(event)

    def resizeEvent(self, event):
        """宽度变化后按最新换行布局定位状态行。"""
        super().resizeEvent(event)
        if hasattr(self, "activity"):
            self.activity.reposition()

    def render_chat(self, chat: Chat, preserve_scroll: bool = True, *, pending_turn: bool = False) -> None:
        """根据完整 Chat 数据重新渲染聊天记录。"""
        self._stop_stream(clear_buffer=True)
        self._user_persona_name = self._user_persona_name_from_chat(chat)
        # 记录当前滚动条状态，以便在刷新后尽可能保持不变
        scroll_bar = self.verticalScrollBar()
        saved_position = scroll_bar.value()
        was_at_bottom = saved_position == scroll_bar.maximum()

        self._message_meta_by_index.clear()
        self._feedback_message_indices = {
            index for index, message in enumerate(chat.message_list)
            if not self._is_user_message(message)
            and (
                self._is_user_message(chat.message_list[index + 1])
                if index + 1 < len(chat.message_list)
                else not pending_turn
            )
        }
        html_parts: list[str] = []
        if self._chat_id != chat.chat_id or not pending_turn:
            self._pending_tools.clear()
        if self._chat_id is not None and self._chat_id != chat.chat_id:
            self.end_activity()
        self._groups.clear()
        self._group_by_link.clear()
        self._expanded.clear()
        self._chat_id = chat.chat_id
        previous_message = False
        entries = chat.display_entries()
        actors = {e.turn_id: chat.message_list[e.message_index].character_name for e in entries
                  if e.message_index is not None and not self._is_user_message(chat.message_list[e.message_index])}
        for entry in entries:
            if entry.tool is not None:
                self._pending_tools.pop(tool_link_id(entry.tool), None)
                entry.tool["actor"] = actors.get(entry.turn_id, getattr(chat.prompt_generator, "character_name", ""))
                html_parts.append(self._render_tool_record_html(entry.tool))
            else:
                if previous_message:
                    html_parts.append("<br><br>")
                index = entry.message_index
                message = chat.message_list[index]
                html_parts.append(self._render_message_html(message, index))
                self._remember_message_meta(index, message)
            previous_message = entry.tool is None
        self._mark_regenerable_turn_reply(chat)

        self.setHtml("".join(html_parts))
        self.fold_tools(entries)
        self._space_tool_rows()
        self.activity.set_state(self.activity.name, self.activity.tool)

        self._scroll_position = saved_position if preserve_scroll and not was_at_bottom else None
        self._scroll_timer.start(10)

    def _restore_scroll(self) -> None:
        """在文档布局完成后恢复阅读位置，跟随底部时使用最新的滚动范围。"""
        bar = self.verticalScrollBar()
        bar.setValue(bar.maximum() if self._scroll_position is None else self._scroll_position)

    def clear_chat(self) -> None:
        """清空聊天显示内容及所有显示层缓存状态。"""
        self._scroll_timer.stop()
        self._stop_stream(clear_buffer=True)
        self._message_meta_by_index.clear()
        self._feedback_message_indices.clear()
        self._pending_tools.clear()
        self._groups.clear()
        self._expanded.clear()
        self._group_by_link.clear()
        self.end_activity()
        self.clear()

    def _append_message_html(self, markup: str):
        """Qt 追加段落会继承上一行格式，正文和译文不沿用工具行边距。"""
        after_tool = self._is_tool_block(self.document().lastBlock())
        self.append(markup)
        if after_tool:
            cursor = QTextCursor(self.document().lastBlock())
            fmt = cursor.blockFormat()
            fmt.setLeftMargin(0)
            fmt.setRightMargin(0)
            fmt.setTextIndent(0)
            fmt.setTopMargin(0)
            fmt.setBottomMargin(0)
            cursor.setBlockFormat(fmt)

    def append_message(
        self,
        message: Message,
        msg_index: int,
        *,
        stream: bool = False,
        interval_ms: int = 30,
    ) -> None:
        """追加显示一条消息，可选择使用逐字流式打印正文。"""
        self.finish_stream_now()
        self._feedback_message_indices.discard(msg_index)
        self._remember_message_meta(msg_index, message)
        if Chat.is_real_user_message(message):
            self._set_regenerable_turn_reply_index(msg_index)
        if stream and not message.attachments:
            self._append_message_streaming(message, msg_index, interval_ms)
            return
        self._append_message_html(self._render_message_html(message, msg_index))
        self._flush_pending_tools()

    def complete_feedback_turn(self) -> None:
        """保留回复完成通知接口，正文不再追加评价入口。"""
        return

    def show_tool_record(self, record: dict) -> None:
        """缓存尚未显示完过渡语的调用，完成回执覆盖原值但不改变声明顺序。"""
        if (self._executing and record.get("turn_id") == self._activity_turn
                and record.get("tool_call_id") == self._executing and record.get("status") != "running"):
            self._executing = ""
            self.activity.set_state(self.activity.name)
        link = tool_link_id(record)
        if link in self._group_by_link:
            # 重复终态通知不能把已折叠的工具再追加到对话末尾。
            return
        self._pending_tools[link] = record
        self._flush_pending_tools()

    def _flush_pending_tools(self) -> None:
        """逐字打印时不抢占正文光标，最后一句显示完后再追加工具行。"""
        from ui_qt.theater_link import saved_target
        if self.is_streaming():
            return
        for call_id, record in list(self._pending_tools.items()):
            after = record.get("message_index", -1)
            if isinstance(after, int) and after >= 0 and after not in self._message_meta_by_index:
                break
            self._pending_tools.pop(call_id)
            self.append_tool_status_line(call_id, self.tool_record_status(record),
                                         theater_link=bool(saved_target(record)))

    def fold_tools(self, entries, turn_id=None):
        """有最终台词才折叠，同轮连续的相同工具遇到真实台词或其他工具即断组。"""
        from itertools import groupby
        for tid, items in groupby(entries, key=lambda e: e.turn_id):
            if turn_id is not None and tid != turn_id:
                continue
            items = list(items)
            if items[-1].tool or not any(e.tool for e in items):
                continue
            for name, run in groupby(items, key=lambda e: e.tool.get("tool_name") if e.tool else None):
                if not name:
                    continue
                rows = [e.tool for e in run]
                if len(rows) < 2 or any(r.get("status") != "completed" for r in rows):
                    continue
                key = tool_link_id(rows[0])
                if key in self._groups:
                    continue
                if self._replace_group(key, rows, initial=True):
                    self._groups[key] = rows
                    self._group_by_link.update({tool_link_id(r): key for r in rows})

    def _replace_group(self, key, rows, *, initial=False):
        """只替换本组所在的文档范围，保留逐字打印光标和后续消息。"""
        start = "toolcall:" + key if initial else "toolgroup:" + key
        expanded = key in self._expanded
        end = "toolcall:" + tool_link_id(rows[-1]) if initial or expanded else start
        block = self.document().lastBlock()
        last = None
        while block.isValid():
            fragment = block.begin()
            href = fragment.fragment().charFormat().anchorHref() if not fragment.atEnd() else ""
            if href == end:
                last = block
            if href == start and last is not None:
                break
            block = block.previous()
        if not block.isValid():
            return False
        if not initial:
            self._expanded.symmetric_difference_update({key})
        opened = key in self._expanded
        arrow = "－" if opened else "＋"
        title = html.escape(group_title(rows))
        markup = (f'<a href="toolgroup:{html.escape(key, quote=True)}" '
                  f'style="color:{self._theme_palette.text_accent};text-decoration:none">'
                  f'{arrow} {title}</a>')
        if opened:
            markup += "".join(self._render_tool_record_html(r) for r in rows)
        cursor = QTextCursor(block)
        cursor.setPosition(last.position() + last.length() - 1, QTextCursor.KeepAnchor)
        start_pos = cursor.selectionStart()
        cursor.insertHtml(markup)
        # 插入 HTML 会替换原文本块，须按位置重新取得有效块。
        self._space_tool_rows(self.document().findBlock(start_pos), len(rows) + 1 if opened else 1)
        return True

    @staticmethod
    def _is_tool_block(block):
        """按首个链接识别普通工具行和折叠标题。"""
        if not block.isValid():
            return False
        first = block.begin()
        return not first.atEnd() and first.fragment().charFormat().anchorHref().startswith(("toolcall:", "toolgroup:"))

    def _space_tool_rows(self, first=None, count=None):
        """统一工具区留白，按实际前缀宽度对齐标题、状态文字与续行。"""
        block = first if first is not None else self.document().firstBlock()
        line = self.fontMetrics().height()
        outer, inner = round(line * .72), round(line * .09)
        inset = round(line * .42)
        metrics = self.fontMetrics()
        label = inset + max(metrics.horizontalAdvance(prefix) for prefix in (TOOL_PREFIX, "＋ ", "－ "))
        while block.isValid() and (count is None or count > 0):
            if self._is_tool_block(block):
                prev = block.previous()
                top = inner if self._is_tool_block(prev) else outer
                if not prev.isValid() or not prev.text() or prev.text().endswith("\u2028"):
                    top = 0
                bottom = 0 if self._is_tool_block(block.next()) else outer
                fmt = block.blockFormat()
                indent = -metrics.horizontalAdvance(block.text()[:2])
                if (fmt.topMargin(), fmt.bottomMargin(), fmt.leftMargin(), fmt.rightMargin(),
                        fmt.textIndent()) != (top, bottom, label, inset, indent):
                    fmt.setLeftMargin(label)
                    fmt.setRightMargin(inset)
                    fmt.setTextIndent(indent)
                    fmt.setTopMargin(top)
                    fmt.setBottomMargin(bottom)
                    QTextCursor(block).setBlockFormat(fmt)
            block = block.next()
            if count is not None:
                count -= 1

    def append_tool_status_line(
        self,
        tool_call_id: str,
        text: str | None = None,
        *,
        status: str = "running",
        duration_sec: float = 0.0,
        theater_link: bool = False,
    ) -> None:
        """同一申请的进度原地更新，只有首次展示时才追加状态行。"""
        if text and self.replace_tool_status(tool_call_id, text, theater_link):
            return
        self.finish_stream_now()
        # 流式打印在台词末尾预留一个换行，接工具时改用统一的段落间距。
        last = self.document().lastBlock()
        if last.text().endswith("\u2028") or (not last.text() and last.previous().isValid()):
            cursor = QTextCursor(self.document())
            cursor.movePosition(QTextCursor.End)
            cursor.deletePreviousChar()
        self.append(self._render_tool_status_html(
            tool_call_id,
            text if text is not None else self._tool_status_text(status, duration_sec), theater_link,
        ))
        last = self.document().lastBlock()
        self._space_tool_rows(last.previous() if last.previous().isValid() else last)

    def replace_tool_status(self, tool_call_id: str, text: str, theater_link=False) -> bool:
        """按链接定位状态文字，保留原字符样式、点击目标及其后已经显示的台词。"""
        block = self.document().lastBlock()
        while block.isValid():
            fragments = block.begin()
            while not fragments.atEnd():
                fragment = fragments.fragment()
                if fragment.isValid() and fragment.charFormat().anchorHref() == "toolcall:" + tool_call_id:
                    cursor = QTextCursor(self.document())
                    cursor.setPosition(fragment.position())
                    cursor.setPosition(fragment.position() + fragment.length(), QTextCursor.KeepAnchor)
                    style = fragment.charFormat()
                    if theater_link:
                        style.setFontWeight(QFont.Bold)
                    cursor.insertText(TOOL_PREFIX + text, style)
                    if theater_link and not self._has_open_link(block, tool_call_id):
                        cursor.insertHtml(self._theater_link_html(tool_call_id))
                    return True
                fragments += 1
            block = block.previous()
        return False

    def append_context_compaction_notice(self, text: str) -> None:
        """在聊天文档末尾追加一条不绑定消息索引的上下文压缩提示。"""
        self.finish_stream_now()
        safe_text = html.escape(text.strip() or "正在整理过往思绪...")
        self.append(
            f'<div style="color: {self._theme_palette.text_secondary}; font-size: small; text-align: center; '
            'margin-top: 8px; margin-bottom: 8px; white-space: nowrap;">'
            f'----------------&nbsp;{safe_text}&nbsp;----------------'
            '</div>'
        )

    def append_worldbook_diagnostic(self, record: dict[str, object]) -> None:
        """在回复下方追加仅供本次运行查看的世界书检索诊断。"""

        lines: list[str] = []
        direct = record.get("direct_retrieval")
        if isinstance(direct, dict):
            query = direct.get("query")
            if isinstance(query, str) and query:
                lines.append(f"直接检索：{query}")
            injected_context = direct.get("injected_context")
            if isinstance(injected_context, dict):
                lines.append(
                    "直接提供："
                    + json.dumps(
                        injected_context,
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                )
            else:
                injected_items = direct.get("injected_items")
                if isinstance(injected_items, list):
                    lines.append(
                        "直接提供："
                        + json.dumps(
                            injected_items,
                            ensure_ascii=False,
                            separators=(",", ":"),
                        )
                    )
            source_failures = direct.get("source_failures")
            if isinstance(source_failures, list) and source_failures:
                lines.append(
                    "来源错误："
                    + json.dumps(
                        source_failures,
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                )
        tool_calls = record.get("tool_calls")
        if isinstance(tool_calls, list):
            for raw_call in tool_calls:
                if not isinstance(raw_call, dict):
                    continue
                tool_name = str(raw_call.get("tool_name") or "unknown")
                arguments = raw_call.get("arguments")
                result = raw_call.get("result")
                lines.append(
                    f"{tool_name} "
                    f"{json.dumps(arguments, ensure_ascii=False, separators=(',', ':'))}"
                )
                lines.append(
                    "返回："
                    + json.dumps(result, ensure_ascii=False, separators=(",", ":"))
                )
        errors = record.get("errors")
        if isinstance(errors, list) and errors:
            lines.append(
                "错误："
                + json.dumps(errors, ensure_ascii=False, separators=(",", ":"))
            )
        if not lines:
            lines.append("本轮没有执行世界书检索。")
        safe_text = html.escape("\n".join(lines))
        self.finish_stream_now()
        self.append(
            '<div style="color: #6F7F96; background-color: rgba(119,153,204,0.08); '
            'border-left: 3px solid #AAB8CC; padding: 7px; margin-top: 8px; '
            'font-size: small; white-space: pre-wrap;">'
            '<b>世界书诊断（仅本次运行）</b><br>'
            f"{safe_text}"
            "</div>"
        )

    def is_streaming(self) -> bool:
        """返回当前是否仍在逐字打印消息正文。"""
        return self._stream_timer.isActive()

    def finish_stream_now(self) -> None:
        """立即补完当前流式消息的剩余正文和翻译。"""
        if not self._stream_timer.isActive():
            return
        self._stream_timer.stop()
        bar = self.verticalScrollBar()
        follow = bar.value() >= bar.maximum() - 1
        cursor = QTextCursor(self.document())
        cursor.movePosition(QTextCursor.End)
        if self._stream_index < len(self._stream_text):
            cursor.insertText(
                self._stream_text[self._stream_index:],
                self._body_character_format(self._stream_anchor_href),
            )
            self._stream_index = len(self._stream_text)
        self._insert_stream_translation(cursor)
        self._insert_stream_feedback(cursor)
        if follow:
            bar.setValue(bar.maximum())
        self._clear_stream_buffer()
        self.streamFinished.emit()

    def contextMenuEvent(self, event: QContextMenuEvent) -> None:
        """根据消息锚点扩展标准右键菜单。"""
        url = self.anchorAt(event.pos())
        msg_index = self._message_index_from_url(url)
        menu = self.createStandardContextMenu(event.pos())

        if msg_index is not None:
            meta = self._message_meta_by_index.get(msg_index)
            last_message_index = max(self._message_meta_by_index.keys(), default=-1)
            can_rollback_to_here = (
                meta is not None
                and meta.can_rollback
                and msg_index < last_message_index
            )
            if (
                meta is not None
                and (
                    meta.can_regenerate_turn_reply
                    or meta.can_edit_message
                    or meta.can_edit_and_resend
                    or can_rollback_to_here
                )
            ):
                menu.addSeparator()
                if meta.can_regenerate_turn_reply:
                    regenerate_turn_action = QAction("重新生成本轮回复", self)
                    regenerate_turn_action.triggered.connect(
                        lambda: self.regenerateTurnReplyRequested.emit(msg_index)
                    )
                    menu.addAction(regenerate_turn_action)
                if meta.can_edit_message and meta.is_user_message:
                    edit_message_action = QAction("编辑消息", self)
                    edit_message_action.triggered.connect(lambda: self.editMessageRequested.emit(msg_index))
                    menu.addAction(edit_message_action)
                if meta.can_edit_and_resend:
                    edit_and_resend_action = QAction("编辑并重发", self)
                    edit_and_resend_action.triggered.connect(
                        lambda: self.editAndResendRequested.emit(msg_index)
                    )
                    menu.addAction(edit_and_resend_action)
                if can_rollback_to_here:
                    rollback_action = QAction("回溯到此处", self)
                    rollback_action.triggered.connect(lambda: self.rollbackRequested.emit(msg_index))
                    menu.addAction(rollback_action)
                menu.addSeparator()
            else:
                menu.addSeparator()

            delete_action = QAction("删除此消息", self)
            delete_action.triggered.connect(lambda: self.deleteMessageRequested.emit(msg_index))
            menu.addAction(delete_action)

            delete_turn_text = "删除此轮对话" if meta is not None and meta.is_user_message else "删除所属轮次"
            delete_turn_action = QAction(delete_turn_text, self)
            delete_turn_action.triggered.connect(lambda: self.deleteTurnRequested.emit(msg_index))
            menu.addAction(delete_turn_action)

            if self._can_fork_after_message(msg_index):
                fork_chat_action = QAction("从这里分叉对话", self)
                fork_chat_action.triggered.connect(lambda: self.forkChatRequested.emit(msg_index))
                menu.addAction(fork_chat_action)

            if meta is not None and not meta.is_user_message:
                menu.addSeparator()
                for label, rating in (("反馈此回复…", "none"),):
                    feedback_action = QAction(label, self)
                    feedback_action.triggered.connect(lambda _checked=False, value=rating: self.feedbackRequested.emit(msg_index, value))
                    menu.addAction(feedback_action)
                regen_action = QAction(f"重新生成音频：情绪{meta.emotion_label}", self)
                regen_action.triggered.connect(lambda: self.regenerateAudioRequested.emit(msg_index))
                menu.addAction(regen_action)

        menu.exec_(event.globalPos())

    def _append_message_streaming(self, message: Message, msg_index: int, interval_ms: int) -> None:
        """追加消息标题，并启动正文的逐字打印。"""
        self._append_message_html(self._render_message_header_html(message, msg_index))
        self._stream_text = f"{message.text}\n"
        self._stream_translation = message.translation or ""
        self._stream_anchor_href = self._message_anchor_href(message, msg_index)
        self._stream_index = 0
        self._stream_timer.start(max(1, interval_ms))

    def _stream_next_character(self) -> None:
        """打印流式正文的下一个字符，或在末尾插入翻译。"""
        bar = self.verticalScrollBar()
        follow = bar.value() >= bar.maximum() - 1
        cursor = QTextCursor(self.document())
        # 如果在打印外文原文：逐个字符打印
        if self._stream_index < len(self._stream_text):
            cursor.movePosition(QTextCursor.End)
            cursor.insertText(
                self._stream_text[self._stream_index],
                self._body_character_format(self._stream_anchor_href),
            )
            if follow:
                bar.setValue(bar.maximum())
            self._stream_index += 1
            return

        self._stream_timer.stop()
        # 如果在打印翻译：一次性插入
        cursor.movePosition(QTextCursor.End)
        self._insert_stream_translation(cursor)
        self._insert_stream_feedback(cursor)
        if follow:
            bar.setValue(bar.maximum())
        self._clear_stream_buffer()
        self.streamFinished.emit()

    def _insert_stream_translation(self, cursor: QTextCursor) -> None:
        """在流式消息末尾插入翻译文本。"""
        if not self._stream_translation:
            return
        safe_translation = html.escape(self._stream_translation)
        safe_href = html.escape(self._stream_anchor_href, quote=True)
        cursor.insertHtml(
            f'<a href="{safe_href}" style="text-decoration: none;">'
            f'<span style="color: {self._theme_palette.text_secondary}; '
            f'font-style: italic;">{safe_translation}</span></a><br>'
        )

    def _feedback_links(self, msg_index: int) -> str:
        """历史正文不再渲染评价行，仍保留右键反馈入口。"""
        return ""

    def _insert_stream_feedback(self, cursor: QTextCursor) -> None:
        """流式正文结束后不追加评价行。"""
        return

    def _body_character_format(self, anchor_href: str) -> QTextCharFormat:
        """创建流式正文使用的高对比可交互字符格式。"""
        character_format = QTextCharFormat()
        character_format.setAnchor(True)
        character_format.setAnchorHref(anchor_href)
        character_format.setForeground(QColor(self._theme_palette.text_primary))
        return character_format

    def _stop_stream(self, *, clear_buffer: bool) -> None:
        """停止当前流式打印，并按需清空缓冲区。"""
        if self._stream_timer.isActive():
            self._stream_timer.stop()
            self.streamFinished.emit()
        if clear_buffer:
            self._clear_stream_buffer()

    def _clear_stream_buffer(self) -> None:
        """清空当前流式打印的内部缓冲。"""
        self._stream_text = ""
        self._stream_translation = ""
        self._stream_anchor_href = ""
        self._stream_index = 0

    def _remember_message_meta(self, msg_index: int, message: Message) -> None:
        """记录消息索引对应的右键菜单元数据。"""
        self._message_meta_by_index[msg_index] = _MessageDisplayMeta(
            is_user_message=self._is_user_message(message),
            can_edit_message=Chat.can_edit_message(message),
            can_edit_and_resend=Chat.can_edit_and_resend_user_message(message),
            can_rollback=Chat.can_rollback_to_message(message),
            can_regenerate_turn_reply=False,
            emotion_label=self._message_emotion_label(message),
        )

    def _can_fork_after_message(self, msg_index: int) -> bool:
        """判断指定消息后方是否是语义完整的分叉位置。"""
        meta = self._message_meta_by_index.get(msg_index)
        if meta is None:
            return False
        if meta.is_user_message:
            return True
        next_meta = self._message_meta_by_index.get(msg_index + 1)
        return next_meta is None or next_meta.is_user_message

    def _mark_regenerable_turn_reply(self, chat: Chat) -> None:
        """标记最后一条真实用户消息是否允许重新生成本轮回复。"""
        message_index = chat.find_last_real_user_message_index()
        self._set_regenerable_turn_reply_index(message_index)

    def _set_regenerable_turn_reply_index(self, message_index: int | None) -> None:
        """将可重新生成本轮回复的标记移动到指定消息。"""
        for index, meta in list(self._message_meta_by_index.items()):
            self._message_meta_by_index[index] = _MessageDisplayMeta(
                is_user_message=meta.is_user_message,
                can_edit_message=meta.can_edit_message,
                can_edit_and_resend=meta.can_edit_and_resend,
                can_rollback=meta.can_rollback,
                can_regenerate_turn_reply=index == message_index,
                emotion_label=meta.emotion_label,
            )
        if message_index is None:
            return

    @staticmethod
    def _message_emotion_label(message: Message) -> str:
        try:
            return message.emotion.as_string()
        except Exception:
            return "happiness"

    def _render_message_html(self, message: Message, msg_index: int) -> str:
        """将一条消息渲染成完整 HTML 片段。"""
        display_message = self._message_for_display(message)
        safe_text = html.escape(display_message.text)
        header = self._render_message_header_html(message, msg_index)
        attachments_html = self._render_attachments_html(display_message)
        safe_href = html.escape(
            self._message_anchor_href(message, msg_index),
            quote=True,
        )
        body = (
            f'<a href="{safe_href}" style="text-decoration: none;">'
            f'<span style="color: {self._theme_palette.text_primary};">'
            f"{safe_text}</span>"
        )
        if display_message.translation:
            safe_translation = html.escape(display_message.translation)
            body += (
                f'<br><span style="color: {self._theme_palette.text_secondary}; '
                f'font-style: italic;">{safe_translation}</span>'
            )
        body += "</a>"
        feedback_html = ""
        if msg_index in self._feedback_message_indices and not self._is_user_message(message):
            feedback_html = self._feedback_links(msg_index)
        return header + body + attachments_html + feedback_html

    def _render_message_header_html(self, message: Message, msg_index: int) -> str:
        """将一条消息的可点击标题渲染成 HTML。"""
        safe_href = html.escape(self._message_anchor_href(message, msg_index), quote=True)
        if self._is_user_message(message):
            display_name = "你"
            if self._user_persona_name is not None:
                display_name = f"你（{self._user_persona_name}）"
            return (
                f'<a href="{safe_href}" '
                f'style="text-decoration: none; color: {self._theme_palette.text_accent};">'
                f'{html.escape(display_name)}：</a>'
            )

        if message.audio_path and message.audio_path != "NO_AUDIO":
            return (
                f'<a href="{safe_href}" '
                f'style="text-decoration: none; color: {self._theme_palette.text_accent};">'
                f'★{html.escape(message.character_name)}：</a>'
            )
        return (
            f'<a href="{safe_href}" '
            f'style="text-decoration: none; color: {self._theme_palette.text_accent};">'
            f'{html.escape(message.character_name)}：</a>'
        )

    def _message_anchor_href(self, message: Message, msg_index: int) -> str:
        """返回整条消息正文用于播放和右键操作的统一锚点地址。"""
        msg_param = f"?msg={msg_index}"
        if self._is_user_message(message):
            return f"user:{msg_param}"
        if message.audio_path and message.audio_path != "NO_AUDIO":
            abs_path = os.path.abspath(message.audio_path).replace("\\", "/")
            return f"{abs_path}[{message.emotion.as_label()}]{msg_param}"
        return f"no-audio:{msg_param}"

    def _render_tool_record_html(self, record: dict[str, object]) -> str:
        """将持久化的工具调用记录渲染成 HTML。"""
        from ui_qt.theater_link import saved_target
        return self._render_tool_status_html(tool_link_id(record),
                                             self.tool_record_status(record), bool(saved_target(record)))

    @staticmethod
    def tool_record_status(record: dict[str, object]) -> str:
        """为实时与历史记录生成一致的工具状态行。"""
        name = str(record.get("tool_name") or "")
        if name in {"create_theater_script", "continue_theater_script"} and record.get("result_content"):
            return str(record["result_content"]).splitlines()[0]
        label = tool_label(name)
        actor = record.get("actor") or ""
        if record.get("status") == "interrupted":
            return f"{label}已中断，结果未知"
        if record.get("status") == "running":
            if name == "start_lottery":
                return f"{actor}正向你发起一次抽签游戏…"
            return f"{actor}正在{label}…"
        if name.startswith("deepseek_") and record.get("ok") is not False:
            return label
        state = "失败" if record.get("ok") is False else "完成"
        duration = record.get("duration_sec")
        elapsed = f" · {duration:.2f} 秒" if isinstance(duration, (float, int)) else ""
        if state == "完成" and name == "start_lottery":
            return f"{actor}向你发起了一次抽签游戏{elapsed}"
        if state == "完成" and name == "change_character_live2d":
            return f"已发起换装{elapsed}"
        return f"{label}{state}{elapsed}"

    @staticmethod
    def _render_attachments_html(message: Message) -> str:
        """渲染消息图片附件缩略图。"""
        image_blocks: list[str] = []
        for attachment in message.attachments:
            if not attachment.is_image():
                continue
            if attachment.availability == "unavailable":
                safe_reason = html.escape(
                    attachment.unavailable_reason or "图片信息无法恢复",
                    quote=True,
                )
                image_blocks.append(
                    '<span style="display: inline-block; margin-top: 6px; '
                    'padding: 4px 8px; color: #B00020; '
                    'background-color: rgba(176, 0, 32, 0.08); '
                    f'border-radius: 4px;" title="{safe_reason}">'
                    '[图片缺失、未发送]</span>'
                )
                continue
            image_path = resolve_attachment_path(attachment.path)
            if not image_path.exists() or not image_path.is_file():
                image_blocks.append(
                    '<span style="display: inline-block; margin-top: 6px; '
                    'padding: 4px 8px; color: #B00020; '
                    'background-color: rgba(176, 0, 32, 0.08); '
                    'border-radius: 4px;">[图片已丢失]</span>'
                )
                continue
            abs_path = str(image_path.resolve()).replace("\\", "/")
            safe_src = html.escape(abs_path, quote=True)
            safe_title = html.escape(attachment.original_name or os.path.basename(abs_path), quote=True)
            href = f"image:{quote(abs_path, safe='')}"
            size_attributes = ChatDisplay._image_thumbnail_size_attributes(image_path)
            image_blocks.append(
                f'<a href="{href}" style="text-decoration: none;">'
                f'<img src="{safe_src}" title="{safe_title}" {size_attributes} '
                f'style="margin-top: 6px; margin-right: 6px; '
                f'border-radius: 6px; vertical-align: top;" />'
                f'</a>'
            )
        if not image_blocks:
            return ""
        return '<br><span style="display: inline-block;">' + "".join(image_blocks) + "</span>"

    @staticmethod
    def _image_thumbnail_size_attributes(image_path: Path, max_size: int = 120) -> str:
        """根据原图尺寸生成 QTextBrowser 可识别的缩略图宽高属性。"""
        image_size = QImageReader(str(image_path)).size()
        if not image_size.isValid() or image_size.width() <= 0 or image_size.height() <= 0:
            return f'width="{max_size}" height="{max_size}"'

        scale = min(
            1.0,
            max_size / image_size.width(),
            max_size / image_size.height(),
        )
        width = max(1, int(image_size.width() * scale))
        height = max(1, int(image_size.height() * scale))
        return f'width="{width}" height="{height}"'

    @staticmethod
    def _has_open_link(block, call_id):
        """避免重复终态通知或历史重绘给同一条状态追加多个打开链接。"""
        fragments = block.begin()
        while not fragments.atEnd():
            if fragments.fragment().charFormat().anchorHref() == "theater:" + quote(call_id, safe=""):
                return True
            fragments += 1
        return False

    def _theater_link_html(self, call_id):
        """链接只携带本地工具调用 ID，实际定位目标从存档记录中读取。"""
        return (f'　<a href="theater:{quote(call_id, safe="")}" '
                f'style="color: {self._theme_palette.text_accent}; text-decoration: underline;">'
                '打开小剧场体验 ↗</a>')

    def _render_tool_status_html(self, tool_call_id: str, text: str, theater_link=False) -> str:
        """根据工具调用 ID 和展示文本生成状态行 HTML。"""
        safe_text = html.escape(TOOL_PREFIX + text)
        style = (
            f"color: {self._theme_palette.text_secondary}; "
            "font-size: normal; font-style: normal;"
        )
        if theater_link:
            style += "font-weight: bold;"
        link = self._theater_link_html(tool_call_id) if theater_link else ""
        safe_tool_call_id = html.escape(tool_call_id, quote=True)
        return (
            f'<div style="margin-top: 0px; margin-bottom: 0px;">'
            f'<a href="toolcall:{safe_tool_call_id}" style="text-decoration: none;">'
            f'<span style="{style}">{safe_text}</span>'
            f'</a>{link}'
            f'</div>'
        )

    @staticmethod
    def _tool_status_text(status: str, duration_sec: float = 0.0) -> str:
        """根据工具调用状态生成用户可读的状态文案。"""
        if status == "completed":
            return f"<工具调用完成 {duration_sec:.2f}秒>"
        return "<正在调用工具...>"

    @staticmethod
    def _user_persona_name_from_chat(chat: Chat) -> str | None:
        """读取单角色对话中冻结的用户人设名称。"""
        prompt_generator = chat.prompt_generator
        if not isinstance(prompt_generator, SingleCharacterPromptGenerator):
            return None
        if prompt_generator.user_persona is None:
            return None
        return prompt_generator.user_persona.name

    @staticmethod
    def _message_for_display(message: Message) -> Message:
        """返回仅用于显示的消息对象，必要时美化内部事件文案。"""
        if message.character_name != "User":
            return message
        display_text = ChatDisplay._format_internal_event_user_text_for_display(message.text)
        if display_text == message.text:
            return message
        return Message(
            character_name=message.character_name,
            text=display_text,
            translation=message.translation,
            emotion=message.emotion,
            audio_path=message.audio_path,
            attachments=message.attachments,
            performance=message.performance,
            worldbook_snapshot=message.worldbook_snapshot,
        )

    @staticmethod
    def _format_internal_event_user_text_for_display(raw_text: str) -> str:
        """将内部事件注入消息转换为更适合聊天框展示的文本。"""
        text = str(raw_text or "").strip()
        if not text.startswith("【系统内部事件触发"):
            return text

        event_name_match = re.search(r"^【系统内部事件触发：([^】]+)】", text)
        event_name = event_name_match.group(1).strip() if event_name_match else "系统事件"

        reminder_match = re.search(r"事件内容：【([^】]+)】", text)
        if reminder_match:
            return f"（自动触发定时器事件：{reminder_match.group(1).strip()}）"

        lottery_theme_match = re.search(r"抽签主题：(.+?)。", text)
        lottery_result_match = re.search(r"结果是：(.+?)。", text)
        if lottery_theme_match and lottery_result_match:
            theme = lottery_theme_match.group(1).strip()
            winner = lottery_result_match.group(1).strip()
            return f"（自动触发抽签结果事件：{theme} -> {winner}）"

        return f"（自动触发事件：{event_name}）"

    @staticmethod
    def _is_user_message(message: Message) -> bool:
        """判断消息是否来自用户。"""
        return message.character_name == "User"

    @staticmethod
    def _message_index_from_url(url: str) -> int | None:
        """从消息锚点 URL 中解析数据模型消息索引。"""
        if not url:
            return None
        match = re.search(r"\?msg=(\d+)", url)
        if not match:
            return None
        return int(match.group(1))

    def _on_anchor_clicked(self, anchor_url: QUrl) -> None:
        """把聊天框中的链接点击转换成语义化信号。"""
        url_text = anchor_url.toString()
        if url_text.startswith("toolgroup:"):
            key = url_text[len("toolgroup:"):]
            if key in self._groups:
                self._replace_group(key, self._groups[key])
            return
        if url_text.startswith("feedback:"):
            index = self._message_index_from_url(url_text)
            rating = url_text.split(":", 1)[1].split("?", 1)[0]
            if index is not None and rating in ("up", "down", "none"):
                self.feedbackRequested.emit(index, rating)
            return
        if url_text.startswith("theater:"):
            self.theaterOpenClicked.emit(unquote(url_text[len("theater:"):]))
            return
        if url_text.startswith("toolcall:"):
            self.toolCallClicked.emit(url_text[len("toolcall:"):])
            return
        if url_text.startswith("image:"):
            image_path = unquote(url_text[len("image:"):])
            QDesktopServices.openUrl(QUrl.fromLocalFile(image_path))
            return
        self.audioLinkClicked.emit(anchor_url)
