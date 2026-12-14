"""Automatic threshold correction: the threshold follows the resting value.

Named "automatic sensitivity correction 2" until 2026-12-06 ("改名 自動閾値
補正(試験中)"), when the first one (src/auto_sens.py, no longer used) was
removed. The setting keeps its key, CONFIG_KEY.

User request 2026-12-05: "自動感度補正2を追加して新方式を開発する / 新方式では
何もジェスチャーしてない時の値と閾値の差を見て、何もジェスチャーしてない時の
値が変動したら閾値もリアルタイムで変動させ差を一定に保つ". (The first
automatic sensitivity correction, src/auto_sens.py, is on hold: "うまくいかない
ので保留".)

For every bound gesture this follows its value while no gesture is being
made (the resting value), and moves the threshold by as much as the resting
value has moved since the reference:

    threshold now = threshold set + k x (rest now - rest at reference)

so the gap between the resting value and the threshold stays what it was.
The reference is the resting value when the threshold was set (or when the
correction first learned it). There is no reset button (removed 2026-12-06:
setting the threshold takes the reference again anyway).

Stuck over a lowered threshold (2026-12-06 "追従は必要 / 追従の結果、
入力しっ放しになったら直前の閾値に戻す"): when the value has been over the
threshold for STUCK_S, is still under the threshold set (it is an input
only because the threshold followed the resting value down), and the
threshold then was lower than it was in the DIP_MAX_S before the value went
over (or before the input it is held in began), the resting value is put back to the highest it was then (median of
3 frames; no higher than the reference, so the threshold no higher than
the one set) and kept at least there until the value is back down where
that lowered threshold's inputs began (or the threshold is set anew, or the
resting value follows up past it). An input over the threshold set is left
alone: a smile after the resting value had come down from a rise was
cancelled in a replay of the dist302 log. dist302 log 12:29:01: Mouth right fell
to 0.10 after an input, came back to 0.35, was held as an input at 0.11,
and the threshold stayed at 0.263 under the value for 30 s (pointer jump).

Resting value (2026-12-05 "そのような遊びは作らない / リアルタイムに /
意図的な入力かどうかは旧方式と同じ方法で見分ける", then "1秒では遅すぎる /
できる限り比べる側も素早く変更して"): the value itself, every frame, except
during an intentional input, judged as in the first correction
(src/auto_sens.py) against a low quantile (BASE_Q; median of 3 frames)
of the last CREEP_S:

- an episode starts when the value is START of the way from that low
  value (or from the highest such value of the last DIP_MAX_S, outside
  inputs, if higher: coming back up from a dip is no input) to the
  threshold; the resting value is held at that low value
  from then on (so the threshold is back where the rise began);
- it is let go (follows again) when the rise to the threshold took longer
  than CREPT_S (crept; 1 s until 2026-12-08 "「ずれ」と判定する境目を、
  1秒から2秒に"), when head tracking moved the pointer MOVE_PX or more
  during that rise (2026-12-08 "ヘッドトラッキングでポインタが大きめに
  動いた時の入力も意図的ではないと判定できる"), when the face brightness
  changed LIGHT_SHARE or more from LIGHT_PRE_S before the rise to the
  threshold (2026-12-09 "午前は環境光で揺れや入力が跳ね上がるのは防げない";
  src/light_watch.py), when the episode zig-zags like flicker (J_VIOLENT,
  R_VIOLENT, after INTENT_MIN_S), when it never reaches the threshold
  within NEAR_MAX_S, or after HOLD_MAX_S;
- the episode ends when the value is back under START and its short
  average under END; the resting value then follows again.

An input let go is no drift if the value then falls back (BACK_SHARE of
its rise, within BACK_MAX_S): its values are then taken back out of where
the value usually was (DIP_MAX_S), so the next rise is measured from
where the let-go one began (2026-12-08 "入力した分だけ閾値が逃げる挙動が
しばらく続く"; dist306 log 18:06:53, Mouth left pressed from 0.34, let go
as crept after 1.1 s: the threshold went up with the value to 1.12, the
0.8-0.9 of the press was where the value usually was for 5 s, and the
next presses, 0.58 -> 0.92, followed by the threshold too, until 18:07:08).

A value at 0 (ZERO_V) is the bottom of the gesture's range, not a resting
value: the resting value is held meanwhile.

While another bound gesture is over its threshold the resting value is
held and nothing is judged (2026-12-05 "他のジェスチャー中の変動は判定に
入れないで"): a gesture that moves along with another one is not taken for
a creep or a flicker. It is held at its value from just before the other
gesture began to rise (the time of that gesture's lowest value in the last
CREEP_S), not at its own lowest value: a gesture that moves the other way
(Mouth left while Mouth right is made) was held at 0 (dist299), nor under
where it usually was in the last DIP_MAX_S (dist308: that time could be in
a dip of its own, and the threshold fell with it). Until
dist299 a gesture held as intentional counted too, and two such gestures
held each other, and with them every other one, for 20 s and more. A
gesture that is being input itself is held by another one for at most
OTH_MAX_S (two gestures held as inputs no longer hold each other for
good). "Being input" lasts from going over the threshold until the episode
ends (the value back down; an input held as intentional that stays under
its threshold holds nothing, since dist306), so a gesture pushed the other way is
held until the other one is back at rest, and then until its own value
is back up where it was (at most CREEP_S); the window does not take the
dip either.

Every frame is written to auto_thresh_log.jsonl (FRAME_LOG_MAX bytes,
then auto_thresh_log.1.jsonl).

Kept per profile, camera and gesture (the reference and the threshold it
belongs to) in auto_thresh.json under the user data folder.
"""
import collections
import json
import logging
import math
import os
import threading
import time

