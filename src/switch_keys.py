"""Shortcut keys for the mouse-page actions, for external switches.

User request 2026-12-03: "機能オプションにショートカットキー(外部スイッチ用)
チェック追加 / 割当ボタンでキーマクロ機能で使うのと同じコンビネーションキー
入力画面 / ただしデフォルトキーは設定済(一般的ではない、他とかぶらないキー)".

Accessibility switches for the disabled are mostly seen by Windows as a USB
keyboard: pressing one sends a key. With a key set per action (Action
options > "Shortcut key (external switch)"), a switch runs that action as
a gesture would.

Settings (profile config, CONFIG_KEY): {action id: {"on": bool, "keys":
["win", "shift", "j"]}}. Missing keys fall back to DEFAULT_KEYS: Win +
Shift + a letter (2026-12-03 "win+shift+アルファベットにして"; F13-F24 in
dist291). Letters Windows itself uses with Win + Shift (S snip, M restore,
R record, C / T / V PowerToys and notifications, Q, A, W) are left out,
and L too: Win+L locks the PC before any hook sees it.

How it works: while at least one action has its key on, a low-level
keyboard hook (WH_KEYBOARD_LL) runs on its own thread. A matching key down
(the exact modifiers held, auto-repeat ignored) is swallowed and queued;
its key up too. Keys this app sends itself (macros, keyboard bindings:
src/key_input.py marks them in dwExtraInfo) pass through. Keys from other
software count: until dist292 every injected key passed, so a software
keyboard (also how a switch is tried out) could not work a shortcut. drain() runs the queued presses on the tk main
thread (run_app's anim_loop), where the gesture actions run too.
"""
import ctypes
import logging
import queue
import threading
import time
from ctypes import wintypes

logger = logging.getLogger("SwitchKeys")

CONFIG_KEY = "switch_keys"

DEFAULT_KEYS = {a: ["win", "shift", k] for a, k in (
    ("left", "j"), ("right", "k"), ("middle", "i"), ("double", "o"),
    ("pause", "p"), ("pointer_jump", "n"), ("gaze_move", "b"),
    ("wheel_vh", "y"), ("wheel_hv", "h"), ("gaze_launcher", "e"),
    ("gaze_clipboard", "x"), ("gaze_taskswitch", "z"), ("reset", "u"),
    ("cycle", "f"))}

MODS = ("ctrl", "shift", "alt", "win")
_MOD_BIT = {"ctrl": 1, "shift": 2, "alt": 4, "win": 8}
_MOD_VKS = {0x10, 0x11, 0x12, 0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5,
            0x5B, 0x5C}

_NAMED_VK = {
    "enter": 0x0D, "esc": 0x1B, "escape": 0x1B, "tab": 0x09, "space": 0x20,
    "backspace": 0x08, "delete": 0x2E, "insert": 0x2D, "home": 0x24,
    "end": 0x23, "pageup": 0x21, "pagedown": 0x22, "left": 0x25, "up": 0x26,
    "right": 0x27, "down": 0x28, "pause": 0x13, "print": 0x2C,
    "printscreen": 0x2C, "scroll_lock": 0x91, "num_lock": 0x90,
    "caps_lock": 0x14, "app": 0x5D, "menu": 0x5D,
    "semicolon": 0xBA, "equal": 0xBB, "comma": 0xBC, "minus": 0xBD,
    "period": 0xBE, "slash": 0xBF, "grave": 0xC0, "bracketleft": 0xDB,
    "backslash": 0xDC, "bracketright": 0xDD, "apostrophe": 0xDE,
    "kp_multiply": 0x6A, "kp_add": 0x6B, "kp_subtract": 0x6D,
    "kp_decimal": 0x6E, "kp_divide": 0x6F,
}


def name_vk(name):
    """Virtual-key code for a key name as the key scan dialog writes it
    ("a", "f13", "enter", "kp_1", "vk_7c"), or None."""
    n = str(name).lower()
    if n.startswith("vk_"):
        try:
            return int(n[3:], 16)
        except ValueError:
            return None
    if len(n) == 1 and ("a" <= n <= "z" or "0" <= n <= "9"):
        return ord(n.upper())
    if n.startswith("f") and n[1:].isdigit() and 1 <= int(n[1:]) <= 24:
        return 0x70 + int(n[1:]) - 1
    if n.startswith("kp_") and n[3:].isdigit() and len(n) == 4:
        return 0x60 + int(n[3:])
    return _NAMED_VK.get(n)


def keys_label(keys):
    """["shift", "f13"] -> "Shift + F13"."""
    out = []
    for k in keys or []:
        k = str(k)
        if k.startswith("vk_"):
            out.append(k.upper())
        elif len(k) <= 3 and (k[:1] == "f" and k[1:].isdigit()):
            out.append(k.upper())
        else:
            out.append(k[:1].upper() + k[1:])
    return " + ".join(out)


