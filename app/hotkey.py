"""全局快捷键：软件在后台或最小化到托盘时也能响应。

- Windows：RegisterHotKey + WM_HOTKEY。
- macOS：Carbon 的 RegisterEventHotKey（Electron / 很多 macOS 应用都是这么做的；
  不需要「辅助功能」权限，也不占用系统的媒体键）。

设置里写的一律是 Ctrl / Alt / Shift / Win（或 Cmd）这种通用写法：
Windows 上 Ctrl 就是 Ctrl；macOS 上 Ctrl 是真正的 Control 键（⌃）、Alt 是 Option（⌥）、Win 是 Command（⌘）。
界面上显示成什么样子由 sysplat.hotkey_label() 决定。
"""
import ctypes
import sys
from ctypes import wintypes

from PySide6.QtCore import QAbstractNativeEventFilter, QObject, Signal

WM_HOTKEY = 0x0312
MOD_ALT, MOD_CONTROL, MOD_SHIFT, MOD_WIN, MOD_NOREPEAT = 0x1, 0x2, 0x4, 0x8, 0x4000
_MODS = {'ctrl': MOD_CONTROL, 'control': MOD_CONTROL, 'alt': MOD_ALT, 'shift': MOD_SHIFT, 'win': MOD_WIN,
         'cmd': MOD_WIN, 'command': MOD_WIN}
HOTKEY_ID = 0xB17E


def parse(seq):
    """'Ctrl+Alt+D' → (修饰键, 虚拟键码)；格式不对返回 None。"""
    parts = [p.strip().lower() for p in (seq or '').replace(' ', '').split('+') if p.strip()]
    if len(parts) < 2:
        return None
    mods = 0
    for p in parts[:-1]:
        if p not in _MODS:
            return None
        mods |= _MODS[p]
    key = parts[-1].upper()
    if len(key) == 1 and (key.isalpha() or key.isdigit()):
        vk = ord(key)
    elif key.startswith('F') and key[1:].isdigit() and 1 <= int(key[1:]) <= 12:
        vk = 0x70 + int(key[1:]) - 1
    else:
        return None
    if not mods & (MOD_CONTROL | MOD_ALT | MOD_WIN):
        return None          # 至少要有 Ctrl / Alt / Win，避免和普通打字冲突
    return mods, vk


# ---------------------------------------------------------------- macOS（Carbon）
# Carbon 的修饰键和虚拟键码（和 Windows 的完全不是一套）
_CARBON_MODS = {'ctrl': 1 << 12, 'control': 1 << 12, 'alt': 1 << 11, 'option': 1 << 11, 'opt': 1 << 11,
                'shift': 1 << 9, 'win': 1 << 8, 'cmd': 1 << 8, 'command': 1 << 8, 'meta': 1 << 8}
_CARBON_KEYS = {
    'A': 0x00, 'S': 0x01, 'D': 0x02, 'F': 0x03, 'H': 0x04, 'G': 0x05, 'Z': 0x06, 'X': 0x07,
    'C': 0x08, 'V': 0x09, 'B': 0x0B, 'Q': 0x0C, 'W': 0x0D, 'E': 0x0E, 'R': 0x0F, 'Y': 0x10,
    'T': 0x11, '1': 0x12, '2': 0x13, '3': 0x14, '4': 0x15, '6': 0x16, '5': 0x17, '9': 0x19,
    '7': 0x1A, '8': 0x1C, '0': 0x1D, 'O': 0x1F, 'U': 0x20, 'I': 0x22, 'P': 0x23, 'L': 0x25,
    'J': 0x26, 'K': 0x28, 'N': 0x2D, 'M': 0x2E,
}
_CARBON_FKEYS = {'F1': 0x7A, 'F2': 0x78, 'F3': 0x63, 'F4': 0x76, 'F5': 0x60, 'F6': 0x61,
                 'F7': 0x62, 'F8': 0x64, 'F9': 0x65, 'F10': 0x6D, 'F11': 0x67, 'F12': 0x6F}
kEventClassKeyboard = 0x6B657962          # 'keyb'
kEventHotKeyPressed = 5
kEventParamDirectObject = 0x2D2D2D2D      # '----'
typeEventHotKeyID = 0x686B6964            # 'hkid'
kEventDurationNoWait = 0


def parse_mac(seq):
    """'Ctrl+Alt+D' → (Carbon 修饰键, Carbon 键码)；格式不对返回 None。"""
    parts = [p.strip().lower() for p in (seq or '').replace(' ', '').split('+') if p.strip()]
    if len(parts) < 2:
        return None
    mods = 0
    for p in parts[:-1]:
        if p not in _CARBON_MODS:
            return None
        mods |= _CARBON_MODS[p]
    key = parts[-1].upper()
    code = _CARBON_KEYS.get(key, _CARBON_FKEYS.get(key))
    if code is None:
        return None
    if not mods & ((1 << 12) | (1 << 11) | (1 << 8)):
        return None
    return mods, code


def valid(seq):
    """这个平台上这个快捷键写法能不能用（设置里输入时校验）。"""
    if sys.platform == 'darwin':
        return parse_mac(seq) is not None
    return parse(seq) is not None


class _EventTypeSpec(ctypes.Structure):
    _fields_ = [('eventClass', ctypes.c_uint32), ('eventKind', ctypes.c_uint32)]


