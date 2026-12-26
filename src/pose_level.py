"""Keep the gesture values the same whichever way the head faces.

User request 2026-11-30: "右を向いても左を向いてもメーターの値が変わらないように"
(the meter should not change when looking right or left).

How it works (since 2026-12-25 "向き補正の学習不具合の修正")
------------
A value at rest, in the units of the meter (below), is taken to be

    level + part(head direction)

The level drifts, and jumps, by itself: on 2026-12-25 Mouth left went back
and forth between two levels 98 times in 49 minutes, with the head still
and the light steady. Only `part` is learned, and only from what changes
within a second or two while the head turns: the level is followed with the
time constant LEVEL_S and taken off, from the value and from the direction
alike, and what is left is fitted by least squares. `part` has a value at
nodes STEP_DEG apart (yaw x pitch) and is linear in between; only the nodes
the head has been at are in use. Neighbouring nodes hold each other with the
weight PRIOR: little evidence gives little correction, and a node just
reached reads as those next to it. A jump of the level counts as CLIP x the
usual change at most.

    out = value - proven x (part(now) - part averaged over the time spent
                            anywhere)

"proven" (0 .. 1, for each gesture) is how far the changes that `part`
foretold at the last turns of the head came true, each one judged before it
is learned from. A correction that is wrong, or tells nothing, fades out by
itself within a few turns, however it came to be learned.

The units of the meter: a value as the response curve of its gesture shows
it (x, x^0.25 or x^4; each value is learned in all three, as the curve can
be changed).

While a gesture is being made (AutoThresh.made) what is taken off its value
stays as it is: raising the eyebrows also moves the face pose the camera
sees, and the correction took a part of the raise for a turn of the head.

Nothing is learned while a gesture is being input (AutoThresh.busy; for
half a minute at most: a resting value over its threshold looks like an
input, and must not stop the learning).

Until dist337 the values were learned as they come from the model, a single
turn outweighed PRIOR (then 5), and nothing was checked (2026-12-26
"視線ジャンプ 値がまったく取得できない"). Mouth right on the fast curve reads
0.0002 at rest and 0.01 when made. Half an hour with hands in front of the
face and unusual turns of the head had left 0.05 in the table for one
direction, the usual one of the hours after it: that was taken off, the
value was 0 whatever the user did, and no sensitivity could help. Replayed
over 5.3 hours of use, clear presses caught / false ones an hour:

                       none        dist337     now
    Raise left eyebrow 92% / 16    75% / 27    89% / 8
    Mouth right        94% / 89    87% / 26    96% / 39
    Close left eye     90% / 10    90% / 13    91% / 9

With a table spoiled on purpose every half hour: 82%, 93% and 91%. The other
gestures hardly change (everyday turns are small, and explain 3-20% of what
a resting value does). A wide turn that always moves a value is half learned
after about 20 turns.

Until dist333 each 2.5 degree cell kept a low quantile of the values seen
there, but for those above half the raw level the gesture fires at. That was
wrong in two ways:
  * a resting value above that half was never learned: at the thresholds of
    2026-12-25 88% of the resting frames of Raise left eyebrow and 47% of
    Close left eye (recording of 2026-11-30);
  * whatever the level did while the head was at one cell was taken for a
    matter of that direction. With the values of 2026-12-25 and unrelated
    head movement the table moved Raise left eyebrow by 36-73% of the way to
    its threshold and Mouth left by 12-35% (sd); now 4-10% and 2-4%. Only
    learning every resting value, the table as it was, was no better.

The older attempts: pose_comp.py (one fitted model, measured against a
moving "usual pose": sometimes corrected the wrong way), head_motion_gate.py
(took off only what changed WHILE the head moved, and faded it out again).

Learning always runs (on or off), so turning it on works at once. What is
learned is per person / camera position, so it is shared by all profiles and
saved under the user data folder, one file per camera since dist291
(2026-12-03 "補正値をカメラごとに保存"): pose_level_<camera>.npz.
reset_current() forgets that of the camera in use (Advanced page, 2026-12-03
"自動向き補正にもリセットボタン追加").
"""
import functools
import logging
import os
import re
import threading
import time

import numpy as np

logger = logging.getLogger("PoseLevel")

CONFIG_KEY = "gesture_pose_level"   # profile setting: > 0 = on (100% since
                                    # 2026-12-14), 0 = off
OFF_KEY = "gesture_pose_level_off"  # {gesture: True}: not corrected

