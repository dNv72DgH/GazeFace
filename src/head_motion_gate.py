"""Ignore expression changes that come with moving the head.

Turning, tilting or shifting the head changes what the face-mesh model
reads for expressions the user is not making. Instead of modelling that
(src/pose_comp.py, which learned a per-pose correction and turned out to
go the wrong way at times), this simply does not count any change in a
gesture value that happens WHILE the head is moving: such changes are
taken to come from the movement.

Per blendshape it keeps an offset. On every new frame, the change in the
raw value since the previous frame is added to the offset in proportion
to how fast the head is moving (0 when still, all of it above
SPEED_FULL), and the value used for gestures is raw - offset. So:
  * turn the head and hold it there: the reading that rose during the
    turn stays absorbed - no gesture;
  * turn back: the reading falls during the move, the offset with it;
  * keep the head still and make the expression: counted in full.
The offset fades (FADE_S) so a change absorbed by mistake - an expression
made while moving - cannot block that gesture for long.

Only the gesture path (Keybinder) uses it; gaze reads the raw values.
"""
import json
import logging
import math
import os
import threading
import time

import numpy as np

logger = logging.getLogger("HeadMotionGate")

CONFIG_KEY = "gesture_motion_ignore"     # profile setting, % of normal (100 = x1), 0 = off
STRENGTH_MAX = 10000                     # x100
# Strength k (= setting / 100). Up to x1 it scales how much of a change is
# absorbed, as before. Above x1 the gate gets stricter instead: the speed
# that counts as "moving" is divided by k, the per-frame cap is k times
# larger and absorbed offsets fade back up to FADE_MAX_MULT times slower.
FADE_MAX_MULT = 10.0
# Once a gesture has fired, the gate steps aside for it until it is
# released (its raw value falls under HOLD_RELEASE x its threshold): the
# raw value is passed through and nothing is absorbed. A drag moves the
# head the whole time it is held, and absorbing then let go of the button
# halfway; and with any offset left, a value hovering just above the
# threshold flickered on and off (sub-monitor meter blinking).
HOLD_RELEASE = 0.8


def strength_params(k):
    """(w scale, speed divisor, cap multiplier, fade multiplier) for a
    strength multiplier k."""
    k = max(0.0, float(k))
    kk = max(1.0, k)
    return min(1.0, k), kk, kk, min(FADE_MAX_MULT, kk)

ANGLE_SMOOTH = 0.2      # head-angle EMA per frame (pose jitter ~1 deg/frame)
SPEED_WINDOW_S = 0.25   # head speed = smoothed-angle travel over this long
# Tuned on a recorded session (2026-11-28, motion_gate_log.csv): the
# user's head moves within about +-6 deg left/right and 4 deg up/down,
# at most ~0.25 rad/s (p99 0.16), and the smoothed pose barely jitters.
# The first values (0.12-0.30) caught 2.4 % of frames and changed nothing.
# 0.04-0.10 halved how much of each gesture's resting value the head pose
# explains (e.g. Raise left eyebrow R^2 0.49 -> 0.27, Mouth left 0.13 ->
# 0.04) and kept 82-99 % of the gesture peaks; lower started to eat the
# gestures themselves.
# These are the defaults until learned (Learner below), kept on the weak
# side: making a gesture shifts the face mesh too, so the pose estimate
# "moves" a little during every gesture (~0.03-0.05 rad/s here), and a
# low threshold without the learned per-gesture caps eats the gestures.
SPEED_START = 0.08      # rad/s (~4.6 deg/s): starts to absorb
SPEED_FULL = 0.20       # rad/s (~11 deg/s): everything that changes is absorbed
# Learned caps: a frame's absorbed change is at most CAP_MARGIN x what the
# head's angle change that frame explains for that blendshape.
CAP_MARGIN = 4.0
FADE_S = 60.0           # absorbed offsets fade back with this time constant (20 was too weak: a held head turn came back within seconds)


