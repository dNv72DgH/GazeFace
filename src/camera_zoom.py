"""Enlarged view: only a part of the camera picture goes to the face
detector, enlarged. Set on the Home page (rate, and the place by clicking
in the preview), one setting per camera.

Why it helps
------------
With the camera some way off, a face is only about 65 of the picture's 640
px wide. The face model looks at it in 256 x 256 px: a blown-up blur. The
detector, which shrinks the whole picture to 128 x 128, often did not find a
lost face again. Enlarging the 640x480 picture adds no detail, so the camera
is also opened at a larger size (LARGE_SIZES in src/utils/list_cameras.py)
while the view is enlarged: the 640x480 the detector gets are then cut from
the camera's 1440x1080.

Coordinates
-----------
A window is (x, y, w, h) in fractions of the whole picture: the middle 4:3
of the camera frame, mirrored as on screen. The face points are put back to
the whole picture (Points, face_geometry), so pointer speed and all learned
corrections do not depend on the window.

Which window
------------
`Viewer.step` is asked for every camera frame. While the face is in the set
window, that is the one. A face that is not (the user sits elsewhere, the
place was set wrongly) must not lose its user the PC, so without a face the
set window, the place the face was last seen at and the whole picture are
looked at in turn (SEARCH_S each), later also part by part. A face found
outside the set window gets a window of the same size around it, and the
set window is looked at again now and then (someone else's face may be the
one that was found). Changes of the window glide, so that the tracker,
which starts each picture from the points of the last one, follows.
When the tracking goes over to a face elsewhere (`Viewer.jumps`), that is
no head movement: the pointer stays where it is (MouseController.act).

With the rate at 1.0 nothing here does anything.
"""
import json
import logging
import threading
import time

import numpy as np

logger = logging.getLogger("CameraZoom")

SETTING = "camera_zoom"       # app-wide: {camera key: [rate, x, y]}
LARGE_STATE = "camera_large"  # app-wide: {camera key: "try" | "ok" | "no"}
RATE_MIN, RATE_MAX = 1.0, 4.0
RATE_ON = 1.05                # below this the view is not enlarged

WHOLE = (0.0, 0.0, 1.0, 1.0)

FACE_FRESH_S = 0.25   # a face seen this recently is being tracked
STAY_S = 0.3          # after losing it: stay this long, it often returns
SEARCH_S = 0.2        # then each window is looked at this long
GLIDE_SHIFT = 0.04    # most the window moves per frame, of its size now
GLIDE_SCALE = 0.05    # ... and grows or shrinks
MARGIN_OUT = 0.05     # room (of the face's size) a tracked face needs in
MARGIN_IN = 0.25      # the set window: to stay there / to go back there
ROOM = 1.6            # a window made for a face: this x the face at least
CHECK_S = 0.25        # tracked outside the set window: how long a look
CHECK_FIRST_S = 3.0   # back at it takes, when the first one is due, and
CHECK_GAP_S = 6.0     # the next ones. After this many they get rarer (each
CHECK_OFTEN = 10      # interrupts the tracking), up to CHECK_MAX_S - the
CHECK_OFTEN_OTHER = 50  # second number for a face that is not the size of
CHECK_MAX_S = 60.0      # the one in the set window
OWN_SIZE = (0.7, 1.4)
LAST_SEEN_S = 600.0   # how long the last place is worth looking at
JUMP = 0.6            # a face this far (x its width) from the one in the
                      # last picture it was seen in: not a head movement
HANG_S = 20.0         # an open at a larger size that takes this long hangs
SCAN_AFTER_S = 3.0    # nowhere so far: also part by part, enlarged
SCAN_SIZE = 0.4       # ... in windows of at least this size


# --------------------------------------------------------------------- #
#  Windows
# --------------------------------------------------------------------- #

def clamp_rate(rate):
    try:
        rate = float(rate)
    except (TypeError, ValueError):
        return RATE_MIN
    if not rate == rate:                        # NaN
        return RATE_MIN
    return min(RATE_MAX, max(RATE_MIN, rate))


def window(rate, x, y):
    """The window of 1/rate of the picture around (x, y), kept inside."""
    rate = clamp_rate(rate)
    if rate < RATE_ON:
        return WHOLE
    s = 1.0 / rate
    return (min(max(0.0, x - s / 2), 1.0 - s),
            min(max(0.0, y - s / 2), 1.0 - s), s, s)