def settings(cfg=None):
    """{action: {"on": bool, "keys": [...]}} with the defaults filled in."""
    if cfg is None:
        try:
            from src.config_manager import ConfigManager
            cfg = ConfigManager().config
        except Exception:
            cfg = {}
    raw = (cfg or {}).get(CONFIG_KEY) or {}
    out = {}
    for action, keys in DEFAULT_KEYS.items():
        d = raw.get(action) or {}
        k = d.get("keys") or list(keys)
        out[action] = {"on": bool(d.get("on", False)), "keys": list(k)}
    return out


def save(action, on=None, keys=None):
    """Store one action's switch setting in the profile config."""
    from src.config_manager import ConfigManager
    raw = dict(ConfigManager().config.get(CONFIG_KEY) or {})
    cur = dict(raw.get(action) or {})
    if on is not None:
        cur["on"] = bool(on)
    if keys is not None:
        cur["keys"] = list(keys)
    raw[action] = cur
    ConfigManager().set_temp_config(CONFIG_KEY, raw)
    ConfigManager().apply_config()
    refresh()


def _table(cfg=None):
    """{(vk, modifier bits): action} for the actions switched on."""
    tab = {}
    from src import lite_mode
    for action, d in settings(cfg).items():
        if not d["on"] or not lite_mode.allows(action):
            continue
        mods, main = 0, None
        for k in d["keys"]:
            k = str(k).lower()
            if k in _MOD_BIT:
                mods |= _MOD_BIT[k]
            else:
                main = name_vk(k)
        if main is None:
            continue
        if (main, mods) in tab:
            logger.warning("switch key %s set for both %s and %s",
                           keys_label(d["keys"]), tab[(main, mods)], action)
            continue
        tab[(main, mods)] = action
    return tab


# --------------------------------------------------------------------- #
# The hook
# --------------------------------------------------------------------- #

WH_KEYBOARD_LL = 13
WM_KEYDOWN, WM_KEYUP, WM_SYSKEYDOWN, WM_SYSKEYUP = 0x100, 0x101, 0x104, 0x105
WM_QUIT = 0x0012
LLKHF_INJECTED = 0x10

LRESULT = ctypes.c_ssize_t
_HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wintypes.WPARAM,
                               wintypes.LPARAM)


class _KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("vkCode", wintypes.DWORD), ("scanCode", wintypes.DWORD),
                ("flags", wintypes.DWORD), ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.c_size_t)]


_user32 = ctypes.WinDLL("user32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_user32.SetWindowsHookExW.argtypes = (ctypes.c_int, _HOOKPROC,
                                      wintypes.HINSTANCE, wintypes.DWORD)
_user32.SetWindowsHookExW.restype = wintypes.HHOOK
_user32.CallNextHookEx.argtypes = (wintypes.HHOOK, ctypes.c_int,
                                   wintypes.WPARAM, wintypes.LPARAM)
_user32.CallNextHookEx.restype = LRESULT
_user32.UnhookWindowsHookEx.argtypes = (wintypes.HHOOK,)
_user32.SetTimer.argtypes = (wintypes.HWND, ctypes.c_size_t, wintypes.UINT,
                             ctypes.c_void_p)
_user32.SetTimer.restype = ctypes.c_size_t
_user32.KillTimer.argtypes = (wintypes.HWND, ctypes.c_size_t)
_user32.GetAsyncKeyState.argtypes = (ctypes.c_int,)
_user32.GetAsyncKeyState.restype = ctypes.c_short
_user32.PostThreadMessageW.argtypes = (wintypes.DWORD, wintypes.UINT,
                                       wintypes.WPARAM, wintypes.LPARAM)
_kernel32.GetModuleHandleW.argtypes = (wintypes.LPCWSTR,)
_kernel32.GetModuleHandleW.restype = wintypes.HMODULE

_lock = threading.Lock()
_tab = {}               # read by the hook (one atomic reference)
_down = {}              # vk swallowed at its key down -> action
_events = queue.Queue()
_hook_thread = None
_hook_tid = None
_proc_ref = None
_watch_started = False
_paused_until = 0.0     # monotonic; the key scan dialog is capturing


def pause(on):
    """While the key scan dialog captures a key, let every key through.
    Lapses by itself after PAUSE_MAX_S, so a dialog left without closing
    cannot leave the switches dead."""
    global _paused_until
    _paused_until = time.monotonic() + PAUSE_MAX_S if on else 0.0


PAUSE_MAX_S = 120.0


def is_paused() -> bool:
    return time.monotonic() < _paused_until


def _mods_now():
    def held(vk):
        return bool(_user32.GetAsyncKeyState(vk) & 0x8000)
    m = 0
    if held(0x11):
        m |= 1
    if held(0x10):
        m |= 2
    if held(0x12):
        m |= 4
    if held(0x5B) or held(0x5C):
        m |= 8
    return m


_OWN = None


def _own_extra():
    """dwExtraInfo this app's own keys carry (src/key_input.py)."""
    global _OWN
    if _OWN is None:
        try:
            from src import key_input
            _OWN = key_input.OWN_EXTRA
        except Exception:
            _OWN = -1
    return _OWN