STEP_DEG = 5.0
YAW_RANGE = (-45.0, 45.0)
PITCH_RANGE = (-60.0, 40.0)
ANGLE_SMOOTH = 0.5    # EMA per new frame on the angles (about as late as
                      # the values, which facemesh.py smooths)
LEVEL_S = 1.5
GAP_S = 3.0           # nothing learned for longer: the level starts anew
FPS = 28.0            # evidence is counted in frames at this rate
PRIOR = 100.0         # ... and the hold between two nodes weighs as many
                      # (5 until dist337)
PROOF = 150.0         # the doubt that what was foretold has to outweigh,
PROOF_MAX = 3000.0    # ... and how much of it is remembered (both in frames
                      # x (change foretold / usual change)^2)
SEEN_MIN = 1.0        # nodes seen for fewer frames (a wrong angle) are not
                      # saved
CLIP = 3.0
NOISE_S = 18.0        # time constant of the usual change of each value
NOISE_MIN = 1e-5
SOLVE_EVERY_S = 1.0   # up to SOLVE_NODES nodes; more: less often, by the
SOLVE_NODES = 100     # square (0.3 ms for 64 nodes, 40 ms for all 399)
SHIFT_TAU = 0.1       # s; the correction glides, so the meter never jumps
                      # (2026-12-01 "各種補正でメーターチラつく")
SAVE_EVERY_S = 60.0
DECAY = 0.999         # per save: half forgotten after 11 hours of use
VERSION = 3           # 1: the table until dist333, 2: raw units, dist337

# The units the values are learned in: value ** power for each response curve
# of the gestures (keybinder.CURVE_POWERS).
POWERS = (1.0, 0.25, 4.0)

NY = int(round((YAW_RANGE[1] - YAW_RANGE[0]) / STEP_DEG)) + 1
NP = int(round((PITCH_RANGE[1] - PITCH_RANGE[0]) / STEP_DEG)) + 1


def _nodes(yaw_deg, pitch_deg):
    """The four nodes around a direction and the weight of each."""
    y = min(max((yaw_deg - YAW_RANGE[0]) / STEP_DEG, 0.0), NY - 1.001)
    p = min(max((pitch_deg - PITCH_RANGE[0]) / STEP_DEG, 0.0), NP - 1.001)
    i, j = int(y), int(p)
    u, v = y - i, p - j
    k = i * NP + j
    return (np.array([k, k + 1, k + NP, k + NP + 1]),
            np.array([(1 - u) * (1 - v), (1 - u) * v, u * (1 - v), u * v]))


def _units(raw):
    """Every value in the units of each response curve, one after another."""
    v = np.clip(np.asarray(raw, dtype=np.float64), 0.0, 1.0)
    return np.concatenate([v ** p for p in POWERS])


def _locked(f):
    """The reset button calls from another thread than the frames."""
    @functools.wraps(f)
    def g(self, *args, **kw):
        with self._lock:
            return f(self, *args, **kw)
    return g


def _cam_file_name(cam):
    return "pose_level_%s.npz" % re.sub(r"[^0-9A-Za-z_-]+", "_", cam)


