"""The panel of the sign-in screen copy (src/lite_main.py): the state, and
for every gesture that does something there its name, a meter and its
threshold, which can be changed on the spot.

  * A button works when the pointer rests on it, too: with a threshold that
    does not suit, a click may be just what cannot be made. (Not while the
    face is not followed: then the pointer rests wherever it was left.)
  * It keeps clear of the other windows there - the on-screen keyboard,
    ClickAssist, a UAC prompt - and goes back when they are gone. It can be
    dragged, and its move button takes it to the next free place.
  * One opaque, unlayered window: this desktop does not draw layered ones
    properly.

What is set here is for this screen only (Store); the everyday settings
stay as they are.
"""

import ctypes
import json
import logging
import os
import threading
import time
import tkinter as tk
from ctypes import wintypes

logger = logging.getLogger("LitePanel")

# Sizes for 100 % scaling.
WIDTH = 600
HEAD = 76
ROW = 52
PAD = 14
NAME_W = 176
BTN = 46
NUM_W = 66
FOLD_W = 56
MOVE_W = 76
MARGIN = 20

BG = "#202124"
FG = "#FFFFFF"
LINE = "#3C4043"
TRACK = "#3C4043"
BTN_BG = "#3C4043"
BTN_DWELL = "#8AB4F8"           # how much of the dwell time has passed
FILL_IDLE = "#EFC1A8"           # as on the sub-monitor
FILL_OVER = "#D9622B"
FILL_OFF = "#9AA0A6"
MARK = "#FFFFFF"

TICK_MS = 50
DWELL_S = 1.0
REPEAT_S = 0.35
REPEATS = 15                    # then the pointer has to leave first
MOVED_PX = 4                    # the pointer was moved, not the panel
STALE_S = 1.5
SAVE_S = 1.0
SCAN_S = 0.4
BACK_S = 1.5                    # the usual place is free for so long
LOWEST, HIGHEST = 0.001, 5.0

ARROWS = {"N": "↑", "NE": "↗", "E": "→", "SE": "↘", "S": "↓",
          "SW": "↙", "W": "←", "NW": "↖", None: "・"}


# --- where the panel goes ----------------------------------------------- #

def overlap(a, b):
    """Shared area of two (x, y, w, h)."""
    w = min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0])
    h = min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1])
    return w * h if w > 0 and h > 0 else 0


def clamp(x, y, w, h, mon):
    """The nearest place at which the panel is on the monitor."""
    return (max(mon[0], min(mon[0] + mon[2] - w, x)),
            max(mon[1], min(mon[1] + mon[3] - h, y)))


def center_zone(mon):
    """Where the password box is. It is part of a window that covers the
    whole screen, so it cannot be told from the windows."""
    x, y, w, h = mon
    return (x + int(w * .3), y + int(h * .25), int(w * .4), int(h * .55))


def spots(w, h, mon, margin):
    """The places the move button goes through, in turn."""
    x0, x2 = mon[0] + margin, mon[0] + mon[2] - w - margin
    y0, y2 = mon[1] + margin, mon[1] + mon[3] - h - margin
    x1, y1 = (x0 + x2) // 2, (y0 + y2) // 2
    return [(x0, y0), (x1, y0), (x2, y0), (x2, y1), (x2, y2), (x1, y2),
            (x0, y2), (x0, y1)]


