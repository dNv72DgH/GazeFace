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
"""GazeFace lite: the copy Windows starts on the secure desktop.

The sign-in / lock screen and UAC prompts run on the "Winlogon" desktop,
which has a small, fixed heap for window and menu objects; the full app
ran out of it while building its settings pages ("No more menus can be
allocated"). On the sign-in screen this process also runs as SYSTEM.
So this is a separate, minimal entry point:

  * head tracking, gesture clicks, face control on/off, Gaze Jump, Gaze
    move, pointer reset / next monitor;
  * one panel (src/gui/lite_panel.py): the state, and the thresholds with
    their meters - no settings window, no pages, no sub-monitor, no
    launcher / task switcher / clipboard history, no keyboard bindings;
  * settings are read, never written. The thresholds set on the panel are
    this copy's own (secure_thresholds.json in its own folder);
  * no program is ever started, but for the app's own overlay process
    (Gaze move arrows, jump ripple), which only draws; without it the
    panel tells the direction. The app never restarts itself (a
    replacement would come up as the full app).

It leaves when its desktop is no longer the one in front (signed in,
prompt answered).
"""

import copy
import ctypes
import logging
import os
import sys
import threading
import time

from src import paths

logger = logging.getLogger("Lite")

TICK_MS = 16
STATUS_MS = 500
OVERLAY_PROOF_S = 6.0      # an overlay that cannot work here is gone by then
# State colours: tracking / face control off / no face or camera.
COL_OK = "#34A853"
COL_OFF = "#9AA0A6"
COL_NOFACE = "#EA4335"


def _setup_logging():
    from src.rotating_log import ResilientRotatingFileHandler
    fmt = "%(asctime)s %(levelname)s %(name)s: %(funcName)s: %(message)s"
    # A file of its own: next to the everyday copy's log.txt when this
    # runs as the user (UAC prompt), in SYSTEM's own folder when it runs
    # as SYSTEM (sign-in screen, see paths.system_data_dir).
    h = ResilientRotatingFileHandler(
        str(paths.user_data_dir() / "log_secure.txt"), mode="a",
        maxBytes=1024 * 1024, backupCount=2, encoding="utf-8")
    logging.basicConfig(format=fmt, level=logging.INFO, handlers=[h])


def _settings_fallback():
    """No settings in this copy's own folder (it could not be made or
    written): read the ones the user's copy left, where they are. Reading
    them there is harmless, writing is switched off (_read_only_config),
    and someone may have no other way to sign in."""
    if (paths.configs_dir() / "default.json").is_file():
        return
    left = paths.signin_data_dir() / "configs"
    if (left / "default.json").is_file():
        logger.error("no settings in %s - reading %s",
                     paths.configs_dir(), left)
        paths.configs_dir = lambda: left


def _read_only_config():
    """Keep every settings write in memory only.

    The only runtime writer left in lite mode is the implicit gaze
    re-calibration; on the sign-in screen the settings are a copy, and on
    a UAC prompt they are the everyday copy's own files, which a second
    writer must not touch.
    """
    from src.config_manager import ConfigManager
    cm = ConfigManager
    for name in ("write_config_file", "write_mouse_bindings_file",
                 "write_keyboard_bindings_file", "write_extensions",
                 "write_app_setting", "add_profile", "remove_profile",
                 "copy_profile", "rename_profile"):
        if hasattr(cm, name):
            setattr(cm, name,
                    lambda self, *a, _n=name, **k:
                    logger.debug("settings write skipped (lite): %s", _n))
    cm.CAN_SAVE = False


def _no_restart():
    """Recovery that would restart the app is turned into a log line.

    A restart spawns the FULL app, which cannot run here. The camera
    loop's in-process recovery (reopen / rescan) still runs.
    """
    from src import restart

    def declined(reason):
        logger.warning("restart not available in lite mode: %s", reason)
        return False
    restart.request_restart = declined


