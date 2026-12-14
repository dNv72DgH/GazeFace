"""A short, soft chime for cues the user should notice without looking
(e.g. each new calibration target).

The tone is generated in memory (no file) and played with the waveOut API
on a short-lived thread, so the caller never waits.

Two things made earlier versions inaudible although playback succeeded:
  * winsound.PlaySound goes through the "System sounds" session of the
    volume mixer, which many people mute. waveOut plays as GazeFace's own
    session.
  * Audio to a TV over HDMI (and some USB / Bluetooth outputs) drops the
    first few hundred ms after silence while the link wakes up, which
    swallowed a 0.12 s tick whole. So a lone chime gets a lead-in of
    silence, and for a run of chimes (a calibration) keep_awake() streams
    silence in the background so each chime starts on time.
Best effort: failures are logged, never raised.
"""
import ctypes
import logging
import math
import struct
import threading
import time
from ctypes import wintypes

logger = logging.getLogger("SoftChime")

RATE = 22050
FREQ_HZ = 880.0         # A5: clear but not shrill
LENGTH_S = 0.28
VOLUME = 0.45           # of full scale
LEAD_IN_S = 0.35        # silence before a lone chime (output wake-up)

_tone_pcm = None
_busy = threading.Lock()
_logged_ok = False
_awake = {"h": None, "hdr": None, "buf": None}
_awake_lock = threading.Lock()


class _WAVEFORMATEX(ctypes.Structure):
    _fields_ = [("wFormatTag", wintypes.WORD), ("nChannels", wintypes.WORD),
                ("nSamplesPerSec", wintypes.DWORD),
                ("nAvgBytesPerSec", wintypes.DWORD),
                ("nBlockAlign", wintypes.WORD),
                ("wBitsPerSample", wintypes.WORD), ("cbSize", wintypes.WORD)]


class _WAVEHDR(ctypes.Structure):
    pass


_WAVEHDR._fields_ = [("lpData", ctypes.c_char_p),
                     ("dwBufferLength", wintypes.DWORD),
                     ("dwBytesRecorded", wintypes.DWORD),
                     ("dwUser", ctypes.c_size_t),
                     ("dwFlags", wintypes.DWORD),
                     ("dwLoops", wintypes.DWORD),
                     ("lpNext", ctypes.POINTER(_WAVEHDR)),
                     ("reserved", ctypes.c_size_t)]

_WAVE_MAPPER = 0xFFFFFFFF
_WHDR_DONE = 0x1
_WHDR_BEGINLOOP = 0x4
_WHDR_ENDLOOP = 0x8


def _winmm():
    return ctypes.WinDLL("winmm")


def _fmt():
    return _WAVEFORMATEX(1, 1, RATE, RATE * 2, 2, 16, 0)   # PCM mono 16-bit


def _tone() -> bytes:
    global _tone_pcm
    if _tone_pcm is None:
        n = int(RATE * LENGTH_S)
        out = bytearray()
        for i in range(n):
            t = i / RATE
            # 8 ms fade-in, gentle decay, faded to zero at the end: a soft
            # "pong" with no click at either edge.
            env = (min(1.0, t / 0.008) * math.exp(-t * 11.0)
                   * min(1.0, (LENGTH_S - t) / 0.03))
            v = VOLUME * env * math.sin(2 * math.pi * FREQ_HZ * t)
            out += struct.pack("<h", int(v * 32767))
        _tone_pcm = bytes(out)
    return _tone_pcm


def _open():
    h = ctypes.c_void_p()
    fmt = _fmt()
    r = _winmm().waveOutOpen(ctypes.byref(h), _WAVE_MAPPER,
                             ctypes.byref(fmt), None, None, 0)
    if r != 0:
        raise OSError("waveOutOpen failed (%d)" % r)
    return h


def _play_blocking(lead_in):
    global _logged_ok
    w = _winmm()
    data = (b"\0\0" * int(RATE * LEAD_IN_S) if lead_in else b"") + _tone()
    h = _open()
    buf = ctypes.create_string_buffer(data, len(data))
    hdr = _WAVEHDR()
    hdr.lpData = ctypes.cast(buf, ctypes.c_char_p)
    hdr.dwBufferLength = len(data)
    try:
        r = w.waveOutPrepareHeader(h, ctypes.byref(hdr), ctypes.sizeof(hdr))
        if r != 0:
            raise OSError("waveOutPrepareHeader failed (%d)" % r)
        r = w.waveOutWrite(h, ctypes.byref(hdr), ctypes.sizeof(hdr))
        if r != 0:
            raise OSError("waveOutWrite failed (%d)" % r)
        deadline = time.monotonic() + len(data) / (2.0 * RATE) + 2.0
        while not (hdr.dwFlags & _WHDR_DONE) and time.monotonic() < deadline:
            time.sleep(0.01)
        if not _logged_ok:
            _logged_ok = True
            logger.info("chime played (waveOut, lead-in=%s)", lead_in)
    finally:
        w.waveOutReset(h)
        w.waveOutUnprepareHeader(h, ctypes.byref(hdr), ctypes.sizeof(hdr))
        w.waveOutClose(h)


def play():
    """Play the chime without blocking. Never raises. A chime still
    playing is not doubled up."""
    lead_in = _awake["h"] is None

    def run():
        if not _busy.acquire(blocking=False):
            return
        try:
            _play_blocking(lead_in)
        except Exception as e:
            logger.warning("chime failed: %s", e)
        finally:
            _busy.release()
    try:
        threading.Thread(target=run, name="SoftChime", daemon=True).start()
    except Exception as e:
        logger.warning("chime thread failed: %s", e)


def keep_awake(on: bool) -> None:
    """Stream silence (on) so the audio output stays awake and chimes
    start on time; off stops it. Safe to call repeatedly."""
    with _awake_lock:
        w = None
        try:
            w = _winmm()
            if on and _awake["h"] is None:
                h = _open()
                buf = ctypes.create_string_buffer(b"\0\0" * RATE, RATE * 2)
                hdr = _WAVEHDR()
                hdr.lpData = ctypes.cast(buf, ctypes.c_char_p)
                hdr.dwBufferLength = RATE * 2          # 1 s, looped
                hdr.dwFlags = _WHDR_BEGINLOOP | _WHDR_ENDLOOP
                hdr.dwLoops = 0xFFFFFFFF
                w.waveOutPrepareHeader(h, ctypes.byref(hdr),
                                       ctypes.sizeof(hdr))
                # Prepare clears no flags we set but be explicit.
                hdr.dwFlags |= _WHDR_BEGINLOOP | _WHDR_ENDLOOP
                r = w.waveOutWrite(h, ctypes.byref(hdr), ctypes.sizeof(hdr))
                if r != 0:
                    w.waveOutUnprepareHeader(h, ctypes.byref(hdr),
                                             ctypes.sizeof(hdr))
                    w.waveOutClose(h)
                    raise OSError("waveOutWrite failed (%d)" % r)
                _awake.update(h=h, hdr=hdr, buf=buf)
            elif not on and _awake["h"] is not None:
                h, hdr = _awake["h"], _awake["hdr"]
                _awake.update(h=None, hdr=None, buf=None)
                w.waveOutReset(h)
                w.waveOutUnprepareHeader(h, ctypes.byref(hdr),
                                         ctypes.sizeof(hdr))
                w.waveOutClose(h)
        except Exception as e:
            logger.warning("keep_awake(%s) failed: %s", on, e)