class MotionGate:
    def __init__(self, n_shapes: int):
        self.n = n_shapes
        self.offset = np.zeros(n_shapes)
        self._prev_raw = None
        self._ang = None
        self._t = None
        self._last_in = None
        self._last_out = None
        self.speed = 0.0
        self.last_w = 0.0
        self.last_angles = None
        self._hist = []                # (t, smoothed angles) for the speed
        self._held = np.zeros(n_shapes, dtype=bool)

    def reset(self):
        self.offset[:] = 0.0
        self._held[:] = False
        self._prev_raw = None
        self._ang = None
        self._t = None
        self._last_in = None
        self._last_out = None
        self._hist = []

    def apply(self, values, angles, strength, now, holds=None):
        """values: raw blendshapes (n,) of the newest frame, angles:
        (yaw, pitch, roll) for it, strength: multiplier (0 = off, 1 =
        normal, up to STRENGTH_MAX / 100), now: monotonic s, holds:
        (indices, raw thresholds) of the bound gestures, or None.
        Returns the values with head-motion changes taken out. Call as
        often as you like; state only advances on a new values object."""
        if values is self._last_in and self._last_out is not None:
            return self._last_out
        raw = np.asarray(values, dtype=np.float64)
        a = np.asarray(angles, dtype=np.float64)
        if self._ang is None or self._prev_raw is None \
                or self._prev_raw.shape != raw.shape:
            self._ang = a.copy()
            self._prev_raw = raw.copy()
            self._t = now
            self._last_in, self._last_out = values, raw
            return raw
        dt = min(0.5, max(1e-3, now - self._t))
        new_ang = self._ang + (a - self._ang) * ANGLE_SMOOTH
        # Speed over a short window, not frame to frame: a degree of pose
        # jitter per frame would otherwise read as fast motion.
        self._hist.append((now, new_ang))
        while len(self._hist) > 2 and now - self._hist[1][0] >= SPEED_WINDOW_S:
            self._hist.pop(0)
        t0, a0 = self._hist[0]
        span = now - t0
        self.speed = (float(np.linalg.norm(new_ang - a0)) / span
                      if span >= SPEED_WINDOW_S * 0.5 else 0.0)
        s0, s1 = current_thresholds()
        wscale, sdiv, cmul, fmul = strength_params(strength)
        s0, s1 = s0 / sdiv, s1 / sdiv
        w = (self.speed - s0) / max(1e-6, s1 - s0)
        w = max(0.0, min(1.0, w)) * wscale
        # Gestures that are firing (judged on the previous output) keep
        # their value: see HOLD_RELEASE.
        if holds is not None and self._last_out is not None:
            idx, thr = holds
            if len(idx):
                prev = np.asarray(self._last_out)[idx]
                was = self._held[idx]
                self._held[:] = False
                self._held[idx] = np.where(was, prev >= thr * HOLD_RELEASE,
                                           prev >= thr)
            else:
                self._held[:] = False
        else:
            self._held[:] = False
        if w > 0:
            d = raw - self._prev_raw
            cap = _cap(new_ang, new_ang - self._ang, len(raw))
            if cap is not None:
                cap = cap * cmul
                np.clip(d, -cap, cap, out=d)
            d[self._held] = 0.0
            self.offset += w * d
            # Never below 0: an absorbed DROP would read the value higher
            # than it really is and could fire a gesture by itself.
            np.maximum(self.offset, 0.0, out=self.offset)
        # Never above the value itself: once what was absorbed has gone
        # (an expression made while moving, then let go with the head
        # still), keeping the rest would swallow the next real press.
        np.minimum(self.offset, raw, out=self.offset)
        self.offset *= math.exp(-dt / (FADE_S * fmul))
        self._ang = new_ang
        self._prev_raw = raw
        self._t = now
        out = np.clip(raw - self.offset, 0.0, 1.0)
        if self._held.any():
            out[self._held] = raw[self._held]
        self._last_in, self._last_out = values, out
        self.last_w = w
        self.last_angles = new_ang
        return out


_inst = None


def instance(n_shapes: int) -> MotionGate:
    global _inst
    if _inst is None or _inst.n != n_shapes:
        _inst = MotionGate(n_shapes)
    return _inst


