"""Automatic sensitivity correction for the gestures.

User requests 2026-12-01:
  * watch the expression values closely; raise the sensitivity when the
    usual expression changes do not reach the threshold, lower it when the
    threshold is crossed far too often or the value stays over it; strength
    on a slider.
  * (second round) Below the threshold, fine rapid changes are the light,
    not the user: ignore them and raise only for deliberate input. Rapid
    changes that reach the threshold, or nearly do: lower. Over the
    threshold all the time, or dipping back and crossing again and again:
    lower a lot (but not for a deliberate drag). The corrections must not
    make the meter flicker.

Each bound gesture gets a multiplier m on its value (the value that is
compared with its threshold, after gain and response curve). The meters
show the value with m applied, so what the user sees is what is judged.

All the work is done in "u" = the value before m, against Tu = T / m.

Signal shape
    Per frame: u, a median of the last 3 frames (drops single-frame
    spikes), a short EMA s, and the second difference |u - 2u' + u''|.
    The second difference is ~0 on a ramp or a plateau and large when the
    value zig-zags, so its mean over an episode divided by the episode's
    height (J) tells a deliberate movement (smooth: J small) from light
    flicker (J large). Big reversals (up then down by REV_MIN of the
    rest-to-threshold span or more) per frame (R) catch flicker that J
    alone misses.

Episodes
    A rest level b is kept per gesture (a low quantile of u). An episode
    starts when u climbs START of the way from b to Tu and ends when both
    s and u are back under END / START.
    * deliberate: J <= J_INTENT and R <= R_INTENT, lasted >=
      INTENT_MIN_S, crossed the threshold at most once;
    * flicker:    J >= J_VIOLENT or R >= R_VIOLENT, or shorter than
      SPIKE_S.

Usual input strength (2026-12-01, third round: "勝手に誤反応が連発する
ラインに調整される ... 普段のジェスチャー入力の強さを見て、閾値を1割超える
くらいを目安に")
    The peaks of the last PEAKS_N clean inputs that fired are kept. After
    each one, when their median reads over TARGET x T, m moves USUAL_SHARE
    of the way (log) down to where it reads TARGET x T. Down only since
    2026-12-03: raising toward it too walked m up to where turning the head
    fired the gesture; raises come from misses alone. The old "only just" raise (every press
    that barely fired raised m a little) is gone: misfires barely fire,
    so it kept walking m up.
    * missed: never fired, median peak >= NEAR_MIN of the way, <= 4 s,
      repeated (MISS_DELIBERATE clean / MISS_REPEAT any within
      MISS_WINDOW_S): a miss is the user saying "this strength should
      fire" (2026-12-02 "空振りしている大事なサイン 捨ててはいけない").
      The misses join the input peaks, and m moves up to where the peaks'
      median reads TARGET x T (at most MISS_UP_MAX per burst); since
      dist290 not to where the misses' own median does, which made the
      raises and the lowering pull against each other. They are also
      remembered for WANT_FORGET_S as the strength that must keep firing.
    No flicker / flutter lowering goes below where the input peaks'
    median, and the remembered misses' median, read FLOOR_R x T. The
    usual-input lowering ignores that floor (2026-12-03 "感度下がらない":
    one burst of misses held every later input at 120-150% for 600 s);
    the misses still count in the peaks' median it aims at.
    At most UP_MAX_FACTOR up / DOWN_MAX_FACTOR down at once, scaled by k
    when k < 1. Raise caps: the rest level stays under REST_CAP x T, and
    the recent flicker peak stays under FLICKER_TARGET x T.

Lower
    * flicker that reached NEAR_HI x T (or fired): m is set so that peak
      would read FLICKER_TARGET x T (at most x DOWN_MAX_FACTOR per
      episode), but not below what the usual input needs to read
      FLOOR_R x T.
    * flutter: the threshold crossed FLUTTER_N times in one episode with
      only short dips in between (never back to rest): a big step down,
      then a fast slide while it stays over.
    * stuck: over the threshold continuously. A press that started with a
      clean, quick rise (a deliberate press / drag) is left alone up to
      max(STUCK_CLEAN_MIN_S, STUCK_FACTOR x the usual long hold); one that
      crept up slowly or out of flicker only gets STUCK_UNCLEAN_S. Then m
      slides down until it lets go.

Meter flicker
    The m that is applied (m_eff) follows the learned m smoothly with time
    constant M_TAU, so no correction shows as a jump on the meter.

k is the slider strength (1.0 = 100 %). m stays within [1/(1+k), 1+k].
A gesture's m goes back to 1 when its threshold is changed by hand, and
m and the input peaks are dropped when its gain or curve changes. A
gesture can be left out (OFF_KEY). m is kept per profile, camera and
gesture in auto_sens.json under the user data folder (the camera since
dist291: key "<profile path>|<camera key>", see utils/camera_names.py).
"""
import json
import logging
import math
import os
import threading
import time
from collections import deque

