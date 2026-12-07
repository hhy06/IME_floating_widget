#!/usr/bin/env python3

'''

v1-v4:
https://chatgpt.com/c/69521b7f-5ea4-832d-b237-d2fb91de8721

v5:
https://gemini.google.com/app/74edabf3c54b6fd5

v6: 新增「中文输入法-英文模式」检测（绿色）
'''

import sys
import ctypes
from ctypes import wintypes
from PyQt5 import QtWidgets, QtCore, QtGui

from ime_hook import tracker

# ========================
# 配置参数
# ========================
COLOR_US = QtGui.QColor(60, 150, 255)      # 蓝色: 英文输入法
COLOR_CN = QtGui.QColor(255, 150, 150)     # 粉色: 中文输入法 - 中文模式 (拼音开启)
COLOR_CN_EN = QtGui.QColor(80, 200, 120)   # 绿色: 中文输入法 - 英文模式 (Ctrl+Space 后无拼音)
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
imm32 = ctypes.windll.imm32

WM_GETOBJECT = 0x003D
OBJID_CARET = 0xFFFFFFF8
TH32CS_SNAPTHREAD = 0x00000004
IME_CMODE_NATIVE = 0x0001  # IME 处于中文（本地文字）转换模式

# IMM32 类型与函数签名
HIMC = ctypes.c_void_p
imm32.ImmGetContext.argtypes = [wintypes.HWND]
imm32.ImmGetContext.restype = HIMC
imm32.ImmReleaseContext.argtypes = [wintypes.HWND, HIMC]
imm32.ImmReleaseContext.restype = wintypes.BOOL
imm32.ImmGetOpenStatus.argtypes = [HIMC]
imm32.ImmGetOpenStatus.restype = wintypes.BOOL
imm32.ImmGetConversionStatus.argtypes = [HIMC, ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD)]
imm32.ImmGetConversionStatus.restype = wintypes.BOOL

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

def _get_imm_state(hwnd):
    """查询输入上下文：返回 (是否存在 IME, IME 是否开启, 转换模式位)"""
    tid = user32.GetWindowThreadProcessId(hwnd, None)
    target = hwnd
    himc = imm32.ImmGetContext(target)
    if not himc:
        # 浏览器等场景下真正的键盘焦点可能在子窗口，回退到 hwndFocus
        gui = GUITHREADINFO()
        gui.cbSize = ctypes.sizeof(gui)
        if user32.GetGUIThreadInfo(tid, ctypes.byref(gui)) and gui.hwndFocus:
            target = gui.hwndFocus
            himc = imm32.ImmGetContext(target)
    if not himc:
        return False, False, 0

    opened = bool(imm32.ImmGetOpenStatus(himc))
    conv = wintypes.DWORD()
    sent = wintypes.DWORD()
    imm32.ImmGetConversionStatus(himc, ctypes.byref(conv), ctypes.byref(sent))
    imm32.ImmReleaseContext(target, himc)
    return True, opened, conv.value


def get_ime_status():
    """
    返回输入法三态：
      'en'    - 英文输入法           -> 蓝色
      'cn'    - 中文输入法 + 中文模式 -> 粉色
      'cn_en' - 中文输入法 + 英文模式 -> 绿色（Ctrl+Space 切换后，无拼音功能）

    v7：改为全局键盘钩子 + 状态机。
    IMM32/TSF 的真实模式是【每线程】状态，进程外无法读取前台窗口线程的值，
    因此改为监听 Ctrl+Space 事件并维护按 HKL 索引的模式状态。
    """
    state, hkl = tracker.get_state()
    return state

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
        state = get_ime_status()
        color = {'en': COLOR_US, 'cn': COLOR_CN, 'cn_en': COLOR_CN_EN}.get(state, COLOR_CN)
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
        sync_cn = menu.addAction("校准: 当前为中文模式(拼音)")
        sync_cn.triggered.connect(lambda: tracker.reset_current(True))
        sync_en = menu.addAction("校准: 当前为英文模式(无拼音)")
        sync_en.triggered.connect(lambda: tracker.reset_current(False))
        inv = menu.addAction("反转当前模式 (热键 Ctrl+Alt+Z)")
        inv.triggered.connect(lambda: tracker.invert_current())
        menu.addSeparator()
        menu.addAction("退出").triggered.connect(app.quit)
        self.setContextMenu(menu)
        self.show()

    def toggle(self):
        enabled = not self.controller.enabled
        self.controller.set_enabled(enabled)
        self.action_toggle.setText("隐藏" if enabled else "显示")

if __name__ == "__main__":
    if "--test" in sys.argv:
        # 诊断模式：显示永远置顶的悬浮窗口，实时列出所有可能有用的输入状态参数。
        from diag import run_test
        run_test()
    else:
        app = QtWidgets.QApplication(sys.argv)
        tracker.start()   # 安装全局 Ctrl+Space 钩子
        controller = IMECaretController()
        tray = Tray(controller, app)
        try:
            sys.exit(app.exec_())
        finally:
            tracker.stop()