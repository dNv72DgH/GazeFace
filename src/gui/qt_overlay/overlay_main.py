# Qt overlay subprocess entry point.
#
# Runs its own QApplication + QML scene, driven by newline-delimited JSON
# commands on stdin (so the main app's tkinter loop never shares a process
# with Qt). One persistent process is reused for every gaze grid: it stays
# hidden between uses and shows instantly on "open".
#
# Protocol (one JSON object per line):
#   {"cmd":"open","rows":R,"cols":C,"cells":[{title,icon,app}],"sel":i,
#    "accent":"#RRGGBB","gradient":<int ABGR>}
#   {"cmd":"cells","rows":R,"cols":C,"cells":[...],"sel":i}   # paging
#   {"cmd":"highlight","sel":i}
#   {"cmd":"notice","cell":i,"text":s,"color":"#RRGGBB"}  # flash + message
#   {"cmd":"close"}                                            # hide
#   {"cmd":"quit"}                                             # exit process
import json
import os
import queue
import sys
import threading
import time

# Allow running as a frozen-exe sub-mode or `python -m`.
_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(_HERE)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from PySide6.QtCore import (                                   # noqa: E402
    QUrl, QTimer, QAbstractNativeEventFilter)
from PySide6.QtGui import QSurfaceFormat                       # noqa: E402
from PySide6.QtQuick import QQuickWindow, QQuickImageProvider  # noqa: E402
from PySide6.QtQml import (                                    # noqa: E402
    QQmlApplicationEngine, QQmlImageProviderBase)
from PySide6.QtWidgets import QApplication                     # noqa: E402

from src.gui.qt_overlay import win_effects                     # noqa: E402


# --- keep-on-top native filter -------------------------------------- #
# Re-asserting topmost on a timer isn't enough: when another app (e.g.
# Explorer) activates, Windows lowers our window for up to the poll
# interval. Intercepting WM_WINDOWPOSCHANGING and forcing hwndInsertAfter
# back to HWND_TOPMOST keeps the overlay above everything at all times.
import ctypes                                                  # noqa: E402
from ctypes import wintypes                                    # noqa: E402

_WM_WINDOWPOSCHANGING = 0x0046
_HWND_TOPMOST = -1


class _MSG(ctypes.Structure):
    _fields_ = [("hwnd", ctypes.c_void_p), ("message", ctypes.c_uint),
                ("wParam", ctypes.c_void_p), ("lParam", ctypes.c_void_p),
                ("time", ctypes.c_uint), ("pt_x", ctypes.c_int),
                ("pt_y", ctypes.c_int)]


class _WINDOWPOS(ctypes.Structure):
    _fields_ = [("hwnd", ctypes.c_void_p),
                ("hwndInsertAfter", ctypes.c_ssize_t),
                ("x", ctypes.c_int), ("y", ctypes.c_int),
                ("cx", ctypes.c_int), ("cy", ctypes.c_int),
                ("flags", ctypes.c_uint)]


class _TopmostFilter(QAbstractNativeEventFilter):
    def __init__(self, hwnd_getter):
        super().__init__()
        self._hwnd_getter = hwnd_getter

    def nativeEventFilter(self, eventType, message):
        try:
            if eventType == b"windows_generic_MSG":
                msg = ctypes.cast(int(message),
                                  ctypes.POINTER(_MSG)).contents
                if (msg.message == _WM_WINDOWPOSCHANGING
                        and msg.hwnd == self._hwnd_getter()):
                    wp = ctypes.cast(msg.lParam,
                                     ctypes.POINTER(_WINDOWPOS)).contents
                    wp.hwndInsertAfter = _HWND_TOPMOST
        except Exception:
            pass
        return False, 0


# --- foreground-change hook ----------------------------------------- #
# WM_WINDOWPOSCHANGING only fires when *our* window is being reordered.
# When another app (Explorer) calls SetForegroundWindow, the system can
# slot its window into the topmost band without touching ours, so the
# filter never sees it and our overlay ends up behind. SetWinEventHook on
# EVENT_SYSTEM_FOREGROUND fires the instant *anything* takes foreground;
# we re-raise the overlay to the top of the topmost band immediately
# (vs. waiting up to 500ms for the poll).
_EVENT_SYSTEM_FOREGROUND = 0x0003
_WINEVENT_OUTOFCONTEXT = 0x0000
_WINEVENT_SKIPOWNPROCESS = 0x0002
_GW_HWNDPREV = 3

_WinEventProc = ctypes.WINFUNCTYPE(
    None, wintypes.HANDLE, wintypes.DWORD, wintypes.HWND,
    wintypes.LONG, wintypes.LONG, wintypes.DWORD, wintypes.DWORD)


def _zorder_intruder(hwnd):
    """First *real* visible window stacked above `hwnd` and actually
    overlapping it, as (hwnd, class, title) — or None if the overlay is
    effectively on top. Zero-area / non-overlapping system helper windows
    (e.g. ThumbnailDeviceHelperWnd, which always rides the topmost band but
    paints nothing) are skipped so the log only flags windows that truly
    cover the overlay. Diagnostics only."""
    try:
        u = ctypes.windll.user32
        orc = wintypes.RECT()
        u.GetWindowRect(hwnd, ctypes.byref(orc))
        h = hwnd
        for _ in range(60):
            h = u.GetWindow(h, _GW_HWNDPREV)   # walks toward the top
            if not h:
                return None
            if not u.IsWindowVisible(h):
                continue
            r = wintypes.RECT()
            u.GetWindowRect(h, ctypes.byref(r))
            if (r.right - r.left) < 200 or (r.bottom - r.top) < 120:
                continue
            # Must actually overlap the overlay to count as covering it.
            iw = min(orc.right, r.right) - max(orc.left, r.left)
            ih = min(orc.bottom, r.bottom) - max(orc.top, r.top)
            if iw <= 0 or ih <= 0:
                continue
            buf = ctypes.create_unicode_buffer(64)
            u.GetClassNameW(h, buf, 64)
            tbuf = ctypes.create_unicode_buffer(64)
            u.GetWindowTextW(h, tbuf, 64)
            return (h, buf.value, tbuf.value)
    except Exception:
        return None
    return None


_WS_EX_TOPMOST = 0x00000008
_GWL_EXSTYLE = -20


def _lost_topmost(hwnd):
    """True if our window no longer carries WS_EX_TOPMOST (something
    demoted it out of the topmost band)."""
    try:
        ex = ctypes.windll.user32.GetWindowLongW(hwnd, _GWL_EXSTYLE)
        return not (ex & _WS_EX_TOPMOST)
    except Exception:
        return False


def _real_intruder(hwnd):
    """First visible, overlapping, non-trivial window stacked above `hwnd`
    that is itself NOT topmost. Such a window can only sit above us if the
    overlay has effectively dropped out of the topmost band (the "Explorer
    launches and the overlay goes behind" bug). Genuinely-topmost windows
    above us (on-screen keyboards, vendor HUDs) are deliberately skipped:
    they are *meant* to sit on top and aggressively veto z-order changes
    (e.g. Hot Virtual Keyboard's CBT hook), so fighting them is futile and
    pointless — the user wants to see them anyway."""
    try:
        u = ctypes.windll.user32
        orc = wintypes.RECT()
        u.GetWindowRect(hwnd, ctypes.byref(orc))
        h = hwnd
        # A topmost overlay only has a handful of windows stacked above it;
        # 600 was needless work to run on the animation thread on every
        # foreground event. 60 covers any realistic z-order depth above us.
        for _ in range(60):
            h = u.GetWindow(h, _GW_HWNDPREV)
            if not h:
                return None
            if not u.IsWindowVisible(h):
                continue
            if u.GetWindowLongW(h, _GWL_EXSTYLE) & _WS_EX_TOPMOST:
                continue   # a real topmost peer — leave it above us
            r = wintypes.RECT()
            u.GetWindowRect(h, ctypes.byref(r))
            if (r.right - r.left) < 200 or (r.bottom - r.top) < 120:
                continue
            iw = min(orc.right, r.right) - max(orc.left, r.left)
            ih = min(orc.bottom, r.bottom) - max(orc.top, r.top)
            if iw <= 0 or ih <= 0:
                continue
            buf = ctypes.create_unicode_buffer(64)
            u.GetClassNameW(h, buf, 64)
            tb = ctypes.create_unicode_buffer(64)
            u.GetWindowTextW(h, tb, 64)
            return (h, buf.value, tb.value)
    except Exception:
        return None
    return None


_OVL_LOG = os.path.join(os.environ.get("TEMP", "."), "GazeFace_overlay_z.log")
_OVL_CMD_LOG = os.path.join(os.environ.get("TEMP", "."),
                            "GazeFace_overlay_cmd.log")


def _zlog(msg):
    try:
        import time
        with open(_OVL_LOG, "a", encoding="utf-8") as f:
            f.write("%.3f %s\n" % (time.time(), msg))
    except Exception:
        pass