logger = logging.getLogger("AutoSens")

CONFIG_KEY = "gesture_auto_sens"   # profile setting, % (100 = normal), 0 = off
OFF_KEY = "gesture_auto_sens_off"  # {gesture: True}: not corrected
STRENGTH_MAX = 200

REST_TAU = 0.2          # rest level = this quantile of u
REST_ETA = 0.002        # rest step per frame, x Tu
S_ALPHA = 0.35          # short EMA per frame (episode end only)
START = 0.45            # episode starts this far from rest to threshold
END = 0.25              # ... and ends under this
NEAR_MIN = 0.6          # a miss must peak at least this far
INTENT_MIN_S = 0.2      # a deliberate movement lasts at least this
NEAR_MAX_S = 4.0        # longer: a change of face, not an attempt
J_INTENT = 0.5          # zig-zag measure: deliberate at or under this
J_VIOLENT = 0.8         # ... flicker at or over this
SPIKE_S = 0.1           # an episode shorter than this is a spike
REV_MIN = 0.12          # a reversal: two frame steps of opposite sign,
                        # both at least this x (threshold - rest)
R_INTENT = 0.1          # reversals per frame: deliberate at or under this
R_VIOLENT = 0.2         # ... flicker at or over this
TARGET = 1.10           # the usual input should peak this x threshold
                        # (2026-12-01 "普段のジェスチャー入力の強さを見て、
                        # 閾値を1割超えるくらいを目安に"; until dist281 every
                        # "only just" press raised m a little more, which
                        # walked it up to where misfires came in a row)
FLOOR_R = 1.05          # lowering never takes the usual input under this
PEAKS_N = 25            # recent input peaks kept per gesture (15 until
                        # dist290: one burst of misses moved the median far)
PEAKS_MIN = 3           # ... needed before the usual strength is trusted
USUAL_SHARE = 0.5       # per clean input, this share (log) of the way
DEADBAND = 0.01         # moves smaller than this (log) are not made
# Repeated misses (2026-12-02 "視線ジャンプ 補正に失敗し続けてる"): one
# burst of misses moved m up to x1.5 at once; Mouth right went 1.2 -> 1.6
# -> 2.0, crossed again and again, was cut to 0.9 and missed again. A
# burst now raises at most MISS_UP_MAX, and the cuts afterwards stop where
# the missed strength still fires (see WANT_FORGET_S).
MISS_UP_MAX = 1.25
WANT_FORGET_S = 600.0   # missed strengths kept as "must fire" this long
UP_MAX_FACTOR = 1.5     # largest raise per episode
REST_CAP = 0.7          # rest x m must stay under this x threshold
                        # (0.5 until dist277: Mouth right rests at ~75 %
                        # of its threshold and could never be raised)

NEAR_HI = 0.9           # flicker this close to the threshold is lowered
FLICKER_TARGET = 0.8    # ... so that it would read this x threshold
DOWN_MAX_FACTOR = 0.8   # most lowering per flicker episode
FLICKER_FORGET_S = 120.0  # remembered flicker peak fades over this
MISS_WINDOW_S = 30.0    # repeated misses (2026-12-01 "届かない入力を繰り返し
                        # ても補正されない"): within this window ...
MISS_DELIBERATE = 3     # ... this many clean misses raise (user setting)
MISS_REPEAT = 6         # ... this many misses, clean or unclear, raise
MISS_OVERRIDE = 6       # ... and this many ignore the flicker cap

FLUTTER_N = 3           # crossings in one episode ...
FLUTTER_GAP_S = 0.6     # ... each after a dip shorter than this
FLUTTER_MIN_DIP_S = 0.1 # dips shorter than this are noise on a held press
FLUTTER_STEP = 0.25     # x k (at most 0.5): one-off cut on flutter
FAST_RATE = 0.4         # x k, per second, while fluttering and over