logger = logging.getLogger("AutoThresh")

CONFIG_KEY = "gesture_auto_sens2"   # profile setting: > 0 = on (always
                                    # full strength since 2026-12-14), 0 = off
OFF_KEY = "gesture_auto_thresh_off"  # {gesture: True}: threshold not moved
STRENGTH_MAX = 100

# Episode and shape measures, as in src/auto_sens.py.
START = 0.45
END = 0.25
S_ALPHA = 0.35
INTENT_MIN_S = 0.2
NEAR_MAX_S = 4.0
J_VIOLENT = 0.8
REV_MIN = 0.12
CREPT_S = 2.0       # a rise to the threshold slower than this: no input
MOVE_PX = 200.0     # ... nor one while the head moved the pointer this far
BACK_SHARE = 0.5    # an input let go whose value falls back this share
BACK_MAX_S = 10.0   # ... of its rise within this: it was no drift
LIGHT_SHARE = 0.15  # ... nor one while the light on the face changed
LIGHT_PRE_S = 0.5   # ... this much (from this long before it began)
R_VIOLENT = 0.2
CREEP_S = 1.0       # the window rises are measured in
BASE_Q = 0.25       # ... from this quantile of it
DIP_MAX_S = 5.0     # ... and not from under its highest in this long
ZERO_V = 1e-6       # a value this low is at the bottom of its range
HOLD_MAX_S = 30.0   # a held input longer than this is let go
WARMUP_N = 30       # frames before episodes and a first reference
REF_DELAY_S = 1.0   # the reference is the value this long after the
                    # threshold is set (2026-12-05 "閾値を変更した1秒後の
                    # 値を使う 次の閾値変更まで変えない")
MIN_THR_SHARE = 0.1  # the moved threshold never goes under this x the set one

FILE_NAME = "auto_thresh.json"
FRAME_LOG = "auto_thresh_log.jsonl"
FRAME_LOG_MAX = 30 * 1024 * 1024
OTH_MAX_S = 4.0
STUCK_S = 1.0       # over a lowered threshold this long: put it back
OVER_GAP_S = 0.3    # ... dips under it shorter than this do not count
SAVE_EVERY_S = 60.0
LOG_EVERY_S = 10.0


