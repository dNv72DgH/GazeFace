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
import concurrent.futures as futures
import logging
import threading
import time

import cv2

logger = logging.getLogger("ListCamera")


# Picture sizes tried while the view is enlarged (src/camera_zoom.py),
# best first; the camera is asked for MJPG, the only format a USB 2 camera
# sends them in at full rate. 4:3 like the usual 640x480 comes first: it
# shows the same part of the scene, and no pixel of it is sent for nothing.
# A camera without a size runs at the nearest it has.
LARGE_SIZES = ((1440, 1080), (1920, 1080), (1280, 720))
LARGE_TRY_S = 5.0           # no further size is tried after this long
LARGE_MIN_HEIGHT = 600      # anything less is the usual picture again
LARGE_MIN_FPS = 20.0        # slower than this: not worth it now
LARGE_CRAWL_FPS = 12.0      # ... and this slow it always is (YUY2 only)
LARGE_FRAMES = 10           # frames timed


class LargeCapture(cv2.VideoCapture):
    """A capture opened at a larger picture size: (width, height)."""
    large = None


def _open_large(i, w, h):
    """Camera i opened at w x h: (capture or None, frames per second).
    None, 0.0: it did not open; None, -1.0: it has no such size;
    None, fps: too slow."""
    # As open parameters: the camera is configured once, straight at this
    # size. Set afterwards, DirectShow would stop and start it each time
    # and drop MJPG again.
    cap = LargeCapture(i, cv2.CAP_DSHOW,
                       [cv2.CAP_PROP_FRAME_WIDTH, w,
                        cv2.CAP_PROP_FRAME_HEIGHT, h,
                        cv2.CAP_PROP_FOURCC,
                        cv2.VideoWriter_fourcc(*"MJPG")])
    try:
        if not cap.isOpened():
            return None, 0.0
        ok = False
        for _ in range(3):              # up to 1 s each
            ok, frame = cap.read()
            if ok:
                break
        if not ok:
            return None, 0.0
        for _ in range(2):              # what piled up while it started
            cap.read()
        t0 = time.monotonic()
        n = 0
        while n < LARGE_FRAMES and time.monotonic() - t0 < 1.0:
            ok, f = cap.read()
            if not ok:
                break
            frame = f
            n += 1
        fps = n / max(time.monotonic() - t0, 1e-3)
        got = (frame.shape[1], frame.shape[0])
        logger.info("Camera %d: asked for %dx%d MJPG, got %dx%d at %.0f fps",
                    i, w, h, got[0], got[1], fps)
        if got[1] < LARGE_MIN_HEIGHT:
            return None, -1.0
        if fps < LARGE_MIN_FPS:
            return None, fps
        cap.large = got
        good, cap = cap, None
        return good, fps
    finally:
        if cap is not None:
            cap.release()


def _open_for_zoom(i):
    """Camera i with a larger picture, if the enlarged view is on for it
    and it can; None = open it as usual."""
    from src import camera_zoom
    from src.utils import camera_names
    key = camera_names.camera_key(i)
    if not camera_zoom.large.begin(key):
        return None
    result = "closed"
    t0 = time.monotonic()
    try:
        for w, h in LARGE_SIZES:
            cap, fps = _open_large(i, w, h)
            if cap is not None:
                result = "ok"
                return cap
            if fps == 0.0:
                result = "closed"
                break
            if fps >= LARGE_CRAWL_FPS:
                result = "slow"
            elif result != "slow":
                result = "none"
            if time.monotonic() - t0 > LARGE_TRY_S:
                break
        return None
    finally:
        camera_zoom.large.end(key, result)
        if result != "ok":
            logger.info("Camera %d: no larger picture (%s)", i, result)


def _opened_as_usual(i):
    """Camera i opens at its usual size: if it just did not at a larger
    one, that is not tried again and again."""
    try:
        from src import camera_zoom
        from src.utils import camera_names
        camera_zoom.large.usual_works(camera_names.camera_key(i))
    except Exception as e:
        logger.error("camera %d: %s", i, e)


