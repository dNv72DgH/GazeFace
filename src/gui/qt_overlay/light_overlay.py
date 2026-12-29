# The gaze overlay process: launcher / clipboard / task grids, gaze-move
# arrows and ring, jump ripple.
#
# Pictures are painted once, with the CPU (light_draw.py), into windows that
# nobody sees. What is on the screen is put together from them by Windows
# itself, which also does every movement: growing, fading, running outwards
# (compositor.py). So nothing here has to keep up with the screen, however
# busy the PC is. Only the ring at the pointer is told its place for every
# frame.
#
# Two ways were tried before. The Qt Quick version (overlay_main.py) draws
# everything with the GPU into one full-screen window, for every frame of a
# 60 px ring too: the frame rate hung on what other programs did with the
# GPU, and a weak GPU could not keep up. Painting every frame with the CPU
# (up to dist336) was smooth until other programs took up the processors and
# the memory bus.
#
# Commands: the JSON lines described in overlay_main.py, from stdin or a
# named pipe. When started with the UIAccess flag (overlay_process.py) the
# windows lie in the layer above ordinary topmost windows, on-screen
# keyboards included; otherwise everything works the same one layer lower.
import copy
import ctypes
import functools
import gc
import json
import math
import os
import sys
import threading
import time
import traceback
from collections import OrderedDict, deque
from ctypes import wintypes

from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QGuiApplication, QImage, QPainter

from src import priority
from src.gui import wheel_indicator as badge
from src.gui.qt_overlay import light_draw as draw
from src.gui.qt_overlay import win_effects
from src.gui.qt_overlay.compositor import Compositor, Motion
from src.gui.qt_overlay.overlay_common import (
    _OVL_CMD_LOG, _OVL_LOG, _abgr_to_argb, _clog, _grab_backdrop,
    _pointer_monitor_rect, _trim_log, _zlog, command_stream)

# Exit codes: it was drawing and cannot any more (OverlayClient starts a
# new process and puts back what was shown), or it could not even start
# (OverlayClient uses the Qt Quick version from then on).
LOST = 75
CANNOT_START = 76

CLASS_NAME = "GazeFaceOverlay"
FADE_MS = 300
RING_HOLD_S = 0.32              # the ring stays this long after the glide
JUMP_MS = 620
TOP_CHECK_S = 0.08
MONITOR_CHECK_S = 0.5
# The picture of the screen for the grid's backdrop takes 60 to 80 ms, but
# up to 500 on a busy PC. Then the last one serves again.
PHOTO_WAIT_S = 0.12
TIDY_S = 5.0                    # unused windows are put away after this
STUCK_S = 5.0                   # a command waits this long: we hang
PROOF_S = 3.0                   # see Overlay.prove
# A picture and the change that shows it go to Windows by two ways, and the
# picture may be the later one: up to 33 ms, seen now and then while the PC
# was busy (2026-12-26). For so long there was the icon of another tile. So
# nothing that is on the screen is painted over, and what is new is shown
# only this long after it was handed over.
ARRIVES_S = 0.05
OCCLUDED = 0xC01E0006           # STATUS_GRAPHICS_PRESENT_OCCLUDED

HWND_TOP = 0
HWND_BOTTOM = 1
SWP_SHOW = 0x0040
SWP_HIDE = 0x0080
SWP_ASYNC = 0x4000
SWP_STAY = 0x0001 | 0x0002 | 0x0010     # no size, no move, no activation
# Showing or hiding a window takes 3 ms here, half of it messages and
# repainting that a finished picture does not need.
SWP_QUICK = 0x0008 | 0x0400 | 0x2000    # no redraw, no changing-message
GW_HWNDNEXT = 2
# Programs whose topmost windows may stay in front of ours. ClickAssist
# comes to the front again and again by itself: fighting it made its
# windows and the sub-monitor flicker over the launcher.
GUESTS = ("clickassist.exe",)
GWL_EXSTYLE = -20
WS_EX_NOREDIRECTIONBITMAP = 0x00200000
LWA_ALPHA = 2
PW_RENDERFULLCONTENT = 2


class _ULWINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("hdcDst", ctypes.c_void_p),
                ("pptDst", ctypes.POINTER(badge._POINT)),
                ("psize", ctypes.POINTER(badge._SIZE)),
                ("hdcSrc", ctypes.c_void_p),
                ("pptSrc", ctypes.POINTER(badge._POINT)),
                ("crKey", wintypes.DWORD),
                ("pblend", ctypes.POINTER(badge._BLEND)),
                ("dwFlags", wintypes.DWORD),
                ("prcDirty", ctypes.POINTER(wintypes.RECT))]


_api_cache = None


def _api():
    """user32 and gdi32 of the badge, with what is used only here."""
    global _api_cache
    if _api_cache is None:
        u, g = badge._api()
        h, vp = wintypes.HWND, ctypes.c_void_p
        u.UpdateLayeredWindowIndirect.argtypes = [vp, ctypes.POINTER(
            _ULWINFO)]
        u.UpdateLayeredWindowIndirect.restype = ctypes.c_int
        u.SetLayeredWindowAttributes.argtypes = [
            vp, wintypes.DWORD, ctypes.c_ubyte, wintypes.DWORD]
        u.DestroyWindow.argtypes = [vp]
        u.IsWindow.argtypes = [vp]
        u.IsWindowVisible.argtypes = [vp]
        u.GetTopWindow.argtypes = [vp]
        u.GetTopWindow.restype = vp
        u.GetWindow.argtypes = [vp, ctypes.c_uint]
        u.GetWindow.restype = vp
        u.GetWindowLongW.argtypes = [vp, ctypes.c_int]
        u.GetWindowThreadProcessId.argtypes = [
            vp, ctypes.POINTER(wintypes.DWORD)]
        u.GetClassNameW.argtypes = [h, wintypes.LPWSTR, ctypes.c_int]
        u.GetSystemMetrics.argtypes = [ctypes.c_int]
        u.PrintWindow.argtypes = [vp, vp, ctypes.c_uint]
        u.MsgWaitForMultipleObjectsEx.argtypes = [
            wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE), wintypes.DWORD,
            wintypes.DWORD, wintypes.DWORD]
        _api_cache = u, g
    return _api_cache


def _physical_px():
    """Physical px for what this thread does, whatever the exe's manifest
    says."""
    try:
        f = ctypes.WinDLL("user32").SetThreadDpiAwarenessContext
        f.argtypes, f.restype = [ctypes.c_void_p], ctypes.c_void_p
        f(ctypes.c_void_p(-4))          # per monitor, version 2
    except Exception:
        pass


@functools.lru_cache(None)
def _register_class():
    u, _g = _api()
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.GetModuleHandleW.restype = ctypes.c_void_p
    k.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    wc = badge._WNDCLASSEXW()
    wc.cbSize = ctypes.sizeof(badge._WNDCLASSEXW)
    # No handling of our own needed, so no Python callback either.
    wc.lpfnWndProc = ctypes.cast(u.DefWindowProcW, ctypes.c_void_p).value
    wc.hInstance = k.GetModuleHandleW(None)
    wc.lpszClassName = CLASS_NAME
    if (not u.RegisterClassExW(ctypes.byref(wc))
            and ctypes.get_last_error() != 1410):       # already there
        raise ctypes.WinError(ctypes.get_last_error())
    return wc.hInstance


class CannotDraw(Exception):
    pass


class NotSeen(CannotDraw):
    """Windows takes our pictures but does not show them."""


# --- monitors ---------------------------------------------------------- #

def monitor(at=None):
    """(left, top, right, bottom, scale) in physical px of the monitor
    under the pointer, or under the point `at`."""
    u, _g = _api()
    r = _pointer_monitor_rect(at)
    if r is None:
        r = (0, 0, u.GetSystemMetrics(0), u.GetSystemMetrics(1))
    dpi = 0
    try:
        x, y = ctypes.c_uint(), ctypes.c_uint()
        mid = badge._POINT((r[0] + r[2]) // 2, (r[1] + r[3]) // 2)
        hmon = u.MonitorFromPoint(mid, badge.MONITOR_DEFAULTTONEAREST)
        shcore = ctypes.WinDLL("shcore")
        shcore.GetDpiForMonitor.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_uint),
            ctypes.POINTER(ctypes.c_uint)]
        if shcore.GetDpiForMonitor(hmon, 0, ctypes.byref(x),
                                   ctypes.byref(y)) == 0:
            dpi = x.value
    except Exception:
        pass
    return r + ((dpi or 96) / 96.0,)


# --- pictures and windows ---------------------------------------------- #

class Canvas:
    """A picture Windows can read without another copy: `image` paints
    into the bitmap selected in `dc`."""

    def __init__(self, w, h):
        _u, g = _api()
        self.w, self.h = w, h
        self.image = None
        self.dib = None
        self.dc = g.CreateCompatibleDC(None)
        bi = badge._BITMAPINFOHEADER()
        bi.biSize = ctypes.sizeof(bi)
        bi.biWidth, bi.biHeight = w, -h         # top-down
        bi.biPlanes, bi.biBitCount = 1, 32
        bits = ctypes.c_void_p()
        self.dib = g.CreateDIBSection(self.dc, ctypes.byref(bi), 0,
                                      ctypes.byref(bits), None, 0)
        if not self.dc or not self.dib or not bits.value:
            self.close()
            raise CannotDraw("no %dx%d bitmap" % (w, h))
        self._old = g.SelectObject(self.dc, self.dib)
        self._buf = (ctypes.c_ubyte * (w * h * 4)).from_address(bits.value)
        self.image = QImage(self._buf, w, h, w * 4, draw.PM)

    def painter(self, box):
        """For painting in the QRect `box`, emptied; its corner is 0, 0."""
        p = draw.painter(self.image)
        p.setClipRect(box)
        p.setCompositionMode(QPainter.CompositionMode_Source)
        p.fillRect(box, Qt.transparent)
        p.setCompositionMode(QPainter.CompositionMode_SourceOver)
        p.translate(box.topLeft())
        return p

    def close(self):
        _u, g = _api()
        self.image = None               # before its memory goes
        if self.dib:
            if getattr(self, "_old", None):
                g.SelectObject(self.dc, self._old)
            g.DeleteObject(self.dib)
        if self.dc:
            g.DeleteDC(self.dc)
        self.dib = self.dc = None

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass


def _window(style, x=0, y=0):
    """A borderless window that never becomes active and that clicks fall
    through."""
    u, _g = _api()
    hwnd = u.CreateWindowExW(
        badge.WS_EX_LAYERED | badge.WS_EX_TRANSPARENT
        | badge.WS_EX_TOOLWINDOW | badge.WS_EX_NOACTIVATE | style,
        CLASS_NAME, "", badge.WS_POPUP, x, y, 1, 1, None, None,
        _register_class(), None)
    if not hwnd:
        raise CannotDraw("no window: WinError %d" % ctypes.get_last_error())
    return hwnd


class Picture:
    """A picture for the compositor: the contents of a window that nobody
    sees.

    Windows keeps it, and so does the graphics card: it goes over once and
    after that only what changes in it. Making such a window takes 10 ms
    and more (other programs' hooks have a look at each new one), so there
    are few of them, made at the start and used again and again."""

    AWAY = -32000
    last = 0.0                          # when one was handed over last

    def __init__(self, comp):
        self.hwnd = _window(0, self.AWAY, self.AWAY)
        # Cloaked, not hidden: a hidden window has no picture.
        if not win_effects.set_cloak(self.hwnd, True):
            raise CannotDraw("cannot cloak a window")
        self.content = comp.content(self.hwnd)
        self.size = None                # of what is in it

    def give(self, canvas, w, h, dirty=None):
        """The top-left w x h px of `canvas`, of which only the QRect
        `dirty` changed, if given."""
        info = _ULWINFO()
        info.cbSize = ctypes.sizeof(info)
        info.dwFlags = badge.ULW_ALPHA
        at, size = badge._POINT(self.AWAY, self.AWAY), badge._SIZE(w, h)
        src = badge._POINT(0, 0)
        blend = badge._BLEND(badge.AC_SRC_OVER, 0, 255, badge.AC_SRC_ALPHA)
        info.pptDst, info.psize = ctypes.pointer(at), ctypes.pointer(size)
        info.hdcSrc, info.pptSrc = canvas.dc, ctypes.pointer(src)
        info.pblend = ctypes.pointer(blend)
        if dirty is not None and self.size == (w, h):
            part = wintypes.RECT(dirty.x(), dirty.y(),
                                 min(w, dirty.x() + dirty.width()),
                                 min(h, dirty.y() + dirty.height()))
            info.prcDirty = ctypes.pointer(part)
        self._update(info)
        if self.size is None:
            u, _g = _api()
            u.SetWindowPos(self.hwnd, HWND_BOTTOM, 0, 0, 0, 0,
                           SWP_STAY | SWP_QUICK | SWP_SHOW)
        self.size = w, h
        Picture.last = time.perf_counter()

    def _update(self, info):
        u, _g = _api()
        for again in (False, True):
            if again:
                time.sleep(0.02)
            if u.UpdateLayeredWindowIndirect(self.hwnd, ctypes.byref(info)):
                return
            err = ctypes.get_last_error()
        raise CannotDraw("window update: WinError %d%s" % (
            err, "" if u.IsWindow(self.hwnd) else ", the window is gone"))

    def close(self):
        u, _g = _api()
        self.content = None
        u.DestroyWindow(self.hwnd)


def _let_arrive(since):
    """Wait until pictures handed over at that time can be shown."""
    left = since + ARRIVES_S - time.perf_counter()
    if left > 0.0:
        time.sleep(left)


class Rows:
    """Places boxes side by side in rows, `w` px wide."""

    GAP = 2                 # clear px between them: they get enlarged

    def __init__(self, w, limit=1 << 30):
        self.w, self.h, self.limit = w, 0, limit
        self._x = self._y = 0

    def place(self, w, h):
        """QRect, or None if there is no room left."""
        if self._x and self._x + w > self.w:
            self._x, self._y = 0, self.h
        if self._x + w > self.w or self._y + h > self.limit:
            return None
        at = QRect(self._x, self._y, w, h)
        self._x += w + self.GAP
        self.h = max(self.h, self._y + h + self.GAP)
        return at


class Sheet(Picture):
    """Many small pictures in one, found by their keys."""

    def __init__(self, comp):
        super().__init__(comp)
        self.canvas = None
        self.where = {}                 # key -> QRect

    def start_for(self, sizes, w=0):
        """Empty, large enough for boxes of these sizes [(w, h)]."""
        w = max([w] + [s[0] for s in sizes])
        rows = Rows(w)
        for s in sizes:
            rows.place(*s)
        self.canvas = None              # free the old one first
        self.canvas = Canvas(w, rows.h)
        self.where = {}
        self._rows = Rows(w, rows.h)

    def have(self, wanted):
        """See that these pictures [(key, w, h, paint)] are in it."""
        new, whole = QRect(), QRect(0, 0, self.canvas.w, self.canvas.h)
        for key, w, h, paint in wanted:
            if key in self.where:
                continue
            at = self._rows.place(w, h)
            if at is None:
                raise CannotDraw("%d pictures do not fit" % len(wanted))
            room = at.adjusted(0, 0, Rows.GAP, Rows.GAP).intersected(whole)
            p = self.canvas.painter(room)
            paint(p)
            p.end()
            self.where[key] = at
            new = new.united(room)
        if not new.isEmpty():
            self.give(self.canvas, whole.width(), whole.height(), new)

    def seal(self):
        """Nothing will be added any more: our own copy can go."""
        self.canvas = None


class TileSheet(Picture):
    """The icons and titles of a grid, as they are at rest and as large as
    on the selected tile. The keys are (tile's uid, scale, number of the
    part).

    While it is on the screen it only gets more pictures, in places where
    there was nothing yet."""

    EDGE = 2                # clear px around the large ones: they get scaled

    def __init__(self, ov):
        super().__init__(ov.comp)
        self.ov = ov
        self.w = self.h = 0
        self.where = {}                 # key -> QRect
        self.since = {}                 # key -> when it was handed over
        self._places = {}               # key -> QRect kept for it
        self._rows = Rows(0, 0)

    def start(self, w, tiles):
        """Empty, w px wide, with places for these tiles and a few more."""
        rows = Rows(w)
        self._find(rows, tiles, {})
        if w != self.w:
            self.w, self.h = w, 0
        # (The second: enough for an ordinary grid, so that the window
        # hardly ever changes its size.)
        self.h = max(self.h, math.ceil(rows.h * 1.2), math.ceil(w * 0.34))
        self.where, self.since, self._places = {}, {}, {}
        self._rows = Rows(w, self.h)
        self.keep(tiles)

    def count(self, tiles):
        return sum((t.uid, 1.0, 0) in self.where for t in tiles)

    def keep(self, tiles):
        """Keep places for the pictures of these tiles that have none yet.
        False if there is not enough room; then nothing is kept."""
        rows = copy.copy(self._rows)
        got = self._find(rows, tiles, self._places)
        if got is None:
            return False
        self._rows = rows
        self._places.update(got)
        return True

    def _find(self, rows, tiles, have):
        """{key: QRect} for what is not in `have`; None if it does not
        fit."""
        k, more = draw.SEL_SCALE, 2 * self.EDGE + 4
        rest, large = [], []
        for t in tiles:
            for j, b in enumerate(t.boxes(1.0)):
                rest.append(((t.uid, 1.0, j), b.width(), b.height()))
                # They are painted later; this is a little more than it
                # takes.
                large.append(((t.uid, k, j), math.ceil(b.width() * k) + more,
                              math.ceil(b.height() * k) + more))
        got = {}
        for boxes in (rest, large):     # those needed first side by side
            for key, w, h in sorted(boxes, key=lambda x: -x[2]):
                if key not in have:
                    got[key] = rows.place(w, h)
                    if got[key] is None:
                        return None
        return got

    def rest(self, tiles):
        """See that the pictures of these tiles at rest are in it."""
        todo = []
        for t in tiles:
            if any((t.uid, 1.0, j) not in self.where
                   for j in range(len(t.boxes(1.0)))):
                todo += [((t.uid, 1.0, j), x[0])
                         for j, x in enumerate(t.parts(1.0))]
        self._paint(todo, 0)
        for t in tiles:
            t.forget(1.0)

    def enlarge(self, t):
        """The same for the large ones of a tile. True if that took some
        work."""
        k = draw.SEL_SCALE
        if all((t.uid, k, j) in self.where
               for j in range(len(t.boxes(1.0)))):
            return False
        for j, x in enumerate(t.parts(k)):      # far apart from each other
            self._paint([((t.uid, k, j), x[0])], self.EDGE)
        t.forget(k)
        return True

    def _paint(self, todo, edge):
        """Paint pictures [(key, QImage)] in the places kept for them, with
        `edge` clear px around, and hand them over."""
        todo = [(key, img, self._places.get(key)) for key, img in todo]
        todo = [(key, img, QRect(at.x(), at.y(), img.width() + 2 * edge,
                                 img.height() + 2 * edge))
                for key, img, at in todo
                if at is not None and img.width() + 2 * edge <= at.width()
                and img.height() + 2 * edge <= at.height()]
        if not todo:
            return
        # What else is in the canvas does not matter: only the parts that
        # are new get read.
        c, g = self.ov.scratch(self.w, self.h), Rows.GAP
        rooms, whole = [], QRect(0, 0, self.w, self.h)
        for _key, img, at in todo:
            room = at.adjusted(-g, -g, g, g).intersected(whole)
            p = c.painter(room)
            p.drawImage(at.x() - room.x() + edge, at.y() - room.y() + edge,
                        img)
            p.end()
            rooms.append(room)
        for part in self._apart(rooms):
            self.give(c, self.w, self.h, part)
        for key, _img, at in todo:
            self.where[key], self.since[key] = at, Picture.last

    def _apart(self, rooms):
        """The QRects to hand over for these: as few as can be without
        touching a picture that is there already. (One around them all, up
        to dist342, went over the older ones between them with whatever was
        in the canvas: icons and titles in shreds, for as long as the sheet
        was in use. 2026-12-27.)"""
        def one(some):
            box = QRect()
            for r in some:
                box = box.united(r)
            return box
        old = list(self.where.values())

        def free(box):
            return not any(box.intersects(o) for o in old)
        if free(one(rooms)):
            return [one(rooms)]
        rows = {}
        for r in rooms:
            rows.setdefault(r.bottom(), []).append(r)
        out = []
        for row in rows.values():
            out += [one(row)] if free(one(row)) else row
        return out