def _clog(msg):
    """Log overlay command/show activity to a file so we can tell, per
    launcher launch, whether the overlay actually received 'open' and
    showed — diagnosing 'the launcher didn't appear'."""
    try:
        import time
        with open(_OVL_CMD_LOG, "a", encoding="utf-8") as f:
            f.write("%.3f %s\n" % (time.time(), msg))
    except Exception:
        pass


def _stderr_banner():
    """Mark each overlay generation in the stderr log.

    Qt writes its own graphics warnings there (device lost, RHI failures,
    shader problems) and OverlayClient appends every generation to the same
    file, so without a divider it is impossible to tell which run a warning
    belongs to.
    """
    try:
        import time as _t
        sys.stderr.write(
            "\n===== overlay start pid=%d %s =====\n"
            % (os.getpid(), _t.strftime("%Y-%m-%d %H:%M:%S")))
        sys.stderr.flush()
    except Exception:
        pass


def _log_screens(app):
    """Record what refresh rate the render side is actually running at.

    A 60 Hz mode is what makes the fixed-interval timers beat (see the
    ring follower), and Windows can silently drop a 120 Hz display back
    to 60 across a display power-off/resume — so this is worth having on
    the record every time the overlay process starts. Since the overlay
    is now recycled on resume, that gives a fresh line per wake-up.
    """
    try:
        for s in app.screens():
            g = s.geometry()
            # Origin included on purpose: two entries for the SAME panel
            # (a TV re-enumerated after sleep) are only distinguishable by
            # where they sit, and the phantom is what the overlay can end
            # up rendering onto invisibly.
            _clog("screen %s %dx%d at %d,%d @%.3fHz dpr=%.2f%s"
                  % (s.name(), g.width(), g.height(), g.x(), g.y(),
                     s.refreshRate(), s.devicePixelRatio(),
                     " PRIMARY" if s is app.primaryScreen() else ""))
    except Exception:
        pass


# Ring-follower restart kick (ms). Only runs the follower again after the
# per-frame chain has gone quiet; deliberately far from any refresh
# period so it can never beat against one.
RING_KICK_MS = 50
# stdin drain interval (ms). The producer sends at 20 Hz.
DRAIN_MS = 20


if getattr(sys, "frozen", False):
    # Bundled data file (build.spec ships it under this relative path).
    _BASE = getattr(sys, "_MEIPASS", os.path.dirname(sys.executable))
    QML_PATH = os.path.join(_BASE, "src", "gui", "qt_overlay",
                            "overlay.qml")
else:
    QML_PATH = os.path.join(_HERE, "overlay.qml")


# Private user32 handle with real prototypes: setting argtypes on the
# shared ctypes.windll.user32 would rewrite them for every module.
_u32 = ctypes.WinDLL("user32", use_last_error=True)
_u32.GetCursorPos.restype = wintypes.BOOL
_u32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
_u32.MonitorFromPoint.restype = wintypes.HMONITOR
_u32.MonitorFromPoint.argtypes = [wintypes.POINT, wintypes.DWORD]


class _MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
                ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD)]


_u32.GetMonitorInfoW.restype = wintypes.BOOL
_u32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR,
                                 ctypes.POINTER(_MONITORINFO)]
_MONITOR_DEFAULTTONEAREST = 2


def _pointer_monitor_rect(at=None):
    """(left, top, right, bottom) of the monitor under the pointer (or
    under the native point `at`), in native pixels, straight from
    Windows. None if it cannot be read."""
    try:
        pt = wintypes.POINT()
        if at is not None:
            pt.x, pt.y = int(at[0]), int(at[1])
        elif not _u32.GetCursorPos(ctypes.byref(pt)):
            return None
        hmon = _u32.MonitorFromPoint(pt, _MONITOR_DEFAULTTONEAREST)
        if not hmon:
            return None
        mi = _MONITORINFO()
        mi.cbSize = ctypes.sizeof(_MONITORINFO)
        if not _u32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
            return None
        r = mi.rcMonitor
        return (r.left, r.top, r.right, r.bottom)
    except Exception:
        return None


# --- frosted backdrop ------------------------------------------------- #
# The grid tools used DWM's acrylic (SetWindowCompositionAttribute), which
# DWM re-blurs at full resolution on every composition while the window
# is up - on a 4K monitor driven by a weak GPU that alone costs ~10 fps.
# Instead: one snapshot of the monitor, taken right before the window
# shows (so it cannot contain the overlay itself), shrunk to
# BACKDROP_W px, blurred and tinted in QML. A static picture of what is
# behind; the tools are only up for seconds.
BACKDROP_W = 320

_g32 = ctypes.WinDLL("gdi32")
_g32.CreateCompatibleDC.restype = ctypes.c_void_p
_g32.CreateCompatibleDC.argtypes = [ctypes.c_void_p]
_g32.CreateDIBSection.restype = ctypes.c_void_p
_g32.CreateDIBSection.argtypes = [ctypes.c_void_p, ctypes.c_void_p,
                                  ctypes.c_uint, ctypes.c_void_p,
                                  ctypes.c_void_p, wintypes.DWORD]
_g32.SelectObject.restype = ctypes.c_void_p
_g32.SelectObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
_g32.SetStretchBltMode.argtypes = [ctypes.c_void_p, ctypes.c_int]
_g32.StretchBlt.restype = wintypes.BOOL
_g32.StretchBlt.argtypes = ([ctypes.c_void_p] + [ctypes.c_int] * 4
                            + [ctypes.c_void_p] + [ctypes.c_int] * 4
                            + [wintypes.DWORD])
_g32.DeleteObject.argtypes = [ctypes.c_void_p]
_g32.DeleteDC.argtypes = [ctypes.c_void_p]
_u32.GetDC.restype = ctypes.c_void_p
_u32.GetDC.argtypes = [ctypes.c_void_p]
_u32.ReleaseDC.argtypes = [ctypes.c_void_p, ctypes.c_void_p]


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", wintypes.DWORD), ("biWidth", ctypes.c_long),
                ("biHeight", ctypes.c_long), ("biPlanes", wintypes.WORD),
                ("biBitCount", wintypes.WORD),
                ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD),
                ("biXPelsPerMeter", ctypes.c_long),
                ("biYPelsPerMeter", ctypes.c_long),
                ("biClrUsed", wintypes.DWORD),
                ("biClrImportant", wintypes.DWORD)]


def _grab_backdrop(rect, w=BACKDROP_W):
    """The screen inside the native `rect` (l, t, r, b), shrunk to `w` px
    wide, as a QImage. None on failure. COLORONCOLOR, not HALFTONE: the
    picture is blurred to mush anyway and it is ~20 ms faster (~60 ms
    for a 4K monitor, nearly all of it DWM handing the frame over)."""
    from PySide6.QtGui import QImage
    l, t, r, b = rect
    W, H = r - l, b - t
    if W <= 0 or H <= 0:
        return None
    w = max(1, min(int(w), W))
    h = max(1, round(H * w / W))
    sdc = _u32.GetDC(None)
    if not sdc:
        return None
    mdc = hbm = old = None
    try:
        mdc = _g32.CreateCompatibleDC(sdc)
        bi = _BITMAPINFOHEADER()
        bi.biSize = ctypes.sizeof(bi)
        bi.biWidth, bi.biHeight = w, -h        # top-down
        bi.biPlanes, bi.biBitCount = 1, 32
        bits = ctypes.c_void_p()
        hbm = _g32.CreateDIBSection(mdc, ctypes.byref(bi), 0,
                                    ctypes.byref(bits), None, 0)
        if not mdc or not hbm or not bits.value:
            return None
        old = _g32.SelectObject(mdc, hbm)
        _g32.SetStretchBltMode(mdc, 3)          # COLORONCOLOR
        if not _g32.StretchBlt(mdc, 0, 0, w, h, sdc, l, t, W, H,
                               0x00CC0020):     # SRCCOPY
            return None
        buf = ctypes.string_at(bits.value, w * h * 4)
        return QImage(buf, w, h, w * 4, QImage.Format_RGB32).copy()
    except Exception as e:
        _clog("backdrop: grab failed: %s" % e)
        return None
    finally:
        if old:
            _g32.SelectObject(mdc, old)
        if hbm:
            _g32.DeleteObject(hbm)
        if mdc:
            _g32.DeleteDC(mdc)
        _u32.ReleaseDC(None, sdc)


def _abgr_to_argb(g):
    """0xAABBGGRR (the acrylic tint) -> '#AARRGGBB' for QML."""
    g = int(g) & 0xFFFFFFFF
    return "#%02X%02X%02X%02X" % ((g >> 24) & 255, g & 255,
                                  (g >> 8) & 255, (g >> 16) & 255)


