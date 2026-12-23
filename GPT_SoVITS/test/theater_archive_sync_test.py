"""聊天历史视图的生命周期回归测试。"""
import pytest
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication

from chat.chat import Chat
from ui_qt.components.chat_display import ChatDisplay
from ui_qt.theme import derive_theme_palette


@pytest.fixture(scope="module")
def app():
    """为真实控件和本地套接字提供主线程事件循环。"""
    return QApplication.instance() or QApplication([])


def test_destroy_view_while_restoring_history(app):
    """历史重绘后立即清空或销毁窗口，不能再访问已被释放的滚动条。"""
    from PyQt5.QtCore import QCoreApplication
    from PyQt5 import sip

    display = ChatDisplay(derive_theme_palette("#7799CC"))
    display.render_chat(Chat(), preserve_scroll=False)
    timer = display._scroll_timer
    assert timer.isActive()
    display.clear_chat()
    assert not timer.isActive()
    display.render_chat(Chat())
    display.deleteLater()
    QCoreApplication.sendPostedEvents(display, QEvent.DeferredDelete)
    assert sip.isdeleted(timer)
    QTest.qWait(30)
