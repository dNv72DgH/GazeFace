# Keeps this process responsive while other programs keep the PC busy.
#
# The face may be the only input there is. With every processor taken (a
# video conversion, say), a camera loop at normal priority got 45 % of its
# rounds and ran up to 0.11 s late; one class higher it missed none and
# was never more than 9 ms late, the same as two classes higher.
import ctypes
from ctypes import wintypes

ABOVE_NORMAL = 0x00008000       # ahead of ordinary programs, behind dwm
HIGH = 0x00000080


def keep_steady(cls=ABOVE_NORMAL):
    """Run ahead of ordinary programs, and at full speed in the background
    as well. (Programs started from here still get the normal priority.)
    Returns what became of it, for the log."""
    try:
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.GetCurrentProcess.restype = wintypes.HANDLE
        me = wintypes.HANDLE(k.GetCurrentProcess())
        k.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        done = k.SetPriorityClass(me, cls)
        err = ctypes.get_last_error()

        class Throttling(ctypes.Structure):
            _fields_ = [("Version", ctypes.c_ulong),
                        ("ControlMask", ctypes.c_ulong),
                        ("StateMask", ctypes.c_ulong)]
        # Execution speed and timer resolution: always the full ones.
        st = Throttling(1, 0x1 | 0x4, 0)
        k.SetProcessInformation.argtypes = [
            wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        if not k.SetProcessInformation(me, 4, ctypes.byref(st),
                                       ctypes.sizeof(st)):
            st.ControlMask = 0x1        # Windows 10 knows only the first
            k.SetProcessInformation(me, 4, ctypes.byref(st),
                                    ctypes.sizeof(st))
        if not done:
            return "not set: WinError %d" % err
        return "high" if cls == HIGH else "above normal"
    except Exception as e:
        return "not set: %s" % e
