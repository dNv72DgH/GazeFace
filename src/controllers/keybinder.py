# Copyright 2023 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import copy
import logging
import math
import threading
import time
import pydirectinput

import src.key_input  # noqa: F401  extended-key flag for PgDn etc.
import win32api

from src import mouse_input

# pydirectinput's FAILSAFE raises if the cursor is in a screen corner — but
# a gaze/head cursor legitimately sits in corners, which would make macro
# keystrokes, launcher clicks and clipboard paste silently abort. Disable it
# globally (mirrors pyautogui.FAILSAFE=False in mouse_controller).
pydirectinput.FAILSAFE = False

import src.shape_list as shape_list
from src.config_manager import ConfigManager
from src.controllers.mouse_controller import MouseController
from src.singleton_meta import Singleton

logger = logging.getLogger("Keybinder")

# Hold time (ms) for a gesture with none set in gesture_hold_ms (0 =
# fire at once). Same default as the gesture options' hold slider.
HOLD_DEFAULT_MS = 0

# disable lag
pydirectinput.PAUSE = 0
pydirectinput.FAILSAFE = False

# Minimum interval (seconds) between consecutive fires of the same
# "control" action (pause / reset / cycle / pointer_jump). Always on,
# independent of the opt-in chattering setting. Stops a gesture that
# noisily oscillates around its threshold from rapid-toggling global
# state (the classic "face control keeps flipping off" symptom).
CONTROL_DEBOUNCE_S = 0.7

# Mouse-page actions that fire once per rising edge through
# _control_debounced rather than mouse_action(). Chattering prevention
# applies to them too (see act()).
CONTROL_ACTIONS = ("pause", "pointer_jump", "gaze_move", "gaze_launcher",
                   "gaze_clipboard", "gaze_taskswitch", "reset", "cycle",
                   "wheel_vh", "wheel_hv")
# Mouse actions that start the wheel rotation mode (src/wheel_mode.py).
WHEEL_ACTIONS = {"wheel_vh": "vh", "wheel_hv": "hv"}

# Disable while the pointer moves (gesture options; 2026-12-20 "ポインタ
# 移動中は無効 追加 デフォルトオフ、感度調整可"): a gesture with it on
# makes no new input while head tracking moves the pointer faster than the
# speed its sensitivity gives (1..100, higher = a slower move already
# counts). Measured over MOVE_OFF_WINDOW_S (MouseController.pointer_speed).
MOVE_OFF_SENS_DEFAULT = 50
MOVE_OFF_WINDOW_S = 0.2


def move_off_speed(sens) -> float:
    """Pointer speed (px/s) from which a gesture with "Disable while the
    pointer moves" at sensitivity `sens` is off: 1500 at 1, about 400 at
    50, 30 at 100."""
    try:
        s = max(1, min(100, int(sens)))
    except (TypeError, ValueError):
        s = MOVE_OFF_SENS_DEFAULT
    return 30.0 + 1470.0 * ((100 - s) / 99.0) ** 2


# Long press of an external switch: how long to wait, after it is let go,
# for its modifier keys to come up before running the function.
LP_MODS_WAIT_S = 0.5

# Click lock ("クリックロック", was "ホールド判定遅延" on the Cursor page):
# how long a click gesture is kept up before the button is held down. One
# value per button since 2026-12-21; a button without its own uses the old
# shared one, so an update changes nothing.
CLICK_LOCK_KEY = "click_lock_ms"        # {button: ms}
CLICK_LOCK_MIN_MS = 1
CLICK_LOCK_MAX_MS = 10000


def click_lock_ms(button, cfg=None) -> int:
    if cfg is None:
        cfg = ConfigManager().config
    cfg = cfg or {}
    v = (cfg.get(CLICK_LOCK_KEY) or {}).get(button)
    if v is None:
        v = cfg.get("hold_trigger_ms", 500)
    try:
        v = int(v)
    except (TypeError, ValueError):
        v = 500
    return max(CLICK_LOCK_MIN_MS, min(CLICK_LOCK_MAX_MS, v))


# Gaze move > Action options: functions that, pressed while a gaze move
# runs, end it AND run (2026-12-20 "直接起動可能機能の選択"). Profile
# setting {"mouse_<action>" | "keyboard_<key>": True = only ends it}.
# Every function is on by default but Gaze Jump, which only ends the move
# as it always did ("視線ジャンプは今までをデフォルトに").
GM_DIRECT_OFF_KEY = "gaze_move_direct_off"
# Gaze move > Action options > "Disable gestures while the arrows show"
# (2026-12-21, on by default): while the direction is being chosen no
# gesture does anything; one made then has to be let go first.
GM_ARROWS_BLOCK_KEY = "gaze_move_arrows_block"
# A gesture that begins this soon after the arrows came up was not made
# because of them (nobody reacts that fast): it counts as made before them.
GM_ARROWS_SEEN_S = 0.2
GM_DIRECT_OFF_DEFAULT = ("mouse_pointer_jump",)


def gm_direct_off(state_name, cfg) -> bool:
    """True: pressed during a gaze move, `state_name` only ends it."""
    v = ((cfg or {}).get(GM_DIRECT_OFF_KEY, {}) or {}).get(state_name)
    if v is None:
        return state_name in GM_DIRECT_OFF_DEFAULT
    return bool(v)

# Chattering prevention interval (ms) for a gesture with none set in
# gesture_chattering_ms. Keep in step with gesture_options_popup.
CHATTERING_DEFAULT_MS = 1000

# After a gaze app (launcher / clipboard / task switcher) closes, suspend
# the normal mouse/keyboard bindings for this long. The confirm gesture
# is usually still held and the picked item's action may still be running;
# this wait lets the gesture relax before bindings re-enable so it doesn't
# immediately fire its own binding.
GAZE_CLOSE_GRACE_S = 0.2

# Motion-freeze: max time the cursor can stay frozen waiting for a
# gesture value to return to baseline. Safety cap so a value that never
# settles can't lock the cursor forever. Per user request: 3 s (was 10).
FREEZE_MAX_HOLD_S = 3.0
# Each refresh of MouseController's time-based freeze lasts this long;
# Keybinder refreshes it every frame while the freeze should hold, so
# when it stops refreshing the cursor releases within this window.
FREEZE_REFRESH_S = 0.2

# Per-gesture response curves applied to the raw blendshape value
# (already in [0, 1]) before the sensitivity gain. Each curve maps
# [0, 1] -> [0, 1] preserving the endpoints, so threshold semantics
# stay roughly the same; only the *shape* of how quickly the signal
# rises with gesture intensity changes.
#
#   linear        : f(x) = x                      no shaping
#   slow_start    : f(x) = x^4.0  (concave up)    weak gestures stay weak,
#                                                  jumps near max — good for
#                                                  "only fire on a strong
#                                                  expression"
#   fast_start    : f(x) = x^0.25 (concave down)  sensitive to small motion,
#                                                  plateaus at the top — good
#                                                  for "tiny expression
#                                                  should already register"
#
# The exponents were 2.5 / 0.4, which barely separated the two settings in
# use: at half intensity they gave 0.18 and 0.76, close enough to linear's
# 0.5 that picking a curve felt like it did nothing. 4.0 / 0.25 give 0.06
# and 0.84 there, so the choice is actually felt. Both still map 0->0 and
# 1->1, so thresholds keep their meaning at the endpoints.
# (src/pose_level.py corrects in the units these give: POWERS there.)
CURVE_POWERS = {"linear": 1.0, "slow_start": 4.0, "fast_start": 0.25}
RESPONSE_CURVES = {name: (lambda x, p=p: x ** p)
                   for name, p in CURVE_POWERS.items()}


# How long the tk main thread may be stalled while an input is held
# before the janitor lets go, regardless of `input_force_release_s`.
#
# This breaks a genuine deadlock, not a slow release. Pressing a mouse
# button on this app's OWN title bar (or a resize border) puts Windows
# into its modal move/size loop inside DefWindowProc — on the tk main
# thread. That is the same thread that runs the gesture pipeline, so the
# button-up that would END the loop can never be sent: the app is holding
# a button down and has disabled the only machinery that could lift it.
# The user is locked out of their pointer until they reach for a physical
# mouse, which for someone who drives this app with their face is not a
# recovery at all.
#
# 2 s is comfortably longer than any hitch a working pipeline produces
# (a real drag keeps ticking, because the app has to move the cursor to
# drag), and short enough that the lock-out is a stumble instead of an
# emergency.
STALL_HOLD_RELEASE_S = 2.0


def _foreground_note() -> str:
    """Which window we were pressing on when the thread wedged.

    The prediction is that it is one of ours, because the deadlock needs
    Windows' modal move/size loop to be running on OUR message thread.
    Logging it turns that from a theory into something the next
    occurrence either confirms or refutes.
    """
    try:
        from src import uipi
        pid, name, title, il = uipi.foreground_info()
        return "foreground=%s(pid=%s, integrity=%s) title=%r" % (
            name or "?", pid, il, (title or "")[:60])
    except Exception as e:
        return "foreground unknown (%s)" % e


def split_combo(keysym):
    """"ctrl+shift+t" -> ["ctrl", "shift", "t"].

    '+' is both the separator and a key of its own (shape_list "plus"),
    so a binding that ENDS in '+' has the plus key as its base:
    "+" -> ["+"], "ctrl++" -> ["ctrl", "+"]. Splitting blindly dropped
    it - Ctrl+Plus pressed Ctrl alone.
    """
    keysym = str(keysym)
    if keysym == "+":
        return ["+"]
    if keysym.endswith("++"):
        parts = [p for p in keysym[:-2].split("+") if p] + ["+"]
    else:
        parts = [p for p in keysym.split("+") if p]
    return parts or [keysym]


