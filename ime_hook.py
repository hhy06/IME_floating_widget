#!/usr/bin/env python3
"""
输入法中英文模式跟踪器 —— 基于 WH_KEYBOARD_LL 全局低级键盘钩子。

背景：
  IMM32 的 conv 位和 TSF 的 INPUTMODE_CONVERSION 都能可靠反映 Ctrl+Space
  切换，但它们都是【每线程】状态，外部进程无法读取前台窗口线程的真实值。
  因此改为监听 Ctrl+Space 按键事件，维护一个按 HKL 索引的状态机。

设计：
  - WH_KEYBOARD_LL 是低级钩子，回调运行在【安装钩子的线程】，无需 DLL 注入。
  - 钩子回调只做最小操作（计数 + 记录事件），状态翻转延迟到 get_state()
    时执行，避免在钩子回调里做重操作拖慢系统输入。
  - 状态按 HKL（键盘布局句柄）索引，切换输入法时各自独立记住中/英文模式。
  - 新遇到的中文输入法默认处于「英文模式」（DEFAULT_CN_MODE）。跨线程读不到
    真实初始值，只能给默认值；若与真实相反，用 Ctrl+Alt+Z 一键反转。

校准：
  - Ctrl+Alt+Z：反转当前输入法的模式（全局热键，复用到同一钩子）。
  - 托盘菜单：直接设为中文模式 / 英文模式 / 反转。

局限：
  - 如果用户通过鼠标点击输入法状态栏切换中英文，钩子无法感知 -> 不同步，
    用 Ctrl+Alt+Z 校准。
  - 程序启动时无法读取已有输入法的当前模式，用 DEFAULT_CN_MODE 作为初值。
"""
import ctypes
import time
from ctypes import wintypes

user32 = ctypes.WinDLL('user32', use_last_error=True)
kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)

WH_KEYBOARD_LL = 13
VK_CONTROL = 0x11
VK_MENU = 0x12          # Alt
VK_SPACE = 0x20
VK_Z = 0x5A             # Ctrl+Alt+Z = 反转当前模式（校准热键）
WM_KEYDOWN = 0x0100
WM_SYSKEYDOWN = 0x0104
HC_ACTION = 0

LANG_EN_US = 0x0409

# 新遇到的中文输入法使用的初始模式。实测豆包起始多为英文模式，故默认 False。
# 若你的输入法起始是中文模式，改成 True 即可（或运行时用 Ctrl+Alt+Z 校准）。
DEFAULT_CN_MODE = False


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ('vkCode', wintypes.DWORD),
        ('scanCode', wintypes.DWORD),
        ('flags', wintypes.DWORD),
        ('time', wintypes.DWORD),
        ('dwExtraInfo', ctypes.c_void_p),
    ]


HOOKPROC = ctypes.WINFUNCTYPE(wintypes.LPARAM, ctypes.c_int,
                              wintypes.WPARAM, wintypes.LPARAM)