CREEP_S = 1.0           # a rise slower than this to the threshold: crept
STUCK_UNCLEAN_S = 3.0
STUCK_CLEAN_MIN_S = 30.0
STUCK_FACTOR = 3.0      # x usual long hold (90th pct)
STUCK_RATE = 0.25       # x k, per second
LHOLD_MAX_S = 30.0

M_TAU = 0.8             # applied multiplier follows the learned one, s

FILE_NAME = "auto_sens.json"
SAVE_EVERY_S = 60.0
LOG_EVERY_S = 2.0

# Head movement (2026-12-01 "視線ジャンプ 首振りの度感度変わる"): turning the
# head moves the values too (Mouth right most), and those rises are smooth,
# so they read as deliberate. Episodes and presses during which the head
# turned are left out of all learning.
HEAD_SMOOTH = 0.3       # EMA per frame on the angles
HEAD_PRE_S = 0.4        # head movement this long before an episode counts
HEAD_RANGE_DEG = 1.5    # yaw or pitch moved this much: the head did it
                        # (user setting 2026-12-01; 5.0 dist279, 0.5 dist280)
HEAD_REST_DEG = 2.0     # rest level not learned while the head moves this
# dist285-287 tried a separate multiplier for head-driven rises; the
# user dropped it (2026-12-03 "首振りての補正は廃止").
WARMUP_FRAMES = 150     # rest level settles this long before any judging


def strength(cfg) -> float:
    try:
        v = float(cfg.get(CONFIG_KEY, 0) or 0)
    except (TypeError, ValueError):
        v = 0.0
    return max(0.0, min(float(STRENGTH_MAX), v)) / 100.0


def gesture_off(cfg, name) -> bool:
    """Automatic correction switched off for this gesture (gesture
    options > Details)."""
    try:
        return bool((cfg.get(OFF_KEY, {}) or {}).get(name, False))
    except Exception:
        return False