def place(home, w, h, mon, others, margin=MARGIN):
    """The best place for the panel: `home` if nothing is there, else the
    nearest free one, rather not over the middle; if all is taken, where
    it covers the least."""
    home = clamp(home[0], home[1], w, h, mon)

    def covered(p):
        return sum(overlap((*p, w, h), o) for o in others)
    if not covered(home):
        return home
    zone = center_zone(mon)
    x0, y0 = mon[0] + margin, mon[1] + margin
    xr = max(0, mon[2] - w - 2 * margin)
    yr = max(0, mon[3] - h - 2 * margin)
    tries = [(x0 + xr * i // 16, y0 + yr * j // 12)
             for i in range(17) for j in range(13)]
    size, far = float(w * h), float(mon[2] + mon[3])
    return min(tries, key=lambda p: (
        round(covered(p) / size, 2),
        overlap((*p, w, h), zone) / size
        + (abs(p[0] - home[0]) + abs(p[1] - home[1])) / far))


# --- the other windows --------------------------------------------------- #

class Watcher(threading.Thread):
    """Looks for the windows to keep clear of, in a thread of its own:
    another program's window or an unhappy system call must not hold up
    the face."""

    def __init__(self, mon):
        super().__init__(name="LitePanelWindows", daemon=True)
        self.mon = mon
        self.found = ()             # ((window, (x, y, w, h)), ...)
        self.stop = False
        u = ctypes.WinDLL("user32", use_last_error=True)
        self._proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND,
                                        wintypes.LPARAM)
        u.EnumWindows.argtypes = [self._proc, wintypes.LPARAM]
        u.IsWindowVisible.argtypes = [wintypes.HWND]
        u.IsIconic.argtypes = [wintypes.HWND]
        u.GetWindowRect.argtypes = [wintypes.HWND,
                                    ctypes.POINTER(wintypes.RECT)]
        u.GetWindowThreadProcessId.argtypes = [
            wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        u.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
        self._u = u
        self._ours = {os.getpid(): True}
        self._pane = None

    def _is_ours(self, pid):
        known = self._ours.get(pid)
        if known is None:
            try:
                from src.gui.qt_overlay.overlay_process import image_path
                name = os.path.basename(image_path(pid)).lower()
                known = name.startswith("gazeface")
            except Exception:
                known = False
            if len(self._ours) > 300:
                self._ours = {os.getpid(): True}
            self._ours[pid] = known
        return known

    def look(self):
        """The visible windows of other programs on our monitor, without
        the tiny ones and those that cover (nearly) all of it: the sign-in
        screen itself, the dimmed picture behind a UAC prompt."""
        from src.gui.qt_overlay import win_effects
        u, out, mon = self._u, [], self.mon
        r, pid = wintypes.RECT(), wintypes.DWORD()

        def each(h, _l):
            try:
                if not u.IsWindowVisible(h) or u.IsIconic(h):
                    return True
                u.GetWindowRect(h, ctypes.byref(r))
                box = (r.left, r.top, r.right - r.left, r.bottom - r.top)
                if box[2] < 40 or box[3] < 40:
                    return True
                on = overlap(box, mon)
                if not on or on >= mon[2] * mon[3] * .8:
                    return True
                # Click-through windows are only decoration.
                if u.GetWindowLongW(h, -20) & 0x20:
                    return True
                u.GetWindowThreadProcessId(h, ctypes.byref(pid))
                if self._is_ours(pid.value) or win_effects.is_cloaked(h):
                    return True
                out.append((int(h), box))
            except Exception:
                pass
            return True
        u.EnumWindows(self._proc(each), 0)
        pane = self._input_pane()
        if pane:
            out.append((0, pane))
        return tuple(out)

    def _input_pane(self):
        """The touch keyboard: its window covers the whole screen, so
        Windows has to be asked what it really takes up."""
        if self._pane is False:
            return None
        try:
            if self._pane is None:
                self._pane = _InputPane()
            box = self._pane.location()
        except Exception as e:
            logger.info("touch keyboard: place not available (%s)", e)
            self._pane = False
            return None
        if box and overlap(box, self.mon) < self.mon[2] * self.mon[3] * .8:
            return box
        return None

    def run(self):
        try:
            ctypes.WinDLL("ole32").CoInitializeEx(None, 0)
        except Exception:
            pass
        bad = 0
        while not self.stop:
            try:
                self.found = self.look()
                bad = 0
            except Exception as e:
                bad += 1
                if bad == 1:
                    logger.error("looking for windows failed: %s", e)
                self.found = ()
            time.sleep(SCAN_S)


class _InputPane:
    """IFrameworkInputPane::Location."""

    def __init__(self):
        import uuid
        ole = ctypes.WinDLL("ole32")
        ole.CoCreateInstance.restype = ctypes.HRESULT
        ole.CoCreateInstance.argtypes = [
            ctypes.c_char_p, ctypes.c_void_p, wintypes.DWORD,
            ctypes.c_char_p, ctypes.POINTER(ctypes.c_void_p)]
        self._p = ctypes.c_void_p()
        ole.CoCreateInstance(
            uuid.UUID("{D5120AA3-46BA-44C5-822D-CA8092C1FC72}").bytes_le,
            None, 1,
            uuid.UUID("{5752238B-24F0-495A-82F1-2FD593056796}").bytes_le,
            ctypes.byref(self._p))
        table = ctypes.c_void_p.from_address(self._p.value).value
        slot = ctypes.c_void_p.from_address(
            table + 6 * ctypes.sizeof(ctypes.c_void_p)).value
        self._location = ctypes.WINFUNCTYPE(
            ctypes.HRESULT, ctypes.c_void_p,
            ctypes.POINTER(wintypes.RECT))(slot)

    def location(self):
        r = wintypes.RECT()
        self._location(self._p, ctypes.byref(r))
        w, h = r.right - r.left, r.bottom - r.top
        return (r.left, r.top, w, h) if w >= 40 and h >= 40 else None


# --- what was set here ---------------------------------------------------- #

class Store:
    """The thresholds set on this screen, and the panel's place, in a file
    in this copy's own folder.

    A threshold counts only as long as the everyday one is what it was
    when this one was set: whoever changes that later means it."""

    def __init__(self, path):
        self.path = path
        self.data = {"thresholds": {}}
        self._dirty = None
        try:
            with open(path, encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict) and isinstance(d.get("thresholds"), dict):
                self.data = d
        except FileNotFoundError:
            pass
        except Exception as e:
            logger.error("%s not read: %s", path, e)

    def get(self, profile, shape, action, base):
        try:
            e = self.data["thresholds"][profile][shape]
            v = float(e["value"])
            if (e["action"] == action and abs(float(e["base"]) - base) < 5e-4
                    and LOWEST <= v <= HIGHEST):
                return v
        except (KeyError, TypeError, ValueError):
            pass
        return None

    def set(self, profile, shape, action, base, value):
        t = self.data["thresholds"]
        if not isinstance(t.get(profile), dict):
            t[profile] = {}
        t[profile][shape] = {"action": action, "base": base, "value": value}
        self.changed()

    def changed(self):
        self._dirty = time.monotonic()

    def flush(self, now=None):
        """Write what has not changed for a second (or, without `now`,
        whatever there is)."""
        if self._dirty is None or (now is not None
                                   and now - self._dirty < SAVE_S):
            return
        self._dirty = None
        tmp = str(self.path) + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.data, f, indent=1)
            os.replace(tmp, self.path)
        except OSError as e:
            logger.error("%s not written: %s", self.path, e)