class _BackdropProvider(QQuickImageProvider):
    """Serves the latest snapshot as image://backdrop/<n>."""

    def __init__(self):
        super().__init__(QQmlImageProviderBase.ImageType.Image)
        self.img = None

    def requestImage(self, id, size, requestedSize):
        from PySide6.QtGui import QImage
        img = self.img if self.img is not None else QImage(1, 1, QImage.Format_RGB32)
        try:
            size.setWidth(img.width())
            size.setHeight(img.height())
        except Exception:
            pass
        return img


# Exit code meaning "this overlay can no longer draw - replace me". Any
# exit makes the main process start a fresh overlay (OverlayClient); the
# distinct code just makes the reason readable in its log.
RENDER_RESTART_EXIT = 75

# A display topology change arrives as a burst of screen add / remove /
# primary-change signals. Wait for it to settle before acting on it.
TOPOLOGY_SETTLE_MS = 2000

# Empty frames a hidden window presents before the jump ripple starts, and
# the most that may take (see _do_jump). 0: start at once, as in 1.13 - the
# wait delayed the first jump without measurably smoothing it. The env
# override is for testing.
JUMP_PREROLL_FRAMES = int(os.environ.get("GAZEFACE_JUMP_PREROLL", "0"))
JUMP_PREROLL_MAX_MS = 120

# Gaze-jump water ripple (ripple.frag). Off: the screen snapshot it needs
# delays every jump by 40-60 ms, which made jumps feel heavy; the drawn
# rings are used instead. The code is kept so it can be switched back on.
WATER_RIPPLE = False

# Water ripple: snapshot side in px on a 1440-px-high monitor
# (scaled with the monitor height), and the largest displacement as a
# share of it.
RIPPLE_SIZE = 368
RIPPLE_AMP = 0.022
# How strongly a snapped jump colours the wave (Visual cue option).
RIPPLE_TINT_MIX = 0.35

# Modes drawn on a plain transparent window (no acrylic, no backdrop).
_CLEAR_MODES = ("jump", "arrows", "ring")