class Stage:
    """A topmost window over a whole monitor. It shows what the compositor
    makes of the visuals in `root`; where there is none, it costs nothing.

    hide() only makes it fully transparent, which is off the screen at
    once and takes a tenth of the time; tidy() puts the window away."""

    def __init__(self, comp):
        self.comp = comp
        self.hwnd = _window(badge.WS_EX_TOPMOST | WS_EX_NOREDIRECTIONBITMAP)
        u, _g = _api()
        u.SetLayeredWindowAttributes(self.hwnd, 0, 255, LWA_ALPHA)
        self._target = comp.target(self.hwnd)
        self.root = self._target.root
        self.opacity = comp.opacity(0.0)
        self.root.faded(self.opacity)
        self.rect = (0, 0, 0, 0)        # x, y, w, h on screen
        self.areas = []                 # the boxes where there is something
        self.visible = False            # to the user
        self.mapped = False             # to Windows

    def cover(self, mon, areas=None):
        """Lie over that monitor, with something only in the boxes `areas`
        (x, y, w, h) on screen, if given."""
        l, t, r, b = mon[:4]
        if self.rect != (l, t, r - l, b - t):
            self.rect = (l, t, r - l, b - t)
            u, _g = _api()
            u.SetWindowPos(self.hwnd, None, *self.rect,
                           badge.SWP_NOACTIVATE | badge.SWP_NOZORDER
                           | SWP_QUICK)
        self.areas = areas or [self.rect]

    # SetWindowPos, not ShowWindow: the first ShowWindow of a process may
    # be replaced by what its starter asked for, which would activate it.
    def place(self, after=HWND_TOP, flags=0):
        """Directly behind the window `after`, or in front of all."""
        u, _g = _api()
        for h in (after, HWND_TOP):     # (it may be gone by now)
            if u.SetWindowPos(self.hwnd, h, 0, 0, 0, 0,
                              SWP_STAY | SWP_QUICK | flags):
                break

    def show(self, after=HWND_TOP):
        """True if that brought the window to the front."""
        self.visible = True
        if self.mapped:
            return False
        self.place(after, SWP_SHOW)
        self.mapped = True
        return True

    def hide(self):
        if self.visible:
            self.visible = False
            self.opacity.set(0.0)
            self.comp.commit()

    def tidy(self):
        """True if there was something to put away."""
        if self.visible or not self.mapped:
            return False
        u, _g = _api()
        u.SetWindowPos(self.hwnd, None, 0, 0, 0, 0, SWP_STAY | SWP_QUICK
                       | SWP_HIDE | badge.SWP_NOZORDER)
        self.mapped = False
        return True

    def close(self):
        u, _g = _api()
        self._target = self.root = None
        u.DestroyWindow(self.hwnd)


# --- keeping in front --------------------------------------------------- #

class Stack:
    """Keeps the shown windows in front of other programs' windows, but
    behind the guests: the app's own small windows (sub-monitor, badges)
    and those of GUESTS."""

    GIVE_WAY = 10           # raises in a row before slowing down
    SLOW_S = 1.0

    def __init__(self, owner):
        self.owner = owner              # pid of the main app
        self._tries = {}
        self._logged = set()
        self._guests = {}               # (window, process) -> is it one?
        try:
            f = ctypes.WinDLL("user32").GetWindowBand
            f.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD)]
            self._band = f
        except Exception:
            self._band = None

    def band(self, hwnd):
        """The window layer: 1 ordinary, 2 UIAccess (0 = unknown)."""
        v = wintypes.DWORD()
        if self._band is None or not self._band(hwnd, ctypes.byref(v)):
            return 0
        return v.value

    def _is_guest(self, hwnd, pid):
        if pid == self.owner:
            return True
        yes = self._guests.get((hwnd, pid))
        if yes is None:
            from src.gui.qt_overlay.overlay_process import image_path
            if len(self._guests) > 500:
                self._guests.clear()
            name = os.path.basename(image_path(pid)).lower()
            yes = self._guests[hwnd, pid] = name in GUESTS
        return yes

    def look(self, shown):
        """One walk through the windows, front to back. Returns
        - the windows of other programs that lie in front of one of ours
          and touch it,
        - the window that ours belong behind: the last of the guests in
          front of all those (HWND_TOP if there is none),
        - the other guests that touch ours."""
        u, _g = _api()
        ours = {s.hwnd: s.areas for s in shown}
        left = set(ours)
        seen, others, guests = [], [], []
        after, first = HWND_TOP, True
        layer = self.band(shown[0].hwnd) if shown else 0
        pid, r = wintypes.DWORD(), wintypes.RECT()
        me = os.getpid()

        def touch(a, areas):
            return any(a[0] < b[0] + b[2] and b[0] < a[0] + a[2]
                       and a[1] < b[1] + b[3] and b[1] < a[1] + a[3]
                       for b in areas)
        h = u.GetTopWindow(None)
        for _ in range(3000):
            if not h:
                break
            if h in ours:
                left.discard(h)
                others += [o for o, box in seen
                           if o not in others and touch(box, ours[h])]
            elif u.IsWindowVisible(h):
                top = u.GetWindowLongW(h, GWL_EXSTYLE) & badge.WS_EX_TOPMOST
                if not left and not top:
                    break               # only ordinary windows from here
                u.GetWindowRect(h, ctypes.byref(r))
                box = (r.left, r.top, r.right - r.left, r.bottom - r.top)
                if (box[2] >= 8 and box[3] >= 8
                        and not win_effects.is_cloaked(h)):
                    u.GetWindowThreadProcessId(h, ctypes.byref(pid))
                    near = any(touch(box, o) for o in ours.values())
                    if pid.value == me:         # (ours, but transparent)
                        pass
                    elif top and self._is_guest(h, pid.value):
                        if first and self.band(h) == layer:
                            after = h
                        elif near:
                            guests.append(h)
                    elif pid.value != self.owner:
                        seen.append((h, box))
                        first = first and not near
            h = u.GetWindow(h, GW_HWNDNEXT)
        return others, after, guests

    def settle(self, surfaces):
        """After ours came to the front: the guests that lie behind them
        now go in front again."""
        u, _g = _api()
        shown = [s for s in surfaces if s.visible]
        if shown:
            for h in reversed(self.look(shown)[2]):
                # Asynchronous: the main app may be busy, and waiting for
                # it would hold up the animation.
                u.SetWindowPos(h, HWND_TOP, 0, 0, 0, 0,
                               SWP_STAY | SWP_ASYNC)

    def raise_(self, shown, after=HWND_TOP):
        u, _g = _api()
        for s in shown:
            if not (u.GetWindowLongW(s.hwnd, GWL_EXSTYLE)
                    & badge.WS_EX_TOPMOST):
                win_effects.force_top(s.hwnd)
                win_effects.ensure_topmost_flag(s.hwnd)
            # HWND_TOP: hvk.exe has HWND_TOPMOST refused (see force_top).
            s.place(after)
        self.settle(shown)

    def fresh(self):
        self._tries.clear()
        self._logged.clear()

    def check(self, surfaces, now):
        shown = [s for s in surfaces if s.visible]
        if not shown:
            return
        others, after, _guests = self.look(shown)
        layer = self.band(shown[0].hwnd) if others else 0
        for h in others:
            # A window in another layer in front of us stays there
            # whatever we do.
            if layer and self.band(h) not in (0, layer):
                continue
            n, last = self._tries.get(h, (0, 0.0))
            if n >= self.GIVE_WAY and now - last < self.SLOW_S:
                continue
            self._tries[h] = (n + 1, now)
            if h not in self._logged:
                self._logged.add(h)
                _zlog("light: raised over %s" % self.name(h))
            self.raise_(shown, after)
            return

    @staticmethod
    def name(hwnd):
        u, _g = _api()
        buf = ctypes.create_unicode_buffer(64)
        u.GetClassNameW(hwnd, buf, 64)
        pid = wintypes.DWORD()
        u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return "%s (pid %d)" % (buf.value, pid.value)


# --- time ---------------------------------------------------------------- #

