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

import logging
import time

import mediapipe as mp
import numpy as np
import numpy.typing as npt
from mediapipe.tasks import python
from mediapipe.tasks.python import vision

import src.utils as utils
from src import camera_zoom
from src.config_manager import ConfigManager
from src.singleton_meta import Singleton

logger = logging.getLogger("FaceMesh")

# No face although frames are processed: rebuild the detector after this
# many seconds, doubling up to the maximum while it stays that way.
# No-face recovery (detector rebuild + camera reopen while no face is
# found, and the watchdog's no-face reset) is switched off for now at the
# user's request (2026-12-01). The code stays; True brings it back.
NO_FACE_RECOVERY_ENABLED = False
NO_FACE_FIRST_RECOVER_S = 8.0
NO_FACE_MAX_RECOVER_S = 60.0
# After this many rebuilds in a row without a face, the user is most
# likely just away: drop to one rebuild per NO_FACE_AWAY_RECOVER_S. Each
# rebuild stalls the UI thread for a few hundred ms, and once a minute
# all night was hundreds of them for nobody. Not stopped outright - a
# detector that is really stuck must still come back on its own, for a
# user who cannot reach the PC to restart the app.
NO_FACE_FAST_TRIES = 8
NO_FACE_AWAY_RECOVER_S = 600.0
# No face for this long: release and reopen the camera (see
# _maybe_reopen_camera). At most once per entry of NO_FACE_CAMERA_REOPEN_AT
# (seconds without a face), then never again until a face has been seen.
# NOT repeated every 30 s: each reopen reconfigures the camera's USB
# endpoints, and on this PC's AMD xHCI controller (which already logs
# "ENDPOINTS_RECONFIGURE_FAILED" now and then) an hour of reopens every
# 30 s while the user was away was followed by a frozen system and an
# unclean reboot - twice on 2026-11-26, again on 2026-11-27.
NO_FACE_CAMERA_REOPEN_AT = (30.0, 120.0)
# Confidence the detector needs to FIND a face (MediaPipe's default 0.5).
# Once found, the face is tracked, which copes with poses the first find
# misses: seen after a Windows update, a still user resting in a usual
# pose was not found for two minutes, until a big head movement. Each
# no-face rebuild steps down this list; finding a face goes back to the
# first value at the next rebuild.
# Lowering it (0.35, 0.25) was tried and did not find the face either,
# so it stays at the default; the steps are kept for the log line only.
DETECT_CONFIDENCE_STEPS = (0.5,)

# Blendshape smoothing window. Fixed rather than configurable: the
# control was removed from the Cursor page, and this is the value every
# profile shipped with. A profile that still carries a "shape_smooth"
# key is simply ignored.
SHAPE_SMOOTH = 5

MP_TASK_FILE = "assets/task/face_landmarker_with_blendshapes.task"

BLENDS_MAX_BUFFER = 100
N_SHAPES = 52
np.set_printoptions(precision=2, suppress=True)

# Iris and eye-corner landmark indices (MediaPipe FaceLandmarker with
# refine_landmarks/iris -> 478 landmarks). Adopted from gaze-mouse:
# uses the iris CENTER landmark only and the two eye-corner landmarks.
# Vertical gaze offset is normalised by eye WIDTH (not height) because
# eye height varies a lot with blinking/expression and is unreliable.
R_EYE_CORNERS = (33, 133)
L_EYE_CORNERS = (263, 362)
R_IRIS_CENTER = 468
L_IRIS_CENTER = 473


