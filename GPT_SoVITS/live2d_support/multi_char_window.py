"""小剧场舞台窗口模式。切换时保持 SDL 窗口及其 OpenGL 上下文。"""
import ctypes
import sys
from ctypes import wintypes


class WindowPlacement(ctypes.Structure):
    """保存 Windows 窗口正常尺寸及最大化/最小化状态。"""

    _fields_ = [("length", wintypes.UINT), ("flags", wintypes.UINT),
                ("showCmd", wintypes.UINT), ("minPosition", wintypes.POINT),
                ("maxPosition", wintypes.POINT), ("normalPosition", wintypes.RECT)]


class StageWindowMode:
    def __init__(self, window, handle):
        self.window = window
        self.handle = wintypes.HWND(handle) if sys.platform == "win32" and handle else None
        self.fullscreen = False
        self.placement = None

    def toggle(self, *, focus=False):
        """从工具栏切换时唤起舞台，让接下来的空格和 Esc 由舞台接收。"""
        if focus and self.handle and ctypes.windll.user32.IsIconic(self.handle):
            ctypes.windll.user32.ShowWindow(self.handle, 9)  # SW_RESTORE
        if self.fullscreen:
            self.leave()
        else:
            self.enter()
        if focus:
            self.window.focus()

    def enter(self):
        if self.fullscreen:
            return
        if self.handle:
            placement = WindowPlacement()
            placement.length = ctypes.sizeof(placement)
            if not ctypes.windll.user32.GetWindowPlacement(self.handle, ctypes.byref(placement)):
                raise ctypes.WinError()
            self.placement = placement
        self.window.set_fullscreen(desktop=True)
        self.fullscreen = True

    def leave(self):
        if not self.fullscreen:
            return
        # SDL 自行恢复原显示器和窗口尺寸。Windows 额外还原最大化前的普通外框。
        self.window.set_windowed()
        self.fullscreen = False
        if self.placement is not None:
            placement, self.placement = self.placement, None
            if not ctypes.windll.user32.SetWindowPlacement(self.handle, ctypes.byref(placement)):
                raise ctypes.WinError()
