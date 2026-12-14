"""Head-pose compensation for gesture sensitivity.

Turning or tilting the head changes what the face-mesh model reads for an
expression it is NOT making: with the head turned right, "mouth to the
left" (mouthLeft) reads higher at rest, so that gesture fires too easily,
and turning the other way makes it harder. This learns, for every
blendshape, how its RESTING value moves with the head's yaw / pitch /
roll, and takes that pose-driven part back out before the gesture
thresholds see the value.

Learning is automatic and continuous. Per blendshape it fits a low
quantile (TAU) of the value as a piecewise-linear function of the head
pose, relative to the user's usual pose:

    rest(pose) = a + sum over yaw/pitch/roll of
                 (b+ * max(d, 0) + b- * max(-d, 0)),  d = pose - usual

A low quantile follows the face at rest and ignores the short spikes of
deliberate gestures. Separate slopes for each direction cope with values
that sit on the 0 floor on one side. The fit is an online pinball-loss
(quantile) regression, one cheap vector update per new frame.

The correction is strength x (rest(pose) - rest(usual)): the value is put
back where it would be at the usual pose. Strength 0 = off (the model
still learns, so turning it on works at once). Only the gesture path
(Keybinder) uses it; gaze tracking reads the raw eye blendshapes.

The model is per person / camera position, not per profile, so it lives
in one file under the user data folder and survives restarts.
"""
import json
import logging
import math
import os
import time

import numpy as np

logger = logging.getLogger("PoseComp")

CONFIG_KEY = "gesture_pose_comp"     # profile setting, 0-100 (%)
INVERT_KEY = "gesture_pose_comp_invert"   # profile setting, bool
STRENGTH_MAX = 100

TAU = 0.25                 # quantile fitted (low = resting value)
LR_A = 0.004               # learning rate: intercept
LR_B = 0.05                # learning rate: slopes
SLOPE_LIMIT = 4.0          # |value change per radian|, sanity bound
USUAL_ALPHA = 1.0 / 18000  # usual-pose EMA per frame (~10 min at 30 fps)
SAVE_EVERY_S = 60.0
N_FEAT = 7                 # 1, yaw+, yaw-, pitch+, pitch-, roll+, roll-
FILE_NAME = "pose_comp.json"
POSE_DEADZONE = 0.02       # rad (~1 deg) of pose wobble ignored
POSE_SMOOTH = 0.25         # pose EMA per call (~0.15 s at 30 Hz)
SHIFT_EASE = 0.2           # correction eases toward its target per call
ACTIVE_MARGIN = 0.06       # above rest by this much = gesture being made
VERSION = 2   # 2: angles against the line of sight (old models dropped)


def head_angles(M):
    """(yaw, pitch, roll) in radians of the face AS THE CAMERA SEES IT,
    from MediaPipe's facial transformation matrix, or None.

    Not the bare head rotation: what shifts the blendshapes is the angle
    between the face and the line of sight from the camera, and that
    changes when the head moves sideways or up/down as well as when it
    turns. The rotation alone (relative to the camera's axis) missed the
    moves - a head shifted left without turning reads "straight", yet the
    camera sees it from the side - so the correction was right for turns
    and wrong, even reversed, for shifts. Here the facing direction is
    measured against the camera-to-face direction (the matrix's
    translation) instead. Facing the camera from anywhere in the picture
    reads 0.
    """
    if M is None:
        return None
    try:
        A = np.asarray(M, dtype=np.float64)
        R = A[:3, :3]
        U, _, Vt = np.linalg.svd(R)
        R = U @ Vt
        f = R @ np.array([0.0, 0.0, 1.0])      # facing direction
        side = R @ np.array([1.0, 0.0, 0.0])   # the face's left-right axis
        t = A[:3, 3]
        n = float(np.linalg.norm(t))
        # Direction from the face back toward the camera. MediaPipe's
        # face sits at negative z in front of a camera at the origin, so
        # that is -t; the sign is taken from the data so a flipped
        # convention cannot invert it.
        v = -t / n if n > 1e-6 else np.array([0.0, 0.0, 1.0])
        if float(f @ v) < 0:
            v = -v
        # A frame whose z axis is the line of sight.
        up = np.array([0.0, 1.0, 0.0])
        x = np.cross(up, v)
        nx = float(np.linalg.norm(x))
        if nx < 1e-6:
            return None
        x /= nx
        y = np.cross(v, x)

        def _asin(val):
            return math.asin(max(-1.0, min(1.0, float(val))))
        return _asin(f @ x), _asin(f @ y), _asin(side @ y)
    except Exception:
        return None


