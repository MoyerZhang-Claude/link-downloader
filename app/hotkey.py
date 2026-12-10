"""全局快捷键：软件在后台或最小化到托盘时也能响应。

Windows：RegisterHotKey；macOS：Carbon 的 RegisterEventHotKey（⌘ / ⌃ / ⌥ / ⇧ + 字母、数字或 F1–F12）。
两个系统都不需要辅助功能权限（不像监听键盘事件那样要在系统设置里授权）。"""
import ctypes
import sys
from ctypes import wintypes

from PySide6.QtCore import QAbstractNativeEventFilter, QObject, Signal

from . import sysenv

WM_HOTKEY = 0x0312
MOD_ALT, MOD_CONTROL, MOD_SHIFT, MOD_WIN, MOD_NOREPEAT = 0x1, 0x2, 0x4, 0x8, 0x4000
_MODS = {'ctrl': MOD_CONTROL, 'control': MOD_CONTROL, 'alt': MOD_ALT, 'shift': MOD_SHIFT, 'win': MOD_WIN,
         'cmd': MOD_WIN, 'command': MOD_WIN, 'meta': MOD_WIN}
HOTKEY_ID = 0xB17E

# macOS：Carbon 的虚拟键码（kVK_ANSI_A…）和 Carbon 的修饰键位
_MAC_KEYCODES = {
    **dict(zip('ABCDEFGHIJKLMNOPQRSTUVWXYZ', (0, 11, 8, 2, 14, 3, 5, 4, 34, 38, 40, 37, 46, 45, 31, 35, 12, 15, 1,
                                               17, 32, 9, 13, 7, 16, 6))),
    # 数字键：1→18, 2→19 … 9→26, 0→29
    **{str(d): 17 + d for d in range(1, 10)}, '0': 29,
}
# F1–F12 的 Carbon 键码不是连着的（F1=122, F2=120, F3=99 …）
_MAC_FKEYS = {1: 122, 2: 120, 3: 99, 4: 118, 5: 96, 6: 97, 7: 98, 8: 100, 9: 101, 10: 109, 11: 103, 12: 111}
_MAC_MODS = {'ctrl': 1 << 12, 'control': 1 << 12, 'alt': 1 << 11, 'shift': 1 << 9, 'win': 1 << 8,
             'cmd': 1 << 8, 'command': 1 << 8, 'meta': 1 << 8}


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


def mac_parse_ok(seq):
    """macOS 快捷键格式检查（设置页用）：修饰键 + 字母、数字或 F1–F12。"""
    parts = [p.strip() for p in (seq or '').replace(' ', '').split('+') if p.strip()]
    if len(parts) < 2 or any(p.lower() not in _MAC_MODS for p in parts[:-1]):
        return False
    key = parts[-1].upper()
    code = _MAC_FKEYS.get(int(key[1:]), 0) if key.startswith('F') and key[1:].isdigit() else _MAC_KEYCODES.get(key, 0)
    mods = 0
    for p in parts[:-1]:
        mods |= _MAC_MODS[p.lower()]
    return bool(code) and bool(mods & ((1 << 8) | (1 << 12) | (1 << 11)))