class Lite:

    def __init__(self, root):
        self.root = root
        self._closing = False
        self.panel = None
        self._raised = 0.0
        self._panel_fails = 0

    # ---- start / stop -------------------------------------------------- #

    def start(self):
        from src.camera_manager import CameraManager
        from src.config_manager import ConfigManager
        from src.controllers import Keybinder, MouseController
        from src.detectors import FaceMesh
        from src import lite_mode

        lite_mode.ACTIVE = True
        cm = ConfigManager()
        cm.start()
        for d in (cm.config, getattr(cm, "temp_config", None)):
            lite_mode.filter_config(d)
        # Only the actions lite mode runs; no keyboard bindings at all.
        cm.mouse_bindings = lite_mode.filter_mouse_bindings(cm.mouse_bindings)
        cm.temp_mouse_bindings = dict(cm.mouse_bindings)
        cm.keyboard_bindings = {}
        cm.temp_keyboard_bindings = {}
        logger.info("lite bindings: %s", {
            k: v[1] for k, v in cm.mouse_bindings.items()})

        CameraManager().start()
        MouseController().start()
        MouseController().set_tk_root(self.root)
        Keybinder().start()
        FaceMesh().start()
        # Face control on: this copy exists to be used right away.
        MouseController().set_active(True)

        try:
            self._build_panel(cm)
        except Exception as e:      # the face works without it
            logger.error("lite panel: %s", e, exc_info=e)
        self.root.after(TICK_MS, self._tick)
        self.root.after(STATUS_MS, self._status)
        threading.Thread(target=self._overlay, name="LiteOverlay",
                         daemon=True).start()

        from src import desktop_guard
        desktop_guard.watch_secure_desktop(
            lambda: self.root.after(0, self.stop))

    def stop(self):
        if self._closing:
            return
        self._closing = True
        logger.info("lite: exiting")
        if self.panel is not None:
            try:
                self.panel.close()
            except Exception as e:
                logger.error("lite panel: %s", e)
        # Hard backstop: a wedged device release must not keep a SYSTEM
        # process alive on a desktop nobody is looking at.
        threading.Thread(target=lambda: (time.sleep(4.0), os._exit(0)),
                         daemon=True).start()
        from src.camera_manager import CameraManager
        from src.controllers import Keybinder, MouseController
        from src.detectors import FaceMesh
        for part in (Keybinder, MouseController, FaceMesh, CameraManager):
            try:
                part().destroy()       # Keybinder first: lifts held input
            except Exception as e:
                logger.error("lite: %s teardown: %s", part.__name__, e)
        os._exit(0)

    # ---- pipeline ------------------------------------------------------ #

    def _tick(self):
        if self._closing:
            return
        try:
            # External switches (src/switch_keys.py), with or without a
            # face in view; only the actions lite mode runs.
            from src import switch_keys
            switch_keys.drain()
        except Exception as e:
            logger.error("lite switch keys: %s", e)
        try:
            from src.camera_manager import CameraManager
            from src.controllers import Keybinder, MouseController
            from src.detectors import FaceMesh
            FaceMesh().detect_frame(*CameraManager().get_shot())
            if FaceMesh().get_landmarks() is not None:
                MouseController().act(FaceMesh().get_track_loc())
                Keybinder().act(FaceMesh().get_blendshapes())
        except Exception as e:
            logger.error("lite tick: %s", e, exc_info=e)
        self.root.after(TICK_MS, self._tick)

    # ---- overlay ------------------------------------------------------- #

    def _overlay(self):
        """The overlay process, for the Gaze move arrows and the jump
        ripple. They are sent to it only while it runs ("qt_overlay"); it
        checks by itself that its pictures appear, and leaves if not. A
        dead one is not replaced here. On a thread of its own."""
        from src.config_manager import ConfigManager
        from src.gui.qt_overlay.qt_gaze_grid import OverlayClient

        def use(on):
            cm = ConfigManager()
            for d in (cm.config, getattr(cm, "temp_config", None)):
                if isinstance(d, dict):
                    d["qt_overlay"] = on
            logger.info("lite overlay in use: %s", on)
        try:
            client = OverlayClient.instance()
            if not client.ensure():
                return
            time.sleep(OVERLAY_PROOF_S)
            if client.overlay_pid() is None:
                logger.warning("the overlay does not work here")
                return
            use(True)
            while not self._closing and client.overlay_pid() is not None:
                time.sleep(0.5)
            if not self._closing:
                use(False)
                logger.warning("the overlay is gone")
        except Exception as e:
            logger.error("lite overlay: %s", e, exc_info=e)

    # ---- panel --------------------------------------------------------- #

    def _build_panel(self, cm):
        from src import paths, shape_list
        from src.gui import lite_panel
        from src.i18n import t
        from src.controllers import Keybinder

        store = lite_panel.Store(
            paths.user_data_dir() / "secure_thresholds.json")

        def known():
            Keybinder().last_know_keybinds = copy.deepcopy(
                cm.mouse_bindings | cm.keyboard_bindings)
        th = lite_panel.Thresholds(cm, store, cm.curr_profile_name.get())
        th.changed = known          # (the first table it has yet to see)
        order = {v[1]: (i, k) for i, (k, v) in enumerate(
            shape_list.available_actions.items())}
        names = sorted(
            (order[v[1]], shape) for shape, v in cm.mouse_bindings.items()
            if v[1] in order and shape in shape_list.blendshape_names)
        self.panel = lite_panel.Panel(
            self.root, [(shape, t(key)) for (_i, key), shape in names],
            th, store,
            lambda: (getattr(Keybinder(), "monitor_snapshot", ()),
                     getattr(Keybinder(), "monitor_ts", 0.0)),
            self._following)
        self._no_activate(self.panel.top)
        self.root.after(lite_panel.TICK_MS, self._panel_tick)

    @staticmethod
    def _following():
        """Does the pointer follow the face now?"""
        from src.controllers import MouseController
        from src.detectors import FaceMesh
        return (bool(MouseController().is_active.get())
                and FaceMesh().get_landmarks() is not None)

    def _panel_tick(self):
        if self._closing:
            return
        from src.gui import lite_panel
        try:
            self.panel.tick()
            self._panel_fails = 0
        except Exception as e:
            self._panel_fails += 1
            logger.error("lite panel: %s", e, exc_info=e)
            if self._panel_fails >= 10:
                return
        self.root.after(lite_panel.TICK_MS, self._panel_tick)

    @staticmethod
    def _no_activate(top):
        """Never take the focus from the sign-in box / UAC prompt."""
        try:
            from ctypes import wintypes
            u = ctypes.WinDLL("user32", use_last_error=True)
            u.GetParent.restype = wintypes.HWND
            u.GetParent.argtypes = [wintypes.HWND]
            u.GetWindowLongW.restype = ctypes.c_long
            u.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
            u.SetWindowLongW.restype = ctypes.c_long
            u.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int,
                                         ctypes.c_long]
            top.update_idletasks()
            hwnd = u.GetParent(top.winfo_id()) or top.winfo_id()
            GWL_EXSTYLE = -20
            ex = u.GetWindowLongW(hwnd, GWL_EXSTYLE)
            u.SetWindowLongW(hwnd, GWL_EXSTYLE,
                             ex | 0x08000000)       # WS_EX_NOACTIVATE
        except Exception as e:
            logger.debug("panel no-activate: %s", e)

    @staticmethod
    def _direction():
        """The arrow of a Gaze move whose direction is being chosen, or
        None."""
        from src.controllers import MouseController
        from src.gui.lite_panel import ARROWS
        m = MouseController()._gaze_move_session
        try:
            return ARROWS[m._cur_dir] if m.arrows_showing() else None
        except AttributeError:
            return None

    def _status(self):
        if self._closing:
            return
        wait = STATUS_MS
        try:
            from src.controllers import MouseController
            from src.detectors import FaceMesh
            from src.i18n import t
            arrow = self._direction()
            if not MouseController().is_active.get():
                col, msg = COL_OFF, t("Face control off")
            elif FaceMesh().get_landmarks() is None:
                col, msg = COL_NOFACE, t("Face not detected")
            elif arrow is not None:
                col, msg = COL_OK, "%s  %s" % (t("Gaze move"), arrow)
                wait = 60
            else:
                col, msg = COL_OK, t("Face control on")
                wait = 200
            if self.panel is not None:
                self.panel.state(col, msg)
                now = time.monotonic()
                if now - self._raised >= STATUS_MS / 1000.0:
                    self._raised = now
                    self.panel.top.attributes("-topmost", True)
        except Exception as e:
            logger.debug("lite status: %s", e)
        self.root.after(wait, self._status)


