# Pictures put together and moved by Windows itself (DirectComposition).
#
# The overlay paints a picture once and hands it over (light_overlay.py,
# Picture). Place, size, opacity and their animations are then only numbers
# here: the desktop compositor applies them on every refresh of the screen,
# from its own thread. Nothing of ours runs per frame, so an animation is
# as smooth as the desktop itself however busy the PC is. Painting every
# frame ourselves was not: with the memory bus taken up by a dozen video
# encoders, copying one 4K picture took 21 ms instead of 1.7 (2026-12-25).
#
# There is no graphics device of ours either: the device is created with
# none.
#
# Only the calls the overlay needs, through ctypes. Slots are places in the
# interface's method table, from dcomp.h of the Windows SDK; mind that
# overloads lie there in the reverse order of the header.
import ctypes
import time
import uuid
from ctypes import (
    HRESULT, POINTER, Structure, byref, c_double, c_float, c_longlong,
    c_uint, c_void_p, wintypes)

_PTR = ctypes.sizeof(c_void_p)
_methods = {}

LINEAR = 1                      # DCOMPOSITION_BITMAP_INTERPOLATION_MODE
HARD = 1                        # DCOMPOSITION_BORDER_MODE
MULTIPLY = 1                    # DCOMPOSITION_OPACITY_MODE


class _GUID(Structure):
    _fields_ = [("raw", ctypes.c_ubyte * 16)]


class _RECTF(Structure):
    _fields_ = [("l", c_float), ("t", c_float), ("r", c_float),
                ("b", c_float)]


class _Object:
    """A COM object; released with the Python one. A failing call raises
    OSError."""

    _curved = frozenset()               # properties a Curve was set to last

    def __init__(self, ptr):
        self.ptr = ptr

    def call(self, slot, types, *args):
        table = c_void_p.from_address(self.ptr).value
        f = _methods.get((table, slot))
        if f is None:
            f = ctypes.WINFUNCTYPE(HRESULT, c_void_p, *types)(
                c_void_p.from_address(table + slot * _PTR).value)
            _methods[(table, slot)] = f
        return f(self.ptr, *args)

    def number(self, slot, value):
        """Set a property to a number or a Curve."""
        if isinstance(value, Curve):
            self.call(slot, (c_void_p,), value.ptr)
            self._curved |= {slot}
            return
        if slot in self._curved:
            # The number it had before the curve would be taken for "no
            # change", and the curve would stay. (Tested; that would leave
            # things on the screen for good.)
            self._curved -= {slot}
            self.call(slot + 1, (c_float,), 0.25 if value == 0.5 else 0.5)
        self.call(slot + 1, (c_float,), value)

    def __del__(self):
        try:
            if self.ptr:
                table = c_void_p.from_address(self.ptr).value
                ctypes.WINFUNCTYPE(ctypes.c_ulong, c_void_p)(
                    c_void_p.from_address(table + 2 * _PTR).value)(self.ptr)
                self.ptr = None
        except Exception:
            pass


class Curve(_Object):
    """How a number goes on over time, in cubic pieces."""

    def begin(self, ticks):
        self.call(4, (c_longlong,), ticks)

    def piece(self, at, v, k1=0.0, k2=0.0, k3=0.0):
        self.call(5, (c_double, c_float, c_float, c_float, c_float),
                  at, v, k1, k2, k3)

    def end(self, at, v):
        self.call(8, (c_double, c_float), at, v)


class Scale(_Object):
    """Enlarges about the visual's own origin."""

    def set(self, x, y=None):
        self.number(3, x)
        self.number(5, x if y is None else y)


class Opacity(_Object):
    def set(self, v):
        self.number(3, v)


class Visual(_Object):
    """A picture, or a group of further visuals, or both (its own picture
    lies behind them)."""

    comp = None

    def __init__(self, ptr):
        super().__init__(ptr)
        self._held = {}                 # what must live as long as we do
        self._in = []

    def at(self, x, y):
        self.number(3, x)
        self.number(5, y)

    def scaled(self, scale):
        self._held["scale"] = scale
        self.call(7, (c_void_p,), scale.ptr if scale else None)

    def faded(self, opacity):
        self._held["opacity"] = opacity
        self.call(10, (c_void_p,), opacity.ptr if opacity else None)

    def smooth(self):
        """Enlarge pictures smoothly, here and in everything inside. Their
        edges are taken as they are: pictures that move have a clear px
        around them."""
        self.call(11, (c_uint,), LINEAR)
        self.call(12, (c_uint,), HARD)

    def show(self, content, part=None, x=0.0, y=0.0, kx=1.0, ky=None):
        """Show a picture, or only the QRect `part` of it: its corner at
        x, y and enlarged by kx, ky."""
        self._held["content"] = content
        self.call(15, (c_void_p,), content.ptr if content else None)
        if part is None:
            return
        ky = kx if ky is None else ky
        l, t = part.x(), part.y()
        self.call(14, (POINTER(_RECTF),), byref(_RECTF(
            l, t, l + part.width(), t + part.height())))
        self.scaled(self.comp.scale(kx, ky) if kx != 1.0 or ky != 1.0
                    else None)
        self.at(x - l * kx, y - t * ky)

    def add(self, child):
        """In front of what is in it already."""
        self.call(16, (c_void_p, wintypes.BOOL, c_void_p), child.ptr,
                  False, None)
        self._in.append(child)

    def remove(self, child):
        self.call(17, (c_void_p,), child.ptr)
        self._in.remove(child)

    def new(self):
        """A new visual, in front of what is in it already."""
        v = self.comp.visual()
        self.add(v)
        return v


