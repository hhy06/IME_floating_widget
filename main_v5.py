#!/usr/bin/env python3

'''

v1-v4:
https://chatgpt.com/c/69521b7f-5ea4-832d-b237-d2fb91de8721

v5:
https://gemini.google.com/app/74edabf3c54b6fd5

'''
import sys
import ctypes
from ctypes import wintypes
from PyQt5 import QtWidgets, QtCore, QtGui

# ========================
# 配置参数
# ========================
COLOR_US = QtGui.QColor(60, 150, 255)
COLOR_CN = QtGui.QColor(255, 150, 150)
WIDTH, HEIGHT = 8, 8
CARET_X_SHIFT = 2
CARET_Y_SHIFT = -5
WINDOW_X_SHIFT, WINDOW_Y_SHIFT = 8, 8
TOP_LAMBDA, BOTTOM_LAMBDA = 0.45, 0.25
BOTTOM_DELTA_Y, TOP_DELTA_Y = 9, 9
BOTTOM_THICKNESS, TOP_THICKNESS = 6, 6

# ========================
# Win32 API 声明
# ========================
user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

WM_GETOBJECT = 0x003D
OBJID_CARET = 0xFFFFFFF8
TH32CS_SNAPTHREAD = 0x00000004

class GUITHREADINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("hwndActive", wintypes.HWND),
        ("hwndFocus", wintypes.HWND),
        ("hwndCapture", wintypes.HWND),
        ("hwndMenuOwner", wintypes.HWND),
        ("hwndMoveSize", wintypes.HWND),
        ("hwndCaret", wintypes.HWND),
        ("rcCaret", wintypes.RECT),
    ]

class THREADENTRY32(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ThreadID", wintypes.DWORD),
        ("th32OwnerProcessID", wintypes.DWORD),
        ("tpBasePri", wintypes.LONG),
        ("tpDeltaPri", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
    ]

def get_caret_screen_pos():
    """
    增强版光标获取：
    1. 发送 WM_GETOBJECT 诱导浏览器激活 Accessibility 接口
    2. 遍历进程内所有线程寻找隐藏的光标句柄
    3. 支持 hwndFocus + rcCaret 的回退计算
    """
    hwnd_foreground = user32.GetForegroundWindow()
    if not hwnd_foreground:
        return None

    # 逻辑 1: 唤醒 Firefox/Chrome 的辅助功能引擎
    # 这一步能显著提高浏览器上报坐标的频率
    user32.SendMessageW(hwnd_foreground, WM_GETOBJECT, 0, OBJID_CARET)

    process_id = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd_foreground, ctypes.byref(process_id))

    # 逻辑 2: 拍摄线程快照，扫描该进程下的所有线程
    snapshot = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPTHREAD, 0)
    te = THREADENTRY32()
    te.dwSize = ctypes.sizeof(te)

    found_pos = None

    if kernel32.Thread32First(snapshot, ctypes.byref(te)):
        while True:
            if te.th32OwnerProcessID == process_id.value:
                info = GUITHREADINFO()
                info.cbSize = ctypes.sizeof(info)
                
                if user32.GetGUIThreadInfo(te.th32ThreadID, ctypes.byref(info)):
                    # 优先级 A: 存在明确的光标句柄
                    if info.hwndCaret:
                        pt = wintypes.POINT(info.rcCaret.left, info.rcCaret.top)
                        user32.ClientToScreen(info.hwndCaret, ctypes.byref(pt))
                        found_pos = (pt.x, pt.y)
                        break
                    
                    # 优先级 B: 存在焦点句柄且 rcCaret 有效 (常见于现代浏览器内部)
                    # 即使 rcCaret.top/left 稍微偏离 0 也能捕捉
                    if info.hwndFocus and (info.rcCaret.left != 0 or info.rcCaret.top != 0):
                        pt = wintypes.POINT(info.rcCaret.left, info.rcCaret.top)
                        user32.ClientToScreen(info.hwndFocus, ctypes.byref(pt))
                        found_pos = (pt.x, pt.y)
                        break

            if not kernel32.Thread32Next(snapshot, ctypes.byref(te)):
                break
    
    kernel32.CloseHandle(snapshot)
    return found_pos