class Overlay:

    def __init__(self):
        _stderr_banner()
        fmt = QSurfaceFormat()
        fmt.setAlphaBufferSize(8)
        QSurfaceFormat.setDefaultFormat(fmt)
        QQuickWindow.setDefaultAlphaBuffer(True)

        self.app = QApplication(sys.argv)
        self.engine = QQmlApplicationEngine()
        self._backdrop = _BackdropProvider()
        self._backdrop_n = 0
        self.engine.addImageProvider("backdrop", self._backdrop)
        self._ripple = _BackdropProvider()     # same: serves .img
        self._ripple_n = 0
        self.engine.addImageProvider("ripple", self._ripple)
        self.engine.load(QUrl.fromLocalFile(QML_PATH))
        roots = self.engine.rootObjects()
        if not roots:
            raise SystemExit(3)
        self.win = roots[0]
        # Show/hide via the QWindow methods. QML starts the window hidden;
        # we showFullScreen() on open.
        self.win.hide()
        self._fx_done = False
        # Native origin of the monitor the window was last anchored to.
        self._origin = (0, 0)
        self._mon_rect = None           # native rect of that monitor
        self._hide_timer = None
        self._want_visible = False
        self._hwnd = 0
        # Shown but cloaked between uses of the jump / gaze-move visuals
        # (see _park).
        self._parked = False
        # Always-on-top enforcer (beats other apps stealing the z-order).
        self._topfilter = _TopmostFilter(lambda: self._hwnd)
        try:
            self.app.installNativeEventFilter(self._topfilter)
        except Exception:
            pass
        # Re-raise the instant any other window takes foreground (e.g.
        # Explorer launching) — the poll alone let us drift behind.
        # _last_fg_t must exist before the hook can fire: the callback
        # reads it for its debounce. (Safe today because OUTOFCONTEXT
        # callbacks only dispatch once the event loop pumps, but don't
        # let correctness hinge on that.)
        self._last_fg_t = 0.0
        self._winevent_cb = _WinEventProc(self._on_foreground_change)
        self._winevent_hook = 0
        try:
            self._winevent_hook = ctypes.windll.user32.SetWinEventHook(
                _EVENT_SYSTEM_FOREGROUND, _EVENT_SYSTEM_FOREGROUND, 0,
                self._winevent_cb, 0, 0,
                _WINEVENT_OUTOFCONTEXT | _WINEVENT_SKIPOWNPROCESS)
        except Exception:
            pass
        _log_screens(self.app)

        # Recycle on display topology changes (see _on_topology).
        self._topology_dirty = False
        self._topology_timer = QTimer()
        self._topology_timer.setSingleShot(True)
        self._topology_timer.timeout.connect(self._topology_settled)
        for sig in (self.app.screenAdded, self.app.screenRemoved,
                    self.app.primaryScreenChanged):
            try:
                sig.connect(lambda *_a: self._on_topology())
            except Exception:
                pass
        # A resolution or scaling change on a screen that stays connected
        # is a layout change too: without the restart the gaze-move
        # shadows came out shifted from their arrows afterwards.
        for scr in self.app.screens():
            self._watch_screen(scr)
        try:
            self.app.screenAdded.connect(self._watch_screen)
        except Exception:
            pass

        # Cursor-ring follower (gaze-move glide). Reads the OS cursor and
        # feeds the ring position to QML (logical px).
        #
        # This used to be a flat 16 ms QTimer, i.e. 62.5 Hz, which is close
        # to but not equal to a 60 Hz display's 16.667 ms. The two beat at
        # 2.5 Hz, so roughly every 0.4 s a produced frame had no vsync slot
        # to land in and the ring visibly hitched. No integer millisecond
        # can express 16.667, so a timer cannot be tuned out of this — the
        # follower has to be paced BY the display instead.
        #
        # afterAnimating fires once per frame on the GUI thread (unlike
        # frameSwapped, which fires on the render thread and could not
        # touch QML properties safely), so it is exactly one update per
        # presented frame at any refresh rate. It only fires while frames
        # are being produced: if the cursor stops, the property write is a
        # no-op, nothing is dirtied, no frame is drawn and the chain goes
        # quiet — which is what we want, and is strictly cheaper than the
        # old unconditional 62.5 Hz. RING_KICK_MS restarts it when the
        # cursor moves again while the chain is idle; it is deliberately
        # nowhere near any refresh period.
        self._ring_on = False
        try:
            self.win.afterAnimating.connect(self._poll_ring)
        except Exception:
            # No per-frame signal: the kick timer alone still drives it.
            pass
        self._ring_timer = QTimer()
        self._ring_timer.timeout.connect(self._poll_ring)

        self._install_render_watch()

        # Commands arrive on a reader THREAD; hand them to the GUI thread
        # via a plain queue drained by a timer. (A cross-thread Signal(dict)
        # does not marshal reliably, which silently dropped commands.)
        self._q = queue.Queue()
        self._stdin_open = True
        threading.Thread(target=self._reader, daemon=True).start()

        self._poll = QTimer()
        self._poll.timeout.connect(self._drain)
        # Also off the refresh neighbourhood (see the ring follower above):
        # this one does not draw anything by itself, but a 62.5 Hz wakeup
        # train on the GUI thread still competes with the render sync for
        # no benefit — the main process only sends at 20 Hz (TICK_MS = 50),
        # so 20 ms here costs nothing in latency and halves the wakeups.
        self._poll.start(DRAIN_MS)

        # If the parent dies its pipe closes, the reader exits, and this
        # watchdog quits us so no orphan overlay lingers.
        self._wd = QTimer()
        self._wd.timeout.connect(self._watchdog)
        self._wd.start(500)

        # Fast topmost enforcer. Other always-on-top apps (on-screen
        # keyboards, vendor overlays) re-assert their own topmost on a
        # timer and slip above us; a 500ms poll loses that race long enough
        # that the overlay looks like it "drifts behind and disappears". We
        # re-raise only when a real window has actually covered the overlay,
        # fast enough to win the fight without constant SetWindowPos churn.
        self._last_intr = None
        self._last_intr_t = 0.0
        self._top_timer = QTimer()
        self._top_timer.timeout.connect(self._enforce_top)
        self._top_timer.start(80)

        # Materialise the native surface once (transparent, content hidden)
        # so the first real open doesn't flash a default-cleared frame.
        QTimer.singleShot(60, self._warm)

    # -- render health --------------------------------------------------- #
    #
    # The reported failure is "everything the GPU draws stops appearing":
    # the overlay process is alive, it receives its commands and it calls
    # showFullScreen (the command log proves all three), but the screen
    # stays empty. Replacing the process every 15 minutes does not prevent
    # it, so whatever is broken is not state this process accumulates.
    #
    # That leaves the graphics side, and these are the three things worth
    # knowing when it next happens:
    #   * which backend was in use at all (D3D11 / OpenGL / software),
    #   * whether Qt reported a scene-graph error or lost the device
    #     (sceneGraphInvalidated fires on a lost D3D device),
    #   * whether frames were still being PRESENTED while nothing was
    #     visible, which separates "rendering stopped" from "rendering
    #     fine, the window is just not composited".
    # None of this changes behaviour; it only makes the next occurrence
    # readable instead of guesswork.

    def _install_render_watch(self):
        self._frames = 0
        self._last_frame_report = 0
        self._sg_ready = False
        self._last_fx = "none"
        try:
            self.win.afterAnimating.connect(self._count_frame)
        except Exception:
            pass
        for sig, cb in (("sceneGraphInitialized", self._on_sg_init),
                        ("sceneGraphInvalidated", self._on_sg_gone),
                        ("sceneGraphError", self._on_sg_error)):
            try:
                getattr(self.win, sig).connect(cb)
            except Exception as e:
                _clog("render: cannot watch %s (%s)" % (sig, e))
        self._render_timer = QTimer()
        self._render_timer.timeout.connect(self._check_render)
        self._render_timer.start(2000)

    def _count_frame(self):
        self._frames += 1

    def _on_sg_init(self):
        self._sg_ready = True
        api = "?"
        try:
            # PySide6's GraphicsApi is a Python enum with no __int__, so
            # read .name rather than mapping numbers (an earlier numeric
            # table was also simply wrong: Direct3D11 is 4, not 3).
            g = self.win.rendererInterface().graphicsApi()
            api = getattr(g, "name", None) or str(g)
        except Exception as e:
            api = "unreadable (%s)" % e
        _clog("render: scene graph initialized, backend=%s" % api)
        _rhi_drew()

    def _on_sg_gone(self):
        # Fires on a lost/reset device as well as on a normal shutdown, so
        # it is only alarming when we still want to be on screen.
        self._sg_ready = False
        _clog("render: SCENE GRAPH INVALIDATED (want_visible=%s frames=%d)"
              % (self._want_visible, self._frames))

    def _on_sg_error(self, error, message):
        _clog("render: SCENE GRAPH ERROR %s: %s" % (error, message))
        _rhi_failed()

    def _check_render(self):
        """Flag 'should be animating, but nothing is being drawn'.

        Scoped to ring mode ON PURPOSE. A settled grid or arrow panel is a
        static scene, and Qt Quick correctly draws zero frames for one, so
        a general "no frames while visible" test reports a healthy overlay
        as broken every two seconds. The cursor-follow ring is the one
        state that must repaint continuously, which makes a gap there a
        real signal rather than noise.
        """
        try:
            if not (self._ring_on and self.win.isVisible()):
                self._last_frame_report = self._frames
                return
            if self._frames != self._last_frame_report:
                self._last_frame_report = self._frames
                return
            _clog("render: NO FRAMES for 2s while the ring is active "
                  "(frames=%d sg_ready=%s)" % (self._frames, self._sg_ready))
        except Exception:
            pass

    def _warm(self):
        try:
            self.win.setProperty("contentOpacity", 0.0)
            self._anchor_to_pointer_screen()
            self.win.showFullScreen()
            QTimer.singleShot(40, self._warm_hide)
        except Exception:
            pass

    def _warm_hide(self):
        # Don't hide if a real open already raced in ahead of the warm.
        if not self._want_visible:
            try:
                self.win.hide()
            except Exception:
                pass

    # -- stdin ---------------------------------------------------------- #

    def _stream(self):
        s = sys.stdin
        if s is not None:
            return s
        # Windowed frozen exes have sys.stdin = None; the parent still
        # wired a pipe onto fd 0.
        try:
            return os.fdopen(0, "r", encoding="utf-8")
        except Exception:
            return None

    def _reader(self):
        stream = self._stream()
        if stream is None:
            self._stdin_open = False
            return
        try:
            for line in stream:
                line = line.strip()
                if not line:
                    continue
                try:
                    self._q.put(json.loads(line))
                except Exception:
                    continue
        except Exception:
            pass
        self._stdin_open = False

    def _drain(self):
        while True:
            try:
                msg = self._q.get_nowait()
            except queue.Empty:
                return
            try:
                self._on_command(msg)
            except Exception:
                pass

    def _on_foreground_change(self, hook, event, hwnd, idobj, idchild,
                              thread, ts):
        # Fired on our own (GUI/animation) thread whenever the foreground
        # window changes. Normally we re-raise immediately rather than
        # waiting for the next enforcer tick. BUT apps like Excel storm
        # this hook — in-cell editors, autocomplete dropdowns, tooltips
        # flip the foreground many times a second — and each call runs a
        # full z-order walk on the same thread that drives the QML
        # animation, stalling frames precisely while Excel is in use.
        # Debounce so a burst collapses to a single re-assert; the 80ms
        # _top_timer still catches anything skipped here within one tick.
        import time
        now = time.monotonic()
        if now - self._last_fg_t < 0.2:
            return
        self._last_fg_t = now
        self._enforce_top()

    def _enforce_top(self):
        # Re-raise ONLY when the overlay has genuinely dropped out of the
        # topmost band — i.e. it lost WS_EX_TOPMOST, or a *non-topmost*
        # window (Explorer, a normal app) is sitting above it. Real topmost
        # peers above us (on-screen keyboards etc.) are left alone, so this
        # neither churns SetWindowPos nor spams the log against windows that
        # are supposed to be on top.
        if not (self._want_visible and self._hwnd and self.win.isVisible()):
            return
        lost = _lost_topmost(self._hwnd)
        intr = _real_intruder(self._hwnd)
        if not lost and intr is None:
            return
        ok = False
        try:
            if intr is not None:
                # Something actually covers us — a real z-order raise is
                # needed (SetWindowPos churn is justified here).
                ok = win_effects.force_top(self._hwnd)
            if lost:
                # Flag-only loss: hvk's CBT hook vetoes the SetWindowPos
                # flag restore, so `lost` would stay True forever and this
                # enforcer would churn SetWindowPos every tick — which
                # visibly degrades the QML animation over time. Restore the
                # style bit via SetWindowLong (not routed through the CBT
                # SetWindowPos filter); with the bit back, quiet ticks stay
                # quiet.
                win_effects.ensure_topmost_flag(self._hwnd)
        except Exception:
            pass
        import time
        now = time.time()
        sig = ("LOST|" if lost else "") + (intr[1] if intr else "")
        if sig != (self._last_intr or "") or now - self._last_intr_t > 1.0:
            _zlog("reassert lost_topmost=%s covered_by=%s force_top_ok=%s"
                  % (lost, (intr[1:] if intr else None), ok))
            self._last_intr = sig
            self._last_intr_t = now

    def _watchdog(self):
        # Parent died -> its pipe closed -> reader exited -> quit so we
        # don't linger as an orphan. (Topmost is handled by _enforce_top.)
        if not self._stdin_open:
            self.app.quit()

    # -- commands ------------------------------------------------------- #

    def _on_command(self, msg):
        cmd = msg.get("cmd")
        if cmd in ("open", "close", "ring_start", "quit"):
            try:
                _clog("recv cmd=%s mode=%s vis=%s want=%s"
                      % (cmd, msg.get("mode"), self.win.isVisible(),
                         self._want_visible))
            except Exception:
                pass
        if cmd == "open":
            prev = self.win.property("mode")
            self._apply_model(msg)
            if (self._on_screen() and prev in _CLEAR_MODES
                    and self.win.property("mode") in _CLEAR_MODES):
                # Gaze move opened while the jump ripple is still up
                # ("Start Gaze move right after the jump"): the window is
                # already shown, on the right monitor, without acrylic.
                # Re-running the full show (click-through, re-anchor,
                # showFullScreen, effects, topmost) mid-ripple dropped
                # frames; only fade the arrows in.
                self._show_in_place()
            else:
                self._show(msg.get("gradient"))
        elif cmd == "cells":
            self._apply_model(msg)
        elif cmd == "highlight":
            self.win.setProperty("sel", int(msg.get("sel", 0)))
        elif cmd == "arrow":
            self.win.setProperty("arrowDir", str(msg.get("dir", "")))
        elif cmd == "ring_start":
            self._want_visible = True
            if msg.get("accent"):
                self.win.setProperty("accent", str(msg["accent"]))
            self.win.setProperty("mode", "ring")
            if not self._on_screen():
                self._show(msg.get("gradient"))
            else:
                # Already up (arrows -> ring): keep content shown, no re-fade.
                if self._hide_timer is not None:
                    self._hide_timer.stop()
                    self._hide_timer = None
            self._ring_start()
        elif cmd == "ring_stop":
            self._ring_stop()
            self._fade_out()
        elif cmd == "jump":
            self._do_jump(msg)
        elif cmd == "notice":
            self.win.setProperty("noticeCell", int(msg.get("cell", -1)))
            self.win.setProperty("noticeText", str(msg.get("text", "")))
            if msg.get("color"):
                self.win.setProperty("noticeColor", str(msg["color"]))
            self.win.setProperty(
                "noticeTick", int(self.win.property("noticeTick") or 0) + 1)
        elif cmd == "close":
            self._ring_stop()
            self._fade_out()
        elif cmd == "quit":
            self.app.quit()

    def _apply_model(self, msg):
        if "mode" in msg:
            self.win.setProperty("mode", str(msg["mode"]))
        if "rows" in msg:
            self.win.setProperty("rows", int(msg["rows"]))
        if "cols" in msg:
            self.win.setProperty("cols", int(msg["cols"]))
        if "accent" in msg and msg["accent"]:
            self.win.setProperty("accent", str(msg["accent"]))
        if msg.get("cellColor"):
            self.win.setProperty("cellColor", str(msg["cellColor"]))
        if msg.get("hlColor"):
            self.win.setProperty("hlColor", str(msg["hlColor"]))
        for _k in ("arrowColor", "centerColor", "pointerColor"):
            if msg.get(_k):
                self.win.setProperty(_k, str(msg[_k]))
        if "arrowDir" in msg:
            self.win.setProperty("arrowDir", str(msg["arrowDir"]))
        if "cells" in msg:
            self.win.setProperty("cells", msg.get("cells") or [])
        if "sel" in msg:
            self.win.setProperty("sel", int(msg.get("sel", 0)))
        if msg.get("cmd") == "open":
            self.win.setProperty("centerMessage", str(msg.get("message") or ""))

    def _anchor_to_pointer_screen(self, at=None):
        """Put the window on the monitor the pointer is on (or the one
        holding the native point `at`), right before it is shown. Returns
        True if the window moved; records the native origin in
        self._origin and the monitor in self._mon_rect for everything that
        positions content by absolute screen coordinates (the ring
        follower, the jump ripple). Only that one monitor is covered: on a
        multi-monitor desk the others stay untouched.

        History. showFullScreen() fills whichever screen the window is
        currently associated with, and Windows re-enumerates displays
        whenever one sleeps, wakes, changes mode or a mirroring display
        appears. On this machine the one physical TV shows up in three
        shapes that the overlay log has recorded repeatedly:

            HISENSE-TV|HISENSE-TV  2560x1440 at 0,0     (clone, 120 Hz)
            HISENSE-TV (2)         2560x1440 at 0,0     PRIMARY, 59.94 Hz
            HISENSE-TV (1)         2560x1440 at 3840,0  60 Hz

        The window kept being left on whichever entry it had last been
        given, drawing perfectly and invisibly. The first fix pinned it to
        the PRIMARY screen, and the log shows that still re-anchoring over
        and over ("was at 3840,0") -- because "primary" is just as much a
        label Windows reassigns as the rest. It is not evidence of which
        entry the TV is actually displaying.

        The pointer is. The user can see it; they are moving it with their
        face. Whatever monitor it is on is, by construction, a real and
        visible one. So that is the one to draw on.

        The monitor is identified through Win32, not Qt, because Qt's own
        list is exactly the thing that goes stale across a re-enumeration.
        Qt screens report their NATIVE origin (sizes are logical, origins
        are not), so the two are matched by origin. If Qt has no screen at
        the pointer's monitor origin -- its list is behind -- this falls
        back to the primary screen and says so in the log.

        Gaze cells stay correct on any screen: the main process maps gaze
        to cells as FRACTIONS of the grid, so it does not care which
        monitor the grid is on, only that the user is looking at it --
        which they are, since it is where their pointer is.
        """
        try:
            from PySide6.QtGui import QGuiApplication
            mon = _pointer_monitor_rect(at)
            self._mon_rect = mon
            scr = None
            if mon is not None:
                for cand in QGuiApplication.screens():
                    g = cand.geometry()
                    if (g.x(), g.y()) == (mon[0], mon[1]):
                        scr = cand
                        break
            why = "pointer"
            if scr is None:
                scr = QGuiApplication.primaryScreen()
                why = ("primary - Qt knows no screen at the pointer's "
                       "monitor %s" % (mon,))
            if scr is None:
                return False
            g = scr.geometry()
            was = (self.win.x(), self.win.y())      # read BEFORE moving
            moved = False
            if self.win.screen() is not scr:
                self.win.setScreen(scr)
                moved = True
            if was != (g.x(), g.y()):
                self.win.setGeometry(g)
                moved = True
            self._origin = (g.x(), g.y())
            if moved or why != "pointer":
                _clog("render: ANCHORED to %s screen %s at %d,%d "
                      "(was at %d,%d)"
                      % (why, scr.name(), g.x(), g.y(), was[0], was[1]))
            return moved
        except Exception as e:
            _clog("render: anchor failed: %s" % e)
            return False

    def _follow_to_monitor(self, at=None):
        """While the window is up, move it to the monitor the pointer (or
        `at`) is now on, if that is a different one. Cheap when nothing
        changed: a rectangle test against the monitor it was put on."""
        if at is None:
            pt = wintypes.POINT()
            if not _u32.GetCursorPos(ctypes.byref(pt)):
                return
            at = (pt.x, pt.y)
        m = self._mon_rect
        if m is None or (m[0] <= at[0] < m[2] and m[1] <= at[1] < m[3]):
            return                      # unknown monitor, or still on it
        if self._anchor_to_pointer_screen(at) and self.win.isVisible():
            self.win.showFullScreen()
            try:
                win_effects.force_top(int(self.win.winId()))
            except Exception:
                pass

    def _show_in_place(self):
        """Switch an already visible, effect-free window to new content:
        cancel a pending hide and fade the content in, nothing else."""
        self._want_visible = True
        if self._hide_timer is not None:
            self._hide_timer.stop()
            self._hide_timer = None
        self.win.setProperty("contentOpacity", 0.0)
        QTimer.singleShot(0, lambda: self.win.setProperty(
            "contentOpacity", 1.0))

    def _on_screen(self):
        """Shown and not parked (cloaked)."""
        return self.win.isVisible() and not self._parked

    def _park(self):
        """Take the jump / gaze-move window off screen WITHOUT hiding it.

        Hiding and re-showing a full-screen window makes Windows set its
        surface up again, and the first frames after that are uneven
        (measured on D3D12 in duplicate-display mode: 10-15 of 120 frames
        over 25 ms in the first quarter second, against 1-3 for a window
        that stays shown). The ripple and the arrows fade-in move most in
        exactly those frames. So: present one empty frame, then cloak the
        window. Cloaked, DWM leaves it out of composition; uncloaking is
        instant and the surface is ready (see _unpark)."""
        self.win.setProperty("contentOpacity", 0.0)
        # "jump" with no ripple running draws nothing at all.
        self.win.setProperty("mode", "jump")
        self._parked = True

        def cloak():
            if not self._parked or self._want_visible:
                return                  # reopened meanwhile
            if not (self._hwnd and win_effects.set_cloak(self._hwnd, True)):
                _clog("render: cloak failed, hiding instead")
                self._parked = False
                self.win.hide()

        self._after_frames(2, cloak, 100)

    def _unpark(self):
        if not self._parked:
            return False
        self._parked = False
        if self._hwnd:
            win_effects.set_cloak(self._hwnd, False)
            win_effects.force_top(self._hwnd)
        return True

    def _show(self, gradient):
        if self._parked:
            if self.win.property("mode") in _CLEAR_MODES:
                # Gaze move from the parked window: no re-show needed.
                self._follow_to_monitor()
                self._unpark()
                self._show_in_place()
                return
            # A grid tool: hide for real, so the backdrop snapshot and the
            # acrylic are set up on a hidden window as always.
            self._parked = False
            self.win.hide()
            if self._hwnd:
                win_effects.set_cloak(self._hwnd, False)
        self._want_visible = True
        if self._hide_timer is not None:
            self._hide_timer.stop()
            self._hide_timer = None
        # Start hidden (instant) then fade the CONTENT in. Window opacity is
        # NOT used to fade — that needs WS_EX_LAYERED, which conflicts with
        # the acrylic backdrop and blanks the window.
        self.win.setProperty("contentOpacity", 0.0)
        # Make the window click-through + no-activate BEFORE showing so it
        # never steals foreground focus from the app the user is in.
        try:
            win_effects.set_click_through(int(self.win.winId()), True)
            self._fx_done = True
        except Exception:
            pass
        self._anchor_to_pointer_screen()
        self._prepare_backdrop(gradient)
        self.win.showFullScreen()
        try:
            _clog("_show: showFullScreen called, vis=%s" % self.win.isVisible())
        except Exception:
            pass
        # winId is valid once the platform window exists; defer effects to
        # the next loop turn so the window has actually mapped.
        QTimer.singleShot(0, lambda: self._apply_fx(gradient))
        QTimer.singleShot(0, lambda: self.win.setProperty(
            "contentOpacity", 1.0))
        # Did this show actually paint anything? A fade-in from 0 to 1 over
        # 300 ms cannot produce zero frames, so if it does, the window went
        # up over a dead renderer — which is the "nothing appears" report.
        before = self._frames
        QTimer.singleShot(1200, lambda: self._after_show_check(before))

    def _prepare_backdrop(self, gradient):
        """Snapshot the monitor for the grid tools' frosted backdrop (see
        BACKDROP_W). Only while hidden: a visible window would be in the
        picture - a re-open mid-fade keeps the snapshot it already has.
        Without a snapshot, _apply_fx falls back to DWM acrylic."""
        if self.win.property("mode") in ("jump", "arrows", "ring"):
            return
        try:
            grad = int(gradient) if gradient is not None else 0xB0101214
        except Exception:
            grad = 0xB0101214
        self.win.setProperty("backdropTint", _abgr_to_argb(grad))
        if self.win.isVisible():
            return
        img = None
        if self._mon_rect is not None:
            t0 = time.perf_counter()
            img = _grab_backdrop(self._mon_rect)
            _clog("backdrop: %s in %.0f ms" % (
                "%dx%d" % (img.width(), img.height()) if img is not None
                else "FAILED", (time.perf_counter() - t0) * 1000))
        if img is None:
            self.win.setProperty("backdropOn", False)
            return
        self._backdrop.img = img
        self._backdrop_n += 1
        self.win.setProperty("backdropSrc",
                             "image://backdrop/%d" % self._backdrop_n)
        self.win.setProperty("backdropOn", True)

    def _window_state(self):
        """Everything between 'a frame was drawn' and 'the user saw it'.

        The frame counter alone turned out not to answer the question: on
        2026-08-17, through the whole period the overlay was invisible,
        every show still reported 37-77 frames. Frames are counted per
        presented frame whatever their contents, so a fully transparent
        scene, a blanked layered window and a covered window all look
        identical to it. These are the fields that tell those apart.
        """
        bits = []
        try:
            u = ctypes.windll.user32
            hwnd = self._hwnd or int(self.win.winId())
            ex = u.GetWindowLongW(hwnd, win_effects.GWL_EXSTYLE)
            names = []
            for flag, nm in ((win_effects.WS_EX_LAYERED, "LAYERED"),
                             (win_effects.WS_EX_TRANSPARENT, "TRANSPARENT"),
                             (win_effects.WS_EX_NOACTIVATE, "NOACTIVATE"),
                             (win_effects.WS_EX_TOOLWINDOW, "TOOLWINDOW"),
                             (0x00000008, "TOPMOST")):
                if ex & flag:
                    names.append(nm)
            bits.append("exstyle=0x%X[%s]" % (ex & 0xFFFFFFFF,
                                              ",".join(names)))
            # WS_EX_LAYERED without SetLayeredWindowAttributes blanks a Qt
            # translucent surface — the exact failure win_effects warns
            # about — so its alpha is worth having on the record.
            if ex & win_effects.WS_EX_LAYERED:
                key = wintypes.DWORD()
                alpha = ctypes.c_ubyte()
                flags = wintypes.DWORD()
                ok = u.GetLayeredWindowAttributes(
                    hwnd, ctypes.byref(key), ctypes.byref(alpha),
                    ctypes.byref(flags))
                bits.append("layered_alpha=%s(ok=%s)" % (alpha.value, ok))
            r = wintypes.RECT()
            u.GetWindowRect(hwnd, ctypes.byref(r))
            bits.append("rect=%d,%d %dx%d"
                        % (r.left, r.top, r.right - r.left,
                           r.bottom - r.top))
            bits.append("visible=%s iconic=%s"
                        % (bool(u.IsWindowVisible(hwnd)),
                           bool(u.IsIconic(hwnd))))
            # Is anything actually stacked above us? NOT WindowFromPoint:
            # that skips WS_EX_TRANSPARENT windows by design, so on a
            # click-through overlay it answers "someone else" every single
            # time, healthy or not. _zorder_intruder walks the z-order and
            # is what the topmost enforcer already trusts.
            intr = _zorder_intruder(hwnd)
            bits.append("covered_by=%s" % ("none" if intr is None
                                           else "%s/%s" % (intr[1], intr[2])))
        except Exception as e:
            bits.append("win-state failed: %s" % e)
        try:
            # A transparent scene still counts as frames, so the content
            # opacity is the difference between "drew" and "showed".
            #
            # want_visible separates the two ways it reads 0: a tool that
            # was closed inside the check window (normal - almost every
            # arrows/jump row is exactly that) from one that is still
            # meant to be on screen and simply never faded in. Without it
            # the log cannot tell them apart, and the 83 suspicious rows
            # in the 08-17..08-22 history are mostly the harmless kind.
            bits.append("want_visible=%s" % self._want_visible)
            bits.append("contentOpacity=%s" % self.win.property(
                "contentOpacity"))
            bits.append("mode=%s" % self.win.property("mode"))
            bits.append("winOpacity=%s" % self.win.opacity())
        except Exception:
            pass
        try:
            comp = wintypes.BOOL()
            ctypes.windll.dwmapi.DwmIsCompositionEnabled(ctypes.byref(comp))
            bits.append("dwm=%s" % bool(comp.value))
        except Exception:
            pass
        bits.append("fx_ok=%s" % self._last_fx)
        return "  ".join(bits)

    def _after_show_check(self, before):
        try:
            drawn = self._frames - before
            dead = drawn <= 0 and self._want_visible
            tag = "SHOW DREW NOTHING" if dead \
                else "show drew %d frames" % drawn
            # Always dump the window state, not only on the failure branch:
            # without healthy rows to compare against, the failing ones say
            # nothing.
            _clog("render: %s | %s" % (tag, self._window_state()))
        except Exception:
            return
        if dead:
            self._restart_process(
                "the renderer produced no frame for a visible show")

    def _restart_process(self, why):
        """Leave, so the main process starts a fresh overlay.

        Measured on 2026-09-19: an overlay process started while the TV was
        mid re-enumeration (two entries, 59.94 Hz) was still showing its
        window correctly placed, visible and opaque 20 minutes later, after
        the display had settled into a single 120 Hz output - and drew zero
        frames for every show, every time, while Qt reported no device loss
        and no scene-graph error. Nothing inside the process recovers from
        that; a new process, created against the display as it is now,
        draws normally. So the only useful response to a dead renderer is
        to be replaced, immediately, instead of leaving the user with a
        grid that answers their gaze but cannot be seen.
        """
        _clog("render: RESTARTING overlay process - %s" % why)
        try:
            sys.stdout.flush()
            sys.stderr.flush()
        except Exception:
            pass
        # TerminateProcess on ourselves - NOT os._exit, and not a Qt
        # shutdown. os._exit ends in ExitProcess, which first calls every
        # loaded DLL's detach routine; with the D3D device in this state the
        # GPU driver's never returned. Measured 2026-09-19: the overlay
        # logged this line at 15:58:02 and was found still "running" at
        # 16:00:28 - all threads gone, window up, nothing drawn, and because
        # the process had not exited the main app never replaced it. Every
        # gesture in between opened into that corpse. TerminateProcess is
        # done by the kernel and runs no user-mode code in this process.
        try:
            import ctypes
            from ctypes import wintypes
            k = ctypes.WinDLL("kernel32", use_last_error=True)
            k.GetCurrentProcess.restype = wintypes.HANDLE
            k.GetCurrentProcess.argtypes = []
            k.TerminateProcess.restype = wintypes.BOOL
            k.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
            k.TerminateProcess(k.GetCurrentProcess(), RENDER_RESTART_EXIT)
        except Exception:
            pass
        os._exit(RENDER_RESTART_EXIT)     # only if the above failed

    def _watch_screen(self, scr):
        for sig in ("geometryChanged", "logicalDotsPerInchChanged",
                    "physicalDotsPerInchChanged"):
            try:
                getattr(scr, sig).connect(lambda *_a: self._on_topology())
            except Exception:
                pass

    def _on_topology(self):
        """A screen was added / removed or the primary changed.

        Rendering resources are built for the display layout that existed
        when this process started; after a layout change they can keep
        "working" while nothing reaches the screen (see _restart_process).
        Replace the process once the change has settled - but never while
        a tool is on screen: that waits for the next hide.
        """
        self._topology_dirty = True
        self._topology_timer.start(TOPOLOGY_SETTLE_MS)

    def _topology_settled(self):
        if not self._topology_dirty:
            return
        _log_screens(self.app)
        if self._want_visible or self._on_screen():
            # Busy - checked again when the window hides.
            return
        self._restart_process("the display layout changed")

    def _hidden_now(self):
        """The window just hid; act on a layout change that waited for it.
        The jump / gaze-move window is parked (cloaked) instead of hidden,
        unless the display layout changed (then the process is replaced)."""
        if (not self._topology_dirty and not self._want_visible
                and self.win.isVisible() and not self._parked
                and self.win.property("mode") in _CLEAR_MODES):
            self._park()
            return
        try:
            self.win.hide()
        finally:
            if self._topology_dirty and not self._want_visible:
                self._restart_process(
                    "the display layout changed while a tool was open")

    def _do_jump(self, msg):
        # One-shot landing ripple at the snap point. Uses a transparent
        # (un-frosted) window so it doesn't flash the whole screen, and
        # auto-hides when the ripple finishes.
        self._want_visible = True
        # Anchor BEFORE converting: the snap point is in absolute screen
        # pixels and has to be made relative to whichever monitor the
        # window ends up on. That is the monitor holding the snap point
        # (where the pointer is going), also when the window is still up
        # from a previous jump on another monitor.
        try:
            at = (int(float(msg.get("x", 0))), int(float(msg.get("y", 0))))
        except Exception:
            at = None
        if not self.win.isVisible():
            self._anchor_to_pointer_screen(at)
        else:
            self._follow_to_monitor(at)
        try:
            dpr = self.win.screen().devicePixelRatio() or 1.0
        except Exception:
            dpr = 1.0
        ox, oy = self._origin
        self.win.setProperty("mode", "jump")
        if msg.get("accent"):
            self.win.setProperty("accent", str(msg["accent"]))
        # Ring / dot colour for THIS jump: set every time, so a snapped
        # (orange) jump does not leave the next plain one orange.
        col = msg.get("color")
        self.win.setProperty("jumpRingColor", str(col or "#FFFFFF"))
        self.win.setProperty("jumpDotColor", str(col or "#80868B"))
        # Water ripple: a snap cue colours the wave itself (see ripple.frag).
        self.win.setProperty("rippleTintMix", RIPPLE_TINT_MIX if col else 0.0)
        self.win.setProperty("jumpX", (float(msg.get("x", 0)) - ox) / dpr)
        self.win.setProperty("jumpY", (float(msg.get("y", 0)) - oy) / dpr)
        self._prepare_ripple(at, dpr)
        self._ring_stop()
        if self._hide_timer is not None:
            self._hide_timer.stop()
            self._hide_timer = None
        self._jump_gen = getattr(self, "_jump_gen", 0) + 1
        gen = self._jump_gen
        was_visible = self.win.isVisible()
        if not was_visible:
            self.win.showFullScreen()
        if self._parked:
            # Surface ready and effects already set: start the ripple and
            # uncloak, nothing else (see _park).
            self._start_jump(gen)
            self._unpark()
            return
        QTimer.singleShot(0, lambda: self._apply_fx(None))
        if was_visible:
            self._start_jump(gen)
        else:
            # The first frames of a window that was hidden come out
            # unevenly (2, 30, 33 ms ...) while Windows sets its surface
            # up, and the ripple moves most in exactly those frames
            # (OutCubic). Let the empty window present a few frames
            # first, then start the ripple.
            QTimer.singleShot(0, lambda: self._after_frames(
                JUMP_PREROLL_FRAMES, lambda: self._start_jump(gen),
                JUMP_PREROLL_MAX_MS))

    def _prepare_ripple(self, at, dpr):
        """Snapshot the screen around the landing point for the water
        ripple (ripple.frag). The window is cloaked or hidden at this
        point, so it is not in the picture. Falls back to the drawn rings
        (rippleOn false) when there is nothing to grab."""
        on = False
        try:
            if WATER_RIPPLE and at is not None and self._mon_rect is not None:
                ml, mt, mr, mb = self._mon_rect
                size = max(64, round(RIPPLE_SIZE * (mb - mt) / 1440))
                half = size // 2
                l, t = max(ml, at[0] - half), max(mt, at[1] - half)
                r, b = min(mr, at[0] + half), min(mb, at[1] + half)
                if r - l >= 16 and b - t >= 16:
                    t0 = time.perf_counter()
                    img = _grab_backdrop((l, t, r, b), w=r - l)
                    ms = (time.perf_counter() - t0) * 1000
                    if ms > 30:
                        _clog("ripple: grab %dx%d took %.0f ms"
                              % (r - l, b - t, ms))
                    if img is not None:
                        ox, oy = self._origin
                        self._ripple.img = img
                        self._ripple_n += 1
                        w = self.win
                        w.setProperty("rippleSrc",
                                      "image://ripple/%d" % self._ripple_n)
                        w.setProperty("rippleX", (l - ox) / dpr)
                        w.setProperty("rippleY", (t - oy) / dpr)
                        w.setProperty("rippleW", (r - l) / dpr)
                        w.setProperty("rippleH", (b - t) / dpr)
                        w.setProperty("rippleCX", float(at[0] - l))
                        w.setProperty("rippleCY", float(at[1] - t))
                        w.setProperty("rippleTexW", float(r - l))
                        w.setProperty("rippleTexH", float(b - t))
                        w.setProperty("rippleRadius", float(half))
                        w.setProperty("rippleAmp", size * RIPPLE_AMP)
                        on = True
        except Exception as e:
            _clog("ripple: snapshot failed: %s" % e)
        self.win.setProperty("rippleOn", on)

    def _start_jump(self, gen):
        if gen != getattr(self, "_jump_gen", 0) or not self._want_visible:
            return                      # superseded, or closed meanwhile
        self.win.setProperty(
            "jumpTick", int(self.win.property("jumpTick") or 0) + 1)
        if self._hide_timer is not None:
            self._hide_timer.stop()
        t = QTimer()
        t.setSingleShot(True)
        t.timeout.connect(self._jump_done)
        t.start(720)
        self._hide_timer = t

    def _after_frames(self, n, fn, max_ms):
        """Call fn once the window has drawn n more frames (asking for
        them with update()), or after max_ms, whichever comes first."""
        state = {"left": n, "done": False}

        def fire():
            if state["done"]:
                return
            state["done"] = True
            try:
                self.win.afterAnimating.disconnect(tick)
            except Exception:
                pass
            fn()

        def tick():
            state["left"] -= 1
            if state["left"] <= 0:
                QTimer.singleShot(0, fire)
            else:
                self.win.update()

        if n <= 0:
            fire()
            return
        self.win.afterAnimating.connect(tick)
        self.win.update()
        QTimer.singleShot(int(max_ms), fire)

    def _jump_done(self):
        # The ripple is over and the window hides: nothing is on screen
        # any more. Left True, a display change seen meanwhile would keep
        # waiting for a "next hide" (see _topology_settled) that already
        # happened.
        self._want_visible = False
        self._hidden_now()

    def _ring_start(self):
        self._ring_on = True
        self._ring_timer.start(RING_KICK_MS)
        self._poll_ring()               # seed now; afterAnimating takes over

    def _ring_stop(self):
        self._ring_on = False
        self._ring_timer.stop()

    def _poll_ring(self):
        # Called once per presented frame (afterAnimating) AND from the
        # kick timer, so it must be cheap and safe to run twice in a row.
        if not self._ring_on:
            return
        try:
            pt = wintypes.POINT()
            ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
            # The glide crossed onto another monitor: the ring goes with it.
            self._follow_to_monitor((pt.x, pt.y))
            dpr = self.win.devicePixelRatio() or 1.0
            # Unchanged values are dropped by QML, so a still cursor draws
            # no frame at all — that is what keeps this from costing more
            # than the old fixed-rate poll.
            # Relative to the window's own monitor: it is no longer always
            # the one at 0,0.
            ox, oy = self._origin
            self.win.setProperty("ringX", (pt.x - ox) / dpr)
            self.win.setProperty("ringY", (pt.y - oy) / dpr)
        except Exception:
            pass

    def _fade_out(self):
        self._want_visible = False
        if not self._on_screen():
            return
        self.win.setProperty("contentOpacity", 0.0)   # animates 1 -> 0
        # Hide for real once the fade finishes (timer so a re-open mid-fade
        # cancels it).
        t = QTimer()
        t.setSingleShot(True)
        t.timeout.connect(self._hidden_now)
        t.start(320)
        self._hide_timer = t

    def _apply_fx(self, gradient):
        try:
            hwnd = int(self.win.winId())
        except Exception:
            return
        self._hwnd = hwnd
        # Gaze move (arrows / ring) and jump want a fully transparent
        # (un-frosted) window — no background blur, just the arrows / ripple
        # over the desktop. The grid tools (launcher / clipboard / task) get
        # the acrylic tint, re-applied on EVERY open so the per-tool
        # transparency slider takes effect.
        # SetWindowCompositionAttribute is undocumented and CAN fail; its
        # result was being thrown away, so a window that came up invisible
        # gave no clue whether the backdrop had been applied at all.
        if self.win.property("mode") in ("jump", "arrows", "ring"):
            win_effects.disable_acrylic(hwnd)
            self._last_fx = "acrylic-off"
        elif self.win.property("backdropOn"):
            win_effects.disable_acrylic(hwnd)   # QML draws the frost
            self._last_fx = "backdrop"
        else:
            try:
                grad = int(gradient) if gradient is not None else 0xB0101214
            except Exception:
                grad = 0xB0101214
            ok = win_effects.enable_acrylic(hwnd, grad)
            self._last_fx = "acrylic=%s grad=0x%X" % (ok, grad)
            if not ok:
                _clog("render: enable_acrylic FAILED (grad=0x%X)" % grad)
        if not self._fx_done:
            win_effects.set_click_through(hwnd, True)
            self._fx_done = True
        win_effects.force_top(hwnd)

    def run(self):
        self.app.exec()