def _median(xs):
    s = sorted(xs)
    n = len(s)
    return 0.5 * (s[(n - 1) // 2] + s[n // 2])


def _bounds(k):
    return 1.0 / (1.0 + k), 1.0 + k


class _Gesture:
    __slots__ = ("m", "m_eff", "thr", "rest", "s", "p1", "p2", "pd1",
                 "ep", "ep_start", "ep_peak", "ep_mpeak", "ep_d2", "ep_n",
                 "ep_rev",
                 "ep_fired", "ep_cross", "flutter",
                 "over", "over_start", "press_clean", "last_release",
                 "lhold90", "peaks", "flick_pk", "last_log",
                 "misses", "ep_hlo", "ep_hhi", "press_head", "frames",
                 "sig", "want")

    def __init__(self):
        self.m = 1.0
        self.m_eff = 1.0
        self.thr = None
        self.rest = None
        self.s = None
        self.p1 = None
        self.p2 = None
        self.pd1 = 0.0
        self.ep = False
        self.ep_start = 0.0
        self.ep_peak = 0.0
        self.ep_mpeak = 0.0
        self.ep_d2 = 0.0
        self.ep_n = 0
        self.ep_rev = 0
        self.ep_fired = False
        self.ep_cross = 0
        self.flutter = False
        self.over = False
        self.over_start = 0.0
        self.press_clean = False
        self.last_release = -1e9
        self.lhold90 = math.log(2.0)    # usual long hold, log seconds
        self.peaks = []                 # recent input peaks, u (oldest first)
        self.flick_pk = None            # recent flicker peak, u
        self.last_log = 0.0
        self.misses = []                # (time, clean, peak) of recent misses
        self.sig = None                 # gain / curve the peaks were taken at
        self.want = []                  # (time, peak) of missed attempts
        self.ep_hlo = None              # head angle range in the episode
        self.ep_hhi = None
        self.press_head = False         # the head moved during this press
        self.frames = 0


class AutoSens:
    def __init__(self):
        self._lock = threading.Lock()
        self._g = {}             # (profile, gesture) -> _Gesture
        self._last_t = None
        self._last_save = time.monotonic()
        self._dirty = False
        self._path = None
        self._hcur = None        # smoothed (yaw, pitch), degrees
        self._hhist = deque()    # (t, yaw, pitch) for HEAD_PRE_S
        self._hlo = None
        self._hhi = None
        self._hmoving = False
        self._adopted = set()    # profiles whose pre-camera data was placed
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
            with open(p, "r", encoding="utf-8") as f:
                data = json.load(f)
            # Before version 3 the raises walked m up to where misfires
            # came in a row: that m is not kept.
            ver = int(data.get("version", 1) or 1)
            old = ver < 3
            drop_peaks = ver < 3
            if old:
                logger.info("auto sens: older correction data, "
                            "multipliers start again from x1")
            for prof, gs in (data.get("profiles") or {}).items():
                for name, d in gs.items():
                    g = _Gesture()
                    g.m = g.m_eff = 1.0 if old else float(d.get("m", 1.0))
                    thr = d.get("thr")
                    g.thr = float(thr) if thr is not None else None
                    g.lhold90 = min(math.log(LHOLD_MAX_S),
                                    float(d.get("lhold90", g.lhold90)))
                    g.peaks = [] if drop_peaks else [
                        float(x) for x in (d.get("peaks") or [])
                        if x is not None][-PEAKS_N:]
                    sig = d.get("sig")
                    g.sig = tuple(sig) if isinstance(sig, list) else None
                    self._g[(prof, name)] = g
            if drop_peaks:
                self._dirty = True
        except Exception as e:
            logger.warning("auto_sens.json not loaded: %s", e)

    def save(self):
        p = self._file()
        if not p:
            return
        with self._lock:
            out = {}
            for (prof, name), g in self._g.items():
                out.setdefault(prof, {})[name] = {
                    "m": round(g.m, 4), "thr": g.thr,
                    "lhold90": round(g.lhold90, 4),
                    "peaks": [round(x, 5) for x in g.peaks],
                    "sig": None if g.sig is None else list(g.sig)}
            self._dirty = False
        try:
            tmp = p + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"version": 4, "profiles": out}, f, indent=1)
            os.replace(tmp, p)
        except Exception as e:
            logger.warning("auto_sens.json not saved: %s", e)

    # -- per camera ---------------------------------------------------- #

    def _scope(self, profile):
        """The key the learned data is kept under: the profile and the
        camera in use (2026-12-03 "補正値をカメラごとに保存"; the input
        strengths differ a lot between cameras). Data saved before this,
        under the profile alone, goes to the first camera seen."""
        try:
            from src.utils import camera_names
            cam = camera_names.current_key()
        except Exception:
            cam = None
        if not cam:
            return profile
        scoped = profile + "|" + cam
        if profile not in self._adopted:
            self._adopted.add(profile)
            with self._lock:
                legacy = [n for (p, n) in self._g if p == profile]
                has_cam = any(p.startswith(profile + "|")
                              for (p, _n) in self._g)
                if legacy and not has_cam:
                    for n in legacy:
                        self._g[(scoped, n)] = self._g.pop((profile, n))
                    self._dirty = True
                    logger.info("auto sens: earlier data kept for camera %s",
                                cam)
        return scoped

    # -- reading ------------------------------------------------------- #

    def mult(self, profile, name, k) -> float:
        """The multiplier to put on this gesture's value now."""
        if k <= 0:
            return 1.0
        g = self._g.get((self._scope(profile), name))
        if g is None:
            return 1.0
        lo, hi = _bounds(k)
        return max(lo, min(hi, g.m_eff))

    def multipliers(self, profile):
        """{gesture: applied m} for the current profile (settings page)."""
        profile = self._scope(profile)
        with self._lock:
            return {n: g.m_eff for (p, n), g in self._g.items()
                    if p == profile}

    def reset(self, profile):
        """Forget what was learned for this profile with the camera in
        use."""
        profile = self._scope(profile)
        with self._lock:
            for (p, _n), g in self._g.items():
                if p == profile:
                    g.m = g.m_eff = 1.0
                    g.peaks = []
                    g.want = []
                    g.flick_pk = None
                    g.misses = []
            self._dirty = True
        logger.info("auto sensitivity reset (%s)", profile)
        self.save()

    # -- learning ------------------------------------------------------ #

    def update(self, profile, g_info, k, now=None, head=None):
        """One new camera frame. g_info: {gesture: {"uval": value before
        m, "thres": threshold}} (the keybinder's pre-pass). head: (yaw,
        pitch) in radians as the camera sees the face, or None."""
        if now is None:
            now = time.monotonic()
        dt = 0.0 if self._last_t is None else min(0.2, now - self._last_t)
        self._last_t = now
        profile = self._scope(profile)
        with self._lock:
            self._head(head, now)
            for name, info in g_info.items():
                try:
                    self._step(profile, name, float(info["uval"]),
                               float(info["thres"]), k, now, dt,
                               info.get("sig"))
                except Exception as e:
                    logger.debug("auto sens %s: %s", name, e)
        if self._dirty and now - self._last_save > SAVE_EVERY_S:
            self._last_save = now
            self.save()

    def _head(self, head, now):
        try:
            if head is None:
                raise ValueError
            a = (math.degrees(float(head[0])), math.degrees(float(head[1])))
            if not all(math.isfinite(x) for x in a):
                raise ValueError
        except Exception:
            self._hcur = None
            self._hhist.clear()
            self._hlo = self._hhi = None
            self._hmoving = False
            return
        if self._hcur is None:
            self._hcur = a
        else:
            self._hcur = tuple(c + HEAD_SMOOTH * (x - c)
                               for c, x in zip(self._hcur, a))
        self._hhist.append((now, self._hcur[0], self._hcur[1]))
        while self._hhist and now - self._hhist[0][0] > HEAD_PRE_S:
            self._hhist.popleft()
        ys = [h[1] for h in self._hhist]
        ps = [h[2] for h in self._hhist]
        self._hlo = [min(ys), min(ps)]
        self._hhi = [max(ys), max(ps)]
        self._hmoving = max(self._hhi[0] - self._hlo[0],
                            self._hhi[1] - self._hlo[1]) >= HEAD_REST_DEG

    @staticmethod
    def _head_range(g):
        if g.ep_hlo is None:
            return 0.0
        return max(g.ep_hhi[0] - g.ep_hlo[0], g.ep_hhi[1] - g.ep_hlo[1])

    def _step(self, profile, name, u, T, k, now, dt, sig=None):
        g = self._g.get((profile, name))
        if g is None:
            g = self._g[(profile, name)] = _Gesture()
        if not (T > 0 and math.isfinite(T) and math.isfinite(u)):
            return
        # Gain or response curve changed: u is on a new scale, so the
        # learned input strength and m no longer mean anything.
        if sig is not None:
            sig = tuple(sig)
            if g.sig != sig:
                if g.sig is not None:
                    logger.info("auto sens %s: gain / curve changed, "
                                "starting over", name)
                    g.m = g.m_eff = 1.0
                    g.peaks = []
                    g.want = []
                    g.flick_pk = None
                    g.misses = []
                    g.rest = None
                    g.frames = 0
                g.sig = sig
                self._dirty = True
        # Threshold changed by hand: start over from the user's setting.
        if g.thr is None or abs(g.thr - T) > 1e-9:
            if g.thr is not None and g.m != 1.0:
                logger.info("auto sens %s: threshold changed, x%.2f -> x1",
                            name, g.m)
            if g.thr is not None:
                g.m = g.m_eff = 1.0
                g.flick_pk = None
                g.misses = []
            g.thr = T
            self._dirty = True
        lo, hi = _bounds(k)
        on = k > 0
        # The applied multiplier glides to the learned one (no jumps on
        # the meter).
        if on:
            g.m = max(lo, min(hi, g.m))
            if dt > 0 and g.m_eff > 0:
                a = 1.0 - math.exp(-dt / M_TAU)
                g.m_eff *= (g.m / g.m_eff) ** a
            g.m_eff = max(lo, min(hi, g.m_eff))
            m = g.m_eff
        else:
            g.m_eff = g.m
            m = 1.0
        Tu = T / m

        # Signal shape.
        if g.p1 is None:
            g.p1 = g.p2 = g.s = u
        d1 = u - g.p1
        d2 = abs(u - 2.0 * g.p1 + g.p2)
        med = sorted((u, g.p1, g.p2))[1]
        g.p2, g.p1 = g.p1, u
        pd1, g.pd1 = g.pd1, d1
        g.s += S_ALPHA * (u - g.s)

        g.frames += 1
        if g.rest is None:
            g.rest = min(u, 0.5 * Tu)
        step = REST_ETA * Tu
        if not self._hmoving:
            g.rest += step * (REST_TAU - (1.0 if u < g.rest else 0.0))
        rest = min(g.rest, 0.9 * Tu)
        span = Tu - rest
        if g.flick_pk is not None and dt > 0:
            g.flick_pk = rest + (g.flick_pk - rest) * math.exp(
                -dt / FLICKER_FORGET_S)

        q = (u - rest) / span if span > 1e-9 else 0.0
        qs = (g.s - rest) / span if span > 1e-9 else 0.0
        if not g.ep and q >= START and g.frames > WARMUP_FRAMES:
            g.ep = True
            g.ep_start = now
            g.ep_peak = u
            g.ep_mpeak = med
            g.ep_d2 = 0.0
            g.ep_n = 0
            g.ep_rev = 0
            g.ep_fired = False
            g.ep_cross = 0
            g.flutter = False
            g.ep_hlo = None if self._hlo is None else list(self._hlo)
            g.ep_hhi = None if self._hhi is None else list(self._hhi)
        if g.ep:
            if self._hcur is not None:
                if g.ep_hlo is None:
                    g.ep_hlo = list(self._hcur)
                    g.ep_hhi = list(self._hcur)
                for i in (0, 1):
                    g.ep_hlo[i] = min(g.ep_hlo[i], self._hcur[i])
                    g.ep_hhi[i] = max(g.ep_hhi[i], self._hcur[i])
            g.ep_peak = max(g.ep_peak, u)
            g.ep_mpeak = max(g.ep_mpeak, med)
            g.ep_d2 += d2
            g.ep_n += 1
            # Measured against the episode's height too: with the rest
            # level close to the threshold the span is tiny and camera
            # noise alone counted as reversals.
            if d1 * pd1 < 0 and min(abs(d1), abs(pd1)) >= REV_MIN * max(
                    span, g.ep_peak - rest):
                g.ep_rev += 1

        # Presses (rising edges over T).
        fired = u * m > T
        if fired and not g.over:
            g.over = True
            g.over_start = now
            gap = now - g.last_release
            g.press_head = (self._head_range(g) >= HEAD_RANGE_DEG
                            if g.ep else self._hmoving)
            if g.ep:
                g.ep_fired = True
                if g.ep_cross == 0 or (FLUTTER_MIN_DIP_S <= gap
                                       < FLUTTER_GAP_S):
                    g.ep_cross += 1
                j, rv = self._shape(g, rest)
                g.press_clean = (g.ep_cross == 1
                                 and now - g.ep_start <= CREEP_S
                                 and j <= J_INTENT and rv <= R_INTENT)
            else:
                g.press_clean = False
        elif not fired and g.over:
            g.over = False
            g.last_release = now
            d = max(0.02, now - g.over_start)
            if g.press_clean and not g.flutter:
                g.lhold90 += 0.05 * (0.9 - (1.0 if math.log(d) < g.lhold90
                                            else 0.0))
                g.lhold90 = min(math.log(LHOLD_MAX_S), g.lhold90)
                self._dirty = True

        # Episode over: judge it.
        if g.ep and qs < END and q < START:
            g.ep = False
            self._judge(g, name, now, rest, span, T, m, k, lo, hi, on)
            return
        if not on or g.frames <= WARMUP_FRAMES:
            return
        # The head turned during this episode / press: not the user's
        # gesture strength, leave it alone.
        if g.ep and self._head_range(g) >= HEAD_RANGE_DEG:
            if g.over:
                g.press_head = True
            return
        if g.over and g.press_head:
            return

        # Flutter: crossing again and again without going back to rest.
        # The cut stops where the usual input would still read FLOOR_R x T:
        # cut below that, the next real input missed, the miss rule raised
        # it again, and the two took turns (2026-12-02, Mouth right).
        floor = self._floor(g, T, now)
        if g.ep and g.ep_cross >= FLUTTER_N and not g.flutter:
            g.flutter = True
            cut = min(g.m, m) * (1.0 - min(0.5, FLUTTER_STEP * k))
            self._set(g, name, max(cut, min(g.m, floor)),
                      lo, hi, now, "crossed %d times without letting go"
                      % g.ep_cross)
            return
        # Held over the threshold.
        if g.over and dt > 0:
            held = now - g.over_start
            if g.flutter:
                if min(g.m, m) <= floor:
                    return
                limit, rate = 0.0, FAST_RATE
            elif g.press_clean:
                limit = max(STUCK_CLEAN_MIN_S,
                            STUCK_FACTOR * math.exp(g.lhold90))
                rate = STUCK_RATE
            else:
                limit, rate = STUCK_UNCLEAN_S, STUCK_RATE
            if held > limit:
                self._set(g, name, min(g.m, m) * math.exp(-k * rate * dt),
                          lo, hi, now, "over for %.0fs%s" % (
                              held, " (flutter)" if g.flutter else
                              "" if g.press_clean else " (crept up)"))

    @staticmethod
    def _shape(g, rest):
        """Zig-zag measures of the episode so far: mean second difference
        over its height, and big reversals per frame."""
        a = max(1e-9, g.ep_peak - rest)
        n = max(1, g.ep_n)
        return (g.ep_d2 / n) / a, g.ep_rev / n

    def _judge(self, g, name, now, rest, span, T, m, k, lo, hi, on):
        dur = now - g.ep_start
        j, rv = self._shape(g, rest)
        deliberate = (j <= J_INTENT and rv <= R_INTENT
                      and dur >= INTENT_MIN_S and g.ep_cross <= 1)
        flicker = j >= J_VIOLENT or rv >= R_VIOLENT or dur < SPIKE_S
        # Neither: noisier than a clean movement, but not flicker either.
        # Counted as an attempt only when it comes again (see misses).
        unclear = (not deliberate and not flicker
                   and dur >= INTENT_MIN_S and g.ep_cross <= 1)
        qpeak = (g.ep_mpeak - rest) / span if span > 1e-9 else 0.0
        r = g.ep_mpeak * m / T           # peak on the meter, x threshold
        hr = self._head_range(g)
        head = hr >= HEAD_RANGE_DEG
        if qpeak >= NEAR_MIN or g.ep_fired:
            logger.info("auto sens %s: episode peak %.0f%% %.2fs J %.2f "
                        "R %.2f x%d head %.1f deg -> %s%s", name, r * 100,
                        dur, j, rv, g.ep_cross, hr,
                        "head moved, ignored" if head else
                        "deliberate" if deliberate else "flicker" if flicker
                        else "unclear" if unclear else "other",
                        " (fired)" if g.ep_fired else "")
        if head:
            return
        # A clean input that fired: one sample of how strong the user's
        # usual input is.
        clean_fire = deliberate and g.ep_fired and g.ep_mpeak > 0
        if clean_fire:
            self._add_peak(g, g.ep_mpeak)
        # Flicker peaks cap the raises. Crossings again and again are the
        # flutter rule's business, and look like the user's own attempts.
        if flicker and g.ep_cross <= 1:
            g.flick_pk = (g.ep_peak if g.flick_pk is None
                          else max(g.flick_pk, g.ep_peak))
        if g.ep_fired:
            g.misses = []
        elif ((deliberate or unclear) and qpeak >= NEAR_MIN
              and dur <= NEAR_MAX_S and g.ep_mpeak > 0):
            g.misses = [x for x in g.misses if now - x[0] <= MISS_WINDOW_S]
            g.misses.append((now, bool(deliberate), g.ep_mpeak))
        if not on:
            return

        if (deliberate or unclear) and dur <= NEAR_MAX_S:
            n_miss = len(g.misses)
            n_clean = sum(1 for x in g.misses if x[1])
            if not g.ep_fired and qpeak >= NEAR_MIN and (
                    (deliberate and n_clean >= MISS_DELIBERATE)
                    or n_miss >= MISS_REPEAT):
                # Attempts that keep falling short: the strength the user
                # wants to fire. Keep it, and move toward it.
                mpk = _median([x[2] for x in g.misses])
                for x in g.misses:
                    self._add_peak(g, x[2])
                    g.want.append((now, x[2]))
                g.misses = []
                # Aim at the median of all input peaks, the misses now among
                # them, not at the misses alone: the same point the lowering
                # aims at. Aimed at the misses, each burst raised x1.25 and
                # the next strong inputs lowered it again; on a second PC
                # whose inputs spread 0.6-1.5 x threshold it swung x0.75 -
                # x1.9 all afternoon (2026-12-03 "補正が全く安定しなかった").
                pk = _median(g.peaks)
                self._toward(g, name, pk, T, m, k, lo, hi, now, 1.0,
                             n_miss >= MISS_OVERRIDE,
                             "missed %d clean / %d in %ds, peak %.0f%%, "
                             "inputs %.0f%% (n=%d)"
                             % (n_clean, n_miss, MISS_WINDOW_S,
                                mpk * m / T * 100, pk * m / T * 100,
                                len(g.peaks)))
            elif (clean_fire and len(g.peaks) >= PEAKS_MIN
                  and _median(g.peaks) * m > TARGET * T):
                # Down only (2026-12-03 "普段の入力が閾値を1割超える場合
                # 感度下げる"): raising on the usual input walked m up to
                # where the head swings fired. Raises come from misses.
                pk = _median(g.peaks)
                self._toward(g, name, pk, T, m, k, lo, hi, now, USUAL_SHARE,
                             None, "usual input %.0f%% (n=%d)"
                             % (pk * m / T * 100, len(g.peaks)))
            return

        if flicker:
            r = g.ep_peak * m / T
            if r >= NEAR_HI:
                f = max(DOWN_MAX_FACTOR,
                        (FLICKER_TARGET / r) ** min(1.0, k))
                new_m = m * f
                new_m = max(new_m, min(g.m, self._floor(g, T, now)))
                if new_m < g.m:
                    self._set(g, name, new_m, lo, hi, now,
                              "flicker (peak %.0f%%)" % (r * 100))

    def _floor(self, g, T, now):
        """Lowest m any lowering may reach (flutter, flicker, usual
        input): the input peaks' median and the recently missed
        strengths' median must still read FLOOR_R x T."""
        f = 0.0
        if len(g.peaks) >= PEAKS_MIN:
            f = FLOOR_R * T / _median(g.peaks)
        g.want = [w for w in g.want if now - w[0] <= WANT_FORGET_S]
        if g.want:
            f = max(f, FLOOR_R * T / _median([w[1] for w in g.want]))
        return f

    def _add_peak(self, g, pk):
        g.peaks.append(float(pk))
        if len(g.peaks) > PEAKS_N:
            del g.peaks[:-PEAKS_N]
        self._dirty = True

    def _toward(self, g, name, pk, T, m, k, lo, hi, now, share, override,
                why):
        """Move m so that an input peaking at pk (u) reads TARGET x T:
        `share` of the way in log terms, scaled by k, at most
        UP_MAX_FACTOR up / DOWN_MAX_FACTOR down at once. Raises are held
        back by the rest level and the recent flicker peak.

        override: None for a clean input that fired; for a burst of misses
        True / False = whether the flicker cap is ignored."""
        if pk <= 1e-9 or m <= 0:
            return
        f = TARGET * T / (pk * m)
        f = min(MISS_UP_MAX if override is not None else UP_MAX_FACTOR,
                max(DOWN_MAX_FACTOR, f))
        new_m = m * f ** (share * min(1.0, k))
        if abs(math.log(new_m / max(1e-9, g.m))) < DEADBAND:
            return               # already there: no nudges, no log
        if new_m > m:
            if g.rest is not None and g.rest > 1e-9:
                cap = REST_CAP * T / g.rest
                if cap < new_m:
                    why += ", held back by rest level %.0f%%" % (
                        g.rest * m / T * 100)
                new_m = min(new_m, cap)
            if override:
                g.flick_pk = None    # the user's attempts win
            elif g.flick_pk is not None and g.flick_pk > 1e-9:
                cap = FLICKER_TARGET * T / g.flick_pk
                if cap < new_m:
                    why += ", held back by flicker %.0f%%" % (
                        g.flick_pk * m / T * 100)
                new_m = min(new_m, cap)
            if new_m > g.m:
                self._set(g, name, new_m, lo, hi, now, "up: " + why)
            else:
                logger.info("auto sens %s: %s, not raised (x%.2f)",
                            name, why, g.m)
        elif new_m < m and new_m < g.m:
            self._set(g, name, new_m, lo, hi, now, "down: " + why)

    def _set(self, g, name, new_m, lo, hi, now, why):
        new_m = max(lo, min(hi, new_m))
        if abs(new_m - g.m) < 1e-6:
            return
        g.m = new_m
        self._dirty = True
        if now - g.last_log >= LOG_EVERY_S:
            g.last_log = now
            logger.info("auto sens %s -> x%.2f (%s)", name, new_m, why)


_inst = None
_inst_lock = threading.Lock()


def instance() -> AutoSens:
    global _inst
    if _inst is None:
        with _inst_lock:
            if _inst is None:
                _inst = AutoSens()
    return _inst
