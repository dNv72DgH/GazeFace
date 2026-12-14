"""Light on the face: its brightness each frame (the camera exposure
lock that was here is gone).

User 2026-12-09: "11:00頃なにもしてない時の値と入力した時の変動の値が跳ね
上がり、制御できなくなった / 午前は環境光で揺れや入力が跳ね上がるのは防げ
ない". Log of that morning: frame brightness mean 120 -> 155 -> 119 from
10:46 to 10:49; the Mouth left resting value went back and forth between
0.6 and 2.9 over tens of seconds (0.8 at night), Raise left eyebrow 0.9 ->
2.2, Mouth right down: light from one side.

Face brightness
---------------
Measured on three skin patches that a gesture hardly changes (forehead,
both cheeks), not on the whole face (an open mouth is dark), each frame in
the detector callback: `face()` gives (mean, left-right balance). The
automatic threshold correction (src/auto_thresh.py) writes them to its
frame log and does not take a rise to the threshold during which the light
changed (LIGHT_SHARE there) for an input.

Exposure
--------
"Lock the camera exposure" (Advanced settings, 2026-12-09) was removed on
2026-12-14 ("カメラの露出を固定を廃止"): locked, the head pointer shook
about 3x as much (still frames 0.8 -> 3.0 px). A camera it left on manual
exposure is put back on automatic once (`tick`), and the setting cleared.

The camera thread calls `tick(cap)` after each read.
"""
import logging
import threading
import time

logger = logging.getLogger("LightWatch")

CONFIG_KEY = "camera_exposure_lock"   # removed setting (see above)

# Skin patches: forehead and both cheeks (MediaPipe face mesh indices),
# half size PATCH x the face width.
FOREHEAD, CHEEK_A, CHEEK_B = 151, 50, 280
FACE_EDGE_A, FACE_EDGE_B = 234, 454
PATCH = 0.07
STRIDE = 2

AUTO_ON = 0.75        # DirectShow CAP_PROP_AUTO_EXPOSURE

_lock = threading.Lock()
_face = None          # (monotonic time, mean, balance)


def measure(img, landmarks) -> None:
    """Face brightness of this frame (img: H x W x 3, landmarks of the
    face mesh, normalised). Detector callback; never raises."""
    global _face
    try:
        h, w = img.shape[0], img.shape[1]
        fw = abs(landmarks[FACE_EDGE_B].x - landmarks[FACE_EDGE_A].x) * w
        r = max(2, int(PATCH * fw))
        vals = []
        for i in (FOREHEAD, CHEEK_A, CHEEK_B):
            x = int(landmarks[i].x * w)
            y = int(landmarks[i].y * h)
            x0, x1 = max(0, x - r), min(w, x + r)
            y0, y1 = max(0, y - r), min(h, y + r)
            if x1 - x0 < 2 or y1 - y0 < 2:
                return
            vals.append(float(img[y0:y1:STRIDE, x0:x1:STRIDE, :3].mean()))
        mean = sum(vals) / 3.0
        a, b = vals[1], vals[2]
        bal = (a - b) / (a + b) if a + b > 1e-6 else 0.0
        with _lock:
            _face = (time.monotonic(), mean, bal)
    except Exception:
        pass


def face(max_age=0.5):
    """(mean, left-right balance) of the latest face, or None."""
    with _lock:
        f = _face
    if f is None or time.monotonic() - f[0] > max_age:
        return None
    return f[1], f[2]


_restore = [None]     # the removed lock was on: put auto exposure back


def tick(cap) -> None:
    """Camera thread, after each successful read. Never raises. Only
    undoes the removed exposure lock: when it was on, the camera is put
    back on automatic exposure once and the setting is cleared."""
    try:
        if cap is None or _restore[0] is False:
            return
        from src.config_manager import ConfigManager
        if _restore[0] is None:
            _restore[0] = bool(ConfigManager()._read_app_setting(
                CONFIG_KEY, False))
            if not _restore[0]:
                return
        import cv2
        cap.set(cv2.CAP_PROP_AUTO_EXPOSURE, AUTO_ON)
        logger.info("Camera exposure: automatic (lock removed)")
        ConfigManager().write_app_setting(CONFIG_KEY, False)
        _restore[0] = False
    except Exception as e:
        _restore[0] = False
        logger.error("exposure restore failed: %s", e)