class _ADAPTER_DESC1(ctypes.Structure):
    _fields_ = [("Description", ctypes.c_wchar * 128),
                ("VendorId", ctypes.c_uint), ("DeviceId", ctypes.c_uint),
                ("SubSysId", ctypes.c_uint), ("Revision", ctypes.c_uint),
                ("DedicatedVideoMemory", ctypes.c_size_t),
                ("DedicatedSystemMemory", ctypes.c_size_t),
                ("SharedSystemMemory", ctypes.c_size_t),
                ("LuidLow", wintypes.DWORD), ("LuidHigh", wintypes.LONG),
                ("Flags", ctypes.c_uint)]


def _com_call(obj, index, restype, *args):
    """Call vtable slot `index` of the COM object pointer `obj`. Pass
    out-parameters as ctypes objects: they go by address."""
    vtbl = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))
    conv = [a if isinstance(a, ctypes.c_uint)
            else ctypes.c_void_p(ctypes.addressof(a)) for a in args]
    fn = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p,
                            *[type(a) for a in conv])(vtbl[0][index])
    return fn(obj, *conv)


def _pick_gpu():
    """Render on the most capable GPU, not on DXGI adapter 0.

    Qt's D3D11 backend takes adapter 0, which is whatever Windows lists
    first. On a desktop with a weak integrated GPU driving one monitor
    (here a Radeon 610M, beside an RTX 5070) that is the integrated one,
    and the frosted, alpha-blended 4K overlay drops to ~42 fps on it
    (60 on the RTX, measured with the real window). The adapter with the
    most dedicated video memory is the one to draw with; Windows copies
    the frames across to a monitor driven by the other GPU, which costs
    far less than the drawing.

    Sets QT_D3D_ADAPTER_INDEX (same order as Qt enumerates: DXGI
    EnumAdapters1). Left alone when already set, so it can be forced.
    GAZEFACE_OVERLAY_GPU (from the app setting "overlay_gpu", passed by
    the main process) overrides the pick: an adapter index, or part of
    an adapter's name ("610M", "RTX")."""
    if os.environ.get("QT_D3D_ADAPTER_INDEX"):
        _clog("gpu: QT_D3D_ADAPTER_INDEX=%s set from outside"
              % os.environ["QT_D3D_ADAPTER_INDEX"])
        return
    try:
        dxgi = ctypes.WinDLL("dxgi")
        iid = (ctypes.c_ubyte * 16)(*bytes.fromhex(
            "78ae0a776ff2ba4da829253c83d1b387"))    # IID_IDXGIFactory1
        factory = ctypes.c_void_p()
        if dxgi.CreateDXGIFactory1(ctypes.byref(iid),
                                   ctypes.byref(factory)) != 0:
            return
        found = []
        try:
            i = 0
            while i < 16:
                ad = ctypes.c_void_p()
                # IDXGIFactory1::EnumAdapters1 (slot 12)
                if _com_call(factory, 12, ctypes.c_long, ctypes.c_uint(i),
                             ad) != 0:
                    break
                try:
                    d = _ADAPTER_DESC1()
                    # IDXGIAdapter1::GetDesc1 (slot 10)
                    if _com_call(ad, 10, ctypes.c_long, d) == 0:
                        found.append((i, d.Description, d.Flags,
                                      int(d.DedicatedVideoMemory)))
                finally:
                    _com_call(ad, 2, ctypes.c_ulong)          # Release
                i += 1
        finally:
            _com_call(factory, 2, ctypes.c_ulong)             # Release
        hw = [a for a in found if not (a[2] & 2)]  # DXGI_ADAPTER_FLAG_SOFTWARE
        want = os.environ.get("GAZEFACE_OVERLAY_GPU", "").strip()
        best = None
        if want:
            if want.isdigit():
                best = next((a for a in found if a[0] == int(want)), None)
            else:
                best = next((a for a in hw
                             if want.lower() in a[1].lower()), None)
            if best is None:
                _clog("gpu: overlay_gpu=%r matches no adapter, picking"
                      % want)
        forced = best is not None
        if best is None:
            if len(hw) < 2:
                return
            best = max(hw, key=lambda a: a[3])
        _clog("gpu: adapters %s -> using %d %s%s" % (
            ["%d:%s(%dMB)" % (a[0], a[1], a[3] >> 20) for a in found],
            best[0], best[1], " (overlay_gpu)" if forced else ""))
        if best[0] != 0:
            os.environ["QT_D3D_ADAPTER_INDEX"] = str(best[0])
    except Exception as e:
        _clog("gpu: adapter pick failed: %s" % e)


