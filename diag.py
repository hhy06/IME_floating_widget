#!/usr/bin/env python3
"""
输入法诊断窗口（--test 模式）。

用法：
    pythonw main_v5.py --test

设计要点：
1. 悬浮、永远置顶、可交互：窗口里有一个输入框，用户把焦点放进去后，
   本进程主线程就是「当前输入法焦点线程」，此时 TF_GetThreadMgr 读到的
   TSF compartment 是真实有效的（TSF 是每线程的）。
2. 每 250ms 刷新一批「可能有用」的原始参数，用户手动切换输入法/按
   Ctrl+Space 时观察哪些值发生变化，据此决定正式版如何判定三态。
3. 只读，不修改任何输入法状态。
"""
import ctypes
import sys
from ctypes import wintypes

from PyQt5 import QtWidgets, QtCore, QtGui

from ime_hook import tracker

try:
    from comtypes import GUID
    from comtypes.automation import VARIANT
    _HAS_COMTYPES = True
except Exception:
    _HAS_COMTYPES = False

user32 = ctypes.windll.user32
imm32 = ctypes.windll.imm32
kernel32 = ctypes.windll.kernel32

# ---------------- TSF GUID ----------------
IID_ITfCompartmentMgr = GUID('{7dcf57ac-18ad-438b-824d-979bffb74b7c}') if _HAS_COMTYPES else None

# name -> GUID.  前两个是官方定义，后面是候选/补充，value 为空属正常。
COMPARTMENTS = {
    'KEYBOARD_OPENCLOSE': GUID('{58273aad-01bb-4164-95c6-755ba0b5162d}'),
    'INPUTMODE_CONVERSION': GUID('{ccf05dd8-4a87-11d7-a6e2-00065b84435c}'),
    'INPUTMODE_SENTENCE': GUID('{f98f5bd4-4d2b-4ba4-8e5e-cf4b1f1bb1e6}'),  # 候选，可能为空
    'KEYBOARD_DISABLED': GUID('{71a5b253-1951-466b-9fbc-9c8808fa84f2}'),
    'HANDWRITING_OPENCLOSE': GUID('{f9ae2c6b-1866-4361-af72-7aa30948890e}'),
    'TIPUISTATUS': GUID('{a865e233-b19f-4bee-90a3-0870c3351a5c}'),
} if _HAS_COMTYPES else {}

# ITfThreadMgr:        3..13 (13=GetGlobalCompartment)
# ITfCompartmentMgr:   3=GetCompartment 4=EnumCompartments 5=ClearCompartment
# ITfCompartment:      3=SetValue 4=GetValue
IDX_QI = 0
IDX_GET_COMPARTMENT = 3
IDX_GET_VALUE = 4

TF_CONVERSIONMODE_FLAGS = [
    (0x0001, 'NATIVE'), (0x0002, 'KATAKANA'), (0x0008, 'FULLSHAPE'),
    (0x0010, 'ROMAN'), (0x0020, 'CHARCODE'), (0x0080, 'SOFTKBD'),
    (0x0100, 'NOCONVERSION'), (0x0400, 'SYMBOL'), (0x0800, 'FIXED'),
]
IME_CMODE_FLAGS = TF_CONVERSIONMODE_FLAGS  # 数值一致

LANG_NAMES = {
    0x0409: 'en-US', 0x0804: 'zh-CN', 0x0404: 'zh-TW', 0x0808: 'zh-HK',
    0x0411: 'ja-JP', 0x0412: 'ko-KR', 0x0407: 'de-DE', 0x040C: 'fr-FR',
}


def _com_call(ptr, index, argtypes, *args):
    """按 vtable 索引调用 COM 方法（stdcall）。"""
    vtbl = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    proto = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, *argtypes)
    return proto(vtbl[index])(ptr, *args)


def _hr(hr):
    return '0x%08X' % (hr & 0xFFFFFFFF)


# ---------------- 基础 Win32 信息 ----------------