class Keybinder(metaclass=Singleton):

    def __init__(self) -> None:
        logger.info("Intialize Keybinder singleton")
        self.top_count = 0
        self.triggered = False
        self.start_hold_ts = math.inf
        self.holding = False
        self.is_started = False
        self.last_know_keybinds = {}
        # Timestamp (seconds) of the last accepted *input* action (click or
        # key press). Chattering prevention uses this as a GLOBAL lockout:
        # once any input fires, no other clicks or keys are accepted for
        # `chattering_threshold_ms` regardless of which gesture caused them
        # or which gesture tries to fire next. Pointer movement is handled
        # by MouseController and is not affected.
        self.last_input_ts = None
        # The gesture whose binding is being dispatched; its own
        # chattering settings apply (see _is_chattering).
        self._cur_shape = None
        # Pointer-jump state: timer that will revert tracking_mode to
        # head after the gaze window expires, plus a flag to avoid
        # stacking error dialogs.
        self._jump_timer = None
        self._calib_dialog_open = False
        # Per-gesture hold-time state. _hold_start[gesture] is the
        # timestamp at which `val` first crossed `thres` on the current
        # rising edge. Cleared when val drops below thres. Used to
        # require a sustained gesture for gesture_hold_ms before firing.
        self._hold_start = {}
        # Since when each gesture is over its threshold (monotonic time).
        self._over_since = {}
        # Always-on debounce for the meta "control" actions (pause,
        # reset, cycle, pointer_jump). These flip global state, so a
        # noisy gesture hovering near its threshold must not be able to
        # rapid-toggle them. Maps control state_name -> last-fire ts.
        self._control_last_ts = {}
        # Live snapshot for the floating gesture sub-monitor: list of
        # (gesture_name, action, val, thres, triggered, suppressed)
        # tuples, plus the time it was produced. Written atomically
        # (single assignment) from the pipeline thread; read from the
        # tk main thread. Stale timestamp = pipeline stopped (camera
        # death indicator for the monitor).
        self.monitor_snapshot = []
        self.monitor_ts = 0.0
        # Timestamps of currently-held physical inputs (mouseDown /
        # keyDown that haven't been released yet), keyed by state_name.
        # The stuck-input janitor force-releases anything held longer
        # than config "input_force_release_s" (default 60 s, 0 = off) —
        # a gesture pipeline that dies mid-press must never leave a
        # mouse button or key permanently pressed.
        self._press_ts = {}
        self._janitor_started = False
        # Per-binding hold-trigger state for "single" mode. The old
        # implementation used the shared self.holding/start_hold_ts
        # pair for ALL single-mode bindings, so with two bound buttons
        # gesture B's release could mouseUp() the button gesture A was
        # holding (wrong button), leaving A's button stuck down.
        self._holding_state = {}   # state_name -> bool (mouseDown sent)
        self._hold_latch = {}      # state_name -> ts of initial click
        # Presses that were spent dropping a macro drag instead of
        # clicking, so their falling edge skips the normal release.
        self._drag_consumed = set()
        # Launcher-mode rising-edge state (separate from key_states so
        # the launcher's local gesture map can't collide with normal
        # bindings). shape -> bool(currently above thres).
        self._launcher_states = {}
        # Per-gesture hold-time start ts while a gaze app is open (mirrors
        # the main loop's _hold_start, applied in _gaze_app_dispatch).
        self._lh_start = {}
        # Was a gaze app (launcher/clipboard/task) open last frame — used to
        # detect the open transition so the still-held launch gesture can be
        # seeded (so it can't immediately fire its in-launcher action).
        self._gaze_app_open = False
        # Guard so two rapid double-click gestures can't run two
        # overlapping DoubleClick threads (the first finisher would
        # clear _click_freeze mid-double-click of the second).
        self._dbl_click_active = False
        # Previous-frame gained value per gesture, for the motion-freeze
        # and simultaneous-block features (detect rapid change).
        self._prev_gesture_val = {}
        # Motion-freeze per-gesture state: shape -> dict(active, start,
        # baseline). Freeze engages on a rising spike and holds until the
        # value returns to baseline (or FREEZE_MAX_HOLD_S elapses).
        self._freeze_state = {}
        # Disable on strong reaction: gesture -> time.time() it is off
        # until.
        self._strong_off_until = {}
        # Long-press mode of the clicks (src/longpress.py): state_name ->
        # {"t0": press time, "idx": function shown, "shown": bool}.
        # "switch_left" etc. are the external switches' own presses.
        self._lp = {}
        self._switch_lp = set()     # switches held in long-press mode
        self._lp_pending = None     # (deadline, function) after letting go

    def start(self):
        if not self.is_started:
            logger.info("Start Keybinder singleton")
            self.init_states()
            self.screen_w, self.screen_h = pydirectinput.size()
            self.monitors = self.get_monitors()
            self.is_started = True
            if not self._janitor_started:
                self._janitor_started = True
                threading.Thread(target=self._stuck_input_janitor,
                                 name="StuckInputJanitor",
                                 daemon=True).start()
            # Shortcut keys for external switches (src/switch_keys.py).
            try:
                from src import switch_keys
                switch_keys.start()
            except Exception as e:
                logger.error("switch keys not started: %s", e)

    def _stuck_input_janitor(self):
        """Daemon loop: force-release any mouse button / key that has
        been physically held longer than `input_force_release_s`.

        This runs on its own thread (NOT the pipeline) so it still
        works when the camera/pipeline dies mid-press — exactly the
        case that used to leave a button stuck down forever."""
        while True:
            time.sleep(0.25)
            try:
                limit_s = float(ConfigManager().config.get(
                    "input_force_release_s", 60))
            except Exception:
                limit_s = 60.0

            # Is the tk main thread wedged while we hold something? Then
            # the app CANNOT release it — see STALL_HOLD_RELEASE_S. This
            # check deliberately ignores `input_force_release_s`,
            # including when it is 0/off: that setting says how long a
            # WORKING app may keep a button down, and turning it off must
            # not be able to lock the user out of their own pointer.
            deadlocked = False
            stalled_for = 0.0
            try:
                from src import ui_heartbeat
                if ui_heartbeat.started():
                    stalled_for = ui_heartbeat.age_s()
                    deadlocked = stalled_for >= STALL_HOLD_RELEASE_S
            except Exception:
                pass

            if limit_s <= 0 and not deadlocked:
                continue  # feature disabled and nothing is wedged
            now = time.time()
            # Macro drags are a deliberate hold, but they still have to
            # time out: the step that would have dropped it may never run
            # (macro aborted, app wedged, user changed their mind).
            try:
                since = mouse_input.held_since()
                if since and (deadlocked or
                              (limit_s > 0 and now - since >= limit_s)):
                    if deadlocked:
                        logger.warning(
                            "DEADLOCK: main thread stalled %.1fs with a "
                            "drag held for %.1fs — releasing so the "
                            "pointer comes back. %s",
                            stalled_for, now - since, _foreground_note())
                    else:
                        logger.warning(
                            "Force-releasing stuck drag after %.0fs held",
                            now - since)
                    mouse_input.drag_release("stuck-input janitor")
            except Exception as e:
                logger.error("drag janitor failed: %s", e)
            for state_name, ts in list(self._press_ts.items()):
                if not deadlocked and (limit_s <= 0 or now - ts < limit_s):
                    continue
                if deadlocked:
                    logger.warning(
                        "DEADLOCK: main thread stalled %.1fs with %s held "
                        "for %.1fs — releasing. %s",
                        stalled_for, state_name, now - ts,
                        _foreground_note())
                try:
                    device, action = state_name.split("_", 1)
                    logger.warning(
                        "Force-releasing stuck input %s after %.0fs "
                        "held", state_name, now - ts)
                    if device == "mouse":
                        mouse_input.button_up(action)
                    else:
                        # A combination ("ctrl+shift+t") was pressed key
                        # by key; keyUp("ctrl+shift+t") names no key and
                        # would leave Ctrl and Shift down system-wide.
                        for k in reversed(self._combo_keys(action)):
                            pydirectinput.keyUp(k)
                    self._holding_state[state_name] = False
                    # The gesture may still be made: keep it "pressed" so
                    # it cannot click / press again at once (a forced drop
                    # used to be followed by a new grab at the pointer),
                    # and retire it on its falling edge without a second
                    # release (_drag_consumed, mouse_action /
                    # keyboard_action).
                    self.key_states[state_name] = True
                    self._hold_latch.pop(state_name, None)
                    self._drag_consumed.add(state_name)
                except Exception as e:
                    logger.error("Stuck-input release of %s failed: %s",
                                 state_name, e)
                finally:
                    self._press_ts.pop(state_name, None)

    def init_states(self) -> None:
        """Re initializes the state of the keybinder.
           If new keybinds are added.
        """
        # A binding change while a button/key is physically down would
        # otherwise orphan the press (its key_states entry is reset to
        # False so the release transition never fires) — lift
        # everything we're holding first.
        self.release_all_held("bindings changed")
        # keep states for all registered keys.
        self.key_states = {}
        for _, v in (ConfigManager().mouse_bindings |
                     ConfigManager().keyboard_bindings).items():
            self.key_states[v[0] + "_" + v[1]] = False
        self.key_states["holding"] = False
        self.last_know_keybinds = copy.deepcopy(
            (ConfigManager().mouse_bindings |
             ConfigManager().keyboard_bindings))

    def release_all_held(self, reason: str = "") -> None:
        """Force-release every physically-held input this class owns
        (mouse buttons via mouseDown, keys via keyDown). Used when
        bindings change mid-press, when face control is paused, and at
        teardown — any path where the normal falling-edge release can
        no longer be reached."""
        # A macro drag holds its button outside _press_ts (it is owned by
        # src.mouse_input, not by a gesture's falling edge), so it has to
        # be dropped explicitly here. A button left down is far worse for
        # someone who cannot reach a real mouse than a lost drag.
        try:
            mouse_input.drag_release(reason or "release_all_held")
        except Exception as e:
            logger.error("drag release failed: %s", e)
        # Consumed-press marks belong to gestures that are being reset
        # here anyway; a stale one would swallow the next real release.
        self._drag_consumed.clear()
        for state_name in list(self._press_ts.keys()):
            try:
                device, action = state_name.split("_", 1)
                logger.info("Releasing held input %s (%s)",
                            state_name, reason)
                if device == "mouse":
                    mouse_input.button_up(action)
                else:
                    # `action` may be a combination ("ctrl+shift+t") —
                    # lift every one of its keys, newest first.
                    for k in reversed(self._combo_keys(action)):
                        pydirectinput.keyUp(k)
            except Exception as e:
                logger.error("release of %s failed: %s", state_name, e)
            finally:
                self._press_ts.pop(state_name, None)
                self._holding_state[state_name] = False
                if state_name in getattr(self, "key_states", {}):
                    self.key_states[state_name] = False
        self.holding = False
        self.start_hold_ts = math.inf
        self._lp_pending = None
        if getattr(self, "_lp", None):
            self._lp.clear()
            self._lp_label(None)

    def get_monitors(self) -> list[dict]:
        out_list = []
        monitors = win32api.EnumDisplayMonitors()
        for i, (_, _, loc) in enumerate(monitors):
            mon_info = {}
            mon_info["id"] = i
            mon_info["x1"] = loc[0]
            mon_info["y1"] = loc[1]
            mon_info["x2"] = loc[2]
            mon_info["y2"] = loc[3]
            mon_info["center_x"] = (loc[0] + loc[2]) // 2
            mon_info["center_y"] = (loc[1] + loc[3]) // 2
            out_list.append(mon_info)

        return out_list

    def get_curr_monitor(self):

        x, y = pydirectinput.position()
        for mon_id, mon in enumerate(self.monitors):
            if x >= mon["x1"] and x <= mon["x2"] and y >= mon[
                    "y1"] and y <= mon["y2"]:
                return mon_id
        #raise Exception("Monitor not found")
        return 0

    def _control_debounced(self, state_name: str) -> bool:
        """Return True if `state_name` fired too recently and this
        rising edge should be ignored. Records the fire timestamp when
        it allows the action through."""
        now = time.time()
        last = self._control_last_ts.get(state_name)
        if last is not None and (now - last) < CONTROL_DEBOUNCE_S:
            return True
        self._control_last_ts[state_name] = now
        # It fires: an input for chattering prevention, like a click.
        self._record_input()
        return False

    def _has_gaze_calibration(self) -> bool:
        # Accept both calibration formats — len 6 (legacy, pre-head-
        # pose) and len 8 (head-pose-aware). MouseController dispatches
        # to the right polynomial based on length.
        calib = ConfigManager().config.get("gaze_calibration", None)
        if calib is None or not isinstance(calib, dict):
            return False
        if "cx" not in calib or "cy" not in calib:
            return False
        cx_len = len(calib["cx"])
        cy_len = len(calib["cy"])
        return cx_len == cy_len and cx_len in (6, 8)

    def _fire_pointer_jump(self) -> None:
        """Pointer-jump gesture handler.

        Behaviour (per user spec): freeze the cursor immediately, dwell
        for `pointer_jump_delay_ms`, then snap the cursor to where the
        user is looking, hold briefly, and resume head tracking.
        Implementation lives in MouseController.begin_pointer_jump.
        """
        # Honour the Face-control toggle: when face control is off, no
        # face-driven cursor manipulation should happen — including
        # Gaze Jump. The user can override this on a per-bind basis
        # via the action options popup (pointer_jump_ignore_face_control)
        # if they want Gaze Jump to fire even with face control off
        # (e.g. they keep face control off for ambient pose but still
        # want a deliberate gaze gesture to snap the cursor).
        try:
            ignore_fc = bool(ConfigManager().config.get(
                "pointer_jump_ignore_face_control", False))
            if (not ignore_fc) and (not MouseController().is_active.get()):
                logger.info("Gaze Jump skipped: face control is off")
                return
        except Exception:
            pass

        if self._calibration_running():
            logger.info("Gaze Jump skipped: calibration running")
            return

        if not self._has_gaze_calibration():
            logger.warning("Gaze Jump aborted: no gaze calibration")
            # Non-blocking, auto-closing notice. A modal messagebox here
            # halted the pipeline tick (act() runs on the tk main
            # thread), freezing ALL gesture processing until dismissed —
            # which a face-control-only user may not be able to do.
            try:
                from src.i18n import t
                self._show_notice(t(
                    "Gaze calibration is required. Open Advanced settings and run the 16-point calibration first."))
            except Exception as e:
                logger.error("Failed to show calibration notice: %s", e)
            return

        delay_ms = int(ConfigManager().config.get(
            "pointer_jump_delay_ms", 200))
        MouseController().begin_pointer_jump(delay_ms)

    def _calibration_running(self) -> bool:
        """True while a gaze calibration is on screen — the gaze tools
        (move / launcher / clipboard / task switcher) must not open over
        it."""
        try:
            from src.gui.gaze_calibrator import GazeCalibrator
            return GazeCalibrator.is_active()
        except Exception:
            return False

    def _fire_gaze_move(self) -> None:
        """Gaze move handler: show the directional overlay, then move
        the cursor in the looked-at direction. Suppressed while face
        control is off (it's a face-driven cursor action)."""
        try:
            if not MouseController().is_active.get():
                logger.info("Gaze move skipped: face control is off")
                return
        except Exception:
            pass
        if self._calibration_running():
            logger.info("Gaze move skipped: calibration running")
            return
        cfg = ConfigManager().config
        display_ms = int(cfg.get("gaze_move_display_ms", 2000))
        speed = float(cfg.get("gaze_move_speed", 50))
        MouseController().begin_gaze_move(display_ms, speed)

    def _fire_wheel_mode(self, kind: str) -> None:
        """Start the wheel rotation mode (head tracking turns the wheel).
        Suppressed while face control is off - it is driven by the head."""
        try:
            if not MouseController().is_active.get():
                logger.info("Wheel rotation skipped: face control is off")
                return
        except Exception:
            pass
        if self._calibration_running():
            logger.info("Wheel rotation skipped: calibration running")
            return
        MouseController().begin_wheel_mode(kind)

    def _fire_gaze_launcher(self) -> None:
        """Open the gaze launcher (face-driven; suppressed when face
        control is off)."""
        try:
            if not MouseController().is_active.get():
                logger.info("Gaze launcher skipped: face control is off")
                return
        except Exception:
            pass
        if self._calibration_running():
            logger.info("Gaze launcher skipped: calibration running")
            return
        try:
            from src.extensions.launcher import Launcher
            Launcher.instance().open()
        except Exception as e:
            logger.error("open launcher failed: %s", e, exc_info=e)

    def _fire_gaze_app(self, which: str) -> None:
        """Open the clipboard-history / task-switcher gaze grid."""
        try:
            if not MouseController().is_active.get():
                logger.info("%s skipped: face control is off", which)
                return
        except Exception:
            pass
        if self._calibration_running():
            logger.info("%s skipped: calibration running", which)
            return
        try:
            if which == "clipboard":
                from src.extensions.clipboard_history import ClipboardHistory
                ClipboardHistory.instance().open()
            else:
                from src.extensions.task_switcher import TaskSwitcher
                TaskSwitcher.instance().open()
        except Exception as e:
            logger.error("open %s failed: %s", which, e, exc_info=e)

    def _gaze_app_dispatch(self, app, g_info) -> None:
        """While a gaze app is open, fire its local gesture map
        (confirm/back/forward/exit/settings) on each rising edge.

        The gesture's per-gesture sensitivity gain + response curve are
        already baked into info["val"] (the act() pre-pass). The Hold-time
        option is applied here too, so a launcher gesture honours every
        gesture-option setting just like a normal binding."""
        try:
            gmap = app.gesture_map() or {}
        except Exception:
            gmap = {}
        hold_cfg = ConfigManager().config.get("gesture_hold_ms", {}) or {}
        for shape, info in g_info.items():
            la = gmap.get(shape)
            if not la:
                continue
            self._cur_shape = shape
            above = info["val"] > info["thres"]
            if above and not self._launcher_states.get(shape, False):
                # Hold-time guard: require sustained-above-threshold for
                # gesture_hold_ms[shape] before firing (0 = immediate).
                hold_ms = float(hold_cfg.get(shape, HOLD_DEFAULT_MS))
                if hold_ms > 0:
                    started = self._lh_start.get(shape)
                    if started is None:
                        self._lh_start[shape] = time.time()
                        continue
                    if (time.time() - started) * 1000 < hold_ms:
                        continue
                # Chattering prevention, as for a normal binding: inside
                # the lockout the edge waits (state untouched).
                if self._is_chattering():
                    continue
                self._launcher_states[shape] = True
                self._lh_start[shape] = None
                self._record_input()
                try:
                    app.on_action(la)
                except Exception as e:
                    logger.error("gaze-app on_action failed: %s", e)
            elif not above:
                self._lh_start[shape] = None
                self._launcher_states[shape] = False

    def _show_notice(self, message: str, ms: int = 4000) -> None:
        """Show a small auto-closing topmost notice. Never blocks the
        pipeline (unlike a modal messagebox). Runs on the tk main
        thread — act() is driven by the tk after() loop."""
        now = time.time()
        if now - getattr(self, "_last_notice_ts", 0.0) < 3.0:
            return  # don't stack notices while the gesture re-fires
        self._last_notice_ts = now
        root = getattr(MouseController(), "_tk_root", None)
        if root is None:
            return
        try:
            import tkinter as tk_mod
            win = tk_mod.Toplevel(root)
            win.overrideredirect(True)
            win.attributes("-topmost", True)
            frame = tk_mod.Frame(win, bg="#202124", padx=14, pady=10)
            frame.pack()
            tk_mod.Label(frame, text=message, bg="#202124",
                         fg="#FFFFFF", font=("Segoe UI", 10),
                         wraplength=420, justify="left").pack()
            win.update_idletasks()
            x = (win.winfo_screenwidth() - win.winfo_reqwidth()) // 2
            win.geometry(f"+{x}+60")
            win.after(ms, win.destroy)
        except Exception as e:
            logger.error("notice failed: %s", e)

    def _chattering_cfg(self, shape):
        """(enabled, interval ms) of `shape`'s chattering prevention.

        Set per gesture in its options (gesture_chattering_enabled /
        gesture_chattering_ms). A gesture with no value of its own is ON
        at CHATTERING_DEFAULT_MS. (The old profile-wide
        chattering_prevention_enabled / chattering_threshold_ms are no
        longer read.)"""
        cfg = ConfigManager().config
        en = (cfg.get("gesture_chattering_enabled", {}) or {}).get(
            shape, True)
        ms = (cfg.get("gesture_chattering_ms", {}) or {}).get(
            shape, CHATTERING_DEFAULT_MS)
        try:
            ms = float(ms)
        except (TypeError, ValueError):
            ms = float(CHATTERING_DEFAULT_MS)
        return bool(en), ms

    def _is_chattering(self) -> bool:
        """Chattering lockout check for the gesture being dispatched.

        Returns True if any input action (from ANY gesture) fired within
        the dispatched gesture's interval, and that gesture has the
        prevention on. While True its clicks and key presses are dropped.
        The lockout window is NOT extended or reset by gestures that
        arrive during it (they're just dropped), and pointer movement
        does not touch it.
        """
        if self.last_input_ts is None:
            return False
        enabled, threshold_ms = self._chattering_cfg(self._cur_shape)
        if not enabled:
            return False
        return (time.time() - self.last_input_ts) * 1000 < threshold_ms

    def _record_input(self) -> None:
        """Stamp the last-input timestamp, starting the lockout window."""
        self.last_input_ts = time.time()

    def _send_double_click(self) -> None:
        """Fire two left clicks ~40 ms apart in a background thread.

        Windows recognises a double-click only when both clicks land
        within ~4 px of each other AND within ~500 ms. The 500 ms is
        no problem (we use 40 ms), but the 4 px window IS a problem
        while head tracking is active — the cursor drifts and the OS
        then sees "single click, mouse moved, single click". So we
        freeze the cursor for the duration of the double click.

        IMPORTANT: this uses MouseController's DEDICATED `_click_freeze`
        flag, NOT the pointer-jump `_jump_locked`. An earlier version
        saved/restored `_jump_locked`, which raced with a concurrent
        pointer-jump thread: the double-click could capture a stale
        `prev_locked=True`, then restore it after the jump had already
        cleared the lock — leaving `_jump_locked` stuck True forever
        (head tracking + gaze frozen, expression gestures still
        working). A separate flag that only the double-click owns
        cannot have that race.
        """

        # One double-click at a time: a second overlapping thread would
        # share _click_freeze with the first, and the first finisher
        # would unfreeze the cursor mid-double-click of the second.
        if self._dbl_click_active:
            return
        self._dbl_click_active = True

        def _run():
            mc = None
            try:
                from src.controllers.mouse_controller import MouseController
                mc = MouseController()
                mc._click_freeze = True
            except Exception as e:
                logger.warning("could not freeze cursor for double "
                               "click: %s", e)

            try:
                mouse_input.click("left")
                time.sleep(0.04)
                mouse_input.click("left")
                # Small settle so the OS finishes processing the second
                # click before we unfreeze and head tracking resumes.
                time.sleep(0.06)
            except Exception as e:
                logger.error("double click failed: %s", e, exc_info=e)
            finally:
                if mc is not None:
                    try:
                        mc._click_freeze = False
                    except Exception:
                        pass
                self._dbl_click_active = False

        threading.Thread(target=_run, name="DoubleClick",
                         daemon=True).start()

    def switch_action(self, action, pressed) -> None:
        """An external switch's shortcut key went down / up
        (src/switch_keys.py; tk main thread, like act()).

        A switch is a button, so the clicks follow it: down presses the
        mouse button and up lets it go (hold = drag). Every other action
        fires on the press. As with a gesture, a press ends a running
        gaze move / wheel rotation mode; their own switch just ends them.
        Chattering prevention and the control debounce are for noisy
        face values, not for a switch, so they do not apply here."""
        from src import lite_mode
        if not lite_mode.allows(action):
            return
        down = self.__dict__.setdefault("_switch_down", set())
        spent = self.__dict__.setdefault("_switch_spent", set())
        if pressed:
            if action in down:
                return
            down.add(action)
        else:
            if action not in down:
                return
            down.discard(action)
            if action in spent:
                spent.discard(action)
                return
        logger.info("switch %s %s", action, "down" if pressed else "up")
        mc = MouseController()
        if pressed:
            if mc.is_gaze_move_active():
                mc.cancel_gaze_move()
                if action == "gaze_move" or not self._gm_direct(
                        "mouse_" + action):
                    spent.add(action)
                    return
            if mc.wheel_mode() is not None:
                mc.end_wheel_mode("switch %s" % action)
                if action in WHEEL_ACTIONS:
                    spent.add(action)
                    self._record_input()
                    return

        if action in ("left", "right", "middle"):
            state_name = "mouse_" + action
            from src import longpress
            if pressed:
                self._lp_run_pending(force=True)
                # Same rule as a gesture's click: a press while a macro
                # drag is held drops the drag instead.
                if mouse_input.is_dragging():
                    mouse_input.drag_release("switch %s" % action)
                    spent.add(action)
                    return
            # Long-press mode: as with a gesture (2026-12-21), instead of
            # the button following the switch. A press that began in this
            # mode also ends in it, whatever the setting says by then.
            lp = longpress.settings(action)
            if (lp["on"] if pressed else action in self._switch_lp):
                if pressed:
                    self._switch_lp.add(action)
                else:
                    self._switch_lp.discard(action)
                self._longpress_action(1.0 if pressed else 0.0, action, 0.5,
                                       lp, source="switch")
                return
            if pressed:
                mouse_input.button_down(action)
                self._press_ts[state_name] = time.time()
            else:
                mouse_input.button_up(action)
                self._press_ts.pop(state_name, None)
            self._record_input()
            return
        if not pressed:
            return
        self._record_input()
        self._fire_action(action)

    def _fire_action(self, action) -> None:
        """Run a mouse-page function at once, as a switch press or a long
        press does (a click is a plain click here; a switch's own click
        follows the switch down / up in switch_action)."""
        from src import lite_mode
        if not lite_mode.allows(action):
            logger.warning("action %s refused (lite mode)", action)
            return
        mc = MouseController()
        if action in ("left", "right", "middle"):
            mouse_input.click(action)
        elif action == "double":
            self._send_double_click()
        elif action == "pause":
            mc.toggle_active()
        elif action == "pointer_jump":
            self._fire_pointer_jump()
        elif action == "gaze_move":
            self._fire_gaze_move()
        elif action in WHEEL_ACTIONS:
            self._fire_wheel_mode(WHEEL_ACTIONS[action])
        elif action == "gaze_launcher":
            self._fire_gaze_launcher()
        elif action == "gaze_clipboard":
            self._fire_gaze_app("clipboard")
        elif action == "gaze_taskswitch":
            self._fire_gaze_app("taskswitch")
        elif action in ("reset", "cycle"):
            if not mc.is_active.get():
                return
            if not getattr(self, "monitors", None):
                return
            mon_id = self.get_curr_monitor()
            if mon_id is None:
                return
            if action == "cycle":
                mon_id = (mon_id + 1) % len(self.monitors)
            pydirectinput.moveTo(self.monitors[mon_id]["center_x"],
                                 self.monitors[mon_id]["center_y"])

    def mouse_action(self, val, action, thres, mode) -> None:
        state_name = "mouse_" + action

        # A click while a macro drag is held DROPS the drag instead of
        # clicking — the same rule the macro's own click step follows.
        #
        # This path was the missing half of it. The Mouse page's clicks
        # never told src.mouse_input anything, so after releasing a drag
        # with a gesture-bound click the OS had the button up but our
        # state still said "dragging". The next drag command then read as
        # "a drag command while dragging" and merely ended the drag that
        # was no longer there, so the second drag never started — the
        # reported "2回目のドラッグが反応しない".
        if (val > thres) and not self.key_states.get(state_name):
            if mouse_input.is_dragging():
                if self._is_chattering():
                    return
                mouse_input.drag_release("mouse action %s" % action)
                self._record_input()
                # Mark the gesture as consumed WITHOUT arming _hold_latch,
                # so single-mode cannot escalate this into a press-and-
                # hold while the user is still making the face.
                self.key_states[state_name] = True
                self._drag_consumed.add(state_name)
                return

        # Retire a consumed press on its falling edge WITHOUT running the
        # normal release. In hold mode that release is an unconditional
        # mouseUp, and we never sent the matching mouseDown — worse, if a
        # new drag was started in the meantime that stray mouseUp would
        # drop it, so the gesture that ends one drag could silently kill
        # the next one.
        if (val < thres) and (state_name in self._drag_consumed):
            self._drag_consumed.discard(state_name)
            self.key_states[state_name] = False
            return

        # Long-press mode (src/longpress.py; left / middle / right).
        if action in ("left", "middle", "right"):
            from src import longpress
            lp = longpress.settings(action)
            if lp["on"]:
                self._longpress_action(val, action, thres, lp)
                return
            if state_name in self._lp:      # switched off mid-press
                self._lp.pop(state_name, None)
                self._lp_label(None)

        # Double-click is a momentary trigger, not a press-and-hold
        # event — short-circuit before the hold/single state machine.
        if action == "double":
            if (val > thres) and (self.key_states[state_name] is False):
                if self._is_chattering():
                    return
                self._send_double_click()
                self._record_input()
                self.key_states[state_name] = True
            elif (val < thres) and (self.key_states[state_name] is True):
                self.key_states[state_name] = False
            return

        mode = "hold" if self.key_states["holding"] else "single"

        if mode == "hold":
            if (val > thres) and (self.key_states[state_name] is False):
                # Chattering lockout: drop the rising edge entirely and
                # leave the gesture state untouched. When the lockout
                # expires the next frame will re-evaluate and the press
                # will go through if the user is still holding the
                # gesture.
                if self._is_chattering():
                    return
                mouse_input.button_down(action)
                self._record_input()
                self._press_ts[state_name] = time.time()
                self.key_states[state_name] = True

            elif (val < thres) and (self.key_states[state_name] is True):
                # Releases are always allowed — we have to lift what we
                # already pressed. Releases do NOT extend the lockout.
                mouse_input.button_up(action)
                self._press_ts.pop(state_name, None)
                self.key_states[state_name] = False

        elif mode == "single":
            # Per-binding hold state (NOT the old shared self.holding —
            # see __init__ comment: with two single-mode bindings the
            # shared flag caused wrong-button releases / stuck buttons).
            if (val > thres):
                if not self.key_states[state_name]:
                    if self._is_chattering():
                        # Drop the click and don't set state — the next
                        # frame will retry once the lockout expires.
                        return
                    mouse_input.click(action)
                    self._record_input()
                    self._hold_latch[state_name] = time.time()
                    self.key_states[state_name] = True
                    self._drag_chatter_logged = False
                    # Drag diagnostics (2026-11-29 "ドラッグできない").
                    logger.info("mouse %s: click (val %.3f > thres %.3f)",
                                action, val, thres)

                if (not self._holding_state.get(state_name)) and (
                    ((time.time() - self._hold_latch.get(
                        state_name, math.inf)) * 1000) >=
                        click_lock_ms(action)):

                    # The hold-trigger transition is also a click-like
                    # event for chattering purposes.
                    if self._is_chattering():
                        if not getattr(self, "_drag_chatter_logged", False):
                            self._drag_chatter_logged = True
                            logger.info("mouse %s: hold reached, drag start "
                                        "waits for the chattering lockout",
                                        action)
                        return
                    mouse_input.button_down(action)
                    self._record_input()
                    self._press_ts[state_name] = time.time()
                    self._holding_state[state_name] = True
                    logger.info("mouse %s: held %d ms -> button down (drag)",
                                action, int((time.time() - self._hold_latch.get(
                                    state_name, time.time())) * 1000))

            elif (val < thres) and (self.key_states[state_name] is True):

                self.key_states[state_name] = False

                held_s = time.time() - self._hold_latch.get(
                    state_name, time.time())
                if self._holding_state.get(state_name):
                    mouse_input.button_up(action)
                    self._press_ts.pop(state_name, None)
                    self._holding_state[state_name] = False
                    logger.info("mouse %s: released after %.2f s -> button "
                                "up (drag end; val %.3f < thres %.3f)",
                                action, held_s, val, thres)
                else:
                    logger.info("mouse %s: released after %.2f s, no drag "
                                "(val %.3f < thres %.3f)",
                                action, held_s, val, thres)
                self._hold_latch.pop(state_name, None)

    def switch_tick(self) -> None:
        """Every pipeline tick (src/switch_keys.py drain, with or without
        a face): step the long presses of the external switches."""
        self._lp_run_pending()
        if not self._switch_lp:
            return
        from src import longpress, switch_keys
        for action in list(self._switch_lp):
            name = "switch_" + action
            if name not in self._lp:
                continue
            if switch_keys.is_paused():
                # The key scan dialog takes the keys now, so the release
                # may never arrive: drop the press, run nothing.
                self._lp.pop(name, None)
                self._lp_label(None)
                continue
            self._longpress_action(1.0, action, 0.5,
                                   longpress.settings(action),
                                   source="switch")

    def device_button(self, action, pressed) -> None:
        """A real mouse button taken over by src/device_clicks.py went
        down (True) / up (False), or its release was lost (None). Like a
        switch's click in long-press mode; it is always in that mode."""
        held = self.__dict__.setdefault("_device_lp", set())
        name = "device_" + action
        if pressed:
            mc = MouseController()
            if mc.is_gaze_move_active():
                mc.cancel_gaze_move()
                if not self._gm_direct("mouse_" + action):
                    return
            if mc.wheel_mode() is not None:
                mc.end_wheel_mode("mouse %s" % action)
            if mouse_input.is_dragging():
                mouse_input.drag_release("mouse %s" % action)
                return
            held.add(action)
        elif action not in held:
            return
        else:
            held.discard(action)
        if pressed is None:
            self.key_states[name] = False
            if self._lp.pop(name, None) is not None:
                self._lp_label(None)
            return
        from src import longpress
        self._longpress_action(1.0 if pressed else 0.0, action, 0.5,
                               longpress.settings(action), source="device")

    def device_tick(self) -> None:
        """Every pipeline tick: step the held real buttons."""
        held = self.__dict__.get("_device_lp")
        if not held:
            return
        from src import longpress
        for action in list(held):
            if "device_" + action in self._lp:
                self._longpress_action(1.0, action, 0.5,
                                       longpress.settings(action),
                                       source="device")

    def _lp_run_pending(self, force=False) -> None:
        """Run what a let-go switch chose, once its modifier keys (Win +
        Shift by default) are up too, so they do not mix into the click
        or the macro's keys; LP_MODS_WAIT_S at the longest."""
        p = self._lp_pending
        if p is None:
            return
        if not force and time.time() < p[0]:
            from src import switch_keys
            if switch_keys._mods_now():
                return
        self._lp_pending = None
        p[1]()

    def _longpress_action(self, val, action, thres, lp,
                          source="mouse") -> None:
        """A click gesture ("mouse"), external switch ("switch") or real
        mouse button ("device") in long-press mode (src/longpress.py). While it is held the function to run steps
        through the list every interval, named beside the pointer;
        letting go runs it."""
        state_name = source + "_" + action
        funcs = lp["funcs"]
        if val > thres:
            if not self.key_states.get(state_name):
                # Chattering prevention is for faces, not for buttons.
                if source == "mouse" and self._is_chattering():
                    return
                if lp["first"] == "press":
                    mouse_input.click(action)
                    self._record_input()
                    logger.info("mouse %s: click on press (long-press "
                                "mode)", action)
                self.key_states[state_name] = True
                self._lp[state_name] = {"t0": time.time(), "idx": 0,
                                        "shown": False}
                return
            st = self._lp.get(state_name)
            if st is None or not funcs:
                return
            el = (time.time() - st["t0"]) * 1000.0
            if el < lp["interval_ms"]:
                return
            idx = int(el // lp["interval_ms"]) % (1 + len(funcs))
            if idx != st["idx"] or not st["shown"]:
                from src import longpress
                st["idx"], st["shown"] = idx, True
                self._lp_label(longpress.click_name(action) if idx == 0
                               else longpress.func_name(funcs[idx - 1]))
        elif self.key_states.get(state_name):
            self.key_states[state_name] = False
            st = self._lp.pop(state_name, None)
            if st is None:
                return
            if st["shown"]:
                self._lp_label(None)
            idx = st["idx"]

            def finish():
                if idx == 0:
                    if lp["first"] == "release":
                        mouse_input.click(action)
                        self._record_input()
                        logger.info("mouse %s: click on release "
                                    "(long-press mode)", action)
                elif idx - 1 < len(funcs):
                    self._lp_run(funcs[idx - 1])
            if source == "switch":
                self._lp_pending = (time.time() + LP_MODS_WAIT_S, finish)
            else:
                finish()

    def _lp_drop(self, binding) -> None:
        """A gesture turned off while its long press is under way: the
        falling edge that follows is not the user letting go, so it must
        not run the function shown at that moment."""
        if not binding or binding[0] != "mouse":
            return
        state_name = "mouse_" + str(binding[1])
        st = self._lp.pop(state_name, None)
        if st is None:
            return
        self.key_states[state_name] = False
        if st["shown"]:
            self._lp_label(None)
        logger.info("%s: long press dropped (strong reaction)", state_name)

    def _lp_run(self, spec) -> None:
        """Run a long-press function (src/longpress.py spec)."""
        from src import lite_mode, longpress
        if lite_mode.ACTIVE:
            logger.warning("long-press function refused (lite mode)")
            return
        logger.info("long press: run %s", longpress.func_name(spec))
        self._record_input()
        try:
            kind = spec.get("type")
            if kind == "drag":
                mouse_input.drag_start(str(spec.get("button") or "left"))
            elif kind == "macro":
                steps = list(spec.get("steps") or [])

                def run():
                    try:
                        from src.extensions.launcher import Launcher
                        Launcher.instance()._send_macro({"steps": steps})
                    except Exception as e:
                        logger.error("long-press macro failed: %s", e)
                threading.Thread(target=run, name="LongPressMacro",
                                 daemon=True).start()
            elif kind == "action":
                self._fire_action(str(spec.get("action") or ""))
        except Exception as e:
            logger.error("long-press function failed: %s", e)

    @staticmethod
    def _lp_label(text) -> None:
        """Show `text` beside the pointer (None = hide). Any thread."""
        root = getattr(MouseController(), "_tk_root", None)
        if root is None:
            return
        try:
            from src.gui import pointer_label
            if text is None:
                root.after(0, pointer_label.hide)
            else:
                root.after(0, lambda: pointer_label.show(root, text))
        except Exception as e:
            logger.error("pointer label failed: %s", e)

    @staticmethod
    def _gm_direct(state_name, cfg=None) -> bool:
        """Does `state_name` ("mouse_left", "keyboard_a") run its own
        function when pressed during a gaze move (else it only ends the
        move)? See GM_DIRECT_OFF_KEY."""
        if cfg is None:
            cfg = ConfigManager().config
        return not gm_direct_off(state_name, cfg)

    def _update_move_off(self, g_info, cfg) -> set:
        """Disable while the pointer moves: the gestures that are off this
        frame (see move_off_speed)."""
        enabled = cfg.get("gesture_move_off_enabled", {}) or {}
        if not any(enabled.get(n) for n in g_info):
            return set()
        sens = cfg.get("gesture_move_off_sens", {}) or {}
        speed = MouseController().pointer_speed(MOVE_OFF_WINDOW_S)
        return {n for n in g_info if enabled.get(n) and speed >= move_off_speed(
            sens.get(n, MOVE_OFF_SENS_DEFAULT))}

    @staticmethod
    def _combo_keys(keysym):
        """Split a binding into the physical keys to press, in order.

        A binding is either a single key ("a", "escape") or a combination
        joined with '+' ("ctrl+shift+t"). Returning a list lets the press /
        release paths treat both the same way: press left-to-right, release
        right-to-left."""
        return split_combo(keysym)

    def keyboard_action(self, val, keysym, thres, mode):

        state_name = "keyboard_" + keysym
        keys = self._combo_keys(keysym)

        # Force-released by the stuck-input janitor: retire on the falling
        # edge, the keys are already up.
        if (val < thres) and (state_name in self._drag_consumed):
            self._drag_consumed.discard(state_name)
            self.key_states[state_name] = False
            return

        if (self.key_states[state_name] is False) and (val > thres):
            if self._is_chattering():
                # Drop the press; leave state False so the next frame
                # re-evaluates after the lockout expires.
                return
            # Modifiers first, then the key — the order a real keyboard
            # produces for a combination.
            for k in keys:
                pydirectinput.keyDown(k)
            self._record_input()
            self._press_ts[state_name] = time.time()
            self.key_states[state_name] = True

        elif (self.key_states[state_name] is True) and (val < thres):
            # Release always allowed; does not extend the lockout.
            for k in reversed(keys):
                pydirectinput.keyUp(k)
            self._press_ts.pop(state_name, None)
            self.key_states[state_name] = False

    def _update_motion_freeze(self, g_info, cfg) -> None:
        """Engage/maintain the cursor motion-freeze.

        Per gesture (when its freeze is enabled): a sharp RISING spike
        (per-frame delta >= sensitivity) starts a freeze that is held
        until the value returns to its pre-spike baseline, or until
        FREEZE_MAX_HOLD_S elapses (safety). Falling edges do NOT freeze.

        Optional grace period ("ignore involuntary movements"): when
        enabled, a detected spike enters a PENDING phase and the cursor
        is NOT frozen yet. If the value falls back to baseline within
        `gesture_freeze_grace_ms`, the spike is treated as an
        involuntary twitch/blink and discarded (no freeze). Only a
        spike that stays elevated past the grace window commits to an
        actual freeze. This keeps a reflexive blink from freezing the
        cursor while still catching deliberate sustained gestures.

        While any gesture's freeze is active we refresh MouseController's
        time-based freeze each frame; when none are active the refresh
        stops and the cursor releases within FREEZE_REFRESH_S.
        """
        freeze_enabled = cfg.get("gesture_freeze_enabled", {}) or {}
        freeze_sens = cfg.get("gesture_freeze_sensitivity", {}) or {}
        ignore_invol = cfg.get("gesture_freeze_ignore_involuntary", {}) or {}
        grace_map = cfg.get("gesture_freeze_grace_ms", {}) or {}
        now = time.time()
        any_active = False

        for shape_name, info in g_info.items():
            if not freeze_enabled.get(shape_name, False):
                self._freeze_state.pop(shape_name, None)
                continue
            # Sensitivity is on the 0..5000 display scale (gained × 1000).
            sens_gained = float(
                freeze_sens.get(shape_name, 100)) / 1000.0
            use_grace = bool(ignore_invol.get(shape_name, False))
            grace_s = max(
                0.0, float(grace_map.get(shape_name, 100)) / 1000.0)
            val = info.get("mval", info["val"])
            prev = info["prev"]
            delta = info["delta"]
            st = self._freeze_state.get(shape_name)
            return_level = None

            if st is None:
                # Idle — trigger only on a sharp RISE.
                if prev is not None and delta >= sens_gained:
                    if use_grace and grace_s > 0:
                        # Hold off: wait out the grace window to see if
                        # this is a brief involuntary spike.
                        self._freeze_state[shape_name] = {
                            "phase": "pending", "start": now,
                            "baseline": prev}
                    else:
                        self._freeze_state[shape_name] = {
                            "phase": "active", "start": now,
                            "baseline": prev}
                        any_active = True
            elif st["phase"] == "pending":
                return_level = st["baseline"] + sens_gained * 0.5
                if val <= return_level:
                    # Returned within grace -> involuntary. Discard.
                    self._freeze_state.pop(shape_name, None)
                elif now - st["start"] >= grace_s:
                    # Still elevated past the grace window -> deliberate
                    # gesture. Commit the freeze (reset start so the 3 s
                    # safety counts from the commit).
                    st["phase"] = "active"
                    st["start"] = now
                    any_active = True
                # else: still within grace — keep waiting, don't freeze.
            else:  # "active"
                return_level = st["baseline"] + sens_gained * 0.5
                if val <= return_level:
                    self._freeze_state.pop(shape_name, None)  # released
                elif now - st["start"] > FREEZE_MAX_HOLD_S:
                    self._freeze_state.pop(shape_name, None)  # safety
                    logger.info(
                        "Motion-freeze for %s auto-released after %.0fs",
                        shape_name, FREEZE_MAX_HOLD_S)
                else:
                    any_active = True

        if any_active:
            try:
                MouseController().set_motion_freeze(FREEZE_REFRESH_S)
            except Exception:
                pass

    def _compute_block_priority(self, g_info, cfg):
        """Return the highest priority among gestures that are (a)
        currently ACTIVE and (b) have simultaneous-input block enabled,
        or None if none qualify. Gestures with priority below this are
        suppressed in the dispatch loop.

        A block-enabled gesture counts as "active" when ANY of:
          * it is rising sharply        (delta >=  sensitivity)
          * it is dropping sharply      (delta <= -sensitivity)   ← 急降下
          * its value is above its own input threshold (val >= thres)
            — i.e. the gesture is being held/triggered.
        So the block holds for the whole life of a gesture (rise → hold
        → fall), not just the instant its value is changing."""
        block_enabled = cfg.get("gesture_block_enabled", {}) or {}
        block_sens = cfg.get("gesture_block_sensitivity", {}) or {}
        priority_map = cfg.get("gesture_priority", {}) or {}
        block_priority = None
        for shape_name, info in g_info.items():
            if not block_enabled.get(shape_name, False):
                continue
            sens_gained = float(
                block_sens.get(shape_name, 100)) / 1000.0
            moving = abs(info["delta"]) >= sens_gained
            above_thres = info["val"] >= info.get("thres", float("inf"))
            if moving or above_thres:
                p = float(priority_map.get(shape_name, 0))
                if block_priority is None or p > block_priority:
                    block_priority = p
        return block_priority

    def _update_strong_off(self, g_info, cfg) -> set:
        """Disable on strong reaction. Returns the gestures that are off.

        A gesture with the option on whose value reaches its strong level
        (a sudden laugh, say) is turned off for its disabled time. The
        level is relative to the gesture's own threshold: sensitivity 1 =
        threshold x 1.05, each step +0.05 (100 = x 6.0). The time restarts
        on every frame the value is still that high, so it counts from
        the moment the reaction ends.
        """
        enabled = cfg.get("gesture_strong_off_enabled", {}) or {}
        sens = cfg.get("gesture_strong_off_sens", {}) or {}
        secs = cfg.get("gesture_strong_off_secs", {}) or {}
        now = time.time()
        off = set()
        for shape_name, info in g_info.items():
            if not enabled.get(shape_name, False):
                self._strong_off_until.pop(shape_name, None)
                continue
            try:
                s = max(1, min(100, int(sens.get(shape_name, 20))))
                hold = max(1, min(120, int(secs.get(shape_name, 2))))
            except (TypeError, ValueError):
                continue
            level = info["thres"] * (1.05 + (s - 1) * 0.05)
            until = self._strong_off_until.get(shape_name, 0.0)
            if info["val"] >= level:
                if now >= until:
                    logger.info("Strong reaction on %s (%.2f >= %.2f): "
                                "off for %d s", shape_name, info["val"],
                                level, hold)
                until = now + hold
                self._strong_off_until[shape_name] = until
            if now < until:
                off.add(shape_name)
        return off

    @staticmethod
    def _face_light():
        """(brightness, left-right balance) of the face this frame, or
        None (src/light_watch.py)."""
        try:
            from src import light_watch
            return light_watch.face()
        except Exception:
            return None

    def _head_pointer_move(self, cfg):
        """How far head tracking moves the pointer for the head's move
        since the last camera frame, px (as MouseController._head_tick
        scales it, before acceleration; also while the pointer is held
        still). 0 when the pointer follows the gaze. For the automatic
        threshold correction: a rise while the head moves the pointer
        this much is no input (2026-12-08 "ヘッドトラッキングでポインタが
        大きめに動いた時の入力も意図的ではないと判定できる")."""
        try:
            if cfg.get("tracking_mode", "head") != "head":
                self._hp_prev = None
                return 0.0
            loc = MouseController().curr_track_loc
            if loc is None:
                return 0.0
            x, y = float(loc[0]), float(loc[1])
            prev = getattr(self, "_hp_prev", None)
            self._hp_prev = (x, y)
            if prev is None:
                return 0.0
            dx, dy = x - prev[0], y - prev[1]
            dx *= float(cfg.get("spd_right" if dx > 0 else "spd_left",
                                0) or 0) * 0.5
            dy *= float(cfg.get("spd_down" if dy > 0 else "spd_up",
                                0) or 0) * 0.5
            return math.hypot(dx, dy)
        except Exception:
            return 0.0

    def _pose_compensate(self, values, cfg):
        """Put each value back to what it reads at the usual head
        direction (src/pose_level.py; Advanced > Gesture sensitivity).
        Returns the values unchanged when there is no head pose or
        anything fails. (What it learns: _learn_direction.)

        The learned per-pose correction (src/pose_comp.py) is no longer
        applied: it sometimes corrected the wrong way. The head-motion
        gate (ignore changes while the head moves) was removed on
        2026-12-01 at the user's request."""
        try:
            import numpy as np
            from src import pose_comp, pose_level
            from src.detectors import FaceMesh
            self._pc_table = self._pc_head = None
            matrix = getattr(FaceMesh(), "_latest_transform_matrix", None)
            ang = pose_comp.head_angles(matrix)
            if ang is None:
                return values
            fresh = values is not getattr(self, "_pc_last_values", None)
            # Direction correction (pose_level.py): learned all the time;
            # when on, values are put back to what they read at the usual
            # direction.
            lvl = pose_level.instance(len(values))
            if fresh:
                lvl.look(ang)
                self._pc_table = lvl
                self._pc_head = self._head_pose(matrix, ang)
            # On/off at 100% since 2026-12-14 (an older profile's
            # partial strength counts as on).
            try:
                k_lvl = 1.0 if float(
                    cfg.get(pose_level.CONFIG_KEY, 0) or 0) > 0 else 0.0
            except Exception:
                k_lvl = 0.0
            # Same object for a repeated frame: reuse its result.
            if k_lvl <= 0:
                out = values
            elif fresh or getattr(self, "_pl_base", None) is None:
                # In the units of each gesture's meter (its curve); what is
                # taken off one that is being made stays as it is.
                at = shape_list.blendshape_indices
                powers = np.ones(len(values))
                for n, c in (cfg.get("gesture_curves", {}) or {}).items():
                    if n in at:
                        powers[at[n]] = CURVE_POWERS.get(c, 1.0)
                hold = np.zeros(len(values), dtype=bool)
                hold[[at[n] for n in getattr(self, "_made", ())]] = True
                out = lvl.correct(values, powers, hold)
                # Gestures with the direction correction switched off
                # (gesture options > Details) keep their own values.
                off = [shape_list.blendshape_indices[n] for n, v in (
                    cfg.get(pose_level.OFF_KEY, {}) or {}).items()
                    if v and n in shape_list.blendshape_indices]
                if off and out is not values:
                    out = np.array(out, dtype=np.float64)
                    src = np.asarray(values, dtype=np.float64)
                    out[off] = src[off]
                self._pl_base = out
            else:
                out = self._pl_base
            self._pc_last_values = values
            self._pc_out = out
            self._pc_applied = out is not values
            return out
        except Exception as e:
            if not getattr(self, "_pc_failed_logged", False):
                self._pc_failed_logged = True
                logger.error("pose correction failed: %s", e, exc_info=e)
            return values

    def _learn_direction(self, raw_values, busy):
        """After the thresholds were judged: the direction correction
        learns from this frame, unless a gesture is being input."""
        try:
            lvl = getattr(self, "_pc_table", None)
            if lvl is not None and not busy:
                lvl.learn(raw_values)
        except Exception as e:
            if not getattr(self, "_pc_failed_logged", False):
                self._pc_failed_logged = True
                logger.error("direction correction not learned: %s", e,
                             exc_info=e)

    @staticmethod
    def _head_pose(matrix, angles):
        """For the frame log: yaw, pitch, roll as the camera sees the face
        (degrees) and where the face is (cm); None if unknown."""
        try:
            return ([math.degrees(a) for a in angles]
                    + [float(matrix[i][3]) for i in range(3)])
        except Exception:
            return None

    @staticmethod
    def _view_rate():
        """Rate of the enlarged camera view (1.0: not enlarged)."""
        try:
            from src import camera_zoom
            return round(float(camera_zoom.get()[0]), 2)
        except Exception:
            return None

    def judged_value(self, name, max_age=0.5):
        """The value `name` was last judged on against its threshold (gain,
        curve, direction correction and auto sensitivity all applied),
        straight from act(), or None if it is not bound / not fresh.
        Meters of bound gestures show this, so they cannot disagree with
        what fires (2026-12-02 "補正後のメーター表示が実際と合わない")."""
        try:
            if time.time() - float(getattr(self, "monitor_ts", 0.0)) > max_age:
                return None
            for s in getattr(self, "monitor_snapshot", None) or ():
                if s[0] == name:
                    return float(s[2])
        except Exception:
            pass
        return None

    def judged_threshold(self, name, max_age=0.5):
        """The threshold `name` was last judged against (moved by automatic
        threshold correction when that is on), or None if it is not
        bound / not fresh."""
        try:
            if time.time() - float(getattr(self, "monitor_ts", 0.0)) > max_age:
                return None
            for s in getattr(self, "monitor_snapshot", None) or ():
                if s[0] == name:
                    return float(s[3])
        except Exception:
            pass
        return None

    def gesture_values(self):
        """The blendshape values the gestures are judged on (pose
        compensated when that is on), for the live meters in the UI."""
        from src.detectors import FaceMesh
        bs = FaceMesh().get_blendshapes()
        if bs is not None:
            out = getattr(self, "_pc_out", None)
            if bs is getattr(self, "_pc_last_values", None):
                if out is not None:
                    bs = out
            elif out is not None and getattr(self, "_pc_applied", False):
                # A frame the keybinder has not processed yet: show the
                # last corrected one (one frame old) instead of this raw
                # one. Raw and corrected frames alternating on the meter
                # was a flicker (2026-12-01).
                bs = out
        return bs

    def act(self, blendshape_values) -> dict:
        """Trigger devices action base on blendshape values

        Args:
            blendshape_values (npt.ArrayLike): blendshape values from tflite model

        Returns:
            dict: debug states
        """

        if blendshape_values is None:
            return

        if (ConfigManager().mouse_bindings |
                ConfigManager().keyboard_bindings) != self.last_know_keybinds:
            self.init_states()

        cfg = ConfigManager().config
        bindings = (ConfigManager().mouse_bindings |
                    ConfigManager().keyboard_bindings)

        # Head-pose compensation (Advanced > Gesture sensitivity): take the
        # part of each value that only comes from the head being turned /
        # tilted back out, before any threshold sees it.
        # Motion detection (motion-freeze, simultaneous-input block) keeps
        # using the UNcompensated values: those react to how fast a value
        # changes, and the correction itself changes while the head turns,
        # which made the pointer freeze on and off ("input became
        # intermittent" with the correction on).
        raw_values = blendshape_values
        blendshape_values = self._pose_compensate(blendshape_values, cfg)

        # --- Pre-pass: compute the gained value + per-frame delta for
        # every bound gesture once, so motion-freeze, simultaneous-block
        # and the action dispatch all share the same numbers. ---
        global_gain = float(cfg.get("gesture_gain", 3.0))
        per_gestures = cfg.get("gesture_gains", {}) or {}
        curves = cfg.get("gesture_curves", {}) or {}
        # (The automatic sensitivity correction, src/auto_sens.py, that
        # scaled val here was removed on 2026-12-06.)
        as_prof = str(ConfigManager().curr_profile_path or "")
        g_info = {}
        for shape_name, v in bindings.items():
            if shape_name not in shape_list.blendshape_names:
                continue
            idx = shape_list.blendshape_indices[shape_name]
            curve_fn = RESPONSE_CURVES.get(
                curves.get(shape_name, "linear"),
                RESPONSE_CURVES["linear"])
            per_gain = float(per_gestures.get(shape_name, 1.0))

            def _gained(x):
                return max(0.0, curve_fn(max(0.0, min(1.0, float(x))))
                           * global_gain * per_gain)
            val = _gained(blendshape_values[idx])
            mval = (val if raw_values is blendshape_values
                    else _gained(raw_values[idx]))
            mprev = self._prev_gesture_val.get(shape_name)
            mdelta = (mval - mprev) if mprev is not None else 0.0
            # v = (device, action, thres, mode); thres is in the same
            # gained units as val, so the block logic can compare them.
            thres = float(v[2])
            # val: what thresholds are judged on (pose compensated).
            # m*: the uncompensated value, its previous frame and change,
            # for the motion-based logic (see above).
            g_info[shape_name] = {"val": val,
                                  "prev": mprev,
                                  "delta": mdelta, "thres": thres,
                                  "mval": mval,
                                  "sig": (round(global_gain * per_gain, 4),
                                          str(curves.get(shape_name,
                                                         "linear")))}

        new_frame = raw_values is not getattr(self, "_as_last_values", None)
        self._as_last_values = raw_values

        # Automatic threshold correction (src/auto_thresh.py): each
        # threshold moves with the gesture's resting value. Everything
        # below (dispatch, meters, block / freeze) sees the moved
        # threshold. Off (k_thr 0) it moves nothing; what is an input is
        # judged all the same, for the direction correction.
        busy = False
        self._made = ()
        try:
            from src import auto_thresh, pose_level
            k_thr = auto_thresh.strength(cfg)
            if g_info:
                # Gestures with the correction switched off (gesture
                # options > Details) keep the threshold as set; they are
                # still passed in so their inputs count as input for
                # the others.
                off = cfg.get(auto_thresh.OFF_KEY, {}) or {}
                # Frame log: with either correction on (raw values, head
                # pose and settings since 2026-12-25 "生値の記録").
                turn_on = float(cfg.get(pose_level.CONFIG_KEY, 0) or 0) > 0
                turn_off = cfg.get(pose_level.OFF_KEY, {}) or {}
                log = new_frame and (k_thr > 0 or turn_on)
                watch = auto_thresh.instance()
                shifts = watch.update(
                    as_prof, {n: (i["val"], i["thres"])
                              for n, i in g_info.items()},
                    k_thr, new_frame=new_frame,
                    move=(self._head_pointer_move(cfg) if log
                          else 0.0),
                    light=(self._face_light() if log else None),
                    off={n for n, o in off.items() if o}, log=log,
                    raw={n: float(raw_values[shape_list.blendshape_indices[
                        n]]) for n in g_info} if log else None,
                    head=getattr(self, "_pc_head", None),
                    setup=dict({n: [i["thres"], *i["sig"],
                                    bool(turn_on and not turn_off.get(n)),
                                    bool(k_thr > 0 and not off.get(n))]
                                for n, i in g_info.items()},
                               view=self._view_rate()) if log else None)
                busy = watch.busy
                self._made = watch.made
                if k_thr <= 0:
                    shifts = {}
                if shifts and off:
                    shifts = {n: sh for n, sh in shifts.items()
                              if not off.get(n)}
                if shifts:
                    bindings = dict(bindings)
                    for n, sh in shifts.items():
                        if n in g_info and n in bindings:
                            v = bindings[n]
                            g_info[n]["thres"] += sh
                            bindings[n] = [v[0], v[1], float(v[2]) + sh,
                                           v[3]]
        except Exception as e:
            logger.debug("auto threshold correction failed: %s", e)
        if new_frame:
            self._learn_direction(raw_values, busy)

        # --- Motion-freeze (rising-spike trigger, hold-until-return). ---
        self._update_motion_freeze(g_info, cfg)

        # --- Simultaneous-input block: while a block-enabled gesture is
        # moving, suppress lower-priority gestures. ---
        block_priority = self._compute_block_priority(g_info, cfg)
        priority_map = cfg.get("gesture_priority", {}) or {}

        # --- Disable on strong reaction: that gesture off for a while. ---
        strong_off = self._update_strong_off(g_info, cfg)
        # --- Disable while the pointer moves: no new presses meanwhile. ---
        move_off = self._update_move_off(g_info, cfg)

        # Update prev-values for next frame now that the pre-pass is done.
        for shape_name, info in g_info.items():
            self._prev_gesture_val[shape_name] = info["mval"]

        # Publish a snapshot for the floating sub-monitor (atomic single
        # assignment; cheap tuples only). Ordered to match the Mouse page's
        # top-to-bottom row order (by action), NOT the arbitrary order the
        # gestures happened to be bound in — otherwise the meters reshuffle
        # whenever a binding is added ("並び順が勝手に変わる").
        # Keyed by action id ("left", "pointer_jump") - what a binding
        # holds in v[1] - not by the page's display labels.
        action_order = {v[1]: i for i, v in enumerate(
            shape_list.available_actions_values)}
        slider_max = cfg.get("gesture_slider_max", {}) or {}
        slider_min = cfg.get("gesture_slider_min", {}) or {}
        snap = []
        now_m = time.monotonic()
        for shape_name, v in bindings.items():
            info = g_info.get(shape_name)
            if info is None:
                continue
            if info["val"] > float(v[2]):
                self._over_since.setdefault(shape_name, now_m)
            else:
                self._over_since.pop(shape_name, None)
            # Same rule as the dispatch below: a gesture already pressed
            # is not suppressed by the block (else its meter flickers).
            suppressed = shape_name in strong_off or (
                shape_name in move_off and
                not self.key_states.get(v[0] + "_" + v[1])) or (
                block_priority is not None and
                not self.key_states.get(v[0] + "_" + v[1]) and
                float(priority_map.get(shape_name, 0)) < block_priority)
            # Per-gesture meter full-scale (threshold units) = the slider
            # ceiling / 1000; default 5.0. The sub-monitor bar uses it so
            # its deflection matches the rescaled threshold slider.
            try:
                # 11 = page_select_gestures.CEILING_MIN: the meter and
                # the slider must agree on the smallest usable range.
                ceil = max(11, min(5000, int(slider_max.get(
                    shape_name, 5000)))) / 1000.0
            except Exception:
                ceil = 5.0
            # Floor (threshold units): the meter's empty end. Ignored when
            # it leaves no room under the ceiling (same rule as the page).
            try:
                floor = max(1, min(5000, int(slider_min.get(
                    shape_name, 1)))) / 1000.0
            except Exception:
                floor = 0.001
            if floor > ceil - 0.01:
                floor = 0.001
            # A threshold outside the range widens it, as on the page.
            ceil = max(ceil, min(5.0, float(v[2])))
            floor = min(floor, max(0.001, float(v[2])))
            snap.append((shape_name, v[1], info["val"], float(v[2]),
                         info["val"] > float(v[2]), suppressed, ceil, floor))
        snap.sort(key=lambda s: action_order.get(s[1], len(action_order)))
        self.monitor_snapshot = snap
        self.monitor_ts = time.time()

        # A gesture that is off reads as 0 from here on (after the meters,
        # which still show the real value): no new presses, and anything
        # it holds is released through the normal falling edge.
        for shape_name in strong_off:
            g_info[shape_name]["val"] = 0.0
            self._lp_drop(bindings.get(shape_name))

        # Gaze-app mode: while a gaze grid (launcher / clipboard / task
        # switcher) is open, ONLY its local gesture map drives it;
        # normal mouse/keyboard bindings are suspended.
        try:
            from src.extensions import active_gaze_app
            app = active_gaze_app()
            if app is not None:
                if not self._gaze_app_open:
                    # Just opened. Seed every gesture ALREADY held at open
                    # time (notably the gesture that launched the app) to
                    # "already down" in the launcher's own rising-edge map,
                    # so it must be RELEASED before it can trigger an
                    # in-launcher action. Without this, a launch gesture
                    # that's ALSO bound to an in-launcher action (e.g. the
                    # same eyebrow raise = "open launcher" AND "exit") fires
                    # that action on the very next frame, so the launcher
                    # flashes open then instantly shuts — the "launcher only
                    # opens every other time" bug.
                    self._gaze_app_open = True
                    try:
                        _gmap = app.gesture_map() or {}
                    except Exception:
                        _gmap = {}
                    for _sh, _inf in g_info.items():
                        if _sh in _gmap and _inf["val"] > _inf["thres"]:
                            self._launcher_states[_sh] = True
                self._gaze_was_active = True
                self._gaze_app_dispatch(app, g_info)
                return
            self._gaze_app_open = False
        except Exception as e:
            logger.error("gaze-app dispatch failed: %s", e)

        # A gaze app just closed (e.g. the confirm gesture both picked an
        # item AND closed the launcher). That gesture is usually still
        # held; without this it would immediately fire its NORMAL mouse
        # binding. Seed every still-held gesture's binding state to "down"
        # so it must be released before it can trigger again.
        if getattr(self, "_gaze_was_active", False):
            self._gaze_was_active = False
            self._gaze_close_ts = time.time()
            # Don't hold the launch gestures off on the control debounce
            # right after a gaze app closes, so re-opening is responsive.
            for _act in ("mouse_gaze_launcher", "mouse_gaze_clipboard",
                         "mouse_gaze_taskswitch"):
                self._control_last_ts.pop(_act, None)

        # Grace wait: for a short time after the app closed, keep the
        # normal bindings suspended and treat every still-held gesture as
        # already-down, so when the wait ends a fresh press is required
        # before anything fires.
        if (time.time() - getattr(self, "_gaze_close_ts", 0.0)
                < GAZE_CLOSE_GRACE_S):
            # Re-sync EVERY binding's rising-edge state to the gesture's
            # current value — BOTH directions. Held -> True (a release is
            # required before it can fire again, so a gesture still held
            # from closing the grid can't immediately trigger its normal
            # binding). Released -> False (ready for a fresh rising edge).
            #
            # The False direction is the bug fix: while the grid is open the
            # dispatch returns early (gaze-app mode), so the LAUNCH
            # gesture's falling edge is never processed and its key_state is
            # left stuck True from the launch. If the user has already let
            # the launch gesture go by the time the grid closes, that stale
            # True makes the NEXT raise produce no rising edge — the
            # "launcher only opens every other time" symptom. Syncing to
            # False here clears it so the next raise reliably re-opens.
            for _sn, _v in bindings.items():
                if _sn in g_info:
                    self.key_states[_v[0] + "_" + _v[1]] = (
                        g_info[_sn]["val"] > float(_v[2]))
            return

        # Gaze move: if a directional move is running, ANY gesture fire
        # ends it (and then runs that gesture's own action below).
        gm_active = MouseController().is_gaze_move_active()
        gm_arrows = (MouseController().gaze_move_arrows()
                     if gm_active and cfg.get(GM_ARROWS_BLOCK_KEY, True)
                     else None)
        # The wheel rotation mode ends the same way.
        wm_active = MouseController().wheel_mode() is not None

        for shape_name, v in bindings.items():
            if shape_name not in shape_list.blendshape_names:
                continue
            device, action, thres, mode = v
            self._cur_shape = shape_name
            # Self-heal: a binding applied between the staleness check
            # at the top of act() and here can reference a state that
            # init_states hasn't created yet — without this a KeyError
            # aborts the whole frame.
            self.key_states.setdefault(device + "_" + action, False)
            val = g_info[shape_name]["val"]

            # Suppress this gesture's input if a higher-priority gesture
            # is currently active (simultaneous-input block). The active
            # gesture itself (at block_priority) and any equal/higher
            # priority gestures are NOT suppressed.
            #
            # IMPORTANT: suppression must never swallow RELEASES — if
            # this gesture already holds a button/key down (key_states
            # True) and we simply `continue`d here, the falling edge
            # would be skipped and the input left stuck pressed until
            # the block cleared. Instead treat the suppressed gesture as
            # val=0: new presses are impossible (0 < thres) while
            # release transitions fire naturally.
            # A gesture that is ALREADY pressed is not cut by the block:
            # the block only stops new presses. Cutting it turned a held
            # left click into click / release / click every chattering
            # interval, so a drag could never start (2026-11-29, Mouth
            # right with block sensitivity 1 counted as "moving" on
            # almost every frame).
            if (block_priority is not None
                    and not self.key_states.get(device + "_" + action)):
                my_priority = float(priority_map.get(shape_name, 0))
                if my_priority < block_priority:
                    val = 0.0
            # Disable while the pointer moves: same rule, a gesture
            # already pressed (a drag) is not cut.
            if (shape_name in move_off
                    and not self.key_states.get(device + "_" + action)):
                val = 0.0
            # Gaze move arrows up: a gesture made now is swallowed (it
            # neither ends the move nor runs) and must be let go first.
            # One made between the jump and its arrows (GM_ARROWS_SEEN_S)
            # still runs, when its hold time and the chattering lockout
            # are over. (Not the jump's own gesture, wavering about its
            # threshold; not what is over it since before the jump; and
            # not what could only end the move now.)
            early = False
            if (gm_arrows is not None and val > thres
                    and not self.key_states.get(device + "_" + action)):
                jump_at, up_at = gm_arrows
                since = self._over_since.get(shape_name, 0.0)
                early = (jump_at is not None
                         and jump_at < since < up_at + GM_ARROWS_SEEN_S
                         and action not in ("gaze_move", "pointer_jump")
                         and self._gm_direct(device + "_" + action, cfg))
                if not early:
                    self.key_states[device + "_" + action] = True
                    if device == "keyboard" or (
                            action not in CONTROL_ACTIONS):
                        self._drag_consumed.add(device + "_" + action)
                    continue

            # Hold-time guard. If the gesture requires sustained-above-
            # threshold for `gesture_hold_ms[shape_name]` ms (e.g. eye
            # close = 100ms by default), defer firing until the hold
            # has elapsed. Below threshold resets the hold timer.
            hold_cfg = ConfigManager().config.get(
                "gesture_hold_ms", {}) or {}
            hold_required_ms = float(hold_cfg.get(shape_name,
                                                  HOLD_DEFAULT_MS))
            if hold_required_ms > 0:
                if val > thres:
                    started = self._hold_start.get(shape_name)
                    if started is None:
                        self._hold_start[shape_name] = time.time()
                        # Still in the hold window — skip this frame.
                        continue
                    if (time.time() - started) * 1000 < hold_required_ms:
                        continue
                    # Hold satisfied — fall through with val > thres so
                    # the existing rising-edge logic fires.
                else:
                    # Released before the hold elapsed (or just idle).
                    self._hold_start[shape_name] = None

            # Gaze move cancel-on-any-gesture. A rising edge while a move
            # is in progress ends the move. Gaze move and Gaze Jump
            # gestures just END it (consume the edge, run nothing);
            # any other gesture ends it AND runs its own action.
            gm_state = device + "_" + action
            if gm_active and (val > thres) and (
                    self.key_states.get(gm_state) is False):
                if early and self._is_chattering():
                    continue            # the arrows stay until then
                MouseController().cancel_gaze_move()
                gm_active = False
                # Gaze move only ends it; so does a function switched
                # off in its options (GM_DIRECT_OFF_KEY), whose falling
                # edge then releases nothing.
                if action == "gaze_move" or not self._gm_direct(
                        gm_state, cfg):
                    self.key_states[gm_state] = True
                    if device == "keyboard" or (
                            action not in CONTROL_ACTIONS):
                        self._drag_consumed.add(gm_state)
                    continue

            # Wheel rotation mode: any gesture's rising edge ends it. A
            # wheel action just ends it (so its gesture toggles the mode);
            # any other gesture then runs its own action.
            if wm_active and (val > thres) and (
                    self.key_states.get(gm_state) is False):
                MouseController().end_wheel_mode("gesture %s" % shape_name)
                wm_active = False
                if action in WHEEL_ACTIONS:
                    self.key_states[gm_state] = True
                    self._record_input()
                    continue

            # Chattering prevention for the control actions (launcher,
            # pause, gaze jump / move, ...): they never reach
            # mouse_action(), where clicks and keys are checked. Same rule
            # as there: a rising edge inside the lockout is skipped with
            # its state left untouched, so a gesture still held when the
            # lockout ends fires then.
            if (device == "mouse" and action in CONTROL_ACTIONS
                    and val > thres
                    and self.key_states.get(gm_state) is False
                    and self._is_chattering()):
                continue

            if (device == "mouse") and (action == "pause"):
                state_name = "mouse_" + action

                if (val > thres) and (self.key_states[state_name] is False):
                    # Mark the edge as consumed regardless, so we don't
                    # spin on it while debounced.
                    self.key_states[state_name] = True
                    if self._control_debounced(state_name):
                        logger.debug("pause toggle debounced")
                    else:
                        mon_id = self.get_curr_monitor()
                        if mon_id is None:
                            return
                        MouseController().toggle_active()
                elif (val < thres) and (self.key_states[state_name] is True):
                    self.key_states[state_name] = False

            elif (device == "mouse") and (action == "pointer_jump"):
                # Switch to gaze mode for `pointer_jump_delay_ms`, let the
                # cursor settle on where the user is looking, then revert
                # to head tracking. Fires once per rising edge.
                state_name = "mouse_" + action
                if (val > thres) and (self.key_states[state_name] is False):
                    self.key_states[state_name] = True
                    if self._control_debounced(state_name):
                        logger.debug("pointer_jump debounced")
                    else:
                        self._fire_pointer_jump()
                elif (val < thres) and (self.key_states[state_name] is True):
                    self.key_states[state_name] = False

            elif (device == "mouse") and (action in WHEEL_ACTIONS):
                # Start the wheel rotation mode. (A running one was ended
                # by the check above, which consumed that edge.)
                state_name = "mouse_" + action
                if (val > thres) and (self.key_states[state_name] is False):
                    self.key_states[state_name] = True
                    if self._control_debounced(state_name):
                        logger.debug("%s debounced", action)
                    else:
                        self._fire_wheel_mode(WHEEL_ACTIONS[action])
                elif (val < thres) and (self.key_states[state_name] is True):
                    self.key_states[state_name] = False

            elif (device == "mouse") and (action == "gaze_move"):
                # Show the 9-direction overlay, then move the cursor in
                # the looked-at direction. (If a move is already running,
                # the cancel-on-any-gesture check above already ended it
                # and consumed this edge, so we only reach here to START
                # a new move.) Fires once per rising edge.
                state_name = "mouse_" + action
                if (val > thres) and (self.key_states[state_name] is False):
                    self.key_states[state_name] = True
                    if self._control_debounced(state_name):
                        logger.debug("gaze_move debounced")
                    else:
                        self._fire_gaze_move()
                elif (val < thres) and (self.key_states[state_name] is True):
                    self.key_states[state_name] = False

            elif (device == "mouse") and (action == "gaze_launcher"):
                # Open the gaze launcher grid. Once open, the launcher's
                # own gesture map takes over (see _launcher_dispatch).
                state_name = "mouse_" + action
                # Diagnostic: trace the launch gesture's value vs threshold
                # near the crossing, throttled. Lets us tell a sub-threshold
                # miss (the brow never reaches thres / its resting value sits
                # near thres) from a stuck latch (state) — the two need
                # different fixes.
                if val > 0.6 * thres:
                    _nt = time.time()
                    if _nt - getattr(self, "_gl_trace_ts", 0.0) > 0.15:
                        self._gl_trace_ts = _nt
                        logger.info("gaze_launcher TRACE val=%.3f thres=%.3f "
                                    "latch=%s", val, thres,
                                    self.key_states[state_name])
                if (val > thres) and (self.key_states[state_name] is False):
                    self.key_states[state_name] = True
                    self._gl_latched_logged = False
                    if self._control_debounced(state_name):
                        logger.info("gaze_launcher rising edge DEBOUNCED "
                                    "(val=%.2f thres=%.2f)", val, thres)
                    else:
                        logger.info("gaze_launcher FIRE (val=%.2f thres=%.2f)",
                                    val, thres)
                        self._fire_gaze_launcher()
                elif (val > thres) and (self.key_states[state_name] is True):
                    # Above threshold but the latch is already True, so no
                    # rising edge is produced — if the user means to
                    # re-open, this is the "every other time" miss. Log once
                    # per latched episode to diagnose without spamming.
                    if not getattr(self, "_gl_latched_logged", False):
                        logger.info("gaze_launcher above thres but latch "
                                    "still True -> NO rising edge "
                                    "(val=%.2f thres=%.2f)", val, thres)
                        self._gl_latched_logged = True
                elif (val < thres) and (self.key_states[state_name] is True):
                    logger.info("gaze_launcher latch cleared (val=%.2f "
                                "thres=%.2f)", val, thres)
                    self.key_states[state_name] = False
                    self._gl_latched_logged = False

            elif (device == "mouse") and (action in ("gaze_clipboard",
                                                     "gaze_taskswitch")):
                state_name = "mouse_" + action
                if (val > thres) and (self.key_states[state_name] is False):
                    self.key_states[state_name] = True
                    if self._control_debounced(state_name):
                        logger.debug("%s debounced", action)
                    elif action == "gaze_clipboard":
                        self._fire_gaze_app("clipboard")
                    else:
                        self._fire_gaze_app("taskswitch")
                elif (val < thres) and (self.key_states[state_name] is True):
                    self.key_states[state_name] = False

            elif MouseController().is_active.get():

                if device == "mouse":

                    if action == "reset":
                        state_name = "mouse_" + action
                        if (val > thres) and (self.key_states[state_name] is
                                              False):
                            self.key_states[state_name] = True
                            if self._control_debounced(state_name):
                                logger.debug("reset debounced")
                            else:
                                mon_id = self.get_curr_monitor()
                                if mon_id is None:
                                    return
                                pydirectinput.moveTo(
                                    self.monitors[mon_id]["center_x"],
                                    self.monitors[mon_id]["center_y"])
                        elif (val < thres) and (self.key_states[state_name] is
                                                True):
                            self.key_states[state_name] = False

                    elif action == "cycle":
                        state_name = "mouse_" + action
                        if (val > thres) and (self.key_states[state_name] is
                                              False):
                            self.key_states[state_name] = True
                            if self._control_debounced(state_name):
                                logger.debug("cycle debounced")
                            else:
                                mon_id = self.get_curr_monitor()
                                next_mon_id = (mon_id + 1) % len(self.monitors)
                                pydirectinput.moveTo(
                                    self.monitors[next_mon_id]["center_x"],
                                    self.monitors[next_mon_id]["center_y"])
                        elif (val < thres) and (self.key_states[state_name] is
                                                True):
                            self.key_states[state_name] = False

                    else:
                        self.mouse_action(val, action, thres, mode)

                elif device == "keyboard":
                    self.keyboard_action(val, action, thres, mode)

    def destroy(self):
        """Destroy the keybinder.

        Releasing held input here is the whole point: os._exit() at the
        end of teardown kills the process with any gesture-held mouse
        button or key still physically DOWN at the OS level, and the
        janitor thread that would have rescued it dies with us. That
        stranded a held button across the user's whole desktop — and
        across a restart, since the new process starts with an empty
        _press_ts and no idea anything is down.
        """
        try:
            self.release_all_held("app teardown")
        except Exception as e:
            logger.error("release on teardown failed: %s", e)