class PoseLevel:
    """look(), correct() and learn() are called once per new camera frame,
    in this order."""

    def __init__(self, n_shapes: int, cam: str = "", load=True):
        self.n = n_shapes
        self._n = n_shapes * len(POWERS)     # columns: see _units
        self.cam = cam or ""
        self._path = None
        self._lock = threading.RLock()
        self._clear()
        if load:
            self._load()

    def _clear(self):
        m = NY * NP
        self.A = np.zeros((m, m))            # the sums of the least squares
        self.B = np.zeros((m, self._n))
        self.seen = np.zeros(m)              # frames spent at each node
        self.noise = np.full(self._n, 1e-3)  # usual change of each value
        self.right = np.zeros(self._n)       # the changes foretold: how far
        self.tried = np.zeros(self._n)       # ... they came true, of how much
        self.part = np.zeros((m, self._n))
        self._usual = np.zeros(self._n)      # part, averaged over `seen`
        self._idx = np.zeros(0, dtype=int)   # the nodes in use
        self._hold = np.zeros((0, 0))        # ... and the hold between them
        self._ang = None
        self._ang_t = 0.0
        self._at = None                      # nodes and weights right now
        self._level = None                   # of each value,
        self._level_at = np.zeros(m)         # ... and of the node weights
        self._learn_t = None
        self._solve_t = 0.0
        self._shift = np.zeros(self._n)      # correction actually applied
        self._shift_t = None
        self._last_save = time.monotonic()
        self._dirty = False

    # -- persistence --------------------------------------------------- #

    def _file(self):
        if self._path is None:
            try:
                from src import paths
                self._path = os.path.join(
                    str(paths.user_data_dir()),
                    _cam_file_name(self.cam) if self.cam
                    else "pose_level.npz")
            except Exception:
                self._path = ""
        return self._path

    def _load(self):
        p = self._file()
        if not p or not os.path.exists(p):
            return
        try:
            with np.load(p) as d:
                if int(d["version"]) != VERSION:
                    logger.info("direction correction: learned anew "
                                "(camera %s)", self.cam or "-")
                    return
                ix = np.unique(np.array(d["nodes"], dtype=int))
                got = {k: np.array(d[k], dtype=np.float64)
                       for k in ("A", "B", "seen", "noise", "right",
                                 "tried")}
            m = len(ix)
            if not (0 < m and 0 <= ix[0] and ix[-1] < NY * NP
                    and got["A"].shape == (m, m)
                    and got["B"].shape == (m, self._n)
                    and got["seen"].shape == (m,)
                    and all(got[k].shape == (self._n,)
                            for k in ("noise", "right", "tried"))
                    and all(np.isfinite(x).all() for x in got.values())):
                raise ValueError("not a table of this kind")
            self.A[np.ix_(ix, ix)] = got["A"]
            self.B[ix] = got["B"]
            self.seen[ix] = got["seen"]
            self.noise = got["noise"]
            self.right = got["right"]
            self.tried = got["tried"]
            self._use(ix)
            logger.info("direction correction loaded: %d nodes, %.1f h "
                        "(camera %s)", m, self.seen.sum() / FPS / 3600.0,
                        self.cam or "-")
        except Exception as e:
            self._clear()
            logger.warning("direction correction not loaded: %s", e)

    @_locked
    def save(self):
        p = self._file()
        if not p or not self._dirty:
            return
        try:
            for x in (self.A, self.B, self.seen):
                x *= DECAY
            ix = self._idx[self.seen[self._idx] >= SEEN_MIN]
            if not len(ix):
                return
            tmp = p + ".tmp.npz"
            np.savez_compressed(tmp, version=VERSION, nodes=ix,
                                A=self.A[np.ix_(ix, ix)], B=self.B[ix],
                                seen=self.seen[ix], noise=self.noise,
                                right=self.right, tried=self.tried)
            os.replace(tmp, p)
            self._dirty = False
        except Exception as e:
            logger.warning("direction correction not saved: %s", e)

    @_locked
    def reset(self):
        """Forget everything learned (this camera)."""
        self._clear()
        p = self._file()
        try:
            if p and os.path.exists(p):
                os.remove(p)
        except Exception as e:
            logger.warning("direction correction not removed: %s", e)
        logger.info("direction correction reset (camera %s)",
                    self.cam or "-")

    # -- per frame ----------------------------------------------------- #

    @_locked
    def look(self, angles, now=None):
        """The head direction of a new frame: (yaw, pitch, ..) in rad."""
        now = time.monotonic() if now is None else now
        a = np.degrees(np.asarray(angles[:2], dtype=np.float64))
        if not np.isfinite(a).all():
            self._at = None
            return
        if self._ang is not None and 0.0 <= now - self._ang_t < 1.0:
            a = self._ang + ANGLE_SMOOTH * (a - self._ang)
        self._ang, self._ang_t = a, now
        self._at = _nodes(a[0], a[1])
        if not np.isin(self._at[0], self._idx).all():
            self._use(self._at[0])

    def _use(self, nodes):
        self._idx = ix = np.union1d(self._idx, nodes)
        y, p = np.divmod(ix, NP)
        near = np.abs(y[:, None] - y) + np.abs(p[:, None] - p) == 1
        # (Only differences count: the 0.001 puts the mean to 0.)
        self._hold = PRIOR * (np.diag(near.sum(1) + 0.001) - near)
        self._solve()

    def _solve(self):
        ix = self._idx
        self.part[ix] = np.linalg.solve(
            self.A[np.ix_(ix, ix)] + self._hold, self.B[ix])
        n = self.seen[ix].sum()
        self._usual = (self.seen[ix] @ self.part[ix] / n if n > 0
                       else np.zeros(self._n))

    @_locked
    def learn(self, raw, now=None):
        """Learn from a new frame (none with a gesture being input)."""
        if self._at is None:
            return
        now = time.monotonic() if now is None else now
        v = _units(raw)
        if not np.isfinite(v).all():
            return
        k, q = self._at
        gap = GAP_S + 1.0 if self._learn_t is None else now - self._learn_t
        self._learn_t = now
        if self._level is None or not 0.0 <= gap <= GAP_S:
            self._level = v
            self._level_at[:] = 0.0
            self._level_at[k] = q
            return
        dt = min(gap, 0.2)
        w = dt * FPS
        h = -self._level_at
        h[k] += q                       # the turn against the last seconds
        ix = self._idx[np.abs(h[self._idx]) > 1e-3]
        h = h[ix]
        change = v - self._level        # ... and the change of the values
        fit = h @ self.part[ix]
        lim = CLIP * self.noise
        off = np.clip(change - fit, -lim, lim)
        # Did what was foretold come true? (Not judged on more than twice
        # of it: one wild moment proves nothing.)
        per = w / (self.noise + NOISE_MIN) ** 2
        far = lim + 2.0 * np.abs(fit)
        self.right += per * fit * np.clip(change, -far, far)
        self.tried += per * fit * fit
        keep = np.minimum(1.0, PROOF_MAX / np.maximum(self.tried, 1e-9))
        self.right *= keep
        self.tried *= keep
        self.noise += (1.0 - np.exp(-dt / NOISE_S)) * (
            np.abs(off) + NOISE_MIN - self.noise)
        self.A[np.ix_(ix, ix)] += w * np.outer(h, h)
        self.B[ix] += w * np.outer(h, fit + off)
        self.seen[k] += w * q
        a = 1.0 - np.exp(-dt / LEVEL_S)
        self._level = self._level + a * change
        self._level_at *= 1.0 - a
        self._level_at[k] += a * q
        self._dirty = True
        if not 0.0 <= now - self._solve_t < SOLVE_EVERY_S * max(
                1.0, (len(self._idx) / SOLVE_NODES) ** 2):
            self._solve_t = now
            self._solve()
        if not 0.0 <= now - self._last_save < SAVE_EVERY_S:
            self._last_save = now
            self.save()

    @_locked
    def correct(self, raw, powers=None, hold=None, now=None):
        """The raw values as they would read at the usual direction (the
        head as of the last look()), corrected in the units of the meter:
        powers has the power of each one's response curve (None: linear).
        hold: True for those being made, whose shift stays. The shift
        glides to its target with the time constant SHIFT_TAU."""
        if self._at is None:
            return raw
        now = time.monotonic() if now is None else now
        k, q = self._at
        # Never more than the value has at rest: what a gesture adds to it
        # shows in full, whatever was learned.
        target = (0.0 if self._level is None else np.minimum(
            self.proven() * (q @ self.part[k] - self._usual), self._level))
        dt = 0.0 if self._shift_t is None else max(0.0, now - self._shift_t)
        self._shift_t = now
        step = (1.0 - np.exp(-dt / SHIFT_TAU)) * (target - self._shift)
        if hold is not None:
            step[np.tile(hold, len(POWERS))] = 0.0
        self._shift = self._shift + step
        p = (np.ones(self.n) if powers is None
             else np.asarray(powers, dtype=np.float64))
        shift = np.choose([POWERS.index(x) for x in p.tolist()],
                          self._shift.reshape(len(POWERS), self.n))
        v = np.clip(np.asarray(raw, dtype=np.float64), 0.0, 1.0)
        return np.clip(v ** p - shift, 0.0, 1.0) ** (1.0 / p)

    def proven(self):
        """How far the correction of each value is applied, 0 .. 1."""
        return np.clip(self.right / (self.tried + PROOF), 0.0, 1.0)


_instances = {}     # camera key -> PoseLevel
_current = None


def _cam():
    try:
        from src import camera_zoom
        from src.utils import camera_names
        cam = camera_names.current_key() or ""
        return cam + camera_zoom.tag() if cam else ""
    except Exception:
        return ""


def instance(n_shapes: int) -> PoseLevel:
    """What is learned for the camera in use."""
    global _current
    cam = _cam()
    inst = _instances.get(cam)
    if inst is None or inst.n != n_shapes:
        inst = _instances[cam] = PoseLevel(n_shapes, cam)
    if _current is not inst:
        if _current is not None:
            _current.save()          # keep what the last camera learned
        _current = inst
    return inst


def reset_current():
    """Forget what is learned for the camera in use (the Advanced page's
    reset button). Works before the first frame too: the saved file goes."""
    cam = _cam()
    (_instances.get(cam) or PoseLevel(0, cam, load=False)).reset()