# --- learning the thresholds ------------------------------------------ #
# How fast "moving" is differs a lot between people (this was first set
# for a few degrees a second and the user's whole range turned out to be
# about that). So the thresholds are learned from the user's own use:
# while learning, every frame's head angles and the raw values of the
# bound gestures are recorded (only while a face is seen). When enough
# has been seen, the recording is replayed through the gate with each
# candidate threshold pair and the strongest pair is kept that
#   * still detects >= RETAIN_MIN of each gesture's presses made with
#     the head still (a press = the raw value reaching the gesture's
#     threshold), and
#   * takes out clearly more of how much the head pose explains the
#     resting values (R^2) than the next weaker pair.
# Runs automatically the first time the option is on (no learned file
# yet) and again on "Relearn" (Advanced > Gesture sensitivity).
LEARN_FILE = "motion_gate.json"
LEARN_VERSION = 4           # 2: + per-blendshape caps; 3: stronger pick; 4: + hold rule
LEARN_MIN_S = 300.0         # face-seen time before it may finish ...
LEARN_MIN_EVENTS = 10       # ... and gesture presses seen by then
LEARN_MAX_S = 900.0         # finishes after this even without presses
CANDIDATES = (0.12, 0.10, 0.08, 0.06, 0.05, 0.04, 0.035, 0.03, 0.025,
              0.02)         # SPEED_START candidates, rad/s, weak -> strong
FULL_RATIO = 2.5            # SPEED_FULL = SPEED_START * this
RETAIN_MIN = 0.8            # share of presses that must still be detected
MIN_PRESSES = 3             # a gesture pressed fewer times does not vote
PRESS_MERGE = 3             # frames: shorter dips stay one press
PRESS_MIN_FRAMES = 3        # shorter blips are not presses (hold guards drop them)
PRESS_RISE_S = 0.3          # how long before the crossing counts as its rise
MIN_REST_FRAMES = 200
GAIN_STEP = 0.002           # R^2 to gain before taking a stronger pair

_learned = {"loaded": False, "pair": None, "slopes": None, "center": None}


def _cap(ang, dang, n):
    """Per-blendshape limit on what one frame may absorb: CAP_MARGIN x
    |angle change| x the learned slope on the side of the usual pose the
    head is on. None when not learned (or a different blendshape count)."""
    S, m = _learned["slopes"], _learned["center"]
    if S is None or S.shape[0] != n:
        return None
    side = (np.asarray(ang) > m).astype(int)          # (3,) 0 = below
    sl = S[:, np.arange(3), side]                     # (n, 3)
    return CAP_MARGIN * (sl @ np.abs(np.asarray(dang)))


def _fit_slopes(V, ang, rest_masks):
    """Slope of each blendshape's resting value against each head angle,
    separately below / above the usual (median) pose: (n, 3, 2) absolute
    values, plus that centre. rest_masks[i] None = no slope (0)."""
    m = np.median(ang, axis=0)
    lo = np.minimum(ang - m, 0.0)
    hi = np.maximum(ang - m, 0.0)
    X = np.c_[np.ones(len(ang)), lo, hi]
    S = np.zeros((V.shape[1], 3, 2))
    for i in range(V.shape[1]):
        msk = rest_masks[i]
        if msk is None:
            continue
        b = np.linalg.lstsq(X[msk], V[msk, i], rcond=None)[0]
        S[i, :, 0] = np.abs(b[1:4])
        S[i, :, 1] = np.abs(b[4:7])
    return S, m


def _learn_path():
    from src import paths
    return os.path.join(str(paths.user_data_dir()), LEARN_FILE)


def _load_learned():
    _learned["loaded"] = True
    try:
        with open(_learn_path(), "r", encoding="utf-8") as f:
            d = json.load(f)
        if int(d.get("version", 0)) == LEARN_VERSION:
            s0, s1 = float(d["speed_start"]), float(d["speed_full"])
            S = np.asarray(d["slopes"], dtype=np.float64)
            m = np.asarray(d["center"], dtype=np.float64)
            if 0 < s0 < s1 and S.ndim == 3 and S.shape[1:] == (3, 2)                     and m.shape == (3,):
                _learned["slopes"], _learned["center"] = S, m
                _learned["pair"] = (s0, s1)
    except FileNotFoundError:
        pass
    except Exception as e:
        logger.warning("motion_gate.json unreadable: %s", e)


def is_learned() -> bool:
    if not _learned["loaded"]:
        _load_learned()
    return _learned["pair"] is not None


def current_thresholds():
    """(SPEED_START, SPEED_FULL) in use: learned, else the defaults."""
    if not _learned["loaded"]:
        _load_learned()
    return _learned["pair"] or (SPEED_START, SPEED_FULL)