def get_active_window_rect():
    hwnd = user32.GetForegroundWindow()
    if not hwnd: return None
    rect = wintypes.RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(rect)): return None
    return rect

def get_ime_status():
    hwnd = user32.GetForegroundWindow()
    if not hwnd: return None, None
    tid = user32.GetWindowThreadProcessId(hwnd, None)
    hkl = user32.GetKeyboardLayout(tid)
    return hkl & 0xFFFF, (hkl >> 16) & 0xFFFF

# ========================
# Qt 组件
# ========================

class Indicator(QtWidgets.QWidget):
    def __init__(self):
        super().__init__()
        self.setWindowFlags(QtCore.Qt.WindowStaysOnTopHint | QtCore.Qt.FramelessWindowHint | QtCore.Qt.Tool)
        self.setAttribute(QtCore.Qt.WA_TranslucentBackground)
        self.color = COLOR_CN

    def paintEvent(self, event):
        painter = QtGui.QPainter(self)
        painter.setRenderHint(QtGui.QPainter.Antialiasing)
        painter.setBrush(QtGui.QBrush(self.color))
        painter.setPen(QtCore.Qt.NoPen)
        painter.drawRect(0, 0, self.width(), self.height())

class IMECaretController(QtCore.QObject):
    def __init__(self):
        super().__init__()
        self.enabled = True
        self.dot = Indicator()
        self.dot.resize(WIDTH, HEIGHT)
        self.top_bar = Indicator()
        self.bottom_bar = Indicator()

        self.timer = QtCore.QTimer()
        self.timer.timeout.connect(self.tick)
        self.timer.start(150) # 略微提高检测频率

    def set_enabled(self, enabled):
        self.enabled = enabled
        if not enabled:
            for w in (self.dot, self.top_bar, self.bottom_bar): w.hide()

    def tick(self):
        if not self.enabled: return
        self.update_color()
        self.update_geometry()

    def update_color(self):
        lang_id, layout_id = get_ime_status()
        color = COLOR_US if (lang_id == 0x0409 or (lang_id == 0x0804 and layout_id == 0x0409)) else COLOR_CN
        for w in (self.dot, self.top_bar, self.bottom_bar):
            w.color = color
            w.update()

    def update_geometry(self):
        caret_pos = get_caret_screen_pos()
        if caret_pos:
            x, y = caret_pos
            self.dot.move(x + CARET_X_SHIFT, y - self.dot.height() + CARET_Y_SHIFT)
            self.dot.show()
            self.top_bar.hide()
            self.bottom_bar.hide()
        else:
            rect = get_active_window_rect()
            if not rect: return
            w_width = rect.right - rect.left
            
            # Top Bar
            t_len = int(TOP_LAMBDA * w_width)
            self.top_bar.resize(t_len, TOP_THICKNESS)
            self.top_bar.move(rect.left + (w_width - t_len) // 2, rect.top + TOP_DELTA_Y)
            self.top_bar.show()

            # Bottom Bar
            b_len = int(BOTTOM_LAMBDA * w_width)
            self.bottom_bar.resize(b_len, BOTTOM_THICKNESS)
            self.bottom_bar.move(rect.left + (w_width - b_len) // 2, rect.bottom - BOTTOM_DELTA_Y - BOTTOM_THICKNESS)
            self.bottom_bar.show()
            self.dot.hide()

class Tray(QtWidgets.QSystemTrayIcon):
    def __init__(self, controller, app):
        icon = app.style().standardIcon(QtWidgets.QStyle.SP_ComputerIcon)
        super().__init__(icon)
        self.controller = controller
        menu = QtWidgets.QMenu()
        self.action_toggle = menu.addAction("隐藏")
        self.action_toggle.triggered.connect(self.toggle)
        menu.addSeparator()
        menu.addAction("退出").triggered.connect(app.quit)
        self.setContextMenu(menu)
        self.show()

    def toggle(self):
        enabled = not self.controller.enabled
        self.controller.set_enabled(enabled)
        self.action_toggle.setText("隐藏" if enabled else "显示")

if __name__ == "__main__":
    app = QtWidgets.QApplication(sys.argv)
    controller = IMECaretController()
    tray = Tray(controller, app)
    sys.exit(app.exec_())