def _own_temp():
    """Temporary files (the overlay's logs) go to this copy's own folder.
    As SYSTEM the usual place is C:\\Windows\\Temp, where anybody could
    lay out a link for us to write through."""
    try:
        d = paths.user_data_dir() / "tmp"
        d.mkdir(parents=True, exist_ok=True)
        os.environ["TEMP"] = os.environ["TMP"] = str(d)
    except OSError as e:
        logger.error("no folder for temporary files: %s", e)


def _physical_px():
    """Real pixels, as the pointer's place and the other windows' are
    given; without this Windows stretches the panel on a scaled screen."""
    try:
        ctypes.WinDLL("shcore").SetProcessDpiAwareness(2)
    except Exception:
        pass


def main() -> int:
    try:
        paths.user_data_dir().mkdir(parents=True, exist_ok=True)
        _setup_logging()
    except Exception:
        pass            # no log is no reason to leave the user without input
    from src import desktop_guard
    logger.info("===== GazeFace lite starting on desktop %s (exe=%s) =====",
                desktop_guard.own_desktop(), sys.executable)
    from src import single_instance
    single_instance.acquire(paths.configs_dir(), quiet=True,
                            scope=desktop_guard.own_desktop())
    # Only once this is the one copy: Windows starts the sign-in one more
    # than once, and this replaces the settings the other is reading.
    paths.adopt_signin_settings()
    paths.ensure_user_data()
    _settings_fallback()
    _read_only_config()
    _no_restart()

    _own_temp()
    _physical_px()

    import tkinter as tk
    root = tk.Tk()
    root.withdraw()
    app = Lite(root)
    try:
        app.start()
        root.mainloop()
    except BaseException as e:
        logger.critical("lite failed: %s", e, exc_info=True)
    app.stop()
    return 0