def _motion_series(T, A, smooth):
    """Smoothed angles and head speed per recorded frame, the same
    arithmetic as MotionGate.apply()."""
    n = len(T)
    ang = np.empty_like(A)
    speed = np.zeros(n)
    a = A[0].copy()
    hist = []
    for k in range(n):
        if k:
            a = a + (A[k] - a) * smooth
        ang[k] = a
        hist.append((T[k], a))
        while len(hist) > 2 and T[k] - hist[1][0] >= SPEED_WINDOW_S:
            hist.pop(0)
        span = T[k] - hist[0][0]
        if span >= SPEED_WINDOW_S * 0.5:
            speed[k] = float(np.linalg.norm(a - hist[0][1])) / span
        if k % 4000 == 0:
            time.sleep(0)           # let the app's own threads run
    return ang, speed


def _gate_out(T, ang, R, speed, s0, s1, S=None, m=None, thr=None):
    """Gate output at strength 1 for recorded raw values R (n,k), with
    the per-blendshape caps when slopes S (k,3,2) / centre m are given,
    and the hold rule when the columns' raw thresholds thr (k,) are."""
    n = len(T)
    w = np.clip((speed - s0) / max(1e-6, s1 - s0), 0.0, 1.0)
    dt = np.clip(np.diff(T, prepend=T[0]), 1e-3, 0.5)
    decay = np.exp(-dt / FADE_S)
    caps = None
    if S is not None:
        dang = np.abs(np.diff(ang, axis=0, prepend=ang[:1]))     # (n,3)
        side = ang > m                                            # (n,3)
        caps = np.zeros(R.shape)
        for j in range(3):
            sl = np.where(side[:, j, None], S[None, :, j, 1],
                          S[None, :, j, 0])                       # (n,k)
            caps += sl * dang[:, j, None]
        caps *= CAP_MARGIN
    off = np.zeros(R.shape[1])
    out = np.empty_like(R)
    out[0] = R[0]
    held = np.zeros(R.shape[1], dtype=bool)
    for k in range(1, n):
        if thr is not None:
            held = np.where(held, out[k - 1] >= thr * HOLD_RELEASE,
                            out[k - 1] >= thr)
        if w[k] > 0:
            d = R[k] - R[k - 1]
            if caps is not None:
                d = np.clip(d, -caps[k], caps[k])
            d = np.where(held, 0.0, d)
            off += w[k] * d
            np.maximum(off, 0.0, out=off)
        np.minimum(off, R[k], out=off)
        off *= decay[k]
        out[k] = np.where(held, R[k], R[k] - off)
        if k % 4000 == 0:
            time.sleep(0)
    return np.clip(out, 0.0, 1.0)


def _pose_r2(v, ang):
    X = np.c_[np.ones(len(v)), ang]
    b = np.linalg.lstsq(X, v, rcond=None)[0]
    res = v - X @ b
    return 1.0 - res.var() / max(v.var(), 1e-12)


def _presses(v, thr):
    """(start, end) frame spans where v is at or above thr: one press
    each. Dips shorter than PRESS_MERGE frames belong to the same one;
    blips shorter than PRESS_MIN_FRAMES are left out."""
    if not np.isfinite(thr):
        return []
    on = np.flatnonzero(v >= thr)
    if len(on) == 0:
        return []
    cut = np.flatnonzero(np.diff(on) > PRESS_MERGE)
    starts = np.r_[on[0], on[cut + 1]]
    ends = np.r_[on[cut], on[-1]] + 1
    return [(a, b) for a, b in zip(starts.tolist(), ends.tolist())
            if b - a >= PRESS_MIN_FRAMES]