# Set while an automatically chosen D3D12 overlay has not drawn yet; holds
# how many starts in a row got no further. See _pick_rhi.
_RHI_PENDING = os.path.join(os.environ.get("TEMP", "."),
                            "GazeFace_overlay_d3d12_pending")
_RHI_MAX_FAILS = 2
_RHI_CHOICES = ("d3d12", "d3d11", "vulkan", "opengl")


def _d3d12_supported():
    """True if the default adapter can make a D3D12 device (feature level
    11_0). With no output pointer D3D12CreateDevice only tests support and
    returns S_FALSE, so nothing is created."""
    try:
        d3d12 = ctypes.WinDLL("d3d12")
        iid = (ctypes.c_ubyte * 16)(*bytes.fromhex(
            "f1199818b61d574bbe541821339b85f7"))    # IID_ID3D12Device
        hr = d3d12.D3D12CreateDevice(None, ctypes.c_uint(0xB000),
                                     ctypes.byref(iid), None)
        return hr in (0, 1)
    except Exception:
        return False


def _read_rhi_fails():
    try:
        with open(_RHI_PENDING, encoding="ascii") as f:
            return int(f.read().strip() or 0)
    except Exception:
        return 0


def _write_rhi_fails(n):
    try:
        with open(_RHI_PENDING, "w", encoding="ascii") as f:
            f.write(str(n))
    except Exception:
        pass


