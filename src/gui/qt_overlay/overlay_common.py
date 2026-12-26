# What both versions of the overlay process share (light_overlay.py and
# the Qt Quick one, overlay_main.py): the logs, the monitor under the
# pointer, the snapshot behind the grids, and where the commands come from.
# Must not import QtQuick: the light overlay runs without it.
import ctypes
import os
import sys
import time
from ctypes import wintypes

_OVL_LOG = os.path.join(os.environ.get("TEMP", "."), "GazeFace_overlay_z.log")
_OVL_CMD_LOG = os.path.join(os.environ.get("TEMP", "."),
                            "GazeFace_overlay_cmd.log")


def _append(path, msg):
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write("%.3f %s\n" % (time.time(), msg))
    except Exception:
        pass


def _zlog(msg):
    _append(_OVL_LOG, msg)


def _clog(msg):
    """Log overlay command/show activity to a file so we can tell, per
    launcher launch, whether the overlay actually received 'open' and
    showed — diagnosing 'the launcher didn't appear'."""
    _append(_OVL_CMD_LOG, msg)


def _trim_log(path, limit=8 << 20):
    """Keep a diagnostic log from growing without end: past `limit` bytes
    it moves to <name>.old (replacing the previous one)."""
    try:
        if os.path.getsize(path) > limit:
            os.replace(path, path + ".old")
    except Exception:
        pass


# --- where the commands come from ------------------------------------- #

PIPE_ARG = "--overlay-pipe="


def pipe_name(argv=None):
    for a in (sys.argv if argv is None else argv):
        if str(a).startswith(PIPE_ARG):
            return str(a)[len(PIPE_ARG):]
    return ""


def command_stream():
    """The JSON lines sent by the main app: from the named pipe given on
    the command line (an overlay started through the shell has no stdin
    from its parent, see overlay_process.py), else from stdin. None if
    there is no such thing."""
    name = pipe_name()
    if name:
        from src.gui.qt_overlay.overlay_process import open_command_pipe
        return open_command_pipe(name)
    s = sys.stdin
    if s is not None:
        return s
    # Windowed frozen exes have sys.stdin = None; the parent still
    # wired a pipe onto fd 0.
    try:
        return os.fdopen(0, "r", encoding="utf-8")
    except Exception:
        return None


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