def __open_camera_task(i, zoom=True):

    logger.info(f"Try openning camera: {i}")

    try:
        cap = None
        if zoom:
            try:
                cap = _open_for_zoom(i)
            except Exception as e:
                logger.error("camera %d: larger picture: %s", i, e)
        if cap is None:
            cap = cv2.VideoCapture(cv2.CAP_DSHOW + i)

        if cap.getBackendName() != "DSHOW":
            logger.info(f"Camera {i}: {cap.getBackendName()} is not supported")
            return (False, i, None)

        if cap.get(cv2.CAP_PROP_FRAME_WIDTH) <= 0:
            logger.info(f"Camera {i}: frame size error.")
            return False, i, None

        ret, frame = cap.read()
        cv2.waitKey(1)

        if not ret:
            logger.info(f"Camera {i}: No frame returned")
            return (False, i, None)

        if zoom and getattr(cap, "large", None) is None:
            _opened_as_usual(i)

        h, w, _ = frame.shape
        logger.info(f"Camera {i}: {cap} height: {h} width: {w}")

        return (True, i, cap)
    except Exception as e:
        # Benign: this index simply has no (DSHOW) camera. Logged at
        # debug so a normal scan over empty indices doesn't fill the log
        # with scary-looking WARNING/assert lines.
        logger.debug(f"Camera {i}: not found {e}")
        return (False, i, None)


# At start, an open at a larger size is given up after this long: the app
# must not wait for it forever with no picture at all.
START_OPEN_S = 20.0


def _open_at_start(i):
    """__open_camera_task for the camera about to be used."""
    try:
        from src import camera_zoom
        wanted = camera_zoom.large_wanted(i)
    except Exception as e:
        logger.error("camera %d: %s", i, e)
        wanted = False
    if not wanted:
        return __open_camera_task(i)
    box = {}
    lock = threading.Lock()
    done = threading.Event()

    def run():
        try:
            result = __open_camera_task(i)
            with lock:
                if "late" not in box:
                    box["result"] = result
                    return
            if result[2] is not None:
                logger.warning("Camera %d opened too late - released", i)
                result[2].release()
        finally:
            done.set()

    threading.Thread(target=run, name="CameraOpen", daemon=True).start()
    done.wait(START_OPEN_S)
    with lock:
        if "result" in box:
            return box["result"]
        box["late"] = True
    logger.error("Camera %d: still opening after %.0f s - going on without "
                 "it", i, START_OPEN_S)
    return False, i, None


def assign_caps_unblock(caps, i):
    ret, _, cap = __open_camera_task(i)
    if not ret:
        logger.info(f"Camera {i}: Failed to open")
    if cap is not None:
        caps[i] = cap

    else:
        if i in caps:
            del caps[i]


def assign_caps_queue(caps, done_callback: callable, max_search: int,
                      zoom_id=None):
    """zoom_id: the camera about to be used - the others are only looked
    at, so none of them needs its larger picture."""

    for i in range(max_search):

        # block
        ret, _, cap = (_open_at_start(i) if i == zoom_id
                       else __open_camera_task(i, zoom=False))
        if not ret:
            logger.info(f"Camera {i}: Failed to open")
        if cap is not None:
            caps[i] = cap

    done_callback()


# NOTE: the old open_camera() helper (spawn a throwaway
# ThreadPoolExecutor per camera swap) was removed — it leaked one pool
# + non-daemon worker thread per swap and raced the read loop's own
# recovery opens. All camera opening now goes through
# reopen_camera_sync on the camera thread (see ThreadCameras._do_pick).


def reopen_camera_sync(caps, i) -> bool:
    """Synchronously (re)open camera `i` into `caps`. Returns True on
    success. Unlike open_camera() this does NOT spawn a thread pool —
    it's meant to be called from a worker thread (the camera read
    loop) that can afford to block, so repeated reopen attempts don't
    leak pools."""
    ret, _, cap = __open_camera_task(i)
    if ret and cap is not None:
        caps[i] = cap
        return True
    if i in caps:
        # Leave the key removed so the read loop knows there's no cap.
        del caps[i]
    return False