class Clock:
    """Waits for the screen's next refresh.

    Not DwmFlush alone: measured here with other programs drawing, it came
    back after 1 to 64 ms where the compositor clock (Windows 11) and the
    vertical blank kept to 8.33 +- 0.1."""

    def __init__(self):
        self._all = []
        self._quick = 0
        self._tick = None
        try:
            f = ctypes.WinDLL("dcomp").DCompositionWaitForCompositorClock
            f.argtypes = [ctypes.c_uint, ctypes.c_void_p, wintypes.DWORD]
            f.restype = wintypes.DWORD
            self._tick = lambda: f(0, None, 50)
            self._all.append(lambda: self._tick() != 0xFFFFFFFF)
        except Exception:
            pass
        try:
            self._all.append(self._blank())
        except Exception:
            pass
        try:
            flush = ctypes.WinDLL("dwmapi").DwmFlush
            self._all.append(lambda: flush() == 0)
        except Exception:
            pass
        self.fresh()

    def fresh(self):
        """Try them all again: a way that fails while the screen is off
        works once it is back on."""
        self._ways = list(self._all)
        self._quick = 0

    def dark(self):
        """True while the screen is off (Windows 11 tells)."""
        return self._tick is not None and self._tick() == OCCLUDED

    @staticmethod
    def _blank():
        class OPEN(ctypes.Structure):
            _fields_ = [("hDc", ctypes.c_void_p),
                        ("hAdapter", ctypes.c_uint),
                        ("luid", ctypes.c_ulonglong),
                        ("source", ctypes.c_uint)]

        class WAIT(ctypes.Structure):
            _fields_ = [("hAdapter", ctypes.c_uint),
                        ("hDevice", ctypes.c_uint),
                        ("source", ctypes.c_uint)]
        g = ctypes.WinDLL("gdi32")
        g.CreateDCW.restype = ctypes.c_void_p
        g.CreateDCW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR,
                                ctypes.c_void_p, ctypes.c_void_p]
        g.DeleteDC.argtypes = [ctypes.c_void_p]
        o = OPEN()
        o.hDc = g.CreateDCW("DISPLAY", None, None, None)
        try:
            if not o.hDc or g.D3DKMTOpenAdapterFromHdc(ctypes.byref(o)):
                raise OSError("no adapter")
        finally:
            if o.hDc:
                g.DeleteDC(o.hDc)
        w = WAIT(o.hAdapter, 0, o.source)
        return lambda: g.D3DKMTWaitForVerticalBlankEvent(
            ctypes.byref(w)) == 0

    def wait(self):
        t = time.perf_counter()
        while self._ways:
            ok = self._ways[0]()
            quick = time.perf_counter() - t < 0.0005
            self._quick = self._quick + 1 if quick else 0
            if ok and self._quick < 20:
                return
            self._ways.pop(0)       # does not wait (any more)
            self._quick = 0
        time.sleep(0.012)


# --- the parts ----------------------------------------------------------- #
#
# A part paints what it needs, sets the visuals up and commits; from then
# on the compositor moves them. step(now) tells when the part wants the
# next call: 0 for the next refresh, a number of seconds, or None for "not
# until told".

class Part:
    name = ""

    def __init__(self, ov):
        self.ov, self.comp = ov, ov.comp
        self.surfaces = []

    @property
    def visible(self):
        return any(s.visible for s in self.surfaces)

    def show(self):
        away = [s for s in self.surfaces if not s.mapped]
        after = self.ov.stack.look(away)[1] if away else HWND_TOP
        new = [s.show(after) for s in self.surfaces]
        self.ov.shown(self, any(new))

    def drop(self):
        """Off the screen at once."""
        was = self.visible
        for s in self.surfaces:
            s.hide()
        if was:
            self.ov.gone(self)

    def idle(self):
        """A bit of work for later use while there is nothing else to do.
        False when there is none left."""
        return False


class _Cell:
    """A tile at rest."""
    __slots__ = ("group", "alpha", "body", "app", "parts", "shown")


class _Mover:
    """A tile that is selected, or on its way there or back: body and
    shadow change from one look to the other while it grows."""

    def __init__(self, scene):
        self.scene, c = scene, scene.comp
        self.group = scene.front.new()
        self.alpha = c.opacity(0.0)
        self.group.faded(self.alpha)
        self.scale = c.scale()
        self.group.scaled(self.scale)

        def layer(name):
            v, o = self.group.new(), c.opacity()
            v.at(-scene.geo.cell(0).width() / 2.0,
                 -scene.geo.cell(0).height() / 2.0)
            v.faded(o)
            return o, scene.frame(v, name)
        self.rest_shadow, _ = layer("rest")
        self.sel_shadow, _ = layer("sel")
        self.body, self.strips = layer(False)
        self.app = False
        # Icon and title: as the resting tile has them, and the large ones.
        self.small, self.see_small = self._pair(1.0)
        self.large, self.see_large = self._pair(0.0)
        self.i = None                   # its tile
        self.on = False                 # selected
        self.until = 0.0                # back at rest then
        self.size = Motion(1.0, 190, 1.1)
        self.look = Motion(0.0, 160)
        self.shade = Motion(0.0, 190)

    def _pair(self, alpha):
        group, see = self.group.new(), self.scene.comp.opacity(alpha)
        group.faded(see)
        return (group.new(), group.new()), see

    def busy(self, now):
        return self.i is not None and (self.on or now < self.until)

    def free(self):
        if self.i is not None:
            self.scene.cells[self.i].alpha.set(1.0)
            self.alpha.set(0.0)
            self.i, self.on = None, False

    def take(self, i, tile, now, still=False):
        """Stand in for tile i, still at rest."""
        self.free()
        self.i = i
        r = self.scene.geo.cell(i)
        self.group.at(r.x() + r.width() / 2.0, r.y() + r.height() / 2.0)
        if tile.app != self.app:
            self.app = tile.app
            self.scene.paint_frame(self.strips, tile.app)
        self.size.set(1.0)
        self.look.set(0.0)
        self.shade.set(0.0)
        self._show(tile, r, now, still)

    def _show(self, tile, r, now, still):
        """The large icon and title. When they may not have arrived yet,
        those of the resting tile, which are on the screen, do until it has
        grown."""
        sheet, k = self.scene.sheet, draw.SEL_SCALE
        cx, cy = r.x() + r.width() / 2.0, r.y() + r.height() / 2.0
        n = len(tile.boxes(1.0))
        for j, v in enumerate(self.small):
            at = sheet.where.get((tile.uid, 1.0, j))
            if at is None:
                v.show(None)
                continue
            b = tile.boxes(1.0)[j]      # 1 clear px around: it gets scaled
            v.show(sheet.content, at.adjusted(-1, -1, 1, 1),
                   r.x() + b.x() - 1 - cx, r.y() + b.y() - 1 - cy)
        # On whole px once it has grown, so that the text is sharp.
        x = draw.qround(r.x() - r.width() * (k - 1.0) / 2.0) - sheet.EDGE
        y = draw.qround(r.y() - r.height() * (k - 1.0) / 2.0) - sheet.EDGE
        there, since = 0, 0.0
        for j, v in enumerate(self.large):
            at = sheet.where.get((tile.uid, k, j))
            if at is None:
                v.show(None)
                continue
            b = tile.boxes(k)[j]
            v.show(sheet.content, at, (x + b.x() - cx) / k,
                   (y + b.y() - cy) / k, 1.0 / k)
            there += 1
            since = max(since, sheet.since[(tile.uid, k, j)])
        c = self.scene.comp
        if there < n:
            see = 1.0, 0.0
        elif still or now >= since + 2 * ARRIVES_S:
            see = 0.0, 1.0
        else:
            t = now + self.size.secs
            see = c.then(now, t, 1.0, 0.0), c.then(now, t, 0.0, 1.0)
        self.see_small.set(see[0])
        self.see_large.set(see[1])

    def go(self, on, now, still=False):
        self.on, to = on, 1.0 if on else 0.0
        for m, v in ((self.size, draw.SEL_SCALE if on else 1.0),
                     (self.look, to), (self.shade, to)):
            m.set(v) if still else m.go(v, now)
        self.until = now + max(m.left(now) for m in (
            self.size, self.look, self.shade))
        c, cell = self.scene.comp, self.scene.cells[self.i]
        self.scale.set(self.size.curve(c))
        self.body.set(self.look.curve(
            c, draw.SEL_BODY - draw.BODY, draw.BODY))
        self.sel_shadow.set(self.shade.curve(c))
        self.rest_shadow.set(self.shade.curve(c, -1.0, 1.0))
        if on or self.until <= now:
            self.alpha.set(1.0)
            cell.alpha.set(0.0)
        else:                           # the resting tile takes over
            self.alpha.set(c.then(now, self.until, 1.0, 0.0))
            cell.alpha.set(c.then(now, self.until, 0.0, 1.0))


class Scene:
    """The tiles of one kind of grid: rows, columns, size and colours. It
    is kept, so that the next grid of the kind only changes what is in its
    tiles."""

    MOVERS = 4              # tiles that can be on their way at a time

    def __init__(self, ov, geo, style):
        self.comp, self.geo = ov.comp, geo
        strips = {"rest": style.shadow(False), "sel": style.shadow(True),
                  False: style.body(False), True: style.body(True)}
        images = [((name, j), s[0]) for name, ss in strips.items()
                  for j, s in enumerate(ss)]
        self.frames = Sheet(self.comp)
        self.frames.start_for([(i.width(), i.height()) for _k, i in images])
        self.frames.have([(key, i.width(), i.height(), _image(i))
                          for key, i in images])
        self.frames.seal()
        self.strips = {name: [s[1:] for s in ss]
                       for name, ss in strips.items()}
        self.root = self.comp.visual()
        self.back, self.front = self.root.new(), self.root.new()
        self.rest_body = self.comp.opacity(draw.BODY)    # all of them share it
        self.cells = []
        self.sheet = None               # with the pictures of its tiles
        self.movers = [_Mover(self) for _ in range(self.MOVERS)]

    def close(self):
        self.frames.close()

    def frame(self, group, name):
        """A shadow or body for the tile whose corner is the origin of
        `group`."""
        out = [group.new() for _ in self.strips[name]]
        self.paint_frame(out, name)
        return out

    def paint_frame(self, visuals, name):
        for j, (part, x, y, ky) in enumerate(self.strips[name]):
            at = self.frames.where[(name, j)]
            visuals[j].show(self.frames.content,
                            part.translated(at.topLeft()), x, y, 1.0, ky)

    def _cell(self, i):
        c, r = _Cell(), self.geo.cell(i)
        c.group = self.back.new()
        c.group.at(r.x(), r.y())
        c.alpha = self.comp.opacity()
        c.group.faded(c.alpha)
        self.frame(c.group, "rest")
        body = c.group.new()
        body.faded(self.rest_body)
        c.body, c.app = self.frame(body, False), False
        c.parts = [c.group.new(), c.group.new()]
        c.shown = [None, None]
        return c

    def fill(self, tiles, sheet):
        """These tiles, all at rest; their pictures are in `sheet`."""
        self.sheet = sheet
        for m in self.movers:
            m.free()
        while len(self.cells) < len(tiles):
            self.cells.append(self._cell(len(self.cells)))
        for i, c in enumerate(self.cells):
            c.alpha.set(1.0 if i < len(tiles) else 0.0)
        for c, t in zip(self.cells, tiles):
            for j, v in enumerate(c.parts):
                at = sheet.where.get((t.uid, 1.0, j))
                if c.shown[j] != (sheet, t.uid, at):
                    c.shown[j] = (sheet, t.uid, at)
                    if at is None:
                        v.show(None)
                    else:
                        b = t.boxes(1.0)[j]
                        v.show(sheet.content, at, b.x(), b.y())
            if c.app != t.app:
                c.app = t.app
                self.paint_frame(c.body, t.app)

    def select(self, i, tile, now, still=False):
        """Tile i stands out from now on, instead of another one."""
        for m in self.movers:
            if m.on and m.i != i:
                m.go(False, now)
        m = self._mover(i, now)
        if m.i != i or not m.busy(now):
            self.sheet.enlarge(tile)    # mostly there already
            now = time.perf_counter()
            m.take(i, tile, now, still)
        self.front.remove(m.group)      # in front of the others
        self.front.add(m.group)
        m.go(True, now, still)

    def _mover(self, i, now):
        free = []
        for m in self.movers:
            if not m.busy(now):
                free.append(m)
            elif m.i == i:              # on its way back: turns round
                return m
        return min(free or [m for m in self.movers if not m.on],
                   key=lambda m: m.until)