def holds(win, box, margin=0.0):
    """Is box (x0, y0, x1, y1) inside win, with room around it? An edge of
    the picture itself needs no room: there is nothing beyond it."""
    mx, my = margin * (box[2] - box[0]), margin * (box[3] - box[1])
    x, y, w, h = win
    e = 1e-6
    return ((x <= e or box[0] - mx >= x)
            and (y <= e or box[1] - my >= y)
            and (x + w >= 1.0 - e or box[2] + mx <= x + w)
            and (y + h >= 1.0 - e or box[3] + my <= y + h))


def glide(win, target):
    """One frame's move from win toward target, along a straight line: a
    face that both of them hold is held all the way."""
    part = 1.0
    for i, limit in ((0, GLIDE_SHIFT), (1, GLIDE_SHIFT), (2, GLIDE_SCALE)):
        d = abs(target[i] - win[i])
        if d > limit * win[2]:
            part = min(part, limit * win[2] / d)
    if part >= 1.0:
        return target
    return tuple(a + part * (b - a) for a, b in zip(win, target))


def middle_in(win, box):
    """Is the middle of box inside win?"""
    x, y = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
    return (win[0] <= x <= win[0] + win[2]
            and win[1] <= y <= win[1] + win[3])


def same(a, b):
    """The same window, but for rounding to whole camera pixels."""
    return all(abs(p - q) < 0.004 for p, q in zip(a, b))


def around(box, size):
    """A window of `size` - more if the face needs it - with the middle of
    box in its middle."""
    size = min(1.0, max(size, ROOM * (box[2] - box[0]),
                        ROOM * (box[3] - box[1])))
    return window(1.0 / size, (box[0] + box[2]) / 2, (box[1] + box[3]) / 2)