def eye_ratios(landmarks, w, h):
    """Per-eye (rx, ry, width_px) for the two eyes - the values
    gaze_ratio averages, kept apart for the calibration's diagnostics
    log. Each eye's iris offset is normalised by that eye's width."""
    def pt(i):
        lm = landmarks[i]
        return (lm.x * w, lm.y * h)

    def eye_ratio(corners, iris_idx):
        c1 = pt(corners[0])
        c2 = pt(corners[1])
        iris = pt(iris_idx)
        x_lo, x_hi = (c1[0], c2[0]) if c1[0] <= c2[0] else (c2[0], c1[0])
        width = max(1e-6, x_hi - x_lo)
        mid_y = (c1[1] + c2[1]) / 2
        rx = (iris[0] - x_lo) / width
        # NB: normalise vertical by eye WIDTH, not height.
        ry = (iris[1] - mid_y) / width
        return rx, ry, width

    return (eye_ratio(R_EYE_CORNERS, R_IRIS_CENTER),
            eye_ratio(L_EYE_CORNERS, L_IRIS_CENTER))


def gaze_ratio(landmarks, w, h):
    """Return (rx, ry) — mean of left+right per-eye iris offsets,
    normalised by eye width. rx is roughly [0, 1] and grows as the iris
    moves to the right of the (mirrored) image, i.e. as the user looks to
    the right; ry is a small signed value, positive looking down.

    Ported from gaze-mouse so calibration semantics match.
    """
    (rx1, ry1, _w1), (rx2, ry2, _w2) = eye_ratios(landmarks, w, h)
    return (rx1 + rx2) / 2, (ry1 + ry2) / 2


def poly_features(rx, ry):
    """Quadratic feature vector used by polynomial gaze->screen mapping.

    Six-feature variant. Kept for backwards-compat with calibrations
    saved before head-pose compensation existed (length-6 cx/cy).
    """
    return np.array([1.0, rx, ry, rx * ry, rx * rx, ry * ry])


def poly_features_pose(rx, ry, hx, hy):
    """Eight-feature variant: 6-feature core + linear head-pose terms.

    `hx`, `hy` are the x/y components of the head-forward direction
    (see FaceMesh.get_head_pose). Including them lets the polynomial
    regression learn how the apparent gaze ratio shifts when the user
    turns/tilts their head, so calibration remains valid across small
    head movements instead of being tied to one specific head pose.
    """
    return np.array([1.0, rx, ry, rx * ry, rx * rx, ry * ry, hx, hy])


def default_gaze_cal(screen_w, screen_h):
    """Identity-ish fallback that maps centre ratios to the screen centre.

    Our rx is normalised to ~[0, 1] with 0.5 = centre gaze (see
    gaze_ratio), so the constant term must subtract the slope's
    contribution at rx=0.5: sx = -0.5W + 2W*rx -> 0.5W at centre.
    (The previous +0.5W constant put centre gaze at 1.5W — pinned to
    the right screen edge whenever the fallback was active.)
    ry is already signed around 0, so cy keeps the plain 0.5H centre.
    """
    cx = [-screen_w * 0.5, screen_w * 2.0, 0.0, 0.0, 0.0, 0.0]
    cy = [screen_h * 0.5, 0.0, screen_h * 4.0, 0.0, 0.0, 0.0]
    return {"cx": cx, "cy": cy}