class _EventHotKeyID(ctypes.Structure):
    _fields_ = [('signature', ctypes.c_uint32), ('id', ctypes.c_uint32)]


_HANDLER = ctypes.CFUNCTYPE(ctypes.c_int32, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)


class _MacHotkey:
    """Carbon 全局快捷键。一个软件只装一个事件处理器，登记表在 self.keys 里。"""

    def __init__(self, emitter):
        self.emitter = emitter
        self.keys = {}                    # hotkey id -> 键码
        self.refs = {}                    # hotkey id -> EventHotKeyRef
        self._next = 1
        self._handler_ref = None
        self.ok = False
        try:
            self.carbon = ctypes.CDLL('/System/Library/Frameworks/Carbon.framework/Carbon')
        except OSError:
            return
        c = self.carbon
        c.GetApplicationEventTarget.restype = ctypes.c_void_p
        c.InstallEventHandler.restype = ctypes.c_int32
        c.InstallEventHandler.argtypes = [ctypes.c_void_p, _HANDLER, ctypes.c_uint32,
                                          ctypes.POINTER(_EventTypeSpec), ctypes.c_void_p,
                                          ctypes.POINTER(ctypes.c_void_p)]
        c.RegisterEventHotKey.restype = ctypes.c_int32
        c.RegisterEventHotKey.argtypes = [ctypes.c_uint32, ctypes.c_uint32, _EventHotKeyID,
                                          ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p)]
        c.UnregisterEventHotKey.restype = ctypes.c_int32
        c.UnregisterEventHotKey.argtypes = [ctypes.c_void_p]
        c.GetEventParameter.restype = ctypes.c_int32
        c.GetEventParameter.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32,
                                        ctypes.POINTER(ctypes.c_uint32), ctypes.c_ulong,
                                        ctypes.c_void_p, ctypes.POINTER(_EventHotKeyID)]
        self._spec = _EventTypeSpec(kEventClassKeyboard, kEventHotKeyPressed)
        self._cb = _HANDLER(self._on_event)          # 必须留引用，否则回调被回收 = 崩溃
        ref = ctypes.c_void_p()
        status = c.InstallEventHandler(c.GetApplicationEventTarget(), self._cb, 1,
                                       ctypes.byref(self._spec), None, ctypes.byref(ref))
        if status != 0:
            return
        self._handler_ref = ref
        self.ok = True

    def _on_event(self, call_ref, event, user_data):
        if not event:
            return 0
        hid = _EventHotKeyID()
        size = ctypes.c_ulong()
        self.carbon.GetEventParameter(event, kEventParamDirectObject, typeEventHotKeyID, None,
                                      ctypes.sizeof(hid), ctypes.byref(hid), ctypes.byref(size))
        if hid.id in self.keys:
            self.emitter.activated.emit()
        return 0

    def register(self, seq):
        parsed = parse_mac(seq)
        if not parsed:
            return False
        mods, code = parsed
        hid = self._next
        self._next += 1
        hk_id = _EventHotKeyID(0x5644484B, hid)      # 'VDHK'
        ref = ctypes.c_void_p()
        status = self.carbon.RegisterEventHotKey(code, mods, hk_id, self.carbon.GetApplicationEventTarget(),
                                                 0, ctypes.byref(ref))
        if status != 0 or not ref.value:
            return False
        self.keys[hid] = code
        self.refs[hid] = ref
        return True

    def unregister(self):
        for ref in self.refs.values():
            try:
                self.carbon.UnregisterEventHotKey(ref)
            except Exception:  # noqa: BLE001
                pass
        self.refs.clear()
        self.keys.clear()


class _Filter(QAbstractNativeEventFilter):
    def __init__(self, emitter):
        super().__init__()
        self.emitter = emitter

    def nativeEventFilter(self, event_type, message):
        if event_type in (b'windows_generic_MSG', b'windows_dispatcher_MSG'):
            msg = wintypes.MSG.from_address(int(message))
            if msg.message == WM_HOTKEY and msg.wParam == HOTKEY_ID:
                self.emitter.activated.emit()
                return True, 0
        return False, 0


class GlobalHotkey(QObject):
    activated = Signal()

    def __init__(self, app, parent=None):
        super().__init__(parent)
        self.current = ''
        self._filter = None
        self._mac = None
        if sys.platform == 'win32':
            self._filter = _Filter(self)
            app.installNativeEventFilter(self._filter)
        elif sys.platform == 'darwin':
            self._mac = _MacHotkey(self)

    def register(self, seq):
        """注册（会先取消旧的）。返回 True / False（快捷键格式不对或已被其它程序占用）。"""
        self.unregister()
        if not seq:
            return False
        if sys.platform == 'darwin':
            if self._mac is None or not self._mac.ok:
                return False
            if self._mac.register(seq):
                self.current = seq
                return True
            return False
        if sys.platform != 'win32':
            return False
        parsed = parse(seq)
        if not parsed:
            return False
        mods, vk = parsed
        if ctypes.windll.user32.RegisterHotKey(None, HOTKEY_ID, mods | MOD_NOREPEAT, vk):
            self.current = seq
            return True
        return False

    def unregister(self):
        if sys.platform == 'win32' and self.current:
            ctypes.windll.user32.UnregisterHotKey(None, HOTKEY_ID)
        elif sys.platform == 'darwin' and self._mac is not None:
            self._mac.unregister()
        self.current = ''