def step(value, up, floor, ceil):
    """One press of + or -, in the thousandths the settings page shows:
    5 % of the value, so that it suits 0.08 as well as 2.5."""
    n = round(value * 1000)
    d = max(1, round(n * .05))
    n += d if up else -d
    lo, hi = max(1, round(floor * 1000)), min(5000, round(ceil * 1000))
    return max(lo, min(hi, n)) / 1000.0


class Thresholds:
    """The thresholds in use by this copy: reads and changes the bindings
    ConfigManager holds in memory.

    changed() is called after a change. The keybinder must take the new
    table for the one it knows: to it another table means other functions,
    and it forgets what is pressed. A gesture still made then counts as a
    new one - a click, on the very button that made the change."""

    def __init__(self, cm, store, profile, changed=None):
        self.cm, self.store, self.profile = cm, store, profile
        self.changed = changed
        self.base = {s: float(v[2]) for s, v in cm.mouse_bindings.items()}
        new = {}
        for s, v in cm.mouse_bindings.items():
            kept = store.get(profile, s, v[1], self.base[s])
            if kept is not None:
                new[s] = kept
        if new:
            logger.info("thresholds of this screen: %s", new)
            self._put(new)

    def _put(self, new):
        b = {s: [v[0], v[1], new.get(s, v[2]), v[3]]
             for s, v in self.cm.mouse_bindings.items()}
        self.cm.mouse_bindings = b
        self.cm.temp_mouse_bindings = dict(b)
        if self.changed is not None:
            self.changed()

    def value(self, shape):
        return float(self.cm.mouse_bindings[shape][2])

    def change(self, shape, up, floor, ceil):
        old = self.value(shape)
        new = step(old, up, floor, ceil)
        if new == old:
            return
        self._put({shape: new})
        self.store.set(self.profile, shape,
                       self.cm.mouse_bindings[shape][1], self.base[shape],
                       new)
        logger.info("threshold %s: %.3f -> %.3f", shape, old, new)