def scan_part(size, k):
    """The k-th of the windows of `size` that cover the whole picture,
    each half over the next (k counts on and on)."""
    size = max(size, SCAN_SIZE)
    n = int(np.ceil(2 * (1.0 - size) / size)) + 1
    if n < 2:
        return WHOLE
    step = (1.0 - size) / (n - 1)
    return (k % n) * step, (k // n % n) * step, size, size


def cut(frame, win, width, height):
    """The window of a camera frame as the detector's picture (RGB,
    mirrored, width x height), and the window it exactly shows (whole
    camera pixels). win None: the whole picture, view not enlarged."""
    import cv2
    h, w = frame.shape[:2]
    vw = min(w, int(h * 4 / 3))
    left = (w - vw) // 2
    if win is None or win == WHOLE:
        cw, ch, ix, iy = vw, h, 0, 0
    else:
        cw = min(vw, max(16, int(round(win[2] * vw))))
        ch = min(h, max(12, int(round(win[3] * h))))
        ix = min(vw - cw, max(0, int(round(win[0] * vw))))
        iy = min(h - ch, max(0, int(round(win[1] * h))))
    # The picture is mirrored, the frame is not.
    x0 = left + vw - ix - cw
    part = frame[iy:iy + ch, x0:x0 + cw]
    if (cw, ch) != (width, height):
        # Enlarged view, shrinking: every camera pixel counts, that is
        # where the noise goes.
        area = win is not None and cw > width
        part = cv2.resize(part, (width, height),
                          interpolation=(cv2.INTER_AREA if area
                                         else cv2.INTER_LINEAR))
    img = cv2.cvtColor(cv2.flip(part, 1), cv2.COLOR_BGR2RGB)
    if win is None:
        return img, None
    return img, (ix / vw, iy / h, cw / vw, ch / h)


class Point:
    __slots__ = ("x", "y", "z")

    def __init__(self, x, y, z):
        self.x, self.y, self.z = x, y, z


class Points:
    """Face points found in the picture of a window, read at their place
    in the whole picture. `array` holds them all (N x 3)."""

    def __init__(self, found, win):
        a = np.array([(p.x, p.y, p.z) for p in found], dtype=np.float64)
        x, y, w, h = win
        a *= (w, h, w)                          # z has the scale of x
        a += (x, y, 0.0)
        self.array = a

    def __len__(self):
        return len(self.array)

    def __getitem__(self, i):
        return Point(*self.array[i].tolist())

    def box(self):
        lo, hi = self.array[:, :2].min(0), self.array[:, :2].max(0)
        return float(lo[0]), float(lo[1]), float(hi[0]), float(hi[1])


# --------------------------------------------------------------------- #
#  The setting
# --------------------------------------------------------------------- #

_lock = threading.Lock()
_all = None               # {camera key: (rate, x, y)}, as saved
_version = 0              # counts changes, for the pages


def _saved(field):
    """An app-wide setting that is an object; {} if there is none. Read
    again when the file is just being replaced: a setting that seems to be
    gone would be off all session, and lost at the next save."""
    from src import config_manager
    for _ in range(5):
        try:
            with open(config_manager.DEFAULT_JSON) as f:
                d = json.load(f).get(field)
            return d if isinstance(d, dict) else {}
        except FileNotFoundError:
            return {}
        except Exception as e:
            err = e
            time.sleep(0.05)
    logger.error("%s not read: %s", field, err)
    return {}


def _clean(v):
    """(rate, x, y) from a saved entry, or None."""
    try:
        rate, x, y = (float(k) for k in v)
        if rate == rate and 0.0 <= x <= 1.0 and 0.0 <= y <= 1.0:
            return clamp_rate(rate), x, y
    except (TypeError, ValueError):
        pass
    return None


def _settings():
    global _all
    if _all is None:
        with _lock:
            if _all is None:
                out = {}
                for k, v in _saved(SETTING).items():
                    c = _clean(v)
                    if c is not None:
                        out[str(k)] = c
                _all = out
    return _all


def camera():
    """Key of the camera in use (src/utils/camera_names.py), or None."""
    try:
        from src.utils import camera_names
        return camera_names.current_key()
    except Exception:
        return None


def get(key=None):
    """(rate, x, y) set for a camera (the one in use); rate 1.0 = off."""
    return _settings().get(key or camera(), (RATE_MIN, 0.5, 0.5))


def known(key=None):
    """Has this camera a setting of its own?"""
    return (key or camera()) in _settings()


def is_on(key=None):
    return get(key)[0] >= RATE_ON


def tag():
    """Added to the camera key where values learned from the picture are
    kept: enlarged, the same camera shows the face sharper, and what was
    learned from the blurred one is not mixed with it."""
    return "_zoom" if is_on() else ""


def put(rate, x, y, key=None):
    """Set and save the enlarged view of a camera (the one in use)."""
    global _version
    key = key or camera()
    v = _clean((rate, x, y))
    if not key or v is None:
        return
    v = (round(v[0], 2), round(v[1], 4), round(v[2], 4))
    s = dict(_settings())
    was = s.get(key, (RATE_MIN, 0.5, 0.5))
    if was == v:
        return
    s[key] = v
    with _lock:
        global _all
        _all = s
        _version += 1
    logger.info("enlarged view of %s: %.2f x around (%.3f, %.3f)", key, *v)
    if v[0] != was[0]:
        large.retry(key)              # the user is trying: so may we
    try:
        from src.config_manager import ConfigManager
        ConfigManager().write_app_setting(
            SETTING, {k: list(w) for k, w in s.items()})
    except Exception as e:
        logger.error("enlarged view setting not saved: %s", e)


def version():
    return _version


# --------------------------------------------------------------------- #
#  Which window the next picture shows
# --------------------------------------------------------------------- #

class Viewer:
    """step() is called by the camera thread for every frame, seen() or
    nothing() by the detector's callback for every picture it looked at.
    Time without a face counts by these pictures: while the detector stands
    still (it is fed by the tk thread, which has pages to build), nothing is
    lost and the window stays where it is."""

    def __init__(self):
        self.jumps = 0            # counts goings over to a face elsewhere
        self._spot = None         # (x, y) of the last face's middle
        self.reset()

    def reset(self):
        """Another camera, or none so far: nothing seen is worth keeping."""
        self._win = None          # None: not enlarged
        self._seen_t = 0.0        # the detector's last answer
        self._face = None         # (time, box, window) of the last face
        self._was = False         # a face was tracked at the last step
        self._lost_t = 0.0
        self._away = None         # window around a face outside the set one
        self._away_for = None     # ... and the set window it was made for
        self._looks = 0           # back at the set window since then
        self._next_check = 0.0
        self._check_t = None      # looking back at the set window since
        self._own = None          # width of the face in the set window

    # -- detector callback ---------------------------------------------- #

    def seen(self, box, win, now=None):
        """A face at box (fractions of the whole picture) in the picture of
        `win`. False: the edge of the window cuts it off, its points are
        not to be used - the next step looks for a better window."""
        whole = holds(win, box)
        now = time.monotonic() if now is None else now
        self._face = (now if whole else None, box, win)
        self._seen_t = now
        if whole:
            # In picture widths: the picture is 4:3.
            spot = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2 * 0.75
            was, self._spot = self._spot, spot
            if was is not None and np.hypot(
                    spot[0] - was[0],
                    spot[1] - was[1]) > JUMP * (box[2] - box[0]):
                self.jumps += 1
        return whole

    def nothing(self, now=None):
        """No face in a picture."""
        self._seen_t = time.monotonic() if now is None else now

    # -- camera thread -------------------------------------------------- #

    def step(self, now=None, setting=None):
        """The window for the next picture, or None: view not enlarged."""
        now = time.monotonic() if now is None else now
        home = window(*(get() if setting is None else setting))
        if self._win is None:
            if home == WHOLE:
                return None
            # Switched on: the face is being tracked in the whole picture,
            # so begin there.
            self.reset()
            self._win, self._lost_t = WHOLE, now
            return WHOLE
        if home == WHOLE and self._win == WHOLE:
            self.reset()
            return None
        face = self._face
        t = self._seen_t
        if face is None:
            self._check_t = None                # reset meanwhile
        if self._check_t is not None:
            if same(face[2], home) and face[0] is not None:
                self._check_t = None            # there is one: its window
            elif t - self._check_t < CHECK_S:
                return home
            else:
                self._check_t = None
                self._win = self._away
                self._was, self._lost_t = False, t
                return self._win
        fresh = (face is not None and face[0] is not None
                 and t - face[0] < FACE_FRESH_S)
        if fresh:
            if not self._was:
                # Found (again): the tracker goes on from this window.
                self._win = face[2]
            self._win = self._tracking(now, home, face[1])
        else:
            if self._was:
                self._lost_t = t
            self._win = self._searching(t, home, face)
        self._was = fresh
        return self._win

    def _tracking(self, now, home, box):
        if holds(home, box,
                 MARGIN_OUT if self._away is None else MARGIN_IN):
            self._away = None
            self._own = box[2] - box[0]
            return glide(self._win, home)
        # The face is not (quite) where the window was set.
        if self._away is None:
            self._looks = 0
            self._next_check = now + CHECK_FIRST_S
        if (self._away is None or self._away_for != home
                or not holds(self._away, box)):
            self._away_for = home
            self._away = around(box, home[2])
        if (now >= self._next_check and home != WHOLE
                and same(self._win, self._away)):
            own = (self._own is None or OWN_SIZE[0]
                   < (box[2] - box[0]) / self._own < OWN_SIZE[1])
            if own and middle_in(home, box):
                # It is there, only too large for the window (high rates).
                self._next_check = now + CHECK_FIRST_S
                return self._away
            # Is there a face where the window was set after all?
            self._looks += 1
            more = self._looks - (CHECK_OFTEN if own else CHECK_OFTEN_OTHER)
            self._next_check = now + min(
                CHECK_MAX_S, CHECK_GAP_S * 2 ** min(8, max(0, more)))
            self._check_t = now
            return home
        return glide(self._win, self._away)

    def _searching(self, t, home, face):
        lost = max(0.0, t - self._lost_t)
        cut_off = face is not None and face[0] is None
        if not cut_off:
            if lost < STAY_S:
                return self._win
            lost -= STAY_S
        places = [home, WHOLE]
        if face is not None and lost < LAST_SEEN_S and not holds(
                home, face[1], MARGIN_OUT):
            places.insert(0 if cut_off else 1, around(face[1], home[2]))
        if home != WHOLE and lost >= SCAN_AFTER_S:
            places.append(scan_part(home[2], int(
                lost / (SEARCH_S * (len(places) + 1)))))
        return places[int(lost / SEARCH_S) % len(places)]


viewer = Viewer()


# --------------------------------------------------------------------- #
#  The camera's larger picture
# --------------------------------------------------------------------- #

class Large:
    """Whether a camera is to be opened at a larger picture size. Every
    way it can go wrong ends with the camera opened as usual (the view is
    then enlarged from the smaller picture):

      * the app or the PC went down while it was opened that way for the
        first time ("try" still saved), or an open hung (HANG_S)
                                                     -> never again ("no")
      * the camera has no larger picture, or only a crawling one -> "no"
      * the open was given up, the picture came too slowly, the camera
        had to be recovered twice, or it opened only as usual three times
        (once can happen while another program lets go of it)
                                                     -> not in this session

    Changing the rate on the Home page clears all of it."""

    def __init__(self):
        self._lock = threading.Lock()
        self._state = None        # {key: "try" | "ok" | "no"}, as saved
        self._open = {}           # key: timer of an open not back yet
        self._off = set()         # not in this session
        self._trouble = {}        # key: recoveries while large
        self._closed = {}         # key: [did not open that way just now,
                                  #       how often it then did as usual]

    def _states(self):
        if self._state is None:
            d = _saved(LARGE_STATE)
            # Left behind by a run that did not survive it.
            hit = [k for k, v in d.items() if v == "try"]
            self._state = d
            for k in hit:
                logger.warning("the larger picture of %s was being tried "
                               "when the app went down - not used", k)
                self._put(k, "no")
        return self._state

    def _put(self, key, value):
        d = dict(self._state or {})
        if d.get(key) == value:
            return
        if value is None:
            d.pop(key, None)
        else:
            d[key] = value
        self._state = d
        try:
            from src.config_manager import ConfigManager
            ConfigManager().write_app_setting(LARGE_STATE, d)
        except Exception as e:
            logger.error("camera size note not saved: %s", e)

    def wanted(self, key):
        """Is this camera to be opened at a larger size now?"""
        if not key or not is_on(key):
            return False
        with self._lock:
            state = self._states().get(key)
            # The first time leaves a note ("try"): not without one.
            return (key not in self._off and state != "no"
                    and (state == "ok" or _can_save()))

    def begin(self, key):
        """About to open: False = open it as usual."""
        if not self.wanted(key):
            return False
        with self._lock:
            if key in self._open:
                logger.warning("the larger picture of %s is still being "
                               "opened - opening it as usual", key)
                self._off.add(key)
                return False
            if self._state.get(key) != "ok":
                self._put(key, "try")
            timer = threading.Timer(HANG_S, self._hangs, (key,))
            timer.daemon = True
            self._open[key] = timer
            timer.start()
        return True

    def _hangs(self, key):
        """The camera may answer again only after the app was restarted:
        it must not hang there again."""
        with self._lock:
            if key in self._open:
                logger.error("the larger picture of %s has not opened after "
                             "%.0f s - not used any more", key, HANG_S)
                self._off.add(key)
                self._put(key, "no")

    def end(self, key, result):
        """How it went: "ok", "none" (no larger picture, or a crawling
        one), "slow" (this time), "closed" (did not open at all)."""
        with self._lock:
            timer = self._open.pop(key, None)
            if timer is not None:
                timer.cancel()
            if result == "closed":
                self._closed.setdefault(key, [True, 0])[0] = True
            else:
                self._closed.pop(key, None)
            if result == "ok":
                self._put(key, "ok")
            elif result == "none":
                self._put(key, "no")
            else:
                if self._state.get(key) == "try":
                    self._put(key, None)
                if result == "slow":
                    self._off.add(key)

    def usual_works(self, key):
        """The camera just opened at its usual size: if it did not at the
        larger one right before, again and again, it is not merely busy."""
        with self._lock:
            c = self._closed.get(key)
            if c is not None and c[0]:
                c[0] = False
                c[1] += 1
                if c[1] >= 3:
                    self._closed.pop(key)
                    self._off.add(key)

    def trouble(self, key, why):
        """The camera had to be recovered, or crawled, while large. True:
        open it as usual from now on."""
        with self._lock:
            n = self._trouble[key] = self._trouble.get(key, 0) + 1
            if n < 2:
                return False
            self._off.add(key)
        logger.warning("%s with the larger picture of %s again - using the "
                       "usual size", why, key)
        return True

    def retry(self, key):
        with self._lock:
            self._off.discard(key)
            self._trouble.pop(key, None)
            self._closed.pop(key, None)
            timer = self._open.pop(key, None)
            if timer is not None:
                timer.cancel()
            if self._states().get(key) == "no":
                self._put(key, None)


def _can_save():
    """False in the sign-in screen copy, whose settings are read only."""
    try:
        from src.config_manager import ConfigManager
        return bool(ConfigManager.CAN_SAVE)
    except Exception:
        return False


large = Large()


def large_wanted(cam_id):
    """Is camera `cam_id` going to be opened at a larger size?"""
    try:
        from src.utils import camera_names
        return large.wanted(camera_names.camera_key(cam_id))
    except Exception:
        return False