def get_window_title(hwnd):
    if not hwnd:
        return ''
    n = user32.GetWindowTextLengthW(hwnd)
    buf = ctypes.create_unicode_buffer(n + 1)
    user32.GetWindowTextW(hwnd, buf, n + 1)
    return buf.value


def get_process_name(pid):
    if not pid:
        return ''
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return ''
    try:
        size = wintypes.DWORD(512)
        buf = ctypes.create_unicode_buffer(512)
        ok = kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size))
        if ok:
            return buf.value.rsplit('\\', 1)[-1]
    finally:
        kernel32.CloseHandle(h)
    return ''


class GUITHREADINFO(ctypes.Structure):
    _fields_ = [
        ('cbSize', wintypes.DWORD), ('flags', wintypes.DWORD),
        ('hwndActive', wintypes.HWND), ('hwndFocus', wintypes.HWND),
        ('hwndCapture', wintypes.HWND), ('hwndMenuOwner', wintypes.HWND),
        ('hwndMoveSize', wintypes.HWND), ('hwndCaret', wintypes.HWND),
        ('rcCaret', wintypes.RECT),
    ]


def fmt_hkl(hkl):
    lang = hkl & 0xFFFF
    layout = (hkl >> 16) & 0xFFFF
    return '0x%08X  lang=0x%04X(%s) layout=0x%04X' % (
        hkl & 0xFFFFFFFF, lang, LANG_NAMES.get(lang, '?'), layout)


def get_klf_name(hkl):
    buf = ctypes.create_unicode_buffer(80)
    ok = user32.GetKeyboardLayoutNameW(buf)
    return buf.value if ok else ''


def fmt_cmds(value):
    parts = [name for bit, name in IME_CMODE_FLAGS if value & bit]
    return ('%s  [%s]' % (bin(value), ','.join(parts) if parts else 'ALPHANUMERIC/0'))


# ---------------- IMM32 状态 ----------------

def imm_state_for_hwnd(hwnd):
    """查询某窗口的 IMM32 状态（只读取，不改动）。"""
    if not hwnd:
        return 'no hwnd'
    himc = imm32.ImmGetContext(hwnd)
    if not himc:
        return 'HIMC=None (无输入上下文)'
    try:
        opened = bool(imm32.ImmGetOpenStatus(himc))
        conv = wintypes.DWORD()
        sent = wintypes.DWORD()
        ok = imm32.ImmGetConversionStatus(himc, ctypes.byref(conv), ctypes.byref(sent))
        return 'HIMC=0x%X opened=%s conv=%s %s sent=%s' % (
            himc & 0xFFFFFFFF, opened,
            ('0x%X' % conv.value) if ok else 'N/A',
            fmt_cmds(conv.value) if ok else '',
            ('0x%X' % sent.value) if ok else 'N/A')
    finally:
        imm32.ImmReleaseContext(hwnd, himc)


# ---------------- TSF compartment 状态 ----------------

def tsf_compartments():
    """读取【本线程】的 TSF compartment（测试窗口有焦点时有效）。"""
    if not _HAS_COMTYPES:
        return {'(error)': 'comtypes 未安装'}
    msctf = ctypes.windll.msctf
    out = {}

    mgr = ctypes.c_void_p()
    hr = msctf.TF_GetThreadMgr(ctypes.byref(mgr))
    out['TF_GetThreadMgr'] = '%s ptr=%s' % (_hr(hr), hex(mgr.value or 0))
    if not mgr.value:
        return out

    cm = ctypes.c_void_p()
    hr = _com_call(mgr, IDX_QI,
                   [ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)],
                   ctypes.byref(IID_ITfCompartmentMgr), ctypes.byref(cm))
    out['QI(ITfCompartmentMgr)'] = _hr(hr)
    if not cm.value:
        return out

    for name, guid in COMPARTMENTS.items():
        comp = ctypes.c_void_p()
        hr = _com_call(cm, IDX_GET_COMPARTMENT,
                       [ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)],
                       ctypes.byref(guid), ctypes.byref(comp))
        if not comp.value:
            out[name] = 'GetCompartment=%s (无此 compartment)' % _hr(hr)
            continue
        v = VARIANT()
        hr = _com_call(comp, IDX_GET_VALUE,
                       [ctypes.POINTER(VARIANT)], ctypes.byref(v))
        if hr & 0xFFFFFFFF == 0:
            val = v.value
            if isinstance(val, int):
                detail = '%d (0x%X)' % (val, val)
                if 'CONVERSION' in name:
                    detail += ' ' + fmt_cmds(val)
            else:
                detail = repr(val)
            out[name] = 'vt=%d %s' % (v.vt, detail)
        else:
            out[name] = 'GetValue=%s vt=%d' % (_hr(hr), v.vt)
    return out


