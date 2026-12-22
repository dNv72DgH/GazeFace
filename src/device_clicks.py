"""Real mouse buttons in long-press mode (src/longpress.py "devices").

User request 2026-12-21 ("マウスなどの実デバイスでも使用する", off by
default). For a click with both long-press mode and this setting on, a
low-level mouse hook swallows the real button and hands its down / up to
the Keybinder, which runs the same long press as for a gesture.

Only real devices: whatever a program sends (this app's own clicks, all
SendInput, included) carries the injected flag and passes, and so do
touch and pen.

A swallowed button does nothing by itself, so nothing may depend on this
app being healthy: when the UI thread has not come round for ALIVE_S the
buttons pass through untouched, and the hook only exists while a click
uses it.
"""

import ctypes
import logging
import queue
import threading
import time
from ctypes import wintypes

from src.switch_keys import _HOOKPROC, _kernel32, _user32

logger = logging.getLogger("DeviceClicks")

WH_MOUSE_LL = 14
WM_MOUSEMOVE = 0x0200
WM_QUIT, WM_TIMER = 0x0012, 0x0113
_MSG = {0x0201: ("left", True), 0x0202: ("left", False),
        0x0204: ("right", True), 0x0205: ("right", False),
        0x0207: ("middle", True), 0x0208: ("middle", False)}
LLMHF_INJECTED = 0x01
# dwExtraInfo of mouse messages Windows makes from touch / pen.
TOUCH_MASK, TOUCH_SIGN = 0xFFFFFF00, 0xFF515700
ALIVE_S = 1.0
REFRESH_S = 0.5
# Windows drops a low-level hook that was too slow a few times, without
# telling: put it back regularly.
REHOOK_MS = 30000


class _MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("pt", wintypes.POINT), ("mouseData", wintypes.DWORD),
                ("flags", wintypes.DWORD), ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.c_size_t)]


_on = frozenset()       # buttons taken over (one atomic reference)
_down = set()           # buttons whose down was swallowed
_events = queue.Queue()
_alive = 0.0            # monotonic, last drain()
_refreshed = 0.0
_thread = None
_tid = None
_proc_ref = None


def _proc(n_code, w_param, l_param):
    # Every mouse move comes through here: leave at once.
    if n_code == 0 and w_param != WM_MOUSEMOVE:
        try:
            m = _MSG.get(w_param)
            if m is not None:
                btn, pressed = m
                ms = ctypes.cast(l_param,
                                 ctypes.POINTER(_MSLLHOOKSTRUCT)).contents
                if not (ms.flags & LLMHF_INJECTED
                        or (ms.dwExtraInfo & TOUCH_MASK) == TOUCH_SIGN):
                    if pressed:
                        if btn in _down:        # its release was lost
                            _down.discard(btn)
                            _events.put((btn, None))
                        if (btn in _on
                                and time.monotonic() - _alive < ALIVE_S):
                            _down.add(btn)
                            _events.put((btn, True))
                            return 1
                    elif btn in _down:
                        _down.discard(btn)
                        _events.put((btn, False))
                        return 1
        except Exception:
            pass
    return _user32.CallNextHookEx(None, n_code, w_param, l_param)


def _hook_loop():
    global _tid, _proc_ref
    _tid = _kernel32.GetCurrentThreadId()
    _proc_ref = _HOOKPROC(_proc)
    module = _kernel32.GetModuleHandleW(None)

    def install():
        h = _user32.SetWindowsHookExW(WH_MOUSE_LL, _proc_ref, module, 0)
        if not h:
            logger.error("device clicks: mouse hook not installed (%d)",
                         ctypes.get_last_error())
        return h
    hook = install()
    if not hook:
        _tid = None
        return
    logger.info("device clicks: listening")
    timer = _user32.SetTimer(None, 0, REHOOK_MS, None)
    msg = wintypes.MSG()
    try:
        while _user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            if msg.message == WM_TIMER:
                if not _down:
                    _user32.UnhookWindowsHookEx(hook)
                    hook = install()
                    if not hook:
                        break
                continue
            _user32.DispatchMessageW(ctypes.byref(msg))
    finally:
        _user32.KillTimer(None, timer)
        if hook:
            _user32.UnhookWindowsHookEx(hook)
        for btn in list(_down):
            _events.put((btn, None))
        _down.clear()
        logger.info("device clicks: stopped")


def refresh(cfg=None):
    """Re-read the settings; start or stop the hook as needed."""
    global _on, _thread, _tid
    from src import longpress
    on = set()
    for b in longpress.BUTTONS:
        lp = longpress.settings(b, cfg)
        if lp["on"] and lp["devices"]:
            on.add(b)
    _on = frozenset(on)
    running = _thread is not None and _thread.is_alive()
    if on and not running:
        _tid = None
        _thread = threading.Thread(target=_hook_loop,
                                   name="DeviceClicksHook", daemon=True)
        _thread.start()
    elif not on and running and _tid and not _down:
        _user32.PostThreadMessageW(_tid, WM_QUIT, 0, 0)


def drain():
    """tk main thread, every pipeline tick: run the queued real button
    presses and step the held ones."""
    global _alive, _refreshed
    now = time.monotonic()
    _alive = now
    if now - _refreshed >= REFRESH_S:
        _refreshed = now
        refresh()
    if _thread is None:
        return
    from src.controllers import Keybinder
    kb = Keybinder()
    kb.device_tick()
    while True:
        try:
            btn, pressed = _events.get_nowait()
        except queue.Empty:
            return
        kb.device_button(btn, pressed)