# 必须显式声明函数签名，否则 64 位下 HHOOK/HMODULE 指针会被截断为 32 位
kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = wintypes.HMODULE
user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
user32.SetWindowsHookExW.restype = wintypes.HHOOK
user32.UnhookWindowsHookEx.argtypes = [wintypes.HHOOK]
user32.UnhookWindowsHookEx.restype = wintypes.BOOL
user32.CallNextHookEx.argtypes = [wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
user32.CallNextHookEx.restype = wintypes.LPARAM


def get_foreground_hkl():
    """返回前台窗口线程的 HKL，失败返回 0。"""
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return 0
    tid = user32.GetWindowThreadProcessId(hwnd, None)
    if not tid:
        return 0
    return user32.GetKeyboardLayout(tid) & 0xFFFFFFFF


def is_en_hkl(hkl):
    return (hkl & 0xFFFF) == LANG_EN_US


class IMEModeTracker:
    def __init__(self):
        self._hook = None
        self._callback = HOOKPROC(self._hook_proc)
        self._mode_by_hkl = {}      # hkl -> bool (True=中文模式, False=英文模式)
        self._pending_toggles = 0   # 钩子收到的 Ctrl+Space 次数（待 get_state 消费）
        self.toggle_count = 0       # 累计消费的切换次数（诊断用）
        self.last_toggle_ts = 0     # 最后一次切换的时间戳
        self.last_toggle_hkl = 0
        self._pending_inverts = 0   # Ctrl+Alt+Z 校准热键次数
        self.invert_count = 0
        self.enabled = False

    # ---------- 钩子 ----------
    def _hook_proc(self, nCode, wParam, lParam):
        if nCode >= 0 and wParam in (WM_KEYDOWN, WM_SYSKEYDOWN):
            kb = ctypes.cast(lParam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
            ctrl = bool(user32.GetAsyncKeyState(VK_CONTROL) & 0x8000)
            alt = bool(user32.GetAsyncKeyState(VK_MENU) & 0x8000)
            if kb.vkCode == VK_SPACE and ctrl and not alt:
                # Ctrl+Space：输入法的中英文切换
                self._pending_toggles += 1
            elif kb.vkCode == VK_Z and ctrl and alt:
                # Ctrl+Alt+Z：我们的校准热键（反转当前模式）
                self._pending_inverts += 1
        return user32.CallNextHookEx(self._hook, nCode, wParam, lParam)

    def start(self):
        if self._hook:
            return True
        hmod = kernel32.GetModuleHandleW(None)
        self._hook = user32.SetWindowsHookExW(WH_KEYBOARD_LL, self._callback,
                                              hmod, 0)
        self.enabled = bool(self._hook)
        return self.enabled

    def stop(self):
        if self._hook:
            user32.UnhookWindowsHookEx(self._hook)
            self._hook = None
        self.enabled = False

    # ---------- 状态 ----------
    def _consume_toggles(self, hkl):
        """把钩子积攒的 Ctrl+Space 事件转成状态翻转。"""
        n = self._pending_toggles
        if not n:
            return
        self._pending_toggles = 0
        self.toggle_count += n
        self.last_toggle_ts = time.time()
        self.last_toggle_hkl = hkl
        if is_en_hkl(hkl):
            return  # 英文输入法下 Ctrl+Space 不改变我们的三态
        cur = self._mode_by_hkl.get(hkl, DEFAULT_CN_MODE)
        self._mode_by_hkl[hkl] = cur if n % 2 == 0 else not cur

    def get_state(self):
        """返回 ('en' | 'cn' | 'cn_en', hkl)。"""
        hkl = get_foreground_hkl()
        self._consume_toggles(hkl)
        if not hkl or is_en_hkl(hkl):
            self._pending_inverts = 0
            return 'en', hkl
        # 消费校准热键：奇数次反转
        if self._pending_inverts:
            n = self._pending_inverts
            self._pending_inverts = 0
            self.invert_count += n
            if n % 2:
                cur = self._mode_by_hkl.get(hkl, DEFAULT_CN_MODE)
                self._mode_by_hkl[hkl] = not cur
        is_cn_mode = self._mode_by_hkl.get(hkl, DEFAULT_CN_MODE)
        return ('cn' if is_cn_mode else 'cn_en'), hkl

    def reset_current(self, cn_mode=True):
        """手动校准当前 HKL 的模式（托盘菜单用）。"""
        hkl = get_foreground_hkl()
        self._pending_toggles = 0
        if hkl and not is_en_hkl(hkl):
            self._mode_by_hkl[hkl] = bool(cn_mode)
        return hkl

    def invert_current(self):
        """反转当前 HKL 的模式（托盘菜单「反转」用）。"""
        hkl = get_foreground_hkl()
        self._pending_toggles = 0
        if hkl and not is_en_hkl(hkl):
            cur = self._mode_by_hkl.get(hkl, DEFAULT_CN_MODE)
            self._mode_by_hkl[hkl] = not cur
        return hkl

    def debug_info(self):
        """诊断窗口显示用。"""
        hkl = get_foreground_hkl()
        if not hkl or is_en_hkl(hkl):
            state = 'en'
        else:
            state = 'cn' if self._mode_by_hkl.get(hkl, DEFAULT_CN_MODE) else 'cn_en'
        return [
            ('DEFAULT_CN_MODE', str(DEFAULT_CN_MODE)),
            ('current_state', state),
            ('hook_enabled', str(self.enabled)),
            ('hook_handle', hex(self._hook or 0)),
            ('toggle_count', str(self.toggle_count)),
            ('invert_count', str(self.invert_count)),
            ('last_toggle_hkl', hex(self.last_toggle_hkl)),
            ('last_toggle_ago', ('%.1fs' % (time.time() - self.last_toggle_ts))
             if self.last_toggle_ts else '-'),
            ('foreground_hkl', hex(hkl)),
            ('tracked_modes', ', '.join('%s:%s' % (hex(k), 'cn' if v else 'cn_en')
                                        for k, v in self._mode_by_hkl.items()) or '(none)'),
        ]


# 全局单例
tracker = IMEModeTracker()