class Compositor(_Object):

    def __init__(self):
        f = ctypes.WinDLL("dcomp").DCompositionCreateDevice2
        f.argtypes = [c_void_p, POINTER(_GUID), POINTER(c_void_p)]
        f.restype = HRESULT
        p = c_void_p()
        # IDCompositionDesktopDevice
        f(None, byref(_GUID.from_buffer_copy(uuid.UUID(
            "5F4633FE-1E08-4CB8-8C75-CE24333F5602").bytes_le)), byref(p))
        super().__init__(p.value)
        k = ctypes.WinDLL("kernel32")
        a, b = c_longlong(), c_longlong()
        k.QueryPerformanceFrequency(byref(a))
        self._hz = a.value
        k.QueryPerformanceCounter(byref(b))
        self._zero = b.value - time.perf_counter() * a.value

    def _new(self, slot, cls, types=(), *args):
        p = c_void_p()
        self.call(slot, tuple(types) + (POINTER(c_void_p),), *args, byref(p))
        return cls(p.value)

    def commit(self):
        """Everything changed since the last time takes effect, at once."""
        self.call(3, ())

    def visual(self):
        v = self._new(6, Visual)
        v.comp = self
        # The opacity of a group counts for each member on its own, not
        # for the finished group: that would need one more picture of its
        # size for every frame.
        v.call(20, (c_uint,), MULTIPLY)
        return v

    def scale(self, x=1.0, y=None):
        s = self._new(11, Scale)
        s.set(x, y)
        return s

    def opacity(self, v=1.0):
        o = self._new(21, Opacity)
        o.set(v)
        return o

    def curve(self, start):
        """An empty curve whose time 0 is `start` (time.perf_counter)."""
        c = self._new(23, Curve)
        c.begin(int(self._zero + start * self._hz))
        return c

    def then(self, now, at, before, after):
        """A number that is `before` until the time `at`."""
        k = self.curve(now)
        k.piece(0.0, before)
        k.end(max(0.001, at - now), after)
        return k

    def target(self, hwnd):
        """The group of visuals that the window `hwnd` shows. Keep the
        returned object: the window is empty without it."""
        t = self._new(24, _Object, (c_void_p, wintypes.BOOL), hwnd, True)
        root = self.visual()
        root.smooth()
        t.call(3, (c_void_p,), root.ptr)
        t.root = root
        return t

    def content(self, hwnd):
        """What the layered window `hwnd` shows, for Visual.show(). It
        follows the window's later changes, but not in step with commit():
        a change made just before one can be seen earlier or later than
        what that commit does."""
        return self._new(26, _Object, (c_void_p,), hwnd)


class Motion:
    """A number on its way to another one, moved by the compositor.

    at(now) tells where it is, for when it has to turn round on the way.
    `back`: None = steady speed, 0 = slowing down (QML's OutCubic), more =
    slightly past the end and back (OutBack with that overshoot)."""

    def __init__(self, value, ms, back=None):
        self.to = self._from = float(value)
        self.secs = ms / 1000.0
        self._t0 = None
        s = back
        self._k = ((1.0, 0.0, 0.0) if s is None
                   else (s + 3.0, -(2.0 * s + 3.0), s + 1.0))

    def set(self, value):
        self.to = self._from = float(value)
        self._t0 = None

    def go(self, to, now):
        """True if it was not on its way there already."""
        if to == self.to:
            return False
        self._from, self.to, self._t0 = self.at(now), float(to), now
        return True

    def at(self, now):
        if self._t0 is None:
            return self.to
        t = (now - self._t0) / self.secs
        if t >= 1.0:
            return self.to
        t = max(0.0, t)
        a, b, c = self._k
        return self._from + (self.to - self._from) * t * (
            a + t * (b + t * c))

    def left(self, now):
        """Seconds until it is there."""
        if self._t0 is None:
            return 0.0
        return max(0.0, self._t0 + self.secs - now)

    def curve(self, comp, factor=1.0, plus=0.0):
        """For the compositor: `factor` times this number `plus` that."""
        end = factor * self.to + plus
        if self._t0 is None:
            return end
        d, t = factor * (self.to - self._from), self.secs
        a, b, c = self._k
        k = comp.curve(self._t0)
        k.piece(0.0, factor * self._from + plus, d * a / t, d * b / t ** 2,
                d * c / t ** 3)
        k.end(t, end)
        return k