# ---------------- 汇总 ----------------

def collect_snapshot(test_hwnd):
    """采集一次所有参数快照，返回 [(分组, [(名称, 值), ...]), ...]。"""
    fg = user32.GetForegroundWindow()
    fg_tid = user32.GetWindowThreadProcessId(fg, None) if fg else 0
    fg_pid = wintypes.DWORD()
    if fg:
        user32.GetWindowThreadProcessId(fg, ctypes.byref(fg_pid))
    else:
        fg_pid.value = 0

    gui = GUITHREADINFO()
    gui.cbSize = ctypes.sizeof(gui)
    got_gui = bool(user32.GetGUIThreadInfo(fg_tid, ctypes.byref(gui))) if fg_tid else False

    hkl_self = user32.GetKeyboardLayout(0)
    hkl_fg = user32.GetKeyboardLayout(fg_tid) if fg_tid else 0

    groups = []

    groups.append(('前台窗口', [
        ('hwnd', hex(fg or 0)),
        ('title', get_window_title(fg)),
        ('pid', '%d  %s' % (fg_pid.value, get_process_name(fg_pid.value))),
        ('tid', str(fg_tid)),
    ]))

    groups.append(('GUIThreadInfo(前台线程)', [
        ('hwndActive', hex(gui.hwndActive or 0) if got_gui else 'N/A'),
        ('hwndFocus', hex(gui.hwndFocus or 0) if got_gui else 'N/A'),
        ('hwndCaret', hex(gui.hwndCaret or 0) if got_gui else 'N/A'),
        ('rcCaret', '(%d,%d)-(%d,%d)' % (gui.rcCaret.left, gui.rcCaret.top,
                                        gui.rcCaret.right, gui.rcCaret.bottom) if got_gui else 'N/A'),
    ]))

    groups.append(('KeyboardLayout', [
        ('HKL(本线程 tid=0)', fmt_hkl(hkl_self)),
        ('KLF(本线程)', get_klf_name(hkl_self)),
        ('HKL(前台 tid=%d)' % fg_tid, fmt_hkl(hkl_fg)),
        ('same?', str(hkl_self == hkl_fg)),
    ]))

    groups.append(('IMM32 - 前台窗口', [
        ('fg hwnd', imm_state_for_hwnd(fg)),
        ('fg hwndFocus', imm_state_for_hwnd(gui.hwndFocus if got_gui else None)),
    ]))

    groups.append(('IMM32 - 测试窗口(本线程/本进程)', [
        ('test hwnd', imm_state_for_hwnd(test_hwnd)),
    ]))

    groups.append(('TSF compartment - 本线程 (焦点在测试窗口时有效)',
                   list(tsf_compartments().items())))

    groups.append(('Ctrl+Space 钩子状态 (全局/跨窗口有效)',
                   tracker.debug_info()))

    return groups


# ---------------- Qt 窗口 ----------------