def _rhi_drew():
    """The scene graph came up: an automatic D3D12 pick works here."""
    if os.environ.get("_GAZEFACE_RHI_AUTO") and os.path.exists(_RHI_PENDING):
        try:
            os.remove(_RHI_PENDING)
        except Exception:
            pass


def _rhi_failed():
    """Scene graph error under an automatic D3D12 pick: use D3D11 from the
    next start on."""
    if os.environ.get("_GAZEFACE_RHI_AUTO"):
        _write_rhi_fails(_RHI_MAX_FAILS)


def _pick_rhi():
    """Draw with Direct3D 12 where it works, not Qt's default Direct3D 11.

    With two monitors in duplicate (clone) mode, the full-screen alpha
    overlay misses vsync on D3D11: 10-20 % of frames take two refreshes
    (33 ms), so the jump ripple, the gaze-move arrows and the glide ring
    stutter. A small window or a single display is smooth, and so is the
    same full-screen window on D3D12 (measured: D3D11 over-25 ms frames
    21-31 of ~140, D3D12 2; transparency unchanged). Vulkan was as bad as
    D3D11, OpenGL did not start.

    GAZEFACE_OVERLAY_RHI (app setting "overlay_backend") forces a backend.
    An automatic D3D12 pick that never gets to draw (driver trouble) falls
    back to D3D11 after _RHI_MAX_FAILS starts in a row; deleting
    _RHI_PENDING retries D3D12."""
    if os.environ.get("QSG_RHI_BACKEND"):
        _clog("rhi: QSG_RHI_BACKEND=%s set from outside"
              % os.environ["QSG_RHI_BACKEND"])
        return
    want = os.environ.get("GAZEFACE_OVERLAY_RHI", "").strip().lower()
    if want in _RHI_CHOICES:
        os.environ["QSG_RHI_BACKEND"] = want
        _clog("rhi: %s (overlay_backend)" % want)
        return
    fails = _read_rhi_fails()
    if fails >= _RHI_MAX_FAILS:
        _clog("rhi: d3d11 (d3d12 failed %d times; delete %s to retry)"
              % (fails, _RHI_PENDING))
        return
    if not _d3d12_supported():
        _clog("rhi: d3d11 (no d3d12 device)")
        return
    _write_rhi_fails(fails + 1)
    os.environ["QSG_RHI_BACKEND"] = "d3d12"
    os.environ["_GAZEFACE_RHI_AUTO"] = "1"
    _clog("rhi: d3d12 (auto, attempt %d)" % (fails + 1))


def _trim_log(path, limit=8 << 20):
    """Keep a diagnostic log from growing without end: past `limit` bytes
    it moves to <name>.old (replacing the previous one)."""
    try:
        if os.path.getsize(path) > limit:
            os.replace(path, path + ".old")
    except Exception:
        pass


def main():
    _trim_log(_OVL_CMD_LOG)
    _pick_gpu()
    _pick_rhi()
    try:
        Overlay().run()
    except SystemExit:
        raise
    except Exception:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