def choose_thresholds(T, A, V, idxs, thr, smooth=ANGLE_SMOOTH):
    """Learn the gate for recorded data. T (n,) seconds, A (n,3) raw head
    angles, V (n,N) all raw blendshapes, idxs the bound gestures' columns,
    thr their raw firing values (inf = cannot fire). Returns a dict with
    the threshold pair, the per-blendshape slopes (N,3,2) and centre."""
    T = np.asarray(T, float)
    A = np.asarray(A, float)
    V = np.asarray(V, float)
    thr = np.asarray(thr, float)
    idxs = list(idxs)
    R = V[:, idxs]
    k = len(idxs)
    ang, speed = _motion_series(T, A, smooth)
    # Resting frames of every blendshape (well under its gesture's
    # threshold when bound): what the head pose does to it at rest.
    thr_all = np.full(V.shape[1], np.inf)
    thr_all[idxs] = thr
    rest_all = []
    for i in range(V.shape[1]):
        lim = np.percentile(V[:, i], 90)
        if np.isfinite(thr_all[i]):
            lim = min(lim, thr_all[i] * 0.7)
        msk = V[:, i] < lim
        rest_all.append(msk if msk.sum() >= MIN_REST_FRAMES else None)
    S, m = _fit_slopes(V, ang, rest_all)
    Sb = S[idxs]
    rest = [rest_all[i] for i in idxs]
    # Presses to keep: of gestures whose threshold is above their own
    # median (one set at noise level "fires" all the time and says
    # nothing), each with the head speed over the second before its rise
    # - a candidate must keep the presses it would itself call "still".
    presses = []
    for i in range(k):
        ps = []
        if np.isfinite(thr[i]) and thr[i] > np.median(R[:, i]):
            for a, b in _presses(R[:, i], thr[i]):
                j0 = int(np.searchsorted(T, T[a] - 1.0))
                j1 = int(np.searchsorted(T, T[a] - PRESS_RISE_S))
                before = speed[j0:j1 + 1].max() if j1 >= j0 else speed[a]
                ps.append((a, b, float(before)))
        presses.append(ps)
    rows = []
    for s0 in CANDIDATES:
        s1 = s0 * FULL_RATIO
        O = _gate_out(T, ang, R, speed, s0, s1, Sb, m, thr)
        r2_raw, r2_out = [], []
        for i in range(k):
            if rest[i] is None or not np.isfinite(thr[i]):
                continue
            r2_raw.append(_pose_r2(R[rest[i], i], ang[rest[i]]))
            r2_out.append(_pose_r2(O[rest[i], i], ang[rest[i]]))
        gain = (float(np.mean(r2_raw) - np.mean(r2_out))
                if r2_raw else 0.0)
        keep = {}
        for i in range(k):
            still = [(a, b) for a, b, before in presses[i] if before < s0]
            if len(still) >= MIN_PRESSES:
                keep[i] = float(np.mean(
                    [bool((O[a:b, i] >= thr[i]).any()) for a, b in still]))
        rows.append({"s0": s0, "s1": s1, "gain": gain, "keep": keep,
                     "moving": float((speed > s0).mean())})
    best = None
    for r in rows:
        if any(v < RETAIN_MIN for v in r["keep"].values()):
            break                   # stronger ones eat gestures even more
        if not r["keep"] and r["s0"] < SPEED_START:
            break                   # nothing to check against: not past default
        if best is None or r["gain"] - best["gain"] >= GAIN_STEP:
            best = r
    if best is None:                # even the weakest eats a gesture
        best = rows[0]
    return {"speed_start": best["s0"], "speed_full": best["s1"],
            "gain": best["gain"], "voters": len(best["keep"]),
            "rows": rows, "slopes": S, "center": m}