class DiagWindow(QtWidgets.QWidget):
    """永远置顶的诊断悬浮窗，含输入框以获得真实输入法焦点。"""

    def __init__(self):
        super().__init__()
        self.setWindowFlags(QtCore.Qt.WindowStaysOnTopHint | QtCore.Qt.Tool)
        self.setWindowTitle('IME DIAG (--test)')
        self.setGeometry(60, 60, 620, 720)
        self.setStyleSheet('''
            QWidget { background: #1e1e1e; color: #d4d4d4; font-family: Consolas; font-size: 11px; }
            QLineEdit { background: #2d2d2d; color: #fff; border: 1px solid #569cd6;
                        padding: 6px; font-size: 13px; }
            QLabel { padding: 1px 0px; }
            QScrollArea { border: none; }
        ''')

        root = QtWidgets.QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)

        tip = QtWidgets.QLabel(
            '全局 Ctrl+Space 钩子 + 状态机。初始模式无法自动读取，若颜色与真实相反，'
            '按 Ctrl+Alt+Z（或托盘菜单）一键反转校准。'
            '在任意窗口按 Ctrl+Space → 看 toggle_count 增加、颜色切换。')
        tip.setWordWrap(True)
        tip.setStyleSheet('color:#9cdcfe;')
        root.addWidget(tip)

        self.edit = QtWidgets.QLineEdit()
        self.edit.setPlaceholderText('在这里点一下获得焦点，然后按 Ctrl+Space 切换中英文')
        root.addWidget(self.edit)

        self.state_label = QtWidgets.QLabel('state: ?')
        self.state_label.setStyleSheet('font-size:14px; font-weight:bold; padding:4px;')
        root.addWidget(self.state_label)

        self.scroll = QtWidgets.QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.container = QtWidgets.QWidget()
        self.vbox = QtWidgets.QVBoxLayout(self.container)
        self.vbox.setAlignment(QtCore.Qt.AlignTop)
        self.scroll.setWidget(self.container)
        root.addWidget(self.scroll)

        self._rows = {}  # key -> QLabel
        self._last = {}  # key -> value（用于高亮变化）

        self.timer = QtCore.QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.timer.start(250)
        self.refresh()

    def _set_row(self, group, name, value):
        key = group + '|' + name
        label = self._rows.get(key)
        if label is None:
            return
        text = '%s = %s' % (name, value)
        prev = self._last.get(key)
        if prev is not None and prev != value:
            label.setStyleSheet('color:#ffd700;')  # 变化过的行标黄
        else:
            label.setStyleSheet('color:#d4d4d4;')
        self._last[key] = value
        label.setText(text)

    def _build_rows(self, groups):
        # 首次构建或分组变化时重建（分组结构固定，只需一次）
        if self._rows:
            return
        for group, items in groups:
            h = QtWidgets.QLabel('── %s ──' % group)
            h.setStyleSheet('color:#4ec9b0; font-weight:bold; padding-top:6px;')
            self.vbox.addWidget(h)
            for name, _ in items:
                lab = QtWidgets.QLabel('')
                lab.setWordWrap(True)
                self.vbox.addWidget(lab)
                self._rows[group + '|' + name] = lab
        self.vbox.addStretch(1)

    def refresh(self):
        try:
            groups = collect_snapshot(int(self.winId()))
            self._build_rows(groups)
            for group, items in groups:
                for name, value in items:
                    self._set_row(group, name, str(value))
            # 当前主程序判定状态（复用正式逻辑）
            try:
                import main_v5
                state = main_v5.get_ime_status()
                color = {'en': '#3c96ff', 'cn': '#ff9696', 'cn_en': '#50c878'}.get(state, '#fff')
                self.state_label.setText('当前检测状态: %s' % state)
                self.state_label.setStyleSheet(
                    'font-size:14px; font-weight:bold; color:%s; padding:4px;' % color)
            except Exception as e:
                self.state_label.setText('state error: %r' % e)
        except Exception as e:
            self.state_label.setText('refresh error: %r' % e)


def run_test():
    app = QtWidgets.QApplication(sys.argv)
    tracker.start()   # 安装全局 Ctrl+Space 钩子
    w = DiagWindow()
    w.show()
    w.edit.setFocus()
    try:
        sys.exit(app.exec_())
    finally:
        tracker.stop()