def strength(cfg) -> float:
    """0.0 (off) or 1.0 (on) from the profile setting. A checkbox at
    100% since 2026-12-14 ("チェックボタンに変更、100%固定に"); an older
    profile's partial strength counts as on."""
    try:
        v = float((cfg or {}).get(CONFIG_KEY, 0) or 0)
    except Exception:
        v = 0.0
    return 1.0 if v > 0 else 0.0


class _G:
    __slots__ = ("rest", "ref", "thr", "n", "last_log", "win", "p1", "p2",
                 "pd1", "s", "ep", "held", "base", "ep_start", "ep_peak",
                 "ep_d2", "ep_n", "ep_rev", "ep_cross", "ref_due", "over",
                 "oth", "oth_t", "oth_base", "oth_cap", "low_t", "med", "ep_over",
                 "post_until", "hist", "zero", "zero_base", "ep_end_t",
                 "over_t", "stuck", "stuck_rest", "stuck_low",
                 "stuck_checked", "rhist", "r1", "r2", "under_t",
                 "skip_t", "ep_move", "back")

    def __init__(self):
        self.rest = None
        self.ref = None
        self.ref_due = None   # time the reference is to be taken
        self.over = False     # over its (moved) threshold last frame
        self.oth = False      # another gesture is being input
        self.oth_t = 0.0
        self.oth_base = 0.0
        self.oth_cap = False
        self.ep_over = False   # this episode went over the threshold
        self.post_until = 0.0  # still held after another input, until
        self.hist = collections.deque()   # (time, base): falling maxima
        self.zero = False
        self.zero_base = 0.0
        self.ep_end_t = -1e9
        self.over_t = 0.0      # when it last went over its threshold
        self.under_t = -1e9    # when it last went under it
        self.skip_t = None     # last frame held by another input
        self.ep_move = 0.0     # pointer moved by the head in the rise, px
        self.back = None       # input let go: [time, began, base, peak]
        self.stuck = False     # the threshold put back (see STUCK_S)
        self.stuck_rest = 0.0
        self.stuck_low = 0.0
        self.stuck_checked = False
        self.rhist = collections.deque()  # (time, resting value, median 3)
        self.r1 = self.r2 = None
        self.low_t = 0.0     # time of the lowest value in the window
        self.med = 0.0
        self.thr = None
        self.n = 0
        self.last_log = 0.0
        self.win = collections.deque()   # (time, median of 3)
        self.p1 = self.p2 = self.s = None
        self.pd1 = 0.0
        self.ep = False
        self.held = False
        self.base = 0.0
        self.ep_start = 0.0
        self.ep_peak = 0.0
        self.ep_d2 = 0.0
        self.ep_n = 0
        self.ep_rev = 0
        self.ep_cross = False