# --- the panel ------------------------------------------------------------ #

class _Button:

    def __init__(self, panel, name, text, do, repeats=False):
        self.panel, self.name, self.do = panel, name, do
        self.repeats = repeats
        c = panel.canvas
        self.back = c.create_rectangle(0, 0, 0, 0, fill=BTN_BG, outline="")
        self.bar = c.create_rectangle(0, 0, 0, 0, fill=BTN_DWELL,
                                      outline="")
        self.text = c.create_text(0, 0, text=text, fill=FG,
                                  font=panel.font(20))
        self.box = (0, 0, 0, 0)
        self._part = 0.0

    def put(self, x, y, w, h):
        self.box = (x, y, w, h)
        c = self.panel.canvas
        c.coords(self.back, x, y, x + w, y + h)
        c.coords(self.text, x + w // 2, y + h // 2)
        self._part = None
        self.progress(0.0)

    def hit(self, x, y):
        b = self.box
        return b[0] <= x < b[0] + b[2] and b[1] <= y < b[1] + b[3]

    def progress(self, part):
        if part != self._part:
            self._part = part
            x, y, w, h = self.box
            c = self.panel.canvas
            c.coords(self.bar, x, y, x + int(w * part), y + h)
            c.itemconfig(self.bar, state="normal" if part else "hidden")


class Panel:

    def __init__(self, root, names, thresholds, store, snapshot, following,
                 mon=None, scale=None, others=None):
        """names: [(gesture, words)] in the order to show them.
        snapshot() -> (Keybinder.monitor_snapshot, its time).
        following() -> is the pointer moved by the face now?"""
        self.root, self.names = root, list(names)
        self.th, self.store = thresholds, store
        self.snapshot, self.following = snapshot, following
        self.top = tk.Toplevel(root)
        self.top.overrideredirect(True)
        self.top.attributes("-topmost", True)
        self.top.configure(bg=BG)
        self.mon = mon or (0, 0, root.winfo_screenwidth(),
                           root.winfo_screenheight())
        self.scale = scale or max(1.0, root.winfo_fpixels("1i") / 96.0)
        # On a small screen it must not take more than its share.
        full = HEAD + ROW * len(self.names) + PAD
        self.scale = min(self.scale, self.mon[2] * .6 / WIDTH,
                         self.mon[3] * .6 / full)
        s = self.px
        self.w = s(WIDTH)
        self.canvas = tk.Canvas(self.top, bg=BG, highlightthickness=0, bd=0)
        self.canvas.pack(fill="both", expand=True)
        c = self.canvas
        self.bar = c.create_rectangle(0, 0, s(14), s(HEAD), fill=FILL_OFF,
                                      outline="")
        self.words = c.create_text(s(30), s(HEAD) // 2, anchor="w", text="",
                                   fill=FILL_OFF, font=self.font(24, True))
        self.buttons = []
        from src.i18n import t
        y, h = s(13), s(HEAD - 26)
        self.fold_b = self._button("fold", "▲", self.fold)
        self.fold_b.put(self.w - s(PAD + FOLD_W), y, s(FOLD_W), h)
        self.move_b = self._button("move", t("Move"), self.next_spot)
        for size in range(17, 9, -1):       # "Verschieben" is a long word
            c.itemconfig(self.move_b.text, font=self.font(size))
            x0, _, x1, _ = c.bbox(self.move_b.text)
            if x1 - x0 <= s(MOVE_W - 8):
                break
        self.move_b.put(self.w - s(PAD + FOLD_W + 8 + MOVE_W), y,
                        s(MOVE_W), h)
        self.rows = {}
        for i, (shape, words) in enumerate(self.names):
            self._row(i, shape, words)
        self.folded = bool(store.data.get("folded"))
        if not self.names:
            self.folded = True
        self.pos = self.home = None
        self._read_home()
        self.accepted = ()          # windows it was put onto by hand
        self._free_since = None
        self._state = None
        self._over = None           # the button under the pointer ...
        self._since = 0.0           # ... since then,
        self._done = 0              # and how often it has worked
        self._armed_from = None     # pointer place when the panel moved
        self._pressed = None
        self._drag = None
        self._size()
        self._go(*self.home)
        c.bind("<ButtonPress-1>", self._press)
        c.bind("<B1-Motion>", self._motion)
        c.bind("<ButtonRelease-1>", self._release)
        self.others = others
        if others is None:
            self.watcher = Watcher(self.mon)
            self.watcher.start()
            self.others = lambda: self.watcher.found

    # -- building

    def px(self, n):
        return int(round(n * self.scale))

    def font(self, size, bold=False):
        from src.i18n import ui_font
        return (ui_font("Yu Gothic UI"), -max(8, self.px(size))) + (
            ("bold",) if bold else ())

    def _button(self, *a, **k):
        b = _Button(self, *a, **k)
        self.buttons.append(b)
        return b

    def _row(self, i, shape, words):
        c, s = self.canvas, self.px
        y = s(HEAD + ROW * i)
        mid = y + s(ROW) // 2
        c.create_line(s(PAD), y, self.w - s(PAD), y, fill=LINE)
        name = c.create_text(s(PAD), mid, anchor="w", text=words, fill=FG,
                             font=self.font(17))
        size = 17
        while size > 10 and c.bbox(name)[2] > s(PAD + NAME_W):
            size -= 1
            c.itemconfig(name, font=self.font(size))
        right = self.w - s(PAD)
        plus = self._button(shape + "+", "＋",
                            lambda: self._change(shape, True), repeats=True)
        plus.put(right - s(BTN), y + s(4), s(BTN), s(ROW - 8))
        num = c.create_text(right - s(BTN) - s(NUM_W) // 2, mid, text="",
                            fill=FG, font=self.font(18))
        minus = self._button(shape + "-", "−",
                             lambda: self._change(shape, False),
                             repeats=True)
        minus.put(right - s(2 * BTN + NUM_W), y + s(4), s(BTN), s(ROW - 8))
        x0 = s(PAD + NAME_W + 8)
        x1 = right - s(2 * BTN + NUM_W + 12)
        y0, y1 = mid - s(8), mid + s(8)
        c.create_rectangle(x0, y0, x1, y1, fill=TRACK, outline="")
        fill = c.create_rectangle(x0, y0, x0, y1, fill=FILL_IDLE, outline="")
        mark = c.create_rectangle(0, 0, 0, 0, fill=MARK, outline="")
        self.rows[shape] = {"num": num, "fill": fill, "mark": mark,
                            "x0": x0, "x1": x1, "y0": y0, "y1": y1,
                            "last": None, "range": (LOWEST, HIGHEST)}

    # -- size and place

    def _read_home(self):
        try:
            fx, fy = (float(v) for v in self.store.data["place"])
            self.home = (self.mon[0] + int(fx * self.mon[2]),
                         self.mon[1] + int(fy * self.mon[3]))
        except (KeyError, TypeError, ValueError):
            self.home = (self.mon[0] + self.px(MARGIN),
                         self.mon[1] + self.px(MARGIN))

    def _set_home(self, x, y):
        self.home = (x, y)
        self.store.data["place"] = [(x - self.mon[0]) / self.mon[2],
                                    (y - self.mon[1]) / self.mon[3]]
        self.store.changed()

    def _size(self):
        self.h = self.px(HEAD if self.folded else
                         HEAD + ROW * len(self.names) + PAD // 2)
        self.canvas.itemconfig(self.fold_b.text,
                               text="▼" if self.folded else "▲")

    def _go(self, x, y):
        x, y = clamp(int(x), int(y), self.w, self.h, self.mon)
        self.pos = (x, y)
        self.top.geometry("%dx%d+%d+%d" % (self.w, self.h, x, y))
        self._armed_from = self._pointer()
        self._leave()

    def fold(self):
        if self.names:
            self.folded = not self.folded
            self.store.data["folded"] = self.folded
            self.store.changed()
            self._size()
            self._go(*self._target())

    def _obstacles(self):
        """The windows to keep clear of now. One it was put onto by hand
        counts again as soon as that window is somewhere else."""
        now = tuple(self.others())
        self.accepted = tuple(o for o in self.accepted if o in now)
        return [box for h, box in now if (h, box) not in self.accepted]

    def _target(self, home=None):
        return place(home or self.home, self.w, self.h, self.mon,
                     self._obstacles(), self.px(MARGIN))

    def next_spot(self):
        """The move button: the next place where nothing is."""
        self.accepted = ()
        others = self._obstacles()
        ring = spots(self.w, self.h, self.mon, self.px(MARGIN))
        at = min(range(len(ring)), key=lambda i: abs(
            ring[i][0] - self.pos[0]) + abs(ring[i][1] - self.pos[1]))
        turn = [ring[(at + k) % len(ring)] for k in range(1, len(ring))]
        free = [p for p in turn if not any(
            overlap((*p, self.w, self.h), o) for o in others)]
        p = (free or turn)[0]
        if not free:
            self._accept(p)
        self._set_home(*p)
        self._go(*p)

    def _accept(self, p):
        self.accepted = tuple(o for o in self.others() if overlap(
            (*p, self.w, self.h), o[1]))

    def _avoid(self, now):
        if self._drag is not None:
            return
        x, y = self._pointer()
        if self._inside(x, y):
            self._free_since = None
            return                  # never away from under the pointer
        others = self._obstacles()
        here = (*self.pos, self.w, self.h)
        if any(overlap(here, o) for o in others):
            p = self._target()
            if p != self.pos:
                logger.info("panel out of the way: %s -> %s", self.pos, p)
                self._go(*p)
            self._free_since = None
            return
        home = clamp(*self.home, self.w, self.h, self.mon)
        if self.pos == home or any(
                overlap((*home, self.w, self.h), o) for o in others) or (
                home[0] <= x < home[0] + self.w
                and home[1] <= y < home[1] + self.h):
            self._free_since = None
        elif self._free_since is None:
            self._free_since = now
        elif now - self._free_since >= BACK_S:
            self._free_since = None
            self._go(*home)

    # -- the pointer

    @staticmethod
    def _pointer():
        p = wintypes.POINT()
        ctypes.windll.user32.GetCursorPos(ctypes.byref(p))
        return p.x, p.y

    def _inside(self, x, y):
        return (self.pos[0] <= x < self.pos[0] + self.w
                and self.pos[1] <= y < self.pos[1] + self.h)

    def _at(self, x, y):
        if not self._inside(x, y):
            return None
        for b in self.buttons:
            if b.hit(x - self.pos[0], y - self.pos[1]):
                return b
        return None

    def _leave(self):
        if self._over is not None:
            self._over.progress(0.0)
        self._over, self._done = None, 0

    def _dwell(self, now):
        x, y = self._pointer()
        a = self._armed_from
        if a is not None:
            # The panel came to the pointer, not the pointer to the panel.
            if (abs(x - a[0]) < self.px(MOVED_PX)
                    and abs(y - a[1]) < self.px(MOVED_PX)):
                return
            self._armed_from = None
        b = self._at(x, y) if (self._pressed is None and self._drag is None
                               and self.following()) else None
        if b is not self._over:
            self._leave()
            self._over, self._since = b, now
        if b is None:
            return
        if self._done and (not b.repeats or self._done > REPEATS):
            b.progress(0.0)
            return
        need = REPEAT_S if self._done else DWELL_S
        b.progress(round(min(1.0, (now - self._since) / need), 2))
        if now - self._since >= need:
            self._since = now
            self._done += 1
            self._do(b)

    def _do(self, b):
        try:
            b.do()
        except Exception as e:
            logger.error("panel button %s: %s", b.name, e, exc_info=e)

    def _press(self, e):
        self._leave()
        x, y = self._pointer()
        self._pressed = self._at(x, y)
        if self._pressed is None:
            self._drag = (x - self.pos[0], y - self.pos[1], False)

    def _motion(self, _e):
        if self._drag is None:
            return
        x, y = self._pointer()
        dx, dy, moving = self._drag
        nx, ny = clamp(x - dx, y - dy, self.w, self.h, self.mon)
        if not moving and (abs(nx - self.pos[0]) + abs(ny - self.pos[1])
                           < self.px(MOVED_PX)):
            return
        self._drag = (dx, dy, True)
        self.pos = (nx, ny)
        self.top.geometry("+%d+%d" % (nx, ny))

    def _release(self, _e):
        b, self._pressed = self._pressed, None
        d, self._drag = self._drag, None
        if b is not None and self._at(*self._pointer()) is b:
            # A click counts as its first use: resting on after it takes
            # the full time again.
            self._over, self._since, self._done = b, time.monotonic(), 0
            if not b.repeats:
                self._done = 1
            self._do(b)
        elif d is not None and d[2]:
            self._accept(self.pos)
            self._set_home(*self.pos)

    # -- the content

    def _change(self, shape, up):
        self.th.change(shape, up, *self.rows[shape]["range"])
        self._number(shape)

    def _number(self, shape):
        r = self.rows[shape]
        n = str(round(self.th.value(shape) * 1000))
        if r.get("n") != n:
            r["n"] = n
            self.canvas.itemconfig(r["num"], text=n)

    def state(self, colour, words):
        if (colour, words) != self._state:
            self._state = (colour, words)
            self.canvas.itemconfig(self.bar, fill=colour)
            self.canvas.itemconfig(self.words, text=words, fill=colour)

    def _meters(self):
        snap, at = self.snapshot()
        live = time.time() - at < STALE_S
        for shape, _a, val, thres, over, off, ceil, floor in snap or ():
            r = self.rows.get(shape)
            if r is None:
                continue
            r["range"] = (floor, ceil)
            span = max(1e-6, ceil - floor)
            width = r["x1"] - r["x0"]
            f = int(width * max(0., min(1., (val - floor) / span))) \
                if live else 0
            m = r["x0"] + int(width * max(0., min(1., (thres - floor)
                                                  / span)))
            col = FILL_OFF if off else FILL_OVER if over else FILL_IDLE
            if (f, m, col) != r["last"]:
                r["last"] = (f, m, col)
                c = self.canvas
                c.coords(r["fill"], r["x0"], r["y0"], r["x0"] + f, r["y1"])
                c.itemconfig(r["fill"], fill=col)
                e, k = self.px(6), max(1, self.px(1.5))
                c.coords(r["mark"], m - k, r["y0"] - e, m + k, r["y1"] + e)
        for shape in self.rows:
            self._number(shape)

    def tick(self):
        now = time.monotonic()
        if not self.folded:
            self._meters()
        self._dwell(now)
        self._avoid(now)
        self.store.flush(now)

    def close(self):
        self.store.flush()
        w = getattr(self, "watcher", None)
        if w is not None:
            w.stop = True