def _own_mark():
    from src import key_input
    return key_input._OWN_MARK


def _mask():
    """Tap an unassigned key (VK 0xE8). With the main key swallowed,
    Windows would see Win (or Alt) pressed and let go alone and open the
    Start menu (the menu bar); a key in between stops that (the same trick
    AutoHotkey uses)."""
    try:
        import pydirectinput as p
        for flags in (0, 0x0002):                       # down, KEYUP
            ki = p.KeyBdInput(0xE8, 0, flags, 0,
                              ctypes.pointer(_own_mark()))
            ii = p.Input_I()
            ii.ki = ki
            x = p.Input(ctypes.c_ulong(1), ii)
            p.SendInput(1, ctypes.pointer(x), ctypes.sizeof(x))
    except Exception:
        pass


def _proc(n_code, w_param, l_param):
    try:
        if n_code == 0 and time.monotonic() >= _paused_until:
            kb = ctypes.cast(l_param,
                             ctypes.POINTER(_KBDLLHOOKSTRUCT)).contents
            vk = int(kb.vkCode)
            own = (kb.flags & LLKHF_INJECTED
                   and int(kb.dwExtraInfo or 0) == _own_extra())
            if not own and vk not in _MOD_VKS:
                if w_param in (WM_KEYDOWN, WM_SYSKEYDOWN):
                    if vk in _down:
                        return 1                      # auto-repeat
                    mods = _mods_now()
                    action = _tab.get((vk, mods))
                    if action is not None:
                        if mods & (_MOD_BIT["win"] | _MOD_BIT["alt"]):
                            _mask()
                        _down[vk] = action
                        _events.put((action, True))
                        return 1
                elif w_param in (WM_KEYUP, WM_SYSKEYUP):
                    action = _down.pop(vk, None)
                    if action is not None:
                        _events.put((action, False))
                        return 1
    except Exception:
        pass
    return _user32.CallNextHookEx(None, n_code, w_param, l_param)


def _hook_loop():
    global _hook_tid, _proc_ref
    _hook_tid = _kernel32.GetCurrentThreadId()
    _proc_ref = _HOOKPROC(_proc)
    hook = _user32.SetWindowsHookExW(WH_KEYBOARD_LL, _proc_ref,
                                     _kernel32.GetModuleHandleW(None), 0)
    if not hook:
        logger.error("switch keys: keyboard hook not installed (%d)",
                     ctypes.get_last_error())
        _hook_tid = None
        return
    logger.info("switch keys: listening")
    msg = wintypes.MSG()
    try:
        while _user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            _user32.TranslateMessage(ctypes.byref(msg))
            _user32.DispatchMessageW(ctypes.byref(msg))
    finally:
        _user32.UnhookWindowsHookEx(hook)
        logger.info("switch keys: stopped")
        # Keys held while the hook went away get their release now.
        for vk, action in list(_down.items()):
            _events.put((action, False))
        _down.clear()


def refresh(cfg=None):
    """Re-read the settings; start or stop the hook as needed."""
    global _tab, _hook_thread
    tab = _table(cfg)
    _own_extra()            # resolved here, not on the hook's first key
    with _lock:
        _tab = tab
        running = _hook_thread is not None and _hook_thread.is_alive()
        if tab and not running:
            _hook_thread = threading.Thread(target=_hook_loop,
                                            name="SwitchKeysHook",
                                            daemon=True)
            _hook_thread.start()
        elif not tab and running and _hook_tid:
            _user32.PostThreadMessageW(_hook_tid, WM_QUIT, 0, 0)


def _watch():
    """Profile switches and settings applied elsewhere change the keys:
    look again every second."""
    last = None
    while True:
        time.sleep(1.0)
        try:
            cur = repr(settings())
            if cur != last:
                last = cur
                refresh()
        except Exception as e:
            logger.debug("switch keys watch: %s", e)


def start():
    global _watch_started
    if _watch_started:
        return
    _watch_started = True
    try:
        refresh()
    except Exception as e:
        logger.error("switch keys not started: %s", e)
    threading.Thread(target=_watch, name="SwitchKeysWatch",
                     daemon=True).start()


_kb = None              # the Keybinder, once a switch has been used


def drain():
    """Run the queued switch presses, and step the long presses of held
    switches (tk main thread, every pipeline tick)."""
    global _kb
    if _kb is not None:
        try:
            _kb.switch_tick()
        except Exception as e:
            logger.error("switch long press failed: %s", e)
    if _events.empty():
        return
    try:
        from src.controllers import Keybinder
        kb = _kb = Keybinder()
    except Exception as e:
        logger.error("switch keys: no keybinder: %s", e)
        return
    while True:
        try:
            action, pressed = _events.get_nowait()
        except queue.Empty:
            return
        try:
            kb.switch_action(action, pressed)
        except Exception as e:
            logger.error("switch %s failed: %s", action, e, exc_info=e)
