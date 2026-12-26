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
resting value it is held at is under the usual level (see below) of when
the input began, the resting value is put back to that level (no higher
than the reference, so the threshold no higher than the one set) and kept
at least there until the value is back down where that lowered threshold's
inputs began (or the threshold is set anew, or the resting value follows up
past it). An input over the threshold set is left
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
  value (or from the usual level, if higher: coming back up from a dip is
  no input) to the threshold; the resting value is held at that low value
  from then on (so the threshold is back where the rise began);
- an episode that starts within CHAIN_S of the one before is held at the
  level of that one, if lower (by CHAIN_SHARE of the gap at most, and only
  while it reaches the threshold within CHAIN_RISE_S): someone who presses
  again before quite letting go starts from higher up each time;
- it is let go (follows again) when the rise to the threshold took longer
  than CREPT_S (crept; 1 s until 2026-12-08 "「ずれ」と判定する境目を、
  1秒から2秒に"), when head tracking moved the pointer MOVE_PX or more
  during that rise (2026-12-08 "ヘッドトラッキングでポインタが大きめに
  動いた時の入力も意図的ではないと判定できる"), when the face brightness
  changed LIGHT_SHARE or more from LIGHT_PRE_S before the rise to the
  threshold (2026-12-09 "午前は環境光で揺れや入力が跳ね上がるのは防げない";
  src/light_watch.py), when the episode zig-zags like flicker (J_VIOLENT,
  R_VIOLENT, after INTENT_MIN_S), when it never reaches the threshold
  within NEAR_MAX_S, or after HOLD_MAX_S. "The rise" is the last half of
  the gap before the threshold (for the pointer its last MOVE_S), not the
  time since the episode began: a value that had hovered half way up for a
  second was refused for the pointer movement of that second (dist327 log
  15:46:19; four of the five "head moved" in 50 minutes were real presses);
- the episode ends when the value is back under START and its short
  average under END; the resting value then follows again;
- an input back under the threshold for HALF_S that has not gone back to
  rest is let go: where it settled is the resting value;
- a quick rise (ONTOP_Q of the gap) on top of an input that has settled
  over the threshold (for ONTOP_S, steady within ONTOP_STEADY) is a press of
  its own, in the same way (the head turned, and that was read as an input).
  Not on top of one that has settled under it: that rise is over the
  threshold before it is ONTOP_Q high, and one press was cut in two
  (dist328). Nor after 1 s, steady or not, as in dist328: a held smile
  (wheel) deepens and wavers by that much, and 73 of 120 were cut in 5 hours
  (48 by dist327).

The usual level is the USUAL_Q quantile of the values of the last USUAL_S
without an input. Until dist327 it was the highest low value of the last
5 s, so whatever raised the value for a moment (a slow or half-made press,
the way down from one) raised the threshold for the presses of the next
5 s; those were missed, were pressed again harder without quite letting go,
and raised it further (2026-12-24 "左クリックしきい値逃げがだんだん多くなり
制御不能に"; dist327 log 15:51:38, six presses in 10 s from 0.133, 0.133,
0.173, 0.192, 0.192, none of them a click). Replayed: left clicks missed
48 -> 13 of 277, pointer jumps 39 -> 5 of 264.

An input let go is no drift if the value then falls back (BACK_SHARE of
its rise, within BACK_MAX_S): its values are then taken back out of the
usual level, so the next rise is measured from where the let-go one began
(2026-12-08 "入力した分だけ閾値が逃げる挙動がしばらく続く"; dist306 log
18:06:53, Mouth left pressed from 0.34, let go as crept after 1.1 s: the
threshold went up with the value to 1.12, the 0.8-0.9 of the press was
where the value usually was for 5 s, and the next presses, 0.58 -> 0.92,
followed by the threshold too, until 18:07:08).

A value at 0 (ZERO_V) is the bottom of the gesture's range, not a resting
value: the resting value is held meanwhile.

While another bound gesture is over its threshold the resting value is
held and nothing is judged (2026-12-05 "他のジェスチャー中の変動は判定に
入れないで"): a gesture that moves along with another one is not taken for
a creep or a flicker. It is held at its value from just before the other
gesture began to rise (the time of that gesture's lowest value in the last
CREEP_S), not at its own lowest value: a gesture that moves the other way
(Mouth left while Mouth right is made) was held at 0 (dist299), nor under
its usual level (dist308: that time could be in a dip of its own, and the
threshold fell with it). Until dist299 a gesture held as intentional counted too, and two such gestures
held each other, and with them every other one, for 20 s and more. A
gesture that is being input itself is held by another one for at most
OTH_MAX_S (two gestures held as inputs no longer hold each other for
good). "Being input" lasts from going over the threshold until the episode
ends (the value back down; an input held as intentional that stays under
its threshold holds nothing, since dist306), so a gesture pushed the other way is
held until the other one is back at rest, and then until its own value
is back up where it was (at most CREEP_S); the window does not take the
dip either.

A gesture whose correction is switched off (OFF_KEY) is judged against the
threshold set, so that its inputs hold the other gestures.

update() is called whether the correction is on or off (k = 0, judged in
states of its own, nothing kept): while it takes something for an input
(`busy`) the direction correction (src/pose_level.py) does not learn.

While either correction is on, every frame is written to
auto_thresh_log.jsonl (see _write_frame), since 2026-12-25 with the raw
values and the head pose ("生値の記録": until then only the corrected values
were there, and whether the correction or the value itself wavered could not
be told). At FRAME_LOG_MAX bytes (18 minutes at 60 frames a second) it is
packed into auto_thresh_log.<time>.jsonl.gz; the last FRAME_LOG_KEEP of
those are kept (half a day: a fault gets looked into hours later).

Kept per profile, camera and gesture (the reference and the threshold it
belongs to) in auto_thresh.json under the user data folder.
"""
import collections
import glob
import gzip
import json
import logging
import math
import os
import shutil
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
MOVE_S = 0.5        # ... (in this long at most)
BACK_SHARE = 0.5    # an input let go whose value falls back this share
BACK_MAX_S = 10.0   # ... of its rise within this: it was no drift
LIGHT_SHARE = 0.15  # ... nor one while the light on the face changed
LIGHT_PRE_S = 0.5   # ... this much (from this long before it began)
R_VIOLENT = 0.2
CREEP_S = 1.0       # the window rises are measured in
BASE_Q = 0.25       # ... from this quantile of it
USUAL_S = 10.0      # ... and not from under the usual level: of this much
USUAL_AGE_S = 15.0  # ... time without an input, no older than this,
USUAL_STEP_S = 0.1  # ... one value this often
USUAL_MIN = 5       # ... (at least so many)
USUAL_Q = 0.4       # ... this quantile
CHAIN_S = 2.0       # a rise this soon after an input is held at its level
CHAIN_SHARE = 0.5   # ... at most this share of the gap under its own
CHAIN_RISE_S = 0.5  # ... until it has taken this long
ONTOP_Q = 0.7       # a rise this high on top of a settled input: a new one
ONTOP_S = 3.0       # ... settled: over the threshold for this long,
ONTOP_STEADY = 0.3  # ... within this share of the gap in the last second
HALF_S = 2.0        # back under the threshold but not at rest this long:
                    # the input is over, and where it settled is the rest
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
FRAME_LOG_KEEP = 40     # packed logs, 5 MB each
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
                 "post_until", "usual", "zero", "zero_base", "ep_end_t",
                 "over_t", "stuck", "stuck_rest", "stuck_low",
                 "stuck_checked", "under_t", "skip_t", "back", "trace",
                 "ep_from", "ep_usual", "cross_t", "chain", "chain_t",
                 "busy_t")

    def __init__(self):
        self.rest = None
        self.ref = None
        self.ref_due = None   # time the reference is to be taken
        self.over = False     # over its (moved) threshold last frame
        self.busy_t = None    # being input (see _busy) since
        self.oth = False      # another gesture is being input
        self.oth_t = 0.0
        self.oth_base = 0.0
        self.oth_cap = False
        self.ep_over = False   # this episode went over the threshold
        self.post_until = 0.0  # still held after another input, until
        self.usual = collections.deque()  # (time, value) without an input
        self.zero = False
        self.zero_base = 0.0
        self.ep_end_t = -1e9
        self.over_t = 0.0      # when it last went over its threshold
        self.under_t = -1e9    # when it last went under it
        self.skip_t = None     # last frame held by another input
        self.back = None       # input let go: [time, began, base, peak]
        self.trace = collections.deque()  # (time, median of 3)
        self.ep_from = 0.0     # where this episode's rise began
        self.ep_usual = None   # the usual level then
        self.cross_t = 0.0     # when it reached the threshold
        self.chain = None      # level the last input was held at
        self.chain_t = 0.0     # ... and when it was over
        self.stuck = False     # the threshold put back (see STUCK_S)
        self.stuck_rest = 0.0
        self.stuck_low = 0.0
        self.stuck_checked = False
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
        self._g_off = {}        # ... while the correction is off
        self._last_t = None
        self._last_save = time.monotonic()
        self._dirty = False
        self._path = None
        self._flog = None
        self._flog_path = None
        self._flog_bytes = 0
        self._flog_retry = 0    # not renamed: next try at this size
        self._move = 0.0        # pointer moved by the head this frame, px
        self._moves = collections.deque()   # (time, px)
        self.busy = False       # a gesture is being input (last frame);
                                # one for over HOLD_MAX_S does not count
        self.made = []          # gestures held as an input (last frame),
                                # still under the threshold or over it
        self._setup = None      # as last written to the frame log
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
               light=None, off=(), log=True, raw=None, head=None, setup=None):
        """items: {gesture: (value, threshold set)}. Learns on a new camera
        frame; returns {gesture: amount to add to its threshold}. move:
        how far head tracking moved the pointer since the last frame, px.
        light: (face brightness, left-right balance) this frame, or None
        (src/light_watch.py). off: gestures whose threshold is not moved.
        log: write the frame log; raw, head, setup: only for that, see
        _write_frame."""
        if now is None:
            now = time.monotonic()
        scope = self._scope(profile)
        states = self._g if k > 0 else self._g_off
        out = {}
        frame = []
        with self._lock:
            if new_frame:
                try:
                    self._move = max(0.0, float(move or 0.0))
                except Exception:
                    self._move = 0.0
                self._moves.append((now, self._move))
                while self._moves[0][0] < now - NEAR_MAX_S - 1.0:
                    self._moves.popleft()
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
                g = states.get((scope, n))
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
                g = states.get((scope, name))
                if g is None:
                    g = states[(scope, name)] = _G()
                kg = 0.0 if name in off else k
                if new_frame:
                    since = [t0 for n, t0 in busy.items() if n != name]
                    self._learn(g, name, val, thr, kg, now,
                                min(since) if since else None)
                # Threshold set anew: the gap to keep is the one now.
                if k <= 0:
                    g.ref, g.ref_due = 0.0, None    # none is needed
                elif g.thr is None or abs(g.thr - thr) > 1e-9:
                    if g.thr is not None:
                        logger.info("auto sens 2 %s: threshold set, "
                                    "reference taken again", name)
                    g.thr = thr
                    g.ref = None
                    g.ref_due = now + REF_DELAY_S
                    self._dirty = True
                shift = self._shift(g, thr, kg, g.rest)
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
                    if not self._busy(g):
                        g.busy_t = None
                    elif g.busy_t is None:
                        g.busy_t = now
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
            if new_frame:
                since = [states[(scope, n)].busy_t for n in out]
                self.busy = any(t0 is not None and now - t0 <= HOLD_MAX_S
                                for t0 in since)
                self.made = [n for n in out if states[(scope, n)].held]
        if frame and log:
            self._write_frame(now, frame, raw, head, setup)
        elif frame:
            self._events = []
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
        # The usual level of when the input it is held in began. (The
        # highest resting value of the 5 s before, until dist327, also cut
        # long presses made after a raised moment, dist327 log 15:36:31.)
        hi = g.ep_usual if g.ep else self._usual(g)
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
                        now - g.over_t, low, hi, g.stuck_low), k > 0)

    @staticmethod
    def _usual(g):
        """The level the value usually was at lately, or None."""
        if len(g.usual) < USUAL_MIN:
            return None
        a = sorted(m for _t, m in g.usual)
        return a[int(USUAL_Q * (len(a) - 1))]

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
        g.trace.append((now, med))
        while g.trace[0][0] < now - NEAR_MAX_S - 1.0:
            g.trace.popleft()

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
                # Not from under where it usually was: that time can
                # fall in a dip of its own (dist307 log 13:49:16,
                # pointer jump then gaze move: Mouth left pushed down to
                # 0.48 by Mouth right, then held there when looking down
                # raised Close left eye; threshold 1.82 -> 1.26, and the
                # look down itself, 0.94 -> 1.38, was a left click).
                usual = self._usual(g)
                if usual is not None:
                    g.oth_base = max(g.oth_base, usual)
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
            usual = self._usual(g)
            g.zero_base = (g.base if g.held else
                           g.rest if usual is None else max(g.rest, usual))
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
        # value, and the usual level (dist305 log 09:19:08, Mouth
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
        low = recent = ms[int(BASE_Q * (len(ms) - 1))]
        # ... and not from under where it usually was (below): the way
        # back up from a dip of its own is no input either
        # (dist301 log 00:58:00, Mouth right fell to 0 for 3.7 s,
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
                    while g.usual and g.usual[-1][0] >= t0:
                        g.usual.pop()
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
                                "from %.4f again" % b0, k > 0)
        if (not (hold or g.ep)
                and (not g.usual or now - g.usual[-1][0] >= USUAL_STEP_S)):
            g.usual.append((now, med))
        while g.usual and (g.usual[0][0] < now - USUAL_AGE_S
                           or len(g.usual) > USUAL_S / USUAL_STEP_S):
            g.usual.popleft()
        usual = self._usual(g)
        if usual is not None:
            low = max(low, usual)

        if hold:
            g.rest = hb
            if g.ep:   # its own episode may still end meanwhile
                base = g.ep_from if g.held else low
                span = thr + self._shift(g, thr, k, base) - base
                if span <= 1e-9 or ((g.s - base) / span < END
                                    and (val - base) / span < START):
                    g.ep = g.held = False; g.ep_end_t = now
            self._take_ref(g, name, val, thr, now)
            return

        # Pressed again on top of an input that has settled over the
        # threshold: not over it for this frame, so that it is a new press
        # when it gets there.
        if (g.held and g.ep_cross and g.over
                and recent > thr + self._shift(g, thr, k, g.base)
                and now - max(g.cross_t, g.over_t) >= ONTOP_S):
            gap = thr + self._shift(g, thr, k, recent) - recent
            # Spread of the window without the rise itself (its top).
            wide = ms[int(0.75 * (len(ms) - 1))] - ms[len(ms) // 10]
            if (gap > 1e-9 and val - recent >= ONTOP_Q * gap
                    and wide <= ONTOP_STEADY * gap):
                self._event(name, "pressed on top of an input: rest %.4f -> "
                            "%.4f" % (g.base, recent), k > 0)
                g.ep = g.held = False
                g.ep_end_t = now
                g.chain = None
                g.rest = val
                return

        base = g.base if g.held else low
        span = thr + self._shift(g, thr, k, base) - base
        if span <= 1e-9:
            g.ep = g.held = False; g.ep_end_t = now
            g.rest = val
            self._take_ref(g, name, val, thr, now)
            return
        q = (val - base) / span
        if not g.ep and q >= START and g.n > WARMUP_N:
            g.ep = g.held = True
            g.ep_from = low
            g.ep_usual = usual
            if g.chain is not None and now - g.chain_t < CHAIN_S:
                low = max(min(low, g.chain), low - CHAIN_SHARE * span)
            self._event(name, "input starts, held at %.4f" % low)
            g.base = base = low
            g.ep_start = now
            g.ep_peak = val
            g.ep_d2 = 0.0
            g.ep_n = 0
            g.ep_rev = 0
            g.ep_cross = False
            g.ep_over = False
        if g.ep:
            g.ep_peak = max(g.ep_peak, val)
            g.ep_d2 += d2
            g.ep_n += 1
            if d1 * pd1 < 0 and min(abs(d1), abs(pd1)) >= REV_MIN * max(
                    span, g.ep_peak - base):
                g.ep_rev += 1
            if (g.held and not g.ep_cross and base < g.ep_from
                    and now - g.ep_start > CHAIN_RISE_S):
                # No quick press: held where its own rise began.
                g.base = base = g.ep_from
            q = (val - base) / span
            if g.held:
                dur = now - g.ep_start
                why = None
                if q > 1.0 and not g.ep_cross:
                    g.ep_cross = True
                    g.cross_t = now
                    # The rise: from when it was last half the gap lower.
                    t0 = next((t for t, m in reversed(g.trace)
                               if m <= val - 0.5 * span), g.ep_start)
                    t0 = max(t0, g.ep_start)
                    moved = sum(px for t, px in self._moves
                                if t >= max(t0, now - MOVE_S))
                    if now - t0 > CREPT_S:
                        why = "crept (%.1fs to the threshold)" % (now - t0)
                    elif moved >= MOVE_PX:
                        why = "head moved (pointer %.0f px)" % moved
                    else:
                        lc = self._light_change(t0 - LIGHT_PRE_S)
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
                # (g.over is as of the last frame: not at the crossing.)
                if (why is None and g.ep_cross and not g.over
                        and now - max(g.under_t, g.cross_t) > HALF_S):
                    why = "half let go for %.0fs" % (now - g.under_t)
                if why is None and dur > HOLD_MAX_S:
                    why = "held over %.0fs" % HOLD_MAX_S
                if why is not None:
                    g.held = False
                    g.back = [now, g.ep_start, base, max(val, g.ep_peak)]
                    self._event(name, "not an input: %s, %.4f from %.4f" % (
                        why, val, base), k > 0)
            # Back where the rise began (not down to the level of the input
            # before it).
            back = g.ep_from if g.held else base
            if ((g.s - back) / span < END and (val - back) / span < START):
                g.chain = (g.base if now - g.ep_start <= HOLD_MAX_S
                           else None)
                g.chain_t = now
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

    def _event(self, name, text, log=False):
        """Noted in the frame log; log: in log.txt too."""
        self._events.append([name, text])
        if log:
            logger.info("auto sens 2 %s: %s", name, text)

    def _write_frame(self, now, frame, raw=None, head=None, setup=None):
        """One line per camera frame. t: time; g: [[gesture, value,
        threshold now, rest, flags (1 episode, 2 held, 4 held by another
        input, 8 over, 16 put back)]]; r: the raw values of the same
        gestures (before the direction correction, the gain and the
        curve); h: the head, yaw, pitch, roll in degrees as the camera sees
        them and x, y, z in cm; m: pointer moved by the head (px); b: face
        brightness, lr: its left-right balance; e: what happened; and in
        the first line of a file and when it changes s: {"view": rate of
        the enlarged view, gesture: [threshold set, gain, curve, corrected
        for the direction, threshold moved]}."""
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
            if raw is not None:
                rec["r"] = [float("%.4g" % raw[f[0]]) for f in frame]
            if head is not None:
                rec["h"] = [round(float(x), 2) for x in head]
            if setup is not None and (setup != self._setup
                                      or not self._flog_bytes):
                rec["s"] = self._setup = setup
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
            if self._flog_bytes > max(FRAME_LOG_MAX, self._flog_retry):
                self._flog.close()
                self._flog = None
                try:
                    os.replace(self._flog_path, self._flog_path.replace(
                        ".jsonl", time.strftime(".%Y%m%d-%H%M%S.jsonl")))
                except OSError:   # being read: again a megabyte later
                    self._flog_retry = self._flog_bytes + (1 << 20)
                else:
                    self._flog_retry = 0
                    threading.Thread(target=_pack_logs,
                                     args=(self._flog_path,),
                                     name="auto_thresh_pack",
                                     daemon=True).start()
        except Exception as e:
            self._events = []
            if self._flog is None:
                self._flog_path = ""   # could not open: give up quietly
            logger.debug("auto_thresh frame log: %s", e)


_pack_lock = threading.Lock()


def _pack_logs(path):
    """Pack the full frame logs next to `path` (one cut off by an exit
    too) and keep the last FRAME_LOG_KEEP."""
    stem = glob.escape(path[:-len(".jsonl")])
    with _pack_lock:
        try:
            for p in glob.glob(stem + ".*.jsonl"):
                tmp = p + ".tmp"
                with open(p, "rb") as f, gzip.open(tmp, "wb", 6) as z:
                    shutil.copyfileobj(f, z, 1 << 20)
                t = os.path.getmtime(p)
                os.utime(tmp, (t, t))
                os.replace(tmp, p + ".gz")
                os.remove(p)
            packed = sorted(glob.glob(stem + ".*.jsonl.gz"),
                            key=os.path.getmtime)
            for p in packed[:-FRAME_LOG_KEEP]:
                os.remove(p)
        except Exception as e:
            logger.debug("auto_thresh frame log not packed: %s", e)


_inst = None
_inst_lock = threading.Lock()


def instance() -> AutoThresh:
    global _inst
    if _inst is None:
        with _inst_lock:
            if _inst is None:
                _inst = AutoThresh()
    return _inst