class PoseComp:
    def __init__(self, n_shapes: int):
        self.n = n_shapes
        self.theta = np.zeros((n_shapes, N_FEAT))
        self.usual = None              # np.array([yaw, pitch, roll])
        self.frames = 0
        self._pose_s = None            # smoothed angles for correct()
        self._shift = None             # correction currently applied
        self._last_save = time.monotonic()
        self._dirty = False
        self._path = None
        self._load()

    # -- persistence --------------------------------------------------- #

    def _file(self):
        if self._path is None:
            try:
                from src import paths
                self._path = os.path.join(str(paths.user_data_dir()),
                                          FILE_NAME)
            except Exception:
                self._path = ""
        return self._path

    def _load(self):
        p = self._file()
        if not p or not os.path.exists(p):
            return
        try:
            with open(p, encoding="utf-8") as f:
                d = json.load(f)
            th = np.asarray(d.get("theta"), dtype=np.float64)
            if d.get("version") == VERSION and th.shape == self.theta.shape \
                    and np.all(np.isfinite(th)):
                self.theta = th
                u = d.get("usual")
                if u is not None and len(u) == 3:
                    self.usual = np.asarray(u, dtype=np.float64)
                self.frames = int(d.get("frames", 0))
                logger.info("pose compensation model loaded (%d frames "
                            "learned)", self.frames)
        except Exception as e:
            logger.warning("pose compensation model not loaded: %s", e)

    def save(self):
        p = self._file()
        if not p or not self._dirty:
            return
        try:
            tmp = p + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"version": VERSION,
                           "theta": self.theta.round(5).tolist(),
                           "usual": (None if self.usual is None
                                     else self.usual.round(5).tolist()),
                           "frames": self.frames}, f)
            os.replace(tmp, p)
            self._dirty = False
        except Exception as e:
            logger.warning("pose compensation model not saved: %s", e)

    # -- per frame ----------------------------------------------------- #

    @staticmethod
    def _features(d):
        # Pose deviations inside POSE_DEADZONE count as none: a degree of
        # wobble is noise, not a turn.
        d = np.sign(d) * np.maximum(np.abs(d) - POSE_DEADZONE, 0.0)
        return np.array([1.0,
                         max(d[0], 0.0), max(-d[0], 0.0),
                         max(d[1], 0.0), max(-d[1], 0.0),
                         max(d[2], 0.0), max(-d[2], 0.0)])

    def learn(self, raw, angles):
        """One new frame: raw blendshape values (n,), head angles."""
        pose = np.asarray(angles, dtype=np.float64)
        if self.usual is None:
            self.usual = pose.copy()
        else:
            self.usual += (pose - self.usual) * USUAL_ALPHA
        x = self._features(pose - self.usual)
        r = np.asarray(raw, dtype=np.float64)
        pred = self.theta @ x
        # d(pinball loss)/d(pred): -TAU above the fit, 1-TAU below it.
        g = np.where(r >= pred, -TAU, 1.0 - TAU)
        lr = np.full(N_FEAT, LR_B)
        lr[0] = LR_A
        self.theta -= (g[:, None] * x[None, :]) * lr[None, :]
        np.clip(self.theta[:, 1:], -SLOPE_LIMIT, SLOPE_LIMIT,
                out=self.theta[:, 1:])
        self.frames += 1
        self._dirty = True
        now = time.monotonic()
        if now - self._last_save >= SAVE_EVERY_S:
            self._last_save = now
            self.save()

    def correct(self, raw, angles, strength):
        """raw (n,) -> values with the pose-driven part removed. strength
        is -1..1; negative applies the correction the other way round
        (the "Reverse the correction" option).

        Kept steady on purpose (a jumpy correction made held gestures
        flicker on and off around their threshold):
          * the head angles are smoothed (POSE_SMOOTH) and the per-frame
            correction eased in (SHIFT_EASE) - the pose estimate jitters
            by a degree or so from frame to frame;
          * while a gesture is being made (value well above its learned
            resting level) its correction is held where it was: making
            the expression changes the face mesh, which moves the
            estimated head pose, which would otherwise move the
            correction under the very gesture being held."""
        if strength == 0 or self.usual is None:
            self._shift = None
            return raw
        a = np.asarray(angles, dtype=np.float64)
        if self._pose_s is None:
            self._pose_s = a.copy()
        else:
            self._pose_s += (a - self._pose_s) * POSE_SMOOTH
        x = self._features(self._pose_s - self.usual)
        target = self.theta[:, 1:] @ x[1:]
        r = np.asarray(raw, dtype=np.float64)
        if self._shift is None or self._shift.shape != target.shape:
            self._shift = target.copy()
        else:
            rest = self.theta @ x
            active = r > rest + ACTIVE_MARGIN
            eased = self._shift + (target - self._shift) * SHIFT_EASE
            self._shift = np.where(active, self._shift, eased)
        return np.clip(r - strength * self._shift, 0.0, 1.0)


_inst = None


def instance(n_shapes: int) -> PoseComp:
    global _inst
    if _inst is None or _inst.n != n_shapes:
        _inst = PoseComp(n_shapes)
    return _inst
