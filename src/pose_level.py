"""Keep the gesture values the same whichever way the head faces.

User request 2026-11-30: "右を向いても左を向いてもメーターの値が変わらないように"
(the meter should not change when looking right or left).

How it works
------------
For every blendshape, this learns the value the face shows AT REST at
each head direction. The table is a grid over yaw x pitch with cells of
CELL_DEG degrees. Each cell keeps a low quantile (TAU) of that cell's
values, updated online. A low quantile follows the resting face and is
not pulled up by the short deliberate gestures in between. While a bound
gesture is being made (its value is above half its firing level), that
gesture's samples are left out.

The correction moves each value back to what it would read at the user's
usual direction (the cell seen most often):

    out = raw - strength x (rest(now) - rest(usual))

rest(now) is read bilinearly from the four nearest cells that have enough
samples (MIN_COUNT). If none of them do, the nearest such cell within
NEAREST_CELLS is used. If there is none at all, nothing is corrected.

This differs from the older attempts:
  * pose_comp.py fitted a piecewise-linear model and measured the head
    against a 10-minute moving "usual pose". When the user sat turned for
    a while, that reference moved, and the correction then went the wrong
    way. Here the reference is the cell seen most often over the whole
    history, and the table is free-form (any shape of dependence).
  * head_motion_gate.py only removes changes made WHILE the head moves,
    and fades them out again. A direction that is held keeps its bias.

Learning always runs (on or off), so turning it on works at once. The
table is per person / camera position, so it is shared by all profiles
and saved under the user data folder, one file per camera since dist291
(2026-12-03 "補正値をカメラごとに保存"): pose_level_<camera>.npz. The
table saved before that (pose_level.npz) goes to the first camera seen.
reset_current() forgets the table of the camera in use (Advanced page,
2026-12-03 "自動向き補正にもリセットボタン追加").
"""
import glob
import logging
import os
import re
import time

import numpy as np

logger = logging.getLogger("PoseLevel")

CONFIG_KEY = "gesture_pose_level"   # profile setting: > 0 = on (100% since
                                    # 2026-12-14), 0 = off
OFF_KEY = "gesture_pose_level_off"  # {gesture: True}: not corrected
STRENGTH_MAX = 150

CELL_DEG = 2.5
YAW_RANGE = (-45.0, 45.0)
PITCH_RANGE = (-60.0, 40.0)
TAU = 0.25            # quantile kept per cell (low = resting value)
ETA = 0.01            # quantile step, in units of the shape's spread
                      # (replay 2026-11-30: 0.01 cut the yaw spread of every
                      # bound gesture; 0.1 / 0.3 made Close left eye worse)
SCALE_MIN = 1e-4      # smallest spread used for the step
MIN_COUNT = 120       # samples before a cell is trusted (~2 s)
NEAREST_CELLS = 3     # fallback search radius, in cells
ANGLE_SMOOTH = 0.3    # EMA per new frame on the angles
ACTIVE_FRACTION = 0.5 # a bound gesture above this x its level: not learned
COUNT_DECAY = 0.999   # per save (~1/min): old habits fade over ~a day of use
SAVE_EVERY_S = 60.0
REF_EVERY_S = 5.0
REF_HYSTERESIS = 1.2  # a new usual direction must be seen this x more often
SHIFT_TAU = 0.3       # s; the correction glides, so the meter never jumps
                      # (2026-12-01 "各種補正でメーターチラつく")
FILE_NAME = "pose_level.npz"
VERSION = 1

NY = int(round((YAW_RANGE[1] - YAW_RANGE[0]) / CELL_DEG))
NP = int(round((PITCH_RANGE[1] - PITCH_RANGE[0]) / CELL_DEG))


def _cell_pos(yaw_deg, pitch_deg):
    """Continuous grid position: cell i covers [i, i+1), centre i+0.5."""
    return ((yaw_deg - YAW_RANGE[0]) / CELL_DEG,
            (pitch_deg - PITCH_RANGE[0]) / CELL_DEG)


def _cam_file_name(cam):
    return "pose_level_%s.npz" % re.sub(r"[^0-9A-Za-z_-]+", "_", cam)