class GlobalHotkey(QObject):
    activated = Signal()

    def __init__(self, app, parent=None):
        super().__init__(parent)
        self.current = ''
        self._filter = None
        self._mac_handlers = None
        self._mac_ref = None
        if sys.platform == 'win32':
            self._filter = _Filter(self)
            app.installNativeEventFilter(self._filter)

    def register(self, seq):
        """注册（会先取消旧的）。返回 True / False（快捷键格式不对或已被其它程序占用）。"""
        self.unregister()
        if sysenv.IS_MAC:
            return self._register_mac(seq)
        if sys.platform != 'win32' or not seq:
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
        if sysenv.IS_MAC:
            self._unregister_mac()
            self.current = ''
            return
        if sys.platform == 'win32' and self.current:
            ctypes.windll.user32.UnregisterHotKey(None, HOTKEY_ID)
        self.current = ''

    # ------------------------------------------------------------ macOS
    def _register_mac(self, seq):
        parts = [p.strip() for p in (seq or '').replace(' ', '').split('+') if p.strip()]
        if len(parts) < 2:
            return False
        mods = 0
        for p in parts[:-1]:
            m = _MAC_MODS.get(p.lower())
            if not m:
                return False
            mods |= m
        key = parts[-1].upper()
        if key.startswith('F') and key[1:].isdigit():
            code = _MAC_FKEYS.get(int(key[1:]), 0)
        else:
            code = _MAC_KEYCODES.get(key, 0)
        if not code or not mods & ((1 << 8) | (1 << 12) | (1 << 11)):
            return False            # 至少要有 ⌘ / ⌃ / ⌥，避免和普通打字冲突
        hk = _carbon()
        if hk is None:
            return False
        try:
            if self._mac_handlers is None:
                def handler(_next, _event, _user):
                    self.activated.emit()
                    return 0            # noErr
                self._mac_handlers = hk.HandlerUPP(handler)
                hk.lib.InstallEventHandler(hk.app_target, self._mac_handlers, 1,
                                           ctypes.byref(_hotkey_event_type()), None, None)
            ref = ctypes.c_void_p()
            st = hk.lib.RegisterEventHotKey(code, hk.mod_flags(mods), _hotkey_id(), hk.app_target, 0,
                                            ctypes.byref(ref))
            if st != 0:
                return False
            self._mac_ref = ref          # RegisterEventHotKey 写出的是指针值；UnregisterEventHotKey 要的就是它
            self.current = seq
            return True
        except Exception:  # noqa: BLE001
            return False

    def _unregister_mac(self):
        if self._mac_ref is not None:
            try:
                _carbon().lib.UnregisterEventHotKey(self._mac_ref)
            except Exception:  # noqa: BLE001
                pass
            self._mac_ref = None


# ---------------------------------------------------------------- macOS：Carbon
class _EventHotKeyID(ctypes.Structure):
    _fields_ = [('signature', ctypes.c_uint32), ('id', ctypes.c_uint32)]


def _hotkey_id():
    return _EventHotKeyID(0x4C444B31, HOTKEY_ID)      # 'LDK1'


class _EventTypeSpec(ctypes.Structure):
    _fields_ = [('eventClass', ctypes.c_uint32), ('eventKind', ctypes.c_uint32)]


def _hotkey_event_type():
    return _EventTypeSpec(0x6B657962, 5)             # kEventClassKeyboard, kEventHotKeyPressed


class _Carbon:
    def __init__(self):
        lib = ctypes.CDLL('/System/Library/Frameworks/Carbon.framework/Versions/A/Carbon')
        self.lib = lib
        self.app_target = ctypes.c_void_p()
        lib.GetApplicationEventTarget.restype = ctypes.c_void_p
        self.app_target = ctypes.c_void_p(lib.GetApplicationEventTarget())
        UPP = ctypes.CFUNCTYPE(ctypes.c_int32, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                               ctypes.c_void_p, ctypes.c_void_p)
        # OSStatus (*)(EventHandlerCallRef, EventRef, void *)，后面两个是占位
        self.HandlerUPP = ctypes.CFUNCTYPE(ctypes.c_int32, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)
        lib.InstallEventHandler.restype = ctypes.c_int32
        lib.InstallEventHandler.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong,
                                            ctypes.POINTER(_EventTypeSpec), ctypes.c_void_p,
                                            ctypes.c_void_p]
        lib.RegisterEventHotKey.restype = ctypes.c_int32
        lib.RegisterEventHotKey.argtypes = [ctypes.c_uint32, ctypes.c_uint32, _EventHotKeyID, ctypes.c_void_p,
                                            ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p)]
        lib.UnregisterEventHotKey.restype = ctypes.c_int32
        lib.UnregisterEventHotKey.argtypes = [ctypes.c_void_p]

    @staticmethod
    def mod_flags(mods):
        # Carbon 的 cmdKey / controlKey / optionKey / shiftKey 正好是 1<<8 / 1<<12 / 1<<11 / 1<<9
        return mods


_carbon_singleton = None


def _carbon():
    global _carbon_singleton
    if _carbon_singleton is None:
        try:
            _carbon_singleton = _Carbon()
        except OSError:
            return None
    return _carbon_singleton