class Learner:
    IDLE = "idle"
    LEARNING = "learning"
    ANALYSING = "analysing"

    def __init__(self):
        self.state = self.IDLE
        self._lock = threading.Lock()
        self._clear()

    def _clear(self):
        self._names = None
        self._idxs = None
        self._thr = None
        self._T, self._A, self._V = [], [], []
        self._face_s = 0.0
        self._t_last = None
        self._events = 0
        self._armed = None

    def start(self):
        with self._lock:
            if self.state == self.ANALYSING:
                return
            self._clear()
            self.state = self.LEARNING
        logger.info("head-motion gate: learning started")

    def busy(self) -> bool:
        return self.state != self.IDLE

    def progress(self) -> float:
        """0..1, by face-seen time (presses can still hold it open)."""
        if self.state == self.ANALYSING:
            return 1.0
        if self.state != self.LEARNING:
            return 0.0
        return min(0.99, self._face_s / LEARN_MIN_S)

    def feed(self, now, angles, values, names, idxs, thr):
        """One new frame: raw head angles, the raw blendshape vector, the
        bound gesture names / indices and the raw value each fires at."""
        if self.state != self.LEARNING:
            return
        with self._lock:
            if self.state != self.LEARNING:
                return
            if self._names != list(names):
                self._clear()           # bindings changed: start over
                self._names = list(names)
                self._idxs = list(idxs)
                self._armed = [True] * len(names)
            self._thr = list(thr)
            if self._t_last is not None:
                gap = now - self._t_last
                if 0 < gap < 0.5:       # a face-less spell does not count
                    self._face_s += gap
            self._t_last = now
            allv = np.array(values, dtype=np.float32)
            vals = [float(allv[i]) for i in idxs]
            self._T.append(self._face_s)
            self._A.append(tuple(float(x) for x in angles))
            self._V.append(allv)
            for j, v in enumerate(vals):
                if self._armed[j] and v >= thr[j]:
                    self._events += 1
                    self._armed[j] = False
                elif v < thr[j] * 0.8:
                    self._armed[j] = True
            done = (self._face_s >= LEARN_MAX_S or
                    (self._face_s >= LEARN_MIN_S and
                     self._events >= LEARN_MIN_EVENTS))
            if not done:
                return
            self.state = self.ANALYSING
            data = (self._T, self._A, self._V, self._idxs, self._thr,
                    self._names)
            self._clear()
        threading.Thread(target=self._analyse, args=data, daemon=True,
                         name="MotionGateLearn").start()

    def _analyse(self, T, A, V, idxs, thr, names):
        try:
            if len(T) < 100 or not names:
                raise ValueError("too little data (%d frames)" % len(T))
            res = choose_thresholds(np.asarray(T), np.asarray(A),
                                    np.vstack(V), idxs, thr)
            d = {"version": LEARN_VERSION,
                 "speed_start": res["speed_start"],
                 "speed_full": res["speed_full"],
                 "learned_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                 "frames": len(T), "seconds": round(float(T[-1]), 1),
                 "gestures": names,
                 "center": [round(float(x), 5) for x in res["center"]],
                 "slopes": np.round(res["slopes"], 5).tolist(),
                 "candidates": [
                     {"speed_start": r["s0"], "r2_gain": round(r["gain"], 4),
                      "moving": round(r["moving"], 3),
                      "fires_kept": {names[i]: round(v, 3)
                                     for i, v in r["keep"].items()}}
                     for r in res["rows"]]}
            p = _learn_path()
            tmp = p + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(d, f, ensure_ascii=False, indent=1)
            os.replace(tmp, p)
            _learned["slopes"] = np.asarray(res["slopes"], dtype=np.float64)
            _learned["center"] = np.asarray(res["center"], dtype=np.float64)
            _learned["pair"] = (res["speed_start"], res["speed_full"])
            _learned["loaded"] = True
            logger.info("head-motion gate learned: %.3f-%.3f rad/s "
                        "(R2 gain %.3f, %d voters, %d frames)",
                        res["speed_start"], res["speed_full"], res["gain"],
                        res["voters"], len(T))
        except Exception as e:
            logger.error("head-motion gate learning failed: %s", e,
                         exc_info=e)
        finally:
            self.state = self.IDLE


_learner = Learner()


def learner() -> Learner:
    return _learner


# --- diagnostics ------------------------------------------------------- #
# While the option is on, the first LOG_SECONDS of each run are written to
# motion_gate_log.csv in the user data folder (one row per frame: head
# angles and speed, absorb weight, and raw / gated value of each bound
# gesture), so its thresholds can be tuned on real head movements.
LOG_SECONDS = 600.0
LOG_FILE = "motion_gate_log.csv"
NL = chr(10)
_log = {"f": None, "t0": None, "done": False, "cols": None}


def log_frame(gate, now, names, idxs, raw, out):
    if _log["done"] or gate.last_angles is None:
        return
    try:
        if _log["f"] is None:
            import os
            from src import paths
            p = os.path.join(str(paths.user_data_dir()), LOG_FILE)
            _log["f"] = open(p, "w", encoding="utf-8", newline="")
            _log["t0"] = now
            _log["cols"] = list(names)
            _log["f"].write("t,yaw,pitch,roll,speed,w," + ",".join(
                "%s_raw,%s_out" % (n.replace(",", " "), n.replace(",", " "))
                for n in names) + NL)
        if list(names) != _log["cols"]:
            return                      # bindings changed: keep columns
        t = now - _log["t0"]
        if t > LOG_SECONDS:
            _log["f"].close()
            _log["done"] = True
            return
        a = gate.last_angles
        cells = ["%.3f" % t, "%.4f" % a[0], "%.4f" % a[1], "%.4f" % a[2],
                 "%.3f" % gate.speed, "%.2f" % gate.last_w]
        for i in idxs:
            cells.append("%.4f" % float(raw[i]))
            cells.append("%.4f" % float(out[i]))
        _log["f"].write(",".join(cells) + NL)
    except Exception:
        _log["done"] = True