class AutoThresh:
    def __init__(self):
        self._lock = threading.Lock()
        self._g = {}            # (scope, gesture) -> _G
        self._last_t = None
        self._last_save = time.monotonic()
        self._dirty = False
        self._path = None
        self._flog = None
        self._flog_path = None
        self._flog_bytes = 0
        self._move = 0.0        # pointer moved by the head this frame, px
        self._light = None      # (face brightness, left-right balance)
        self._lhist = collections.deque()   # (time, face brightness)
        self._flog_flush = 0.0
        self._events = []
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
            for scope, gs in (data.get("scopes") or {}).items():
                for name, d in gs.items():
                    g = _G()
                    g.ref = None if d.get("ref") is None else float(d["ref"])
                    g.thr = None if d.get("thr") is None else float(d["thr"])
                    self._g[(scope, name)] = g
        except Exception as e:
            logger.warning("auto_thresh.json not loaded: %s", e)

    def save(self):
        p = self._file()
        if not p:
            return
        with self._lock:
            out = {}
            for (scope, name), g in self._g.items():
                if g.ref is not None:
                    out.setdefault(scope, {})[name] = {
                        "ref": round(g.ref, 6), "thr": g.thr}
            self._dirty = False
        try:
            tmp = p + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"version": 1, "scopes": out}, f, indent=1)
            os.replace(tmp, p)
        except Exception as e:
            logger.warning("auto_thresh.json not saved: %s", e)

    @staticmethod
    def _scope(profile):
        try:
            from src.utils import camera_names
            cam = camera_names.current_key()
        except Exception:
            cam = None
        return profile + "|" + cam if cam else profile

    # -- use ----------------------------------------------------------- #

    @staticmethod
    def _shift(g, thr, k, rest):
        if rest is None or g.ref is None:
            return 0.0
        return max(k * (rest - g.ref), (MIN_THR_SHARE - 1.0) * thr)

    def update(self, profile, items, k, new_frame=True, now=None, move=0.0,
               light=None):
        """items: {gesture: (value, threshold set)}. Learns on a new camera
        frame; returns {gesture: amount to add to its threshold}. move:
        how far head tracking moved the pointer since the last frame, px.
        light: (face brightness, left-right balance) this frame, or None
        (src/light_watch.py)."""
        if now is None:
            now = time.monotonic()
        scope = self._scope(profile)
        out = {}
        frame = []
        with self._lock:
            if new_frame:
                try:
                    self._move = max(0.0, float(move or 0.0))
                except Exception:
                    self._move = 0.0
                self._light = light
                if light is not None:
                    self._lhist.append((now, float(light[0])))
                while self._lhist and self._lhist[0][0] < (
                        now - CREPT_S - LIGHT_PRE_S - 1.0):
                    self._lhist.popleft()
            # Gestures being input (over their threshold, or back under
            # it but not yet back down to rest; as of the last frame) ->
            # when each began to rise.
            busy = {}
            for n in items:
                g = self._g.get((scope, n))
                if g is not None and self._busy(g):
                    busy[n] = g.low_t
            for name, (val, thr) in items.items():
                try:
                    val, thr = float(val), float(thr)
                except Exception:
                    continue
                if not (math.isfinite(val) and math.isfinite(thr)
                        and thr > 0):
                    continue
                g = self._g.get((scope, name))
                if g is None:
                    g = self._g[(scope, name)] = _G()
                if new_frame:
                    since = [t0 for n, t0 in busy.items() if n != name]
                    self._learn(g, name, val, thr, k, now,
                                min(since) if since else None)
                # Threshold set anew: the gap to keep is the one now.
                if g.thr is None or abs(g.thr - thr) > 1e-9:
                    if g.thr is not None:
                        logger.info("auto sens 2 %s: threshold set, "
                                    "reference taken again", name)
                    g.thr = thr
                    g.ref = None
                    g.ref_due = now + REF_DELAY_S
                    self._dirty = True
                shift = self._shift(g, thr, k, g.rest)
                out[name] = shift
                if new_frame:
                    was = g.over
                    g.over = val > thr + shift
                    if g.over and not was:
                        if now - g.under_t > OVER_GAP_S:
                            g.over_t = now
                            g.stuck_checked = False
                    elif was and not g.over:
                        g.under_t = now
                    if g.over and g.ep:
                        g.ep_over = True
                    frame.append([name, round(val, 4), round(thr + shift, 4),
                                  round(g.rest, 4) if g.rest is not None
                                  else None,
                                  (1 if g.ep else 0) + (2 if g.held else 0)
                                  + (4 if g.oth else 0) + (8 if g.over
                                                           else 0)
                                  + (16 if g.stuck else 0)])
                if (abs(shift) > 1e-9 and now - g.last_log >= LOG_EVERY_S
                        and new_frame):
                    g.last_log = now
                    logger.info("auto sens 2 %s: rest %.3f (ref %.3f), "
                                "threshold %.3f -> %.3f", name, g.rest,
                                g.ref, thr, thr + shift)
        if frame:
            self._write_frame(now, frame)
        if self._dirty and now - self._last_save > SAVE_EVERY_S:
            self._last_save = now
            self.save()
        return out

    def _learn(self, g, name, val, thr, k, now, other_since=None):
        self._stuck_check(g, name, val, thr, k, now)
        self._learn_rest(g, name, val, thr, k, now, other_since)
        if g.stuck:
            if g.rest >= g.stuck_rest and not g.held:
                g.stuck = False   # it follows up past it by itself
                self._event(name, "threshold follows again (rest up)")
            else:
                g.rest = g.stuck_rest
        # Resting value history, median of 3 frames (a one-frame spike
        # is no threshold to go back to).
        r = g.rest
        if r is not None:
            m = sorted((r, g.r1 if g.r1 is not None else r,
                        g.r2 if g.r2 is not None else r))[1]
            g.r2, g.r1 = g.r1, r
            g.rhist.append((now, m))
        while g.rhist and g.rhist[0][0] < (now - DIP_MAX_S - HOLD_MAX_S
                                           - STUCK_S - 1.0):
            g.rhist.popleft()

    def _stuck_check(self, g, name, val, thr, k, now):
        if g.stuck and (g.ref_due is not None or val <= g.stuck_low):
            g.stuck = False
            self._event(name, "threshold follows again")
        if (g.stuck or g.stuck_checked or not g.over or g.rest is None
                or g.ref is None or now - g.over_t < STUCK_S):
            return
        g.stuck_checked = True    # once each time it goes over
        if g.med >= thr:
            return    # over the threshold set too: an input
        # Before the value went over, or before the input it is held in
        # began if that was earlier (dist302 log: held from 12:29:01 at
        # 0.11, the level before the drop was 12:28:58).
        t1 = min(g.over_t, g.ep_start) if g.ep else g.over_t
        hi = max((m for t, m in g.rhist
                  if t1 - DIP_MAX_S <= t <= t1), default=None)
        if hi is None:
            return
        hi = min(hi, g.ref)
        if hi <= g.rest + 1e-6:
            return    # the threshold was not lowered
        low = g.rest
        g.stuck = True
        g.stuck_rest = hi
        g.stuck_low = low + START * (thr + self._shift(g, thr, k, low) - low)
        self._event(name, "stuck over the lowered threshold %.1fs: rest "
                    "%.4f -> %.4f (until under %.4f)" % (
                        now - g.over_t, low, hi, g.stuck_low))

    def _learn_rest(self, g, name, val, thr, k, now, other_since=None):
        # Signal shape (as in auto_sens).
        if g.p1 is None:
            g.p1 = g.p2 = g.s = val
        d1 = val - g.p1
        d2 = abs(val - 2.0 * g.p1 + g.p2)
        med = sorted((val, g.p1, g.p2))[1]
        g.p2, g.p1 = g.p1, val
        pd1, g.pd1 = g.pd1, d1
        g.s += S_ALPHA * (val - g.s)
        g.med = med
        g.n += 1

        # Another gesture being input: hold, judge nothing (a gesture over
        # its own threshold: for at most OTH_MAX_S).
        if other_since is None:
            g.oth_cap = False
        elif g.oth and self._busy(g) and now - g.oth_t > OTH_MAX_S:
            g.oth_cap = True
        if g.oth_cap:
            other_since = None
        holding = other_since is not None
        if holding and not g.oth:
            g.oth = True
            g.oth_t = now
            if g.held or g.ep or now - g.ep_end_t < CREEP_S:
                # In (or just out of) an input of its own: where that
                # input rose from. The value when the other one began to
                # rise was its own input (dist304 log 23:40:29, Raise left
                # eyebrow held at 3.06 by Close left eye: threshold 5.18,
                # and the next raises missed).
                g.oth_base = g.base
            else:
                # Its value when the other gesture began to rise.
                # (The window holds no held values: the last one before
                # it, if none since then.)
                g.oth_base = next((m for t, m in g.win
                                   if t >= other_since),
                                  g.win[-1][1] if g.win else med)
                # Not from under where it usually was (DIP_MAX_S): that
                # time can fall in a dip of its own (dist307 log 13:49:16,
                # pointer jump then gaze move: Mouth left pushed down to
                # 0.48 by Mouth right, then held there when looking down
                # raised Close left eye; threshold 1.82 -> 1.26, and the
                # look down itself, 0.94 -> 1.38, was a left click).
                if g.hist:
                    g.oth_base = max(g.oth_base, g.hist[0][1])
            self._event(name, "hold (other input) at %.4f" % g.oth_base)
        if not holding and g.oth:
            g.oth = False
            g.post_until = now + CREEP_S
            self._event(name, "other input over")
            if g.ep:
                g.ep_start += now - g.oth_t
        # After the other input, until it is back up where it was (at most
        # CREEP_S): Mouth left / right push each other to 0, and the way
        # back up from 0 read as a quick rise, an input held at 0 for 30 s
        # (dist300 log 00:13:14, 00:16:10).
        post = (not holding and now < g.post_until
                and val < g.oth_base)
        if not post:
            g.post_until = 0.0
        # A value at 0 is no resting value: the gesture is pushed under
        # the bottom of its range (Mouth right while the mouth is a little
        # to the left, 23 s at 0 in the dist301 log from 00:56:39). Held
        # where it usually was; the way back up was read as an input.
        zero = (not holding and not post and val <= ZERO_V
                and g.rest is not None)
        if zero and not g.zero:
            g.zero = True
            g.zero_base = (g.base if g.held else
                           max(g.rest, g.hist[0][1]) if g.hist else g.rest)
            self._event(name, "hold (at 0) at %.4f" % g.zero_base)
        elif not zero and g.zero:
            g.zero = False
            self._event(name, "off 0")
        hb = g.zero_base if zero else g.oth_base
        hold = holding or post or zero
        # The window takes neither the dip nor the rise (dist304 log
        # 00:00:35, Mouth right rose to 0.65 with Smile left; 0.6 then was
        # "where it usually was" for 5 s and the next pointer jumps missed).
        # Nor the held value, only once when the hold is over (from there a
        # rise is measured): held values in the window were the next hold
        # value, and the 5 s "usual level" (dist305 log 09:19:08, Mouth
        # left held at 0.70 for 18 s, the threshold at 0.93 while the value
        # was 0.35-0.46, and the left clicks at 0.90 missed).
        if holding or post:
            g.skip_t = now
        else:
            if g.skip_t is not None:
                g.win.append((g.skip_t, g.oth_base))
                g.skip_t = None
            g.win.append((now, hb if hold else med))
        while len(g.win) > 1 and g.win[0][0] < now - CREEP_S:
            g.win.popleft()
        low = min(m for _t, m in g.win)
        g.low_t = max(t for t, m in g.win if m == low)
        # Where a rise is measured from: a low quantile of the window,
        # not its lowest value. With the lowest value a dip and the way
        # back (Mouth left 0.37 -> 0.00 -> 0.37 in 0.15 s, dist300 log
        # 00:07:31) read as a quick rise: an input, held at 0 for 30 s.
        ms = sorted(m for _t, m in g.win)
        low = ms[int(BASE_Q * (len(ms) - 1))]
        # ... and not from under where it usually was in the last
        # DIP_MAX_S: the way back up from a dip of its own is no input
        # either (dist301 log 00:58:00, Mouth right fell to 0 for 3.7 s,
        # came back to 0.27, was held at 0 as an input, read over its
        # threshold 0.146 for 30 s and jumped the pointer).
        # An input let go that falls back was no drift: its values are
        # no level the value usually was.
        if g.back is not None:
            if now - g.back[0] > BACK_MAX_S:
                g.back = None
            elif not hold:
                g.back[3] = max(g.back[3], med)
                b0 = g.back[2]
                lvl = b0 + BACK_SHARE * (g.back[3] - b0)
                if med <= lvl:
                    t0 = g.back[1]
                    while g.hist and g.hist[-1][0] >= t0:
                        g.hist.pop()
                    # Nor the way down (dist305 log 09:23:34: 0.65 of it
                    # was where the next press was measured from).
                    keep = [x for x in g.win if x[1] <= lvl]
                    g.win.clear()
                    g.win.extend(keep or [(now, med)])
                    g.back = None
                    if not g.held:
                        g.ep = False
                        g.ep_end_t = now
                    self._event(name, "input let go fell back: measured "
                                "from %.4f again" % b0)
        # Not from a window that holds an input (its tail included).
        if not (hold or g.ep) and now - g.ep_end_t > CREEP_S:
            while g.hist and g.hist[-1][1] <= low:
                g.hist.pop()
            g.hist.append((now, low))
        while len(g.hist) > 1 and g.hist[0][0] < now - DIP_MAX_S:
            g.hist.popleft()
        if g.hist:
            low = max(low, g.hist[0][1])

        if hold:
            g.rest = hb
            if g.ep:   # its own episode may still end meanwhile
                base = g.base if g.held else low
                span = thr + self._shift(g, thr, k, base) - base
                if span <= 1e-9 or ((g.s - base) / span < END
                                    and (val - base) / span < START):
                    g.ep = g.held = False; g.ep_end_t = now
            self._take_ref(g, name, val, thr, now)
            return

        base = g.base if g.held else low
        span = thr + self._shift(g, thr, k, base) - base
        if span <= 1e-9:
            g.ep = g.held = False; g.ep_end_t = now
            g.rest = val
            self._take_ref(g, name, val, thr, now)
            return
        q = (val - base) / span
        qs = (g.s - base) / span
        if not g.ep and q >= START and g.n > WARMUP_N:
            self._event(name, "input starts, held at %.4f" % low)
            g.ep = g.held = True
            g.base = base = low
            g.ep_start = now
            g.ep_peak = val
            g.ep_d2 = 0.0
            g.ep_n = 0
            g.ep_rev = 0
            g.ep_cross = False
            g.ep_over = False
            g.ep_move = 0.0
        if g.ep:
            g.ep_peak = max(g.ep_peak, val)
            g.ep_d2 += d2
            g.ep_n += 1
            if d1 * pd1 < 0 and min(abs(d1), abs(pd1)) >= REV_MIN * max(
                    span, g.ep_peak - base):
                g.ep_rev += 1
            if not g.ep_cross:
                g.ep_move += self._move
            if g.held:
                dur = now - g.ep_start
                why = None
                if q > 1.0 and not g.ep_cross:
                    g.ep_cross = True
                    if dur > CREPT_S:
                        why = "crept (%.1fs to the threshold)" % dur
                    elif g.ep_move >= MOVE_PX:
                        why = "head moved (pointer %.0f px)" % g.ep_move
                    else:
                        lc = self._light_change(g.ep_start - LIGHT_PRE_S)
                        if lc >= LIGHT_SHARE:
                            why = "light changed (%.0f%%)" % (lc * 100)
                if why is None and dur >= INTENT_MIN_S:
                    a = max(1e-9, g.ep_peak - base)
                    j = (g.ep_d2 / g.ep_n) / a
                    rv = g.ep_rev / g.ep_n
                    if j >= J_VIOLENT or rv >= R_VIOLENT:
                        why = "flicker (j %.2f, r %.2f)" % (j, rv)
                if why is None and not g.ep_cross and dur > NEAR_MAX_S:
                    why = "under the threshold for %.0fs" % dur
                if why is None and dur > HOLD_MAX_S:
                    why = "held over %.0fs" % HOLD_MAX_S
                if why is not None:
                    g.held = False
                    g.back = [now, g.ep_start, base, max(val, g.ep_peak)]
                    self._event(name, "not an input: " + why)
            if qs < END and q < START:
                g.ep = g.held = False
                g.ep_end_t = now
                self._event(name, "input over")
        g.rest = g.base if g.held else val
        self._take_ref(g, name, val, thr, now)

    def _take_ref(self, g, name, val, thr, now):
        # Not while the gesture is over its threshold or in an input: the
        # threshold would go under the resting value and stay over it
        # (dist300 log: reference Mouth left 0.813, threshold 0.770; it
        # read over its threshold all along and held every other gesture).
        # Then it is taken as soon as that is over.
        if val >= thr or g.ep or g.oth:
            return
        if g.ref_due is not None and now >= g.ref_due:
            # The value REF_DELAY_S after the threshold was set (2026-12-05
            # "1秒後の値": that frame's value, not the lowest of the second);
            # kept until the threshold is set again.
            g.ref_due = None
            g.ref = val
            self._dirty = True
            logger.info("auto sens 2 %s: reference %.3f (threshold %.3f)",
                        name, g.ref, g.thr or thr)
        elif g.ref is None and g.ref_due is None and g.n >= WARMUP_N:
            g.ref = g.rest
            self._dirty = True
            logger.info("auto sens 2 %s: reference rest %.3f (threshold "
                        "%.3f)", name, g.ref, g.thr or thr)

    def _light_change(self, since):
        """How much the face brightness changed since `since`: (highest -
        lowest) / lowest; 0 when unknown."""
        b = [x for t, x in self._lhist if t >= since]
        if len(b) < 2:
            return 0.0
        lo = min(b)
        return (max(b) - lo) / lo if lo > 1.0 else 0.0

    @staticmethod
    def _busy(g):
        # An input under its threshold holds no other gesture (dist305 log
        # 09:19: small Mouth right rises, 0.34-0.39 under its threshold
        # 0.41, held Mouth left again and again).
        return g.over or (g.ep and g.ep_over)

    def _event(self, name, text):
        self._events.append([name, text])

    def _write_frame(self, now, frame):
        """One line per camera frame: t, [[gesture, value, threshold now,
        rest, flags (1 episode, 2 held, 4 held by another input, 8 over)]],
        m: pointer moved by the head (px), b: face brightness, lr: its
        left-right balance, and what happened."""
        if self._flog_path == "":
            return
        try:
            if self._flog is None:
                if self._flog_path is None:
                    from src import paths
                    self._flog_path = os.path.join(
                        str(paths.user_data_dir()), FRAME_LOG)
                self._flog = open(self._flog_path, "a", encoding="utf-8")
                self._flog_bytes = self._flog.tell()
            rec = {"t": round(time.time(), 3), "g": frame}
            if self._move > 0:
                rec["m"] = round(self._move, 1)
            if self._light is not None:
                rec["b"] = round(float(self._light[0]), 1)
                rec["lr"] = round(float(self._light[1]), 3)
            if self._events:
                rec["e"] = self._events
                self._events = []
            line = json.dumps(rec, ensure_ascii=False,
                              separators=(",", ":")) + chr(10)
            self._flog.write(line)
            self._flog_bytes += len(line)
            if now - self._flog_flush >= 1.0:
                self._flog_flush = now
                self._flog.flush()
            if self._flog_bytes > FRAME_LOG_MAX:
                self._flog.close()
                self._flog = None
                old = self._flog_path.replace(".jsonl", ".1.jsonl")
                os.replace(self._flog_path, old)
        except Exception as e:
            self._events = []
            if self._flog is None:
                self._flog_path = ""   # could not open: give up quietly
            logger.debug("auto_thresh frame log: %s", e)


_inst = None
_inst_lock = threading.Lock()


def instance() -> AutoThresh:
    global _inst
    if _inst is None:
        with _inst_lock:
            if _inst is None:
                _inst = AutoThresh()
    return _inst