class PoseLevel:
    def __init__(self, n_shapes: int, cam: str = ""):
        self.n = n_shapes
        self.cam = cam or ""
        self.est = np.zeros((NY, NP, n_shapes), dtype=np.float64)
        self.cnt = np.zeros((NY, NP), dtype=np.float64)
        self.scale = np.full(n_shapes, 0.01, dtype=np.float64)
        self._ang = None
        self._ref = None           # (iy, ip) of the usual direction
        self._ref_ts = 0.0
        self._shift = None         # smoothed correction actually applied
        self._shift_t = None
        self._last_save = time.monotonic()
        self._dirty = False
        self._path = None
        self._load()

    # -- persistence --------------------------------------------------- #

    def _file(self):
        if self._path is None:
            try:
                from src import paths
                d = str(paths.user_data_dir())
                if not self.cam:
                    self._path = os.path.join(d, FILE_NAME)
                else:
                    self._path = os.path.join(d, _cam_file_name(self.cam))
                    self._adopt_legacy(d)
            except Exception:
                self._path = ""
        return self._path

    def _adopt_legacy(self, d):
        """The table from before per-camera files becomes this camera's,
        when no camera has one yet."""
        old = os.path.join(d, FILE_NAME)
        if (os.path.exists(self._path) or not os.path.exists(old)
                or glob.glob(os.path.join(d, "pose_level_*.npz"))):
            return
        try:
            os.replace(old, self._path)
            logger.info("pose level: earlier table kept for camera %s",
                        self.cam)
        except Exception as e:
            logger.warning("pose level: earlier table not moved: %s", e)

    def _load(self):
        p = self._file()
        if not p or not os.path.exists(p):
            return
        try:
            with np.load(p) as d:
                if (int(d["version"]) == VERSION
                        and d["est"].shape == self.est.shape
                        and d["cnt"].shape == self.cnt.shape):
                    self.est = d["est"].astype(np.float64)
                    self.cnt = d["cnt"].astype(np.float64)
                    self.scale = d["scale"].astype(np.float64)
                    logger.info("pose level table loaded (%d cells learned,"
                                " camera %s)",
                                int((self.cnt >= MIN_COUNT).sum()),
                                self.cam or "-")
        except Exception as e:
            logger.warning("pose level table not loaded: %s", e)

    def save(self):
        p = self._file()
        if not p or not self._dirty:
            return
        try:
            self.cnt *= COUNT_DECAY
            tmp = p + ".tmp.npz"
            np.savez_compressed(tmp, version=VERSION,
                                est=self.est.astype(np.float32),
                                cnt=self.cnt.astype(np.float32),
                                scale=self.scale)
            os.replace(tmp, p)
            self._dirty = False
        except Exception as e:
            logger.warning("pose level table not saved: %s", e)

    def reset(self):
        """Forget everything learned (this camera)."""
        self.est[:] = 0.0
        self.cnt[:] = 0.0
        self.scale[:] = 0.01
        self._ref = None
        self._shift = None
        self._shift_t = None
        self._dirty = False
        p = self._file()
        try:
            if p and os.path.exists(p):
                os.remove(p)
        except Exception as e:
            logger.warning("pose level table not removed: %s", e)
        logger.info("pose level table reset (camera %s)", self.cam or "-")

    def learned_cells(self):
        return int((self.cnt >= MIN_COUNT).sum())

    # -- per frame ----------------------------------------------------- #

    def _smooth(self, angles):
        a = np.degrees(np.asarray(angles[:2], dtype=np.float64))
        if self._ang is None:
            self._ang = a
        else:
            self._ang = self._ang + ANGLE_SMOOTH * (a - self._ang)
        return self._ang

    def learn(self, raw, angles, active_idx=None, active_thr=None):
        """One new frame. `active_idx` / `active_thr`: bound gestures and
        their raw firing levels; a gesture being made is not learned."""
        yaw, pitch = self._smooth(angles)
        fy, fp = _cell_pos(yaw, pitch)
        iy, ip = int(np.floor(fy)), int(np.floor(fp))
        if not (0 <= iy < NY and 0 <= ip < NP):
            return
        v = np.clip(np.asarray(raw, dtype=np.float64), 0.0, 1.0)
        use = np.ones(self.n, dtype=bool)
        if active_idx is not None and len(active_idx):
            use[active_idx] = v[active_idx] < (
                np.asarray(active_thr, dtype=np.float64) * ACTIVE_FRACTION)
        e = self.est[iy, ip]
        if self.cnt[iy, ip] <= 0:
            e[:] = v
        else:
            step = ETA * np.maximum(self.scale, SCALE_MIN)
            upd = step * (TAU - (v < e))
            e[use] += upd[use]
            self.scale[use] += 0.001 * (np.abs(v - e)[use] - self.scale[use])
        self.cnt[iy, ip] += 1.0
        self._dirty = True
        now = time.monotonic()
        if now - self._last_save >= SAVE_EVERY_S:
            self._last_save = now
            self.save()

    def _usual(self):
        now = time.monotonic()
        if self._ref is None or now - self._ref_ts >= REF_EVERY_S:
            self._ref_ts = now
            if self.cnt.max() >= MIN_COUNT:
                best = np.unravel_index(int(self.cnt.argmax()),
                                        self.cnt.shape)
                # Keep the old reference unless the new one clearly wins:
                # a swap between two close cells moved every value at once.
                if (self._ref is None or self.cnt[self._ref] < MIN_COUNT
                        or self.cnt[best] > REF_HYSTERESIS
                        * self.cnt[self._ref]):
                    self._ref = best
            else:
                self._ref = None
        return self._ref

    def rest_at(self, yaw_deg, pitch_deg):
        """Learned resting values at a direction, or None if unknown."""
        fy, fp = _cell_pos(yaw_deg, pitch_deg)
        # Bilinear over the four nearest cell centres.
        gy, gp = fy - 0.5, fp - 0.5
        y0, p0 = int(np.floor(gy)), int(np.floor(gp))
        ty, tp = gy - y0, gp - p0
        acc = np.zeros(self.n)
        wsum = 0.0
        for dy, wy in ((0, 1.0 - ty), (1, ty)):
            for dp, wp in ((0, 1.0 - tp), (1, tp)):
                y, p = y0 + dy, p0 + dp
                w = wy * wp
                if (w > 0 and 0 <= y < NY and 0 <= p < NP
                        and self.cnt[y, p] >= MIN_COUNT):
                    acc += w * self.est[y, p]
                    wsum += w
        if wsum > 0.05:
            return acc / wsum
        # Nearest trusted cell.
        cy, cp = int(np.floor(fy)), int(np.floor(fp))
        best, bd = None, None
        for y in range(max(0, cy - NEAREST_CELLS),
                       min(NY, cy + NEAREST_CELLS + 1)):
            for p in range(max(0, cp - NEAREST_CELLS),
                           min(NP, cp + NEAREST_CELLS + 1)):
                if self.cnt[y, p] >= MIN_COUNT:
                    d = (y - cy) ** 2 + (p - cp) ** 2
                    if bd is None or d < bd:
                        best, bd = (y, p), d
        return None if best is None else self.est[best].copy()

    def correct(self, raw, strength):
        """Values put back to the usual direction (uses the angles of the
        last learn() call). Call once per new frame. Unchanged when
        nothing is known yet.

        The shift glides to its target with time constant SHIFT_TAU: a
        switch to the nearest-cell fallback, a cell becoming trusted, or a
        new usual direction used to move the value in one step, which
        showed as flicker on the meter."""
        if strength <= 0 or self._ang is None:
            self._shift = None
            return raw
        target = None
        ref = self._usual()
        if ref is not None:
            now_rest = self.rest_at(self._ang[0], self._ang[1])
            if now_rest is not None:
                target = float(strength) * (now_rest - self.est[ref])
        if target is None:
            if self._shift is None:
                return raw
            target = np.zeros_like(self._shift)   # fade out, not a jump
        now = time.monotonic()
        if self._shift is None or self._shift.shape != target.shape:
            self._shift = np.array(target, dtype=np.float64)
        else:
            dt = min(0.5, max(0.0, now - (self._shift_t or now)))
            a = 1.0 - np.exp(-dt / SHIFT_TAU)
            self._shift += a * (target - self._shift)
        self._shift_t = now
        return np.clip(np.asarray(raw, dtype=np.float64) - self._shift,
                       0.0, 1.0)


_instances = {}     # camera key -> PoseLevel
_current = None


def _cam():
    try:
        from src.utils import camera_names
        return camera_names.current_key() or ""
    except Exception:
        return ""


def instance(n_shapes: int) -> PoseLevel:
    """The table of the camera in use."""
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
    """Forget the table of the camera in use (the Advanced page's reset
    button). Works before the first frame too: the saved file goes."""
    inst = _current
    if inst is not None and inst.cam == _cam():
        inst.reset()
        return
    PoseLevel(1, _cam()).reset()