class FaceMesh(metaclass=Singleton):

    def __init__(self):
        # monotonic times: model start, and the latest callback of any
        # kind (face or no face). 0 = none yet. Read by the home screen's
        # status ("preparing face tracking" until results flow).
        self.started_mono = 0.0
        self.last_result_mono = 0.0
        self.last_face_mono = 0.0
        self._detect_step = 0
        self._detect_conf = DETECT_CONFIDENCE_STEPS[0]
        # Frame-change diagnostics: a small grey copy of the previous
        # frame and how much the latest one differs from it.
        self._prev_small = None
        self._frame_change = None
        # No-face recovery (see _maybe_recover): next allowed rebuild,
        # and the current back-off.
        self._next_recover_mono = 0.0
        self._recover_gap_s = NO_FACE_FIRST_RECOVER_S
        self._recover_tries = 0
        # No-face camera reopen (see _maybe_reopen_camera): next allowed
        # reopen and how many in this no-face spell.
        self._next_cam_reopen_mono = 0.0
        self._cam_reopens = 0
        logger.info("Intialize FaceMesh singleton")
        self.mp_landmarks = None
        self.track_loc = None
        self.blendshapes_buffer = np.zeros([BLENDS_MAX_BUFFER, N_SHAPES])
        self.smooth_blendshapes = None
        self.model = None
        self.latest_time_ms = 0
        self.is_started = False
        # Most-recent 4x4 head transformation matrix from MediaPipe.
        # Stored from mp_callback so callers can read head pose without
        # re-running detection.
        self._latest_transform_matrix = None
        # Enlarged view (src/camera_zoom.py): the part of the camera
        # picture each submitted frame shows, by timestamp, and the head
        # pose worked out for the whole picture.
        self._windows = {}
        self._geometry = None
        # Cross-thread rebuild request. The MediaPipe model must only be
        # closed/recreated on the same thread that calls detect_async
        # (the pipeline / tk main thread). Closing it from another
        # thread while a detect_async is in flight crashes the process
        # with a C-level access violation. So other threads (e.g. the
        # watchdog) set this flag and detect_frame performs the rebuild.
        self._rebuild_requested = False

    def _build_model(self):
        self._detect_conf = DETECT_CONFIDENCE_STEPS[
            getattr(self, "_detect_step", 0)]
        # In Windows, needs to open buffer directly
        with open(MP_TASK_FILE, mode="rb") as f:
            f_buffer = f.read()
        base_options = python.BaseOptions(model_asset_buffer=f_buffer)
        options = vision.FaceLandmarkerOptions(
            base_options=base_options,
            output_face_blendshapes=True,
            output_facial_transformation_matrixes=True,
            running_mode=mp.tasks.vision.RunningMode.LIVE_STREAM,
            num_faces=1,
            min_face_detection_confidence=self._detect_conf,
            min_face_presence_confidence=min(0.5, self._detect_conf),
            result_callback=self.mp_callback)
        self.model = vision.FaceLandmarker.create_from_options(options)

    def start(self):
        if not self.is_started:
            logger.info("Start FaceMesh singleton")
            self.started_mono = time.monotonic()
            self._build_model()
            self.calc_smooth_kernel()
            self.is_started = True

    def request_rebuild(self):
        """Thread-safe: ask the pipeline thread to rebuild the model on
        its next detect_frame. Safe to call from any thread."""
        logger.info("FaceMesh rebuild requested")
        self._rebuild_requested = True

    def _rebuild_model_inline(self):
        """Rebuild the MediaPipe model. MUST be called from the same
        thread that runs detect_frame (the pipeline/main thread)."""
        try:
            if self.model is not None:
                try:
                    self.model.close()
                except Exception:
                    pass
            self.model = None
            self._build_model()
            # A fresh model has no timestamp history — reset ours too
            # so detection resumes immediately regardless of what the
            # old counter held.
            self.latest_time_ms = 0
            logger.info("FaceMesh model rebuilt (pipeline thread)")
        except Exception as e:
            logger.error("FaceMesh rebuild failed: %s", e, exc_info=e)
            self.model = None
            # With no model, detect_frame early-returns on every frame:
            # the app is permanently blind and nothing in-process can
            # fix it (the rebuild WAS the fix). Restart instead of
            # sitting here tracking nothing.
            try:
                from src import app_status, restart
                app_status.set_error("Face detection error", "restarting")
                restart.request_restart("FaceMesh rebuild failed: %s" % e)
            except Exception:
                pass

    def calc_smooth_kernel(self):
        self.smooth_kernel = utils.calc_smooth_kernel(
            SHAPE_SMOOTH)

    def _whole_picture(self, mp_result, window):
        """(face points, head matrix) of a result as they are in the whole
        camera picture - (None, None) if the face is cut off by the edge of
        the window. window None: the frame was the whole picture."""
        points = mp_result.face_landmarks[0]
        matrix = (mp_result.facial_transformation_matrixes[0]
                  if mp_result.facial_transformation_matrixes else None)
        if window is None:
            return points, matrix
        points = camera_zoom.Points(points, window)
        if not camera_zoom.viewer.seen(points.box(), window):
            return None, None
        if window != camera_zoom.WHOLE and self._geometry is not False:
            try:
                if self._geometry is None:
                    from src.face_geometry import Geometry
                    self._geometry = Geometry(MP_TASK_FILE)
                matrix = self._geometry.matrix(
                    points.array, ConfigManager().config["fix_width"]
                    / ConfigManager().config["fix_height"])
            except Exception as e:
                # MediaPipe's own then: made for the window, a bit off.
                logger.error("head pose for the enlarged view: %s", e)
                self._geometry = False
        return points, matrix

    def calc_track_loc(self, landmarks, matrix,
                       use_transformation_matrix=False):
        screen_w = ConfigManager().config["fix_width"]
        screen_h = ConfigManager().config["fix_height"]

        # Note: gaze tracking no longer overrides track_loc here. The gaze
        # path is owned end-to-end by MouseController (it reads raw gaze
        # ratios via get_gaze_ratio(), applies polynomial calibration,
        # median-smooths, and positions the cursor absolutely). This
        # function continues to return a head-tracking position for the
        # head-mode path and as a fallback.

        if use_transformation_matrix:
            M = matrix
            U, _, V = np.linalg.svd(M[:3, :3])
            R = U @ V

            res = R @ np.array([0, 0, 1])

            x_pixel = (res[0] / 1) * 0.3
            y_pixel = (res[1] / 1) * 0.3

            x_pixel = screen_w / 2 + (x_pixel * screen_w / 2)
            y_pixel = screen_h / 2 - (y_pixel * screen_h / 2)

        else:
            axs = []
            ays = []

            for p in ConfigManager().config["tracking_vert_idxs"]:
                px = landmarks[p].x * screen_w
                py = landmarks[p].y * screen_h
                axs.append(px)
                ays.append(py)

            x_pixel = np.mean(axs)
            y_pixel = np.mean(ays)

        return np.array([x_pixel, y_pixel], np.float32)

    def get_gaze_ratio(self):
        """Latest (rx, ry) gaze ratio (gaze-mouse formula). None if no face.

        Used by both the gaze tracker (MouseController) and the
        calibration routine. The values are normalised by EYE WIDTH per
        gaze-mouse so they're roughly comparable to gaze-mouse's
        saved calibration coefficients.
        """
        if self.mp_landmarks is None:
            return None
        return self._gaze_ratio_from_landmarks(self.mp_landmarks)

    def _gaze_ratio_from_landmarks(self, landmarks):
        if landmarks is None:
            return None
        # Need at least 478 landmarks for iris indices to exist.
        if len(landmarks) <= max(R_IRIS_CENTER, L_IRIS_CENTER):
            return None
        # The actual w/h cancel out for our purposes because ratios are
        # used afterwards, but pass the fixed cam frame size for
        # consistency with the calibration that captured them.
        w = ConfigManager().config["fix_width"]
        h = ConfigManager().config["fix_height"]
        try:
            return gaze_ratio(landmarks, w, h)
        except Exception:
            return None

    def get_eye_ratios(self):
        """Per-eye ((rx, ry, width_px), (rx, ry, width_px)) for the latest
        frame, or None - see eye_ratios()."""
        landmarks = self.mp_landmarks
        if landmarks is None or len(landmarks) <= max(R_IRIS_CENTER,
                                                      L_IRIS_CENTER):
            return None
        try:
            return eye_ratios(landmarks,
                              ConfigManager().config["fix_width"],
                              ConfigManager().config["fix_height"])
        except Exception:
            return None

    def get_head_pose(self):
        """Return (head_x, head_y) — x/y components of the head-forward
        unit vector in the camera frame. Both lie in roughly [-0.5, 0.5]
        for normal head movements:
            head_x > 0 -> looking to user's right
            head_y < 0 -> looking down (camera y-axis flipped)
        Returns (0.0, 0.0) when no face is detected so callers don't
        have to special-case None.

        Used by the head-pose-compensated gaze polynomial (8-feature
        variant). The values are deliberately small/normalised so
        polynomial-regression coefficients stay numerically sane.
        """
        M = self._latest_transform_matrix
        if M is None:
            return 0.0, 0.0
        try:
            # SVD-orthogonalise the rotation block (defensive — guards
            # against numerical drift in M[:3,:3] not being exactly a
            # rotation).
            U, _, V = np.linalg.svd(M[:3, :3])
            R = U @ V
            forward = R @ np.array([0.0, 0.0, 1.0])
            return float(forward[0]), float(forward[1])
        except Exception:
            return 0.0, 0.0

    def mp_callback(self, mp_result, output_image, timestamp_ms: int):
        now = time.monotonic()
        if not self.last_result_mono and self.started_mono:
            logger.info("Face tracking ready: first result %.1f s after "
                        "start", now - self.started_mono)
        self.last_result_mono = now
        window = self._windows.pop(timestamp_ms, None)
        for t in [t for t in list(self._windows) if t < timestamp_ms]:
            self._windows.pop(t, None)      # frames MediaPipe skipped
        points = matrix = None
        try:
            if len(mp_result.face_landmarks) >= 1:
                points, matrix = self._whole_picture(mp_result, window)
            elif window is not None:
                camera_zoom.viewer.nothing()
        except Exception as e:
            logger.error("face points not read: %s", e, exc_info=e)
        try:
            if points is not None:
                if not self.last_face_mono or (
                        now - self.last_face_mono > NO_FACE_FIRST_RECOVER_S):
                    logger.info("Face found (%s)", self._frame_stats())
                self.last_face_mono = now
                self._recover_gap_s = NO_FACE_FIRST_RECOVER_S
                self._next_recover_mono = 0.0
                self._recover_tries = 0
                self._detect_step = 0
                self._next_cam_reopen_mono = 0.0
                self._cam_reopens = 0
        except Exception:
            pass
        # The whole body is guarded: this is invoked from MediaPipe's
        # C++ callback context, where an escaping Python exception can
        # corrupt/stop the detector. calc_track_loc in particular can
        # raise on an empty facial_transformation_matrixes list or an
        # out-of-range tracking_vert_idxs from a hand-edited config.
        try:
            if points is not None and len(mp_result.face_blendshapes) >= 1:
                self.mp_landmarks = points
                # Light on the face (src/light_watch.py).
                try:
                    from src import light_watch
                    light_watch.measure(output_image.numpy_view(),
                                        mp_result.face_landmarks[0])
                except Exception:
                    pass
                # Cache the head transformation matrix so get_head_pose()
                # can read it without re-running detection.
                if matrix is not None:
                    self._latest_transform_matrix = matrix
                # Point for moving pointer
                self.track_loc = self.calc_track_loc(
                    points, matrix,
                    use_transformation_matrix=ConfigManager(
                    ).config["use_transformation_matrix"])
                self.blendshapes_buffer = np.roll(self.blendshapes_buffer,
                                                  shift=-1,
                                                  axis=0)

                self.blendshapes_buffer[-1] = np.array(
                    [b.score for b in mp_result.face_blendshapes[0]])
                self.smooth_blendshapes = utils.apply_smoothing(
                    self.blendshapes_buffer, self.smooth_kernel)

            else:
                self.mp_landmarks = None
                self.track_loc = None
                self._latest_transform_matrix = None
        except Exception as e:
            logger.error("mp_callback failed: %s", e, exc_info=e)
            self.mp_landmarks = None
            self.track_loc = None

    def detect_frame(self, frame_np: npt.ArrayLike, window=None):
        """window: the part of the camera picture this frame shows
        (CameraManager.get_shot)."""

        # Service a cross-thread rebuild request here, on the pipeline
        # thread, so we never close the model out from under an
        # in-flight detect_async (which crashes with a C access
        # violation).
        if self._rebuild_requested:
            self._rebuild_requested = False
            self._rebuild_model_inline()

        self._maybe_recover()

        # If the model failed to (re)build, skip this frame rather than
        # raising 'NoneType has no attribute detect_async'.
        if self.model is None:
            return

        # MONOTONIC clock, not wall clock: detect_async timestamps only
        # need to be strictly increasing. With time.time(), a backward
        # system-clock step (NTP sync, manual change) made this guard
        # reject every frame until the wall clock caught up — face
        # tracking silently froze for the entire step, and a model
        # rebuild couldn't recover because latest_time_ms kept the
        # future value. time.monotonic() can never step backwards.
        t_ms = int(time.monotonic() * 1000)
        if t_ms <= self.latest_time_ms:
            return

        self._last_frame = frame_np         # for the no-face diagnostics
        try:
            small = np.asarray(frame_np[::16, ::16], np.float32).mean(axis=2)
            if self._prev_small is not None and \
                    self._prev_small.shape == small.shape:
                self._frame_change = float(
                    np.abs(small - self._prev_small).mean())
            self._prev_small = small
        except Exception:
            pass
        frame_mp = mp.Image(image_format=mp.ImageFormat.SRGB, data=frame_np)
        if window is not None:
            self._windows[t_ms] = window
        self.model.detect_async(frame_mp, t_ms)
        self.latest_time_ms = t_ms

    def _maybe_recover(self):
        """Rebuild the detector when it keeps answering "no face".

        Seen after start-up: frames were processed and results came back,
        but without a face, for a whole minute until the watchdog rebuilt
        the model - with the user sitting in front of the camera, and
        nothing on screen moving. Someone who is really away costs a
        rebuild now and then (a few hundred ms), so the gaps grow:
        8 s, 16 s, 32 s, then once a minute, and after
        NO_FACE_FAST_TRIES of them once every ten minutes. It keeps
        running while Face control is off: the gesture that turns it
        back on needs the detector too. Pipeline thread only."""
        if not NO_FACE_RECOVERY_ENABLED:
            return
        if not self.last_result_mono:
            return                  # still starting: nothing to judge yet
        now = time.monotonic()
        since = now - max(self.last_face_mono, self.started_mono)
        self._maybe_reopen_camera(now, since)
        if since < NO_FACE_FIRST_RECOVER_S or now < self._next_recover_mono:
            return
        # No camera picture at all (none connected, or between cameras):
        # the detector is being fed the placeholder image, so "no face"
        # says nothing about the detector.
        try:
            from src.camera_manager import CameraManager
            if CameraManager().showing_placeholder():
                # Give a returning camera the usual grace period before
                # its first frames are judged.
                self._next_recover_mono = now + NO_FACE_FIRST_RECOVER_S
                return
        except Exception:
            pass
        self._recover_tries += 1
        logger.warning("No face for %.0f s although frames are processed "
                       "- rebuilding the detector (try %d, %s)", since,
                       self._recover_tries, self._frame_stats())
        if self._recover_tries >= NO_FACE_FAST_TRIES:
            self._recover_gap_s = NO_FACE_AWAY_RECOVER_S
        self._next_recover_mono = now + self._recover_gap_s
        self._recover_gap_s = min(self._recover_gap_s * 2,
                                  max(NO_FACE_MAX_RECOVER_S,
                                      self._recover_gap_s))
        self._detect_step = min(self._detect_step + 1,
                                len(DETECT_CONFIDENCE_STEPS) - 1)
        self._rebuild_model_inline()

    def _maybe_reopen_camera(self, now, since):
        """No face for NO_FACE_CAMERA_REOPEN_AT[i] seconds: release and
        reopen the camera - at most len(NO_FACE_CAMERA_REOPEN_AT) times
        per no-face spell (the counter resets when a face is found).

        Reported 2026-11-25 (the log of it was lost): the camera's cable
        dropped out for a moment and came straight back, but no face was
        found again until the app was restarted by hand. Rebuilding the
        detector (above) does not touch the camera, so a device that came
        back in a bad state stayed that way. A couple of reopens cover
        that; repeating them for as long as the user is away does not
        help and wears on the USB controller (see the constant).
        Pipeline thread only; the reopen itself runs in the camera thread
        (CameraManager.request_reopen)."""
        if self._cam_reopens >= len(NO_FACE_CAMERA_REOPEN_AT):
            return
        if since < NO_FACE_CAMERA_REOPEN_AT[self._cam_reopens]:
            return
        if now < self._next_cam_reopen_mono:
            return
        self._next_cam_reopen_mono = now + 10.0
        try:
            from src.camera_manager import CameraManager
            cm = CameraManager()
            if cm.showing_placeholder():
                return      # no camera picture at all: the camera thread's
                            # own recovery handles that
            self._cam_reopens += 1
            logger.warning("No face for %.0f s - releasing and reopening "
                           "the camera (%d of %d, %s)", since,
                           self._cam_reopens, len(NO_FACE_CAMERA_REOPEN_AT),
                           self._frame_stats())
            cm.request_reopen()
        except Exception as e:
            logger.error("no-face camera reopen failed: %s", e)

    def _frame_stats(self) -> str:
        """Size and brightness of the latest frame, for the log: tells a
        dark or blank camera (exposure still settling, lens covered, the
        wrong device) from a detector problem. No image is kept."""
        f = getattr(self, "_last_frame", None)
        if f is None:
            return "no frame"
        try:
            g = np.asarray(f, dtype=np.float32).mean(axis=2)
            change = ("%.1f" % self._frame_change
                      if self._frame_change is not None else "?")
            return ("frame %dx%d, brightness mean %.0f, contrast %.0f, "
                    "change from previous frame %s, detect confidence %.2f"
                    % (g.shape[1], g.shape[0], float(g.mean()),
                       float(g.std()), change, self._detect_conf))
        except Exception as e:
            return "frame stats failed: %s" % e

    def results_state(self) -> str:
        """'starting' until the first result, 'stalled' when results
        stopped for over a second and a half, 'noface' when results come
        but without a face for over two seconds, else 'ok'."""
        if not self.last_result_mono:
            return "starting"
        now = time.monotonic()
        if now - self.last_result_mono > 1.5:
            return "stalled"
        if now - max(self.last_face_mono, self.started_mono) > 2.0:
            return "noface"
        return "ok"

    def get_landmarks(self):
        return self.mp_landmarks

    def get_track_loc(self):
        return self.track_loc

    def get_blendshapes(self):
        return self.smooth_blendshapes

    # Mediapipe blendshape indices: 9 = eyeBlinkLeft, 10 = eyeBlinkRight
    # (see src.shape_list). Used to gate gaze sampling — iris positions are
    # garbage while the lids are closed.
    def is_blinking(self, thresh=0.3):
        """True while either eye is blinking (blendshape above `thresh`).

        Checks the RAW latest frame as well as the smoothed value: a blink
        is fast (~100 ms) and the smoothing kernel clips its peak, so the
        smoothed eyeBlink score often never reaches the threshold. The raw
        buffer keeps the true peak, catching the blink as it happens."""
        try:
            raw = self.blendshapes_buffer
            if raw is not None:
                r = raw[-1]
                if float(r[9]) > thresh or float(r[10]) > thresh:
                    return True
            bs = self.smooth_blendshapes
            if bs is not None:
                return float(bs[9]) > thresh or float(bs[10]) > thresh
        except Exception:
            pass
        return False

    def destroy(self):
        if self.model is not None:
            self.model.close()
        self.model = None
        self.mp_landmarks = None
        self.blendshapes_buffer = None