def _image(img):
    return lambda p: p.drawImage(0, 0, img)


class Grid(Part):
    name = "grid"
    TILES_KEPT = 120
    SCENES_KEPT = 6

    def __init__(self, ov):
        super().__init__(ov)
        c = self.comp
        self.s = Stage(c)
        self.surfaces = [self.s]
        self.fade = Motion(0.0, FADE_MS, 0.0)
        self.behind = Picture(c)
        self.sheets = [TileSheet(ov), TileSheet(ov)]    # first: in use
        self._off = 0.0                 # when tiles left the screen last
        self._behind, self._tiles, self._flash, self._toast, self._card = (
            self.s.root.new() for _ in range(5))
        self._flash_scale = c.scale()
        self._flash.scaled(self._flash_scale)
        self._frame = self._flash.new()
        self._alpha = {}
        for v in (self._flash, self._toast, self._card):
            self._alpha[v] = c.opacity(0.0)
            v.faded(self._alpha[v])
        self._pictures = {}             # of the last three, two for each
        self._written = None            # on the card
        self.icons = draw.Icons()
        self.scene, self._scenes = None, OrderedDict()
        self._kept = OrderedDict()
        self._photos = {}
        self.mon = self.geo = None
        self.msg = {}
        self.tint = None
        self.tiles, self.sel = [], 0
        self._todo = []
        self.flash = None
        self._edge = 0
        self.color = "#D9622B"

    # -- commands

    def open(self, msg, now):
        mon = monitor()
        if self.visible and mon != self.mon:
            self.drop()
        try:
            tint = _abgr_to_argb(int(msg["gradient"]))
        except Exception:
            tint = "#B0141210"
        self.msg, self.mon = dict(msg), mon
        again = self.visible            # still fading out: a photo now
        #                                 would show ourselves
        photo = None if again else self._photo(tint)
        if not again:
            self.ov.tidy()
        self._fill()
        filled, given = time.perf_counter(), Picture.last
        if not again or tint != self.tint:
            self.tint = tint
            self._backdrop(photo)
        self._alpha[self._flash].set(0.0)
        self._alpha[self._toast].set(0.0)
        self.flash = None
        self.s.cover(mon)
        self.show()
        _let_arrive(given)              # (the photo took longer, mostly)
        t = time.perf_counter()
        self.fade.go(1.0, t)
        self.s.opacity.set(self.fade.curve(self.comp))
        self.comp.commit()
        _clog("light: grid ready in %.0f ms, its tiles in %.0f" % (
            (time.perf_counter() - now) * 1000, (filled - now) * 1000))

    def cells(self, msg, now):
        self.msg.update({k: v for k, v in msg.items() if k != "cmd"})
        if self.visible:
            self._fill()
            _let_arrive(Picture.last)
            self.comp.commit()
            self._off = time.perf_counter()

    def highlight(self, sel, now):
        if self.visible and 0 <= sel < len(self.tiles) and sel != self.sel:
            self.msg["sel"] = self.sel = sel
            self.scene.select(sel, self.tiles[sel], now)
            self.comp.commit()

    def notice(self, msg, now):
        if msg.get("color"):
            self.color = str(msg["color"])
        if not self.visible:
            return
        c = self.comp
        i = int(msg.get("cell", -1))
        self.flash = None
        if 0 <= i < len(self.tiles):
            r = self.geo.cell(i)
            self._flash.at(r.x() + r.width() / 2.0, r.y() + r.height() / 2.0)
            self._draw_flash(16)
        toast = draw.Toast(self.geo, str(msg.get("text", "")), self.color)
        self._put(self._toast, toast.rect, toast.draw)
        _let_arrive(Picture.last)
        if 0 <= i < len(self.tiles):
            self.flash = Motion(0.0, 750, 0.0)
            self.flash.go(1.0, time.perf_counter())
            self._flash_scale.set(self.flash.curve(c, 0.14, 1.0))
            self._alpha[self._flash].set(self.flash.curve(c, -1.0, 1.0))
        else:
            self._alpha[self._flash].set(0.0)
        # In 150 ms, stays 1700, out 400.
        k = c.curve(time.perf_counter())
        k.piece(0.0, 0.0, 1 / 0.15)
        k.piece(0.15, 1.0)
        k.piece(1.85, 1.0, -1 / 0.4)
        k.end(2.25, 0.0)
        self._alpha[self._toast].set(k)
        c.commit()

    def close(self, now):
        if self.visible and self.fade.go(0.0, now):
            self.s.opacity.set(self.fade.curve(self.comp))
            self.comp.commit()

    def drop(self):
        if self.visible:
            self._off = time.perf_counter()
        super().drop()
        self.fade.set(0.0)
        # Really hidden, now: the launcher waits for that before it sends
        # keys and clicks to the program underneath.
        self.s.tidy()

    def moved(self):
        """Has the monitor changed under the open grid?"""
        l, t, r, b = self.mon[:4]
        return monitor(((l + r) // 2, (t + b) // 2)) != self.mon

    def step(self, now):
        if not self.visible:
            return None
        due = None
        if self.fade.to == 0.0:
            due = self.fade.left(now)
            if due <= 0.0:
                self.drop()
                return None
        if self.flash is not None:
            if self.flash.left(now) > 0.0:
                # Its edge gets thinner from 16 to 4 in whole steps; growing
                # and fading is up to the compositor.
                edge = max(4, draw.qround(16 * (1.0 - self.flash.at(now))))
                if edge != self._edge:
                    self._draw_flash(edge, same=True)
                due = min(0.015, due or 1.0)
            else:
                self.flash = None
        return due

    def idle(self):
        # The large icon and title of a tile, before it is looked at.
        while self._todo:
            if self.sheets[0].enlarge(self._todo.pop(0)):
                return True
        return False

    # -- pictures

    def _photo(self, tint):
        """Starts making the picture for the backdrop, on the side: it is
        mostly waiting for the compositor, and the tiles can be prepared
        meanwhile."""
        box, at = {"t": time.perf_counter()}, self.mon[:4]

        def run():
            _physical_px()
            snap = _grab_backdrop(at)
            box["ms"] = (time.perf_counter() - box["t"]) * 1000
            if snap is not None:
                box["frost"] = snap, tint, draw.frost(snap, tint)
        box["thread"] = threading.Thread(target=run, daemon=True)
        box["thread"].start()
        return box

    def _backdrop(self, photo):
        at = self.mon[:4]
        last = self._photos.get(at)
        got = None
        if photo is not None:
            spent = time.perf_counter() - photo["t"]
            photo["thread"].join(max(0.0, PHOTO_WAIT_S - spent)
                                 if last else 2.0)
            # (Later it may be of the grid itself.)
            got = photo.get("frost")
            _clog("backdrop: %s" % (
                "%dx%d in %.0f ms" % (got[0].width(), got[0].height(),
                                      photo["ms"]) if got
                else "FAILED in %.0f ms" % photo["ms"] if "ms" in photo
                else "late, the last one again"))
        if got is None and last is not None:
            got = last
            if got[1] != self.tint:
                got = got[0], self.tint, draw.frost(got[0], self.tint)
        if got is not None:
            self._photos[at] = got
            img = got[2]
        else:                           # plain, in the tint's own colour
            img = QImage(16, 9, QImage.Format_RGB32)
            img.fill(draw.rgba(self.tint).rgb() | 0xFF000000)
        box = img.rect()
        c = self.ov.scratch(box.width(), box.height())
        p = c.painter(box)
        p.drawImage(0, 0, img)
        p.end()
        self.behind.give(c, box.width(), box.height())
        self._behind.show(self.behind.content, box, 0, 0,
                          (at[2] - at[0]) / float(box.width()),
                          (at[3] - at[1]) / float(box.height()))

    def _put(self, visual, rect, paint, same=False):
        """Paint the picture of `visual` for the QRect `rect`. The one it
        shows until the next commit stays as it is, unless `same`."""
        two = self._pictures.setdefault(visual, [None, None])
        if not same:
            two.reverse()
        if two[0] is None:
            two[0] = Picture(self.comp)
        box = QRect(0, 0, rect.width(), rect.height())
        c = self.ov.scratch(box.width(), box.height())
        p = c.painter(box)
        p.translate(-rect.x(), -rect.y())
        paint(p)
        p.end()
        two[0].give(c, box.width(), box.height())
        visual.show(two[0].content, box, rect.x(), rect.y())

    def _draw_flash(self, edge, same=False):
        self._edge = edge
        r = self.geo.cell(0)
        r = QRect(-(r.width() // 2), -(r.height() // 2), r.width(),
                  r.height())
        self._put(self._frame, r.adjusted(-2, -2, 2, 2),
                  lambda p: draw.draw_flash(p, self.geo, r, edge,
                                            self.color), same)

    def _sheet(self, w, tiles):
        """The sheet for the pictures of these tiles, with places for them.
        The one on the screen will do if there is room for what is new."""
        s = next((s for s in self.sheets
                  if s.w == w and s.keep(tiles)), None)
        if s is None:
            # Start one again: not the one on the screen, or else the one
            # that has older pictures of these tiles.
            s = self.sheets[1]
            if (not self.visible
                    and self.sheets[0].count(tiles) > s.count(tiles)):
                s = self.sheets[0]
            _let_arrive(self._off)      # (it may still be seen)
            s.start(w, tiles)
        if s is not self.sheets[0]:
            self.sheets.reverse()
        return s

    def _fill(self):
        """The tiles, the selection and the message, as `msg` has them."""
        m, mon = self.msg, self.mon
        w, h = mon[2] - mon[0], mon[3] - mon[1]
        rows, cols = int(m.get("rows", 3)), int(m.get("cols", 3))
        look = (w, h, mon[4], rows, cols, m.get("cellColor") or "#202228",
                m.get("hlColor") or "#382E1F")
        scene = self._scenes.pop(look, None)
        if scene is None:
            geo = draw.Geometry(w, h, mon[4], rows, cols)
            scene = Scene(self.ov, geo, draw.TileStyle(geo, *look[5:]))
        self._scenes[look] = scene
        self.geo = scene.geo
        self.tiles = [self._tile(c or {}, look)
                      for c in (m.get("cells") or [])]
        once = list(dict.fromkeys(self.tiles))      # (some may be the same)
        sheet = self._sheet(w, once)
        sheet.rest(once)
        scene.fill(self.tiles, sheet)
        self.sel = max(0, min(int(m.get("sel", 0)), len(self.tiles) - 1))
        if self.tiles:
            scene.select(self.sel, self.tiles[self.sel],
                         time.perf_counter(), still=True)
        if scene is not self.scene:
            if self.scene is not None:
                self._tiles.remove(self.scene.root)
            self._tiles.add(scene.root)
            self.scene = scene
        while len(self._scenes) > self.SCENES_KEPT:
            self._scenes.popitem(last=False)[1].close()
        self._todo = once
        text = m.get("message")
        if text and self._written != (look, text, self.color):
            self._written = look, text, self.color
            card = draw.Card(self.geo, str(text), self.color)
            self._put(self._card, card.rect, card.draw)
        self._alpha[self._card].set(1.0 if text else 0.0)

    def _tile(self, cell, look):
        icon = str(cell.get("icon") or "")
        try:
            stamp = os.path.getmtime(icon) if icon else 0
        except OSError:
            stamp = 0
        key = (look, str(cell.get("title") or ""), icon, stamp,
               bool(cell.get("app")))
        t = self._kept.pop(key, None)
        if t is None:
            t = draw.Tile(self.geo, cell, self.icons)
        self._kept[key] = t
        while len(self._kept) > self.TILES_KEPT:
            self._kept.popitem(last=False)
        return t


class _Arrow:
    """One of the nine. It grows about its middle while it is selected."""

    def __init__(self, name, stage):
        self.comp = c = stage.comp
        self.group = stage.root.new()
        self.alpha, self.scale = c.opacity(draw.DIM_ARROW), c.scale()
        self.group.faded(self.alpha)
        self.group.scaled(self.scale)
        # Two pictures, each sharp at one of the two sizes. The large one
        # is shown on the way as well.
        self.small, self.big = self.group.new(), self.group.new()
        self.see_small, self.see_big = c.opacity(1.0), c.opacity(0.0)
        self.small.faded(self.see_small)
        self.big.faded(self.see_big)
        # (QML's OutBack: 1.2 set for the arrows, its default for the ring
        # in the middle.)
        self.size = Motion(1.0, 180, 1.2 if name else 1.70158)
        self.look = Motion(draw.DIM_ARROW, 180)
        self.pic = self.at = None
        self.since = 0.0                # when the large one was painted

    def go(self, on, now, still=False):
        for m, v in ((self.size, draw.SEL_ARROW if on else 1.0),
                     (self.look, 1.0 if on else draw.DIM_ARROW)):
            m.set(v) if still else m.go(v, now)
        self.scale.set(self.size.curve(self.comp))
        self.alpha.set(self.look.curve(self.comp))
        back, there = now + self.size.left(now), self.since + ARRIVES_S
        if on and not still and now < there:
            self.see_big.set(self.comp.then(now, there, 0.0, 1.0))
            self.see_small.set(self.comp.then(now, there, 1.0, 0.0))
        elif on or back <= now:
            self.see_big.set(1.0 if on else 0.0)
            self.see_small.set(0.0 if on else 1.0)
        else:
            self.see_big.set(self.comp.then(now, back, 1.0, 0.0))
            self.see_small.set(self.comp.then(now, back, 0.0, 1.0))

    def box(self, scale):
        side = self.pic.box(scale)
        return (self.at[0] - side // 2, self.at[1] - side // 2, side, side)


def _last_call(msg, now):
    """When to take a picture away though nobody has said so ("secs" in the
    command that puts it up), or None."""
    try:
        return now + float(msg["secs"])
    except (KeyError, TypeError, ValueError):
        return None


class Arrows(Part):
    name = "arrows"
    NAMES = tuple(draw.DIRS) + ("",)

    def __init__(self, ov):
        super().__init__(ov)
        self.s = Stage(self.comp)
        self.surfaces = [self.s]
        self.small, self.big = Sheet(self.comp), Sheet(self.comp)
        self.items = {n: _Arrow(n, self.s) for n in self.NAMES}
        self.fade = Motion(0.0, FADE_MS, 0.0)
        self.until = None
        self.dir = ""
        self.mon = None
        self.msg = {}
        self._look = None

    def _place(self, msg):
        l, t, r, b, d = self.mon
        w, h = (r - l) / d, (b - t) / d
        base = draw.qround(min(w, h) * 0.144)
        arrow = msg.get("arrowColor") or "#CFC5AF"
        center = msg.get("centerColor") or "#CFC5AF"
        look = (self.mon, arrow, center)
        if look == self._look:
            return
        self._look = look
        for n, it in self.items.items():
            dx, dy = draw.DIRS.get(n, (0, 0))
            x = draw.qround((w / 2 + dx * w * 0.40) * d)
            y = draw.qround((h / 2 + dy * h * 0.36) * d)
            it.at = l + x, t + y
            it.group.at(x, y)
            it.pic = draw.Arrow(n, base if n else base * 0.72,
                                arrow if n else center, d)
        for sheet, scale in ((self.small, 1.0), (self.big, draw.SEL_ARROW)):
            sides = [it.pic.box(scale) for it in self.items.values()]
            sheet.start_for([(s, s) for s in sides],
                            3 * (max(sides) + Rows.GAP))
        for n in self.NAMES:
            self._paint(n, self.small, self.items[n].small, 1.0)
        self.small.seal()

    def _paint(self, n, sheet, visual, scale):
        """False if that picture was there already."""
        if n in sheet.where:
            return False
        pic = self.items[n].pic
        side = pic.box(scale)
        sheet.have([(n, side, side, lambda p: pic.draw(p, side, scale))])
        corner = -side / 2.0 / scale
        visual.show(sheet.content, sheet.where[n], corner, corner,
                    1.0 / scale)
        return True

    def _enlarged(self, n):
        it = self.items[n]
        if not self._paint(n, self.big, it.big, draw.SEL_ARROW):
            return False
        it.since = Picture.last
        if len(self.big.where) == len(self.items):
            self.big.seal()
        return True

    def open(self, msg, now):
        mon = monitor()
        if self.visible and mon != self.mon:
            self.drop()
        self.mon, self.msg = mon, dict(msg)
        self._place(msg)
        to = str(msg.get("arrowDir") or "")
        if self.visible:                # still fading out
            self.arrow(to, now)
        else:
            self._select(to, now, still=True)
            self.s.cover(mon, self._areas())
            self.show()
            _let_arrive(Picture.last)   # (new ones only now and then)
        self.until = _last_call(msg, now)
        self.fade.go(1.0, time.perf_counter())
        self.s.opacity.set(self.fade.curve(self.comp))
        self.comp.commit()

    def _areas(self):
        return [it.box(draw.SEL_ARROW if n == self.dir else 1.0)
                for n, it in self.items.items()]

    def _select(self, name, now, still=False):
        if name in self.items and self._enlarged(name):
            now = time.perf_counter()
        for n, it in self.items.items():
            if still or n in (name, self.dir):
                it.go(n == name, now, still)
        self.dir = name

    def arrow(self, name, now):
        self.msg["arrowDir"] = name
        if name == self.dir or self.mon is None:
            return
        self._select(name, now)
        self.s.cover(self.mon, self._areas())
        self.comp.commit()

    def close(self, now):
        if self.visible and self.fade.go(0.0, now):
            self.s.opacity.set(self.fade.curve(self.comp))
            self.comp.commit()

    def drop(self):
        super().drop()
        self.fade.set(0.0)

    moved = Grid.moved

    def step(self, now):
        if not self.visible:
            return None
        if self.fade.to:
            if self.until is None or now < self.until:
                return None if self.until is None else self.until - now
            _clog("light: arrows left up, taken away")
            self.close(now)
        left = self.fade.left(now)
        if left > 0.0:
            return left
        self.drop()
        return None

    def idle(self):
        # The large pictures, before they are needed.
        return self.mon is not None and any(
            self._enlarged(n) for n in self.NAMES)


class Ring(Part):
    """Goes with the pointer while a gaze move runs.

    It moves inside its window. Moving a small window with it instead, as
    up to dist336, took 10 ms for every frame while the PC was busy; this
    takes 0.2."""
    name = "ring"

    def __init__(self, ov):
        super().__init__(ov)
        self.s = Stage(self.comp)
        self.surfaces = [self.s]
        self.picture = Picture(self.comp)
        self.visual = self.s.root.new()
        self._look = None
        self.color = "#CFC5AF"
        self.on = False
        self.until = None
        self._until = 0.0
        self._pos = None
        self.mon = None

    def start(self, msg, now):
        if msg.get("pointerColor"):
            self.color = str(msg["pointerColor"])
        self.on = True
        self.until = _last_call(msg, now)
        self._pos = None
        self._follow()
        self.show()
        self.s.opacity.set(1.0)
        self.comp.commit()

    def stop(self, now):
        if self.on:
            self.on = False
            self._until = now + RING_HOLD_S

    def _follow(self):
        pos = badge._cursor()
        if pos is None or pos == self._pos:
            return
        mon = self.mon
        if (self._pos is None or mon is None
                or not (mon[0] <= pos[0] < mon[2]
                        and mon[1] <= pos[1] < mon[3])):
            self.mon = mon = monitor(pos)
        self._pos = pos
        side = draw.ring_side(mon[4])
        if self._look != (side, self.color):
            self._look = (side, self.color)
            box = QRect(0, 0, side, side)
            c = self.ov.scratch(side, side)
            p = c.painter(box)
            draw.draw_ring(p, side, self.color, mon[4])
            p.end()
            self.picture.give(c, side, side)
            self.visual.show(self.picture.content, box)
        x, y = pos[0] - side // 2, pos[1] - side // 2
        self.s.cover(mon, [(x, y, side, side)])
        self.visual.at(x - mon[0], y - mon[1])
        self.comp.commit()

    def step(self, now):
        if not self.s.visible:
            return None
        if self.on and self.until is not None and now >= self.until:
            _clog("light: ring left up, taken away")
            self.stop(now)
        if self.on:
            self._follow()
            return 0
        if now >= self._until:
            self.drop()
            return None
        return self._until - now


class _Ripple:
    """The ripple in one size and colour: two rings that run outwards and
    a dot that swells, all of them fading.

    With f = (1 - t / T) ** 3, which goes from 1 to 0, every radius,
    thickness and opacity is a + b * f. A ring gets thinner while it
    grows, which scaling a picture cannot do. So there are several
    pictures of it, each for a stretch of the way in which it hardly
    changes otherwise."""

    GROW, THIN = 1.15, 0.8      # by so much, or so many units

    def __init__(self, ov, unit, ring, dot):
        self.comp = ov.comp
        self.root = self.comp.visual()
        self.parts = []         # (scale, opacity, f from, to, a, b, c)
        self.sheet = Sheet(self.comp)
        todo = []
        # Radius a + b * f, thickness c * f but at least `least`, opacity
        # d * f; begins where f is `f`.
        for a, b, c, least, d, f in (
                (185.0, -150.0, 10.0, 2.0, 1.0, 1.0),
                (145.0, -110 / 0.82, 7 / 0.82, 1.0, 0.8 / 0.82, 0.82)):
            while f > 0.0:
                to = ((a + b * f) * self.GROW - a) / b
                if c * f > least:
                    to = max(to, f - self.THIN / c, least / c - 0.01)
                if to < 0.02:
                    to = 0.0
                R = a + b * to          # the largest: it only gets shrunk
                thick = max(least, c * (f + to) / 2)
                todo.append((draw.jump_side(R * unit, unit), functools.partial(
                    self._ring, R * unit, thick * unit, unit, ring),
                    f, to, a / R, b / R, d))
                f = to
        todo.append((draw.jump_side(24.0 * unit, unit, 1.6),
                     functools.partial(self._dot, unit, dot),
                     1.0, 0.0, 1.0, -1 / 1.6, 1.0))
        self.sheet.start_for([(t[0], t[0]) for t in todo])
        self.sheet.have([(i, t[0], t[0], t[1]) for i, t in enumerate(todo)])
        self.sheet.seal()
        for i, (side, _paint, f, to, a, b, d) in enumerate(todo):
            group = self.root.new()
            scale, alpha = self.comp.scale(), self.comp.opacity(0.0)
            group.scaled(scale)
            group.faded(alpha)
            group.new().show(self.sheet.content, self.sheet.where[i],
                             -side // 2, -side // 2)
            self.parts.append((scale, alpha, f, to, a, b, d))

    @staticmethod
    def _ring(R, thick, unit, color, p):
        m = draw.jump_side(R, unit) / 2.0
        draw.jump_ring(p, m, m, R, thick, unit, color)

    @staticmethod
    def _dot(unit, color, p):
        m = draw.jump_side(24.0 * unit, unit, 1.6) / 2.0
        draw.jump_dot(p, m, m, 1.6, unit, color)

    def play(self, t0):
        for scale, alpha, f, to, a, b, d in self.parts:
            scale.set(self._curve(t0, f, to, a, b, a + b * f, a + b * to))
            alpha.set(self._curve(t0, f, to, 0.0, d, 0.0, 0.0))

    def _curve(self, t0, f, to, a, b, before, after):
        """a + b * f in that stretch, `before` and `after` it."""
        T = JUMP_MS / 1000.0
        start, end = (T * (1.0 - v ** (1 / 3.0)) for v in (f, to))
        k = self.comp.curve(t0)
        if start > 0.0:
            k.piece(0.0, before)
        s, b = T - start, b / T ** 3
        k.piece(start, a + b * s ** 3, -3 * b * s * s, 3 * b * s, -b)
        k.end(end, after)
        return k

    def close(self):
        self.sheet.close()


class Jump(Part):
    """One-shot ripple where a gaze jump lands."""
    name = "jump"
    KEPT = 3

    def __init__(self, ov):
        super().__init__(ov)
        self.s = Stage(self.comp)
        self.surfaces = [self.s]
        self._ripples = OrderedDict()   # (px per unit, colour) -> _Ripple
        self.ripple = None
        self.t0 = 0.0

    def ready(self, unit, color):
        """The ripple in that colour (None: the usual one)."""
        r = self._ripples.pop((unit, color), None)
        if r is None:
            r = _Ripple(self.ov, unit, str(color or "#FFFFFF"),
                        str(color or "#80868B"))
        self._ripples[(unit, color)] = r
        return r

    def start(self, msg, now):
        x, y = int(float(msg.get("x", 0))), int(float(msg.get("y", 0)))
        mon = monitor((x, y))
        unit = (mon[3] - mon[1]) / 1440.0
        r = self.ready(unit, msg.get("color") or None)
        if r is not self.ripple:
            if self.ripple is not None:
                self.s.root.remove(self.ripple.root)
            self.s.root.add(r.root)
            self.ripple = r
        while len(self._ripples) > self.KEPT:
            self._ripples.popitem(last=False)[1].close()
        r.root.at(x - mon[0], y - mon[1])
        n = math.ceil(draw.JUMP_REACH * unit)
        self.s.cover(mon, [(x - n, y - n, 2 * n, 2 * n)])
        self.show()
        self.t0 = time.perf_counter()
        r.play(self.t0)
        self.s.opacity.set(1.0)
        self.comp.commit()

    def step(self, now):
        if not self.visible:
            return None
        left = self.t0 + JUMP_MS / 1000.0 - now
        if left > 0.0:
            return left
        self.drop()
        return None


# --- commands -------------------------------------------------------------- #

class Commands(threading.Thread):
    """Reads the JSON lines; sets `event` for each one."""

    def __init__(self, stream):
        super().__init__(name="OverlayCommands", daemon=True)
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreateEventW.restype = wintypes.HANDLE
        k.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL,
                                   wintypes.BOOL, wintypes.LPCWSTR]
        k.SetEvent.argtypes = [wintypes.HANDLE]
        self._k = k
        self.event = wintypes.HANDLE(k.CreateEventW(None, False, False,
                                                    None))
        self.queue = deque()            # (time, command)
        self.arrived = threading.Event()
        self.open = True
        self._stream = stream

    def run(self):
        try:
            for line in self._stream:
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except Exception:
                    continue
                self.queue.append((time.perf_counter(), msg))
                self._k.SetEvent(self.event)
                self.arrived.set()
        except Exception:
            pass
        # The main app is gone, or has closed its end.
        self.open = False
        self._k.SetEvent(self.event)


class Overlay:

    def __init__(self, stream, owner=None):
        _physical_px()
        self.app = QGuiApplication.instance() or QGuiApplication(
            sys.argv[:1])           # for the fonts
        self.comp = Compositor()
        self._scratch = None
        self.stack = Stack(owner if owner is not None else _owner_pid())
        self.grid, self.arrows = Grid(self), Arrows(self)
        self.ring, self.jump = Ring(self), Jump(self)
        self.parts = (self.grid, self.arrows, self.ring, self.jump)
        self.clock = Clock()
        self.commands = Commands(stream)
        self._stop = False
        self.proven = False
        self._stats = {}
        self._last_top = self._last_mon = self._last_up = 0.0
        self._last = None               # time of the last frame, if moving

    # -- used by the parts

    def scratch(self, w, h):
        """A canvas to paint a picture in, at least w x h px."""
        c = self._scratch
        if c is None or c.w < w or c.h < h:
            if c is not None:
                w, h = max(w, c.w), max(h, c.h)
            self._scratch = c = None    # free the old one first
            self._scratch = c = Canvas(w, h)
        return c

    def shown(self, part, in_front):
        if part.name not in self._stats:
            self._stats[part.name] = [time.perf_counter(), 0, 0.0, 0.0]
            self.stack.fresh()
            self.clock.fresh()
        if in_front:
            self.stack.settle(self._surfaces())
        else:
            self.stack.check(self._surfaces(), time.perf_counter())

    def tidy(self, one=False):
        """Put away the windows that are only transparent."""
        done = False
        for s in self._surfaces():
            if s.tidy():
                done = True
                if one:
                    break
        return done

    def _surfaces(self):
        """The windows on the screen (the parts keep others, which nobody
        sees: Picture)."""
        return [s for p in self.parts for s in p.surfaces]

    def gone(self, part):
        st = self._stats.pop(part.name, None)
        if st is not None:
            _clog("light: %s up %.2f s, %slongest work %.1f ms" % (
                part.name, time.perf_counter() - st[0],
                "%d frames, longest gap %.0f ms, " % (st[1], st[2] * 1000)
                if st[1] else "", st[3] * 1000))

    # -- commands

    def command(self, msg, now):
        self._do(msg, now)
        took = time.perf_counter() - now
        for st in self._stats.values():
            st[3] = max(st[3], took)

    def _do(self, msg, now):
        cmd = msg.get("cmd")
        if cmd in ("open", "close", "ring_start", "quit"):
            _clog("recv cmd=%s mode=%s light up=%s" % (
                cmd, msg.get("mode"),
                ",".join(p.name for p in self.parts if p.visible) or "-"))
        if (cmd in ("open", "jump") and not self.proven
                and not self.prove()):
            raise NotSeen("the test picture is not seen")
        if cmd == "open":
            if str(msg.get("mode") or "grid") == "arrows":
                self.grid.drop()
                self.ring.drop()
                self.arrows.open(msg, now)
            else:
                for p in (self.arrows, self.ring, self.jump):
                    p.drop()
                self.grid.open(msg, now)
        elif cmd == "cells":
            self.grid.cells(msg, now)
        elif cmd == "highlight":
            self.grid.highlight(int(msg.get("sel", 0)), now)
        elif cmd == "arrow":
            self.arrows.arrow(str(msg.get("dir") or ""), now)
        elif cmd == "ring_start":
            self.ring.start(msg, now)
            self.arrows.drop()
            self.grid.drop()
        elif cmd == "ring_stop":
            self.ring.stop(now)
            self.arrows.close(now)
        elif cmd == "jump":
            for p in (self.grid, self.arrows, self.ring):
                p.drop()
            self.jump.start(msg, now)
        elif cmd == "notice":
            self.grid.notice(msg, now)
        elif cmd == "close":
            self.ring.stop(now)
            self.arrows.close(now)
            self.grid.close(now)
        elif cmd == "quit":
            self._stop = True

    # -- the loop

    def prove(self):
        """See that Windows really shows what we put together. Where it does
        not, there would be no error, only a launcher that never appears.

        False if it does not. While the screen is off nothing gets put
        together and nobody looks: then this is left for the next time
        there is something to show (_do)."""
        if self.clock.dark():
            _clog("light: the screen is off, test picture later")
            return True
        pic, stage = Picture(self.comp), Stage(self.comp)
        win_effects.set_cloak(stage.hwnd, True)
        box = QRect(0, 0, 8, 8)
        c = Canvas(8, 8)
        p = c.painter(box)
        p.fillRect(box, Qt.white)
        p.end()
        pic.give(c, 8, 8)
        stage.root.new().show(pic.content, box)
        stage.cover((0, 0, 8, 8))
        t0 = time.perf_counter()
        fade = Motion(0.0, FADE_MS, 0.0)
        fade.go(1.0, t0 - 1.0)
        stage.opacity.set(fade.curve(self.comp))
        stage.place(HWND_TOP, SWP_SHOW)     # in the layer of the real ones
        self.comp.commit()
        u, _g = _api()
        while not self.proven and time.perf_counter() - t0 < PROOF_S:
            c.image.fill(Qt.black)
            u.PrintWindow(stage.hwnd, c.dc, PW_RENDERFULLCONTENT)
            self.proven = c.image.pixelColor(4, 4).green() > 250
            if not self.proven:
                time.sleep(0.01)
        _clog("light: test picture %s after %.0f ms" % (
            "seen" if self.proven else "NOT SEEN",
            (time.perf_counter() - t0) * 1000))
        stage.close()
        pic.close()
        return self.proven or self.clock.dark()

    def warm(self):
        """Do once what would make the first use slow, off screen: load the
        fonts, fill the caches, take the first picture for the backdrop."""
        mon = monitor()
        g = self.grid
        g.mon, g.tint = mon, "#80101214"
        g.msg = {"rows": 4, "cols": 4, "message": "Ab", "cells": [
            {"title": "Ab", "icon": "", "app": False},
            {"title": "ランチャー", "icon": "", "app": True}]}
        photo = g._photo(g.tint)
        g._fill()
        g.idle()
        g._backdrop(photo)
        self.arrows.mon = mon
        self.arrows._place({})
        self.jump.ready((mon[3] - mon[1]) / 1440.0, None)
        self.comp.commit()
        self.stack.look(self.arrows.surfaces)       # learns the guests

    def step(self, now):
        """One round. Seconds until the next one is due, or None."""
        due = None
        for p in self.parts:
            t = time.perf_counter()
            again = p.step(now)
            st = self._stats.get(p.name)
            if st is not None and again == 0:
                st[1] += 1
                st[3] = max(st[3], time.perf_counter() - t)
                if self._last is not None:
                    st[2] = max(st[2], now - self._last)
            if again is not None:
                due = again if due is None else min(due, again)
        self._last = now if due == 0 else None
        if any(p.visible for p in self.parts):
            self._last_up = now
            if now - self._last_top >= TOP_CHECK_S:
                self._last_top = now
                self.stack.check(self._surfaces(), now)
            if now - self._last_mon >= MONITOR_CHECK_S:
                self._last_mon = now
                for p in (self.grid, self.arrows):
                    if p.visible and p.fade.to and p.moved():
                        _clog("light: the monitor changed, %s again"
                              % p.name)
                        p.drop()
                        p.open(p.msg, now)
                        due = 0
            due = TOP_CHECK_S if due is None else min(due, TOP_CHECK_S)
        return due

    def round(self):
        self.app.processEvents()
        queue = self.commands.queue
        while queue:
            self.command(queue[0][1], time.perf_counter())
            queue.popleft()             # (after it: see _watch)
        return self.step(time.perf_counter())

    def _watch(self):
        """Leave when the drawing thread hangs while commands wait, in some
        driver or another program's hook say: nobody would notice, as the
        commands are still taken from the pipe."""
        while True:
            self.commands.arrived.wait()
            self.commands.arrived.clear()
            time.sleep(STUCK_S)
            try:
                since = self.commands.queue[0][0]
            except IndexError:
                continue
            if time.perf_counter() - since >= STUCK_S:
                _clog("light: hangs, leaving")
                _leave(LOST)

    def run(self):
        u, _g = _api()
        self.commands.start()
        threading.Thread(target=self._watch, daemon=True).start()
        event = (wintypes.HANDLE * 1)(self.commands.event)
        cleaned = time.perf_counter()
        while True:
            due = self.round()
            if self._stop or not (self.commands.open or self.commands.queue):
                break
            if due == 0:
                self.clock.wait()
                continue
            if any([p.idle() for p in self.parts]):
                continue
            if due is None and any(s.mapped for s in self._surfaces()):
                left = TIDY_S - (time.perf_counter() - self._last_up)
                if left <= 0:
                    self.tidy(one=True)
                    continue
                due = left
            if due is None and time.perf_counter() - cleaned > 60:
                gc.collect()            # off otherwise, see main()
                cleaned = time.perf_counter()
            ms = 60000 if due is None else max(1, math.ceil(due * 1000))
            # Any message or input for us, or a command.
            u.MsgWaitForMultipleObjectsEx(1, event, ms, 0x04FF, 0x0004)
        for p in self.parts:
            p.drop()


def _owner_pid():
    """The main app: whoever is at the other end of the pipe, or our
    parent."""
    from src.gui.qt_overlay import overlay_common, overlay_process
    if overlay_common.pipe_name():
        return overlay_process.server_pid
    return os.getppid()


def _keep_steady():
    """Keep the speed independent of what other programs do: ahead of
    ordinary programs for the few ms a frame takes, never throttled as a
    background process, and with the memory for one grid kept in RAM."""
    done = priority.keep_steady(priority.HIGH)
    if done != "high":
        _clog("light: priority %s" % done)
    try:
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.GetCurrentProcess.restype = wintypes.HANDLE
        k.SetProcessWorkingSetSizeEx.argtypes = [
            wintypes.HANDLE, ctypes.c_size_t, ctypes.c_size_t,
            wintypes.DWORD]
        k.SetProcessWorkingSetSizeEx(wintypes.HANDLE(k.GetCurrentProcess()),
                                     96 << 20, 1 << 30, 0x1 | 0x8)
    except Exception as e:
        _clog("light: memory not reserved: %s" % e)


def _leave(code):
    """End the process. Not a normal exit: that runs every DLL's clean-up
    code, which has hung before (see OverlayClient); nothing here needs
    it."""
    try:
        k = ctypes.WinDLL("kernel32")
        k.GetCurrentProcess.restype = wintypes.HANDLE
        k.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
        k.TerminateProcess(wintypes.HANDLE(k.GetCurrentProcess()), code)
    except Exception:
        pass
    os._exit(code)


def main(stream=None):
    for log in (_OVL_CMD_LOG, _OVL_LOG):
        _trim_log(log)
    t0 = time.perf_counter()
    code = CANNOT_START
    try:
        _keep_steady()                  # first: the user may be waiting
        ov = Overlay(stream if stream is not None else command_stream())
        ov.prove()
        ov.warm()
        # Nothing here makes reference cycles in earnest; collecting in the
        # middle of an animation would cost a frame. See run().
        gc.collect()
        gc.freeze()
        gc.disable()
        m = monitor()
        _clog("light: ready in %.0f ms, layer %d, monitor %dx%d at %d,%d "
              "x%.2f" % ((time.perf_counter() - t0) * 1000,
                         ov.stack.band(ov.grid.s.hwnd), m[2] - m[0],
                         m[3] - m[1], m[0], m[1], m[4]))
        code = LOST
        ov.run()
        code = 0
    except Exception as e:
        if isinstance(e, NotSeen):
            code = CANNOT_START
        _clog("light: cannot go on: %s | %s" % (
            e, traceback.format_exc().replace("\n", " | ")))
    _leave(code)
