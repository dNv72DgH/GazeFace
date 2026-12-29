# Starting the overlay process with the UIAccess flag, and the pipe that
# carries its commands.
#
# Why: Windows stacks windows in layers. The topmost windows of a process
# with UIAccess lie in a layer above every ordinary topmost window, and
# nothing an ordinary process does can bring its window in front of them.
# The on-screen keyboard (hvk.exe) is such a process, so an overlay
# started as the ordinary GazeFace.exe was always behind it.
#
# UIAccess is not inherited: CreateProcess (subprocess.Popen) refuses to
# start GazeFace_UI.exe, only ShellExecuteEx does (see src/restart.py),
# and that hands the new process no stdin. So the commands go through a
# named pipe whose name is passed on the command line.
import ctypes
import logging
import os
import secrets
import subprocess
import sys
import threading
import time
from ctypes import wintypes

from src.gui.qt_overlay.overlay_common import PIPE_ARG, _clog

logger = logging.getLogger("QtGazeGrid")

PREFIX = "GazeFaceOverlay-"
# The overlay opens the pipe first thing, before its slow imports, so this
# is process start plus unpacking - well under a second normally, more
# under an antivirus scan.
CONNECT_S = 15.0
LAUNCH_S = 20.0                 # for ShellExecuteEx to return

_GENERIC_READ = 0x80000000
_OPEN_EXISTING = 3
# The server may learn who we are, never act in our name.
_SQOS_IDENTIFICATION = 0x00100000 | 0x00010000
_PIPE_ACCESS_OUTBOUND = 0x00000002
_FIRST_INSTANCE = 0x00080000
_PIPE_NOWAIT = 0x00000001
_PIPE_REJECT_REMOTE = 0x00000008
_INVALID = ctypes.c_void_p(-1).value
_ERROR_BUSY = 231
_ERROR_NO_DATA = 232
_ERROR_CONNECTED = 535
_ERROR_LISTENING = 536
_TERMINATE = 0x0001
_QUERY_LIMITED = 0x1000

server_pid = 0                  # overlay side: the main app's pid

_k = None


def _k32():
    """Private kernel32 handle with prototypes."""
    global _k
    if _k is None:
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        h, d, p = wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER
        k.CreateNamedPipeW.argtypes = [wintypes.LPCWSTR, d, d, d, d, d, d,
                                       ctypes.c_void_p]
        k.CreateNamedPipeW.restype = h
        k.CreateFileW.argtypes = [wintypes.LPCWSTR, d, d, ctypes.c_void_p,
                                  d, d, h]
        k.CreateFileW.restype = h
        k.ConnectNamedPipe.argtypes = [h, ctypes.c_void_p]
        k.DisconnectNamedPipe.argtypes = [h]
        k.SetNamedPipeHandleState.argtypes = [h, p(d), p(d), p(d)]
        k.GetNamedPipeClientProcessId.argtypes = [h, p(d)]
        k.GetNamedPipeServerProcessId.argtypes = [h, p(d)]
        k.WriteFile.argtypes = [h, ctypes.c_void_p, d, p(d),
                                ctypes.c_void_p]
        k.CloseHandle.argtypes = [h]
        k.WaitForSingleObject.argtypes = [h, d]
        k.WaitForSingleObject.restype = d
        k.GetExitCodeProcess.argtypes = [h, p(d)]
        k.OpenProcess.argtypes = [d, wintypes.BOOL, d]
        k.OpenProcess.restype = h
        k.TerminateProcess.argtypes = [h, d]
        k.QueryFullProcessImageNameW.argtypes = [h, d, wintypes.LPWSTR,
                                                 p(d)]
        k.LocalFree.argtypes = [ctypes.c_void_p]
        _k = k
    return _k


# --- main app side ---------------------------------------------------- #

class _PipeWriter:
    """The write end, with the two calls OverlayClient makes on stdin.
    write() blocks while the pipe is full, like a process's stdin."""

    def __init__(self, handle):
        self._h = handle

    def write(self, data):
        k = _k32()
        buf = ctypes.create_string_buffer(data, len(data))
        done, n = 0, wintypes.DWORD()
        while done < len(data):
            if not self._h or not k.WriteFile(
                    self._h, ctypes.addressof(buf) + done, len(data) - done,
                    ctypes.byref(n), None):
                raise BrokenPipeError("overlay pipe: WinError %d"
                                      % ctypes.get_last_error())
            done += n.value

    def flush(self):
        pass

    def close(self):
        h, self._h = self._h, None
        if h:
            _k32().CloseHandle(h)


class PipeProcess:
    """An overlay started through the shell, with the parts of
    subprocess.Popen that OverlayClient and its callers use."""

    def __init__(self, pid, handle, writer):
        self.pid = pid
        self._h = handle
        self.stdin = writer
        self.returncode = None

    def poll(self):
        if self.returncode is None and self._h:
            k = _k32()
            if k.WaitForSingleObject(self._h, 0) == 0:
                code = wintypes.DWORD()
                ok = k.GetExitCodeProcess(self._h, ctypes.byref(code))
                self.returncode = int(code.value) if ok else -1
        return self.returncode

    def wait(self, timeout=None):
        if self.returncode is None and self._h:
            ms = 0xFFFFFFFF if timeout is None else int(timeout * 1000)
            if _k32().WaitForSingleObject(self._h, ms) != 0:
                raise subprocess.TimeoutExpired("overlay", timeout)
        return self.poll()

    def kill(self):
        if self.poll() is not None:
            return
        k = _k32()
        if k.TerminateProcess(self._h, 1):
            return
        # The handle the shell gave us may lack the right to do that.
        h = k.OpenProcess(_TERMINATE, False, self.pid)
        if not h:
            raise OSError("OpenProcess: WinError %d"
                          % ctypes.get_last_error())
        try:
            k.TerminateProcess(h, 1)
        finally:
            k.CloseHandle(h)

    def close(self):
        try:
            self.stdin.close()
        except Exception:
            pass
        h, self._h = self._h, None
        if h:
            if self.returncode is None:
                self.returncode = -1        # unknown from here on
            _k32().CloseHandle(h)

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass


class _SecurityAttributes(ctypes.Structure):
    _fields_ = [("nLength", wintypes.DWORD),
                ("lpSecurityDescriptor", ctypes.c_void_p),
                ("bInheritHandle", wintypes.BOOL)]


def _create_pipe(name):
    """The pipe, open to this user (and the system) only: the launcher and
    clipboard titles go through it. Returns the handle or None."""
    k = _k32()
    sa, sd = None, ctypes.c_void_p()
    try:
        adv = ctypes.WinDLL("advapi32", use_last_error=True)
        conv = adv.ConvertStringSecurityDescriptorToSecurityDescriptorW
        conv.argtypes = [wintypes.LPCWSTR, wintypes.DWORD,
                         ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p]
        if conv("D:P(A;;GA;;;OW)(A;;GA;;;SY)(A;;GA;;;BA)", 1,
                ctypes.byref(sd), None):
            sa = _SecurityAttributes(ctypes.sizeof(_SecurityAttributes),
                                     sd, False)
    except Exception:
        sa = None
    try:
        h = k.CreateNamedPipeW(
            "\\\\.\\pipe\\" + name, _PIPE_ACCESS_OUTBOUND | _FIRST_INSTANCE,
            _PIPE_NOWAIT | _PIPE_REJECT_REMOTE, 1, 1 << 16, 0, 0,
            ctypes.byref(sa) if sa is not None else None)
        err = ctypes.get_last_error()
    finally:
        if sd.value:
            k.LocalFree(sd)
    if not h or h == _INVALID:
        logger.error("overlay pipe not created: WinError %d", err)
        return None
    return h


def _belongs(pid, root):
    """Is `pid` the process we started? (A venv's python.exe starts the
    real one as its child.)"""
    if pid == root:
        return True
    if getattr(sys, "frozen", False):
        return False
    try:
        import psutil
        return psutil.Process(pid).ppid() == root
    except Exception:
        return False


def _connect(h, started):
    """Wait until the process we started is at the other end."""
    k = _k32()
    deadline = time.monotonic() + CONNECT_S
    while True:
        ctypes.set_last_error(0)
        k.ConnectNamedPipe(h, None)
        err = ctypes.get_last_error()
        if err == _ERROR_CONNECTED:
            pid = wintypes.DWORD()
            k.GetNamedPipeClientProcessId(h, ctypes.byref(pid))
            if _belongs(pid.value, started.pid):
                mode = wintypes.DWORD(0)            # bytes, blocking
                return bool(k.SetNamedPipeHandleState(
                    h, ctypes.byref(mode), None, None))
            logger.warning("overlay pipe: pid %s is not our overlay",
                           pid.value)
            k.DisconnectNamedPipe(h)
        elif err == _ERROR_NO_DATA:                 # came and went
            k.DisconnectNamedPipe(h)
        elif err not in (0, _ERROR_LISTENING):
            logger.error("overlay pipe: WinError %d", err)
            return False
        if started.exited():
            logger.error("overlay exited before it took its commands")
            return False
        if time.monotonic() > deadline:
            logger.error("overlay did not take its commands in %.0f s",
                         CONNECT_S)
            return False
        time.sleep(0.02)


def _launch(exe, args, cwd):
    """Start `exe` through the shell; a restart._Launched or None.

    On a thread of its own: ShellExecuteEx needs COM, which leaves hidden
    windows behind on its thread, and ours never looks at its messages.
    It can also block for long, right after sign-in say. (Should it start
    the process after we gave up: that finds no pipe and leaves.)"""
    from src.restart import _shell_execute_launch
    box = []
    t = threading.Thread(
        target=lambda: box.append(_shell_execute_launch(exe, args, cwd)),
        name="OverlayLaunch", daemon=True)
    t.start()
    t.join(LAUNCH_S)
    if not box:
        logger.error("overlay start through the shell: no answer")
        return None
    return box[0]


class _STARTUPINFOW(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD), ("lpReserved", wintypes.LPWSTR),
                ("lpDesktop", wintypes.LPWSTR), ("lpTitle", wintypes.LPWSTR)
                ] + [(n, wintypes.DWORD) for n in (
                    "dwX", "dwY", "dwXSize", "dwYSize", "dwXCountChars",
                    "dwYCountChars", "dwFillAttribute", "dwFlags")] + [
                ("wShowWindow", wintypes.WORD),
                ("cbReserved2", wintypes.WORD),
                ("lpReserved2", ctypes.c_void_p),
                ("hStdInput", wintypes.HANDLE),
                ("hStdOutput", wintypes.HANDLE),
                ("hStdError", wintypes.HANDLE)]


class _PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [("hProcess", wintypes.HANDLE), ("hThread", wintypes.HANDLE),
                ("dwProcessId", wintypes.DWORD),
                ("dwThreadId", wintypes.DWORD)]


def _uiaccess_token():
    """A copy of our own token with the UIAccess flag set, for windows in
    front of those of the sign-in screen. Only the system account may set
    it; OSError otherwise."""
    k, adv = _k32(), ctypes.WinDLL("advapi32", use_last_error=True)
    h, p = wintypes.HANDLE, ctypes.POINTER
    adv.OpenProcessToken.argtypes = [h, wintypes.DWORD, p(h)]
    adv.DuplicateTokenEx.argtypes = [h, wintypes.DWORD, ctypes.c_void_p,
                                     ctypes.c_int, ctypes.c_int, p(h)]
    adv.SetTokenInformation.argtypes = [h, ctypes.c_int, ctypes.c_void_p,
                                        wintypes.DWORD]
    k.GetCurrentProcess.restype = h
    mine, new = h(), h()
    if not adv.OpenProcessToken(h(k.GetCurrentProcess()), 0x0002 | 0x0008,
                                ctypes.byref(mine)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        # MAXIMUM_ALLOWED, SecurityImpersonation, TokenPrimary
        if not adv.DuplicateTokenEx(mine, 0x02000000, None, 2, 1,
                                    ctypes.byref(new)):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        k.CloseHandle(mine)
    on = wintypes.DWORD(1)
    if not adv.SetTokenInformation(new, 26, ctypes.byref(on), 4):
        err = ctypes.get_last_error()
        k.CloseHandle(new)
        raise ctypes.WinError(err)
    return new


def launch_ourselves(exe, args, cwd):
    """Start `exe` on our own desktop without the shell, which has nobody
    to serve it on the sign-in screen: with the UIAccess flag if we may set
    it, else as an ordinary child."""
    from src.restart import _Launched
    line = subprocess.list2cmdline([exe] + list(args))
    k = _k32()
    try:
        token = _uiaccess_token()
        try:
            adv = ctypes.WinDLL("advapi32", use_last_error=True)
            f = adv.CreateProcessAsUserW
            f.argtypes = [wintypes.HANDLE, wintypes.LPCWSTR, wintypes.LPWSTR,
                          ctypes.c_void_p, ctypes.c_void_p, wintypes.BOOL,
                          wintypes.DWORD, ctypes.c_void_p, wintypes.LPCWSTR,
                          ctypes.POINTER(_STARTUPINFOW),
                          ctypes.POINTER(_PROCESS_INFORMATION)]
            si, pi = _STARTUPINFOW(), _PROCESS_INFORMATION()
            si.cb = ctypes.sizeof(si)
            buf = ctypes.create_unicode_buffer(line)
            if not f(token, exe, buf, None, None, False, 0x08000000, None,
                     cwd, ctypes.byref(si), ctypes.byref(pi)):
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            k.CloseHandle(token)
        k.CloseHandle(pi.hThread)
        logger.info("overlay started with the UIAccess flag")
        return _Launched(pi.dwProcessId, handle=pi.hProcess)
    except OSError as e:
        logger.info("overlay started without the UIAccess flag: %s", e)
    p = subprocess.Popen([exe] + list(args), cwd=cwd,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
    h = k.OpenProcess(0x00100000 | _QUERY_LIMITED | _TERMINATE, False, p.pid)
    if not h:
        p.kill()
        return None
    return _Launched(p.pid, handle=h)


def start(exe, args, cwd, launch=None):
    """Start `exe` (through the shell) and connect its command pipe.
    A PipeProcess, or None if any step fails (nothing is left running)."""
    name = "%s%d-%s" % (PREFIX, os.getpid(), secrets.token_hex(8))
    h = _create_pipe(name)
    if h is None:
        return None
    started = proc = None
    try:
        started = (launch or _launch)(exe, list(args) + [PIPE_ARG + name],
                                      cwd)
        if started is None:
            return None
        proc = PipeProcess(started.pid, started._handle, _PipeWriter(h))
        if _connect(h, started):
            done, proc, h = proc, None, None
            return done
        return None
    except Exception as e:
        logger.error("overlay start through the shell failed: %s", e)
        return None
    finally:
        if proc is not None:                # started, but not usable
            try:
                proc.kill()
            except Exception:
                pass
            proc.close()                    # closes the pipe as well
        elif h is not None:
            _k32().CloseHandle(h)


# --- overlay side ----------------------------------------------------- #

def image_path(pid):
    """The exe a process runs; "" if that cannot be had."""
    k = _k32()
    h = k.OpenProcess(_QUERY_LIMITED, False, pid)
    if not h:
        return ""
    try:
        n = wintypes.DWORD(32768)
        buf = ctypes.create_unicode_buffer(n.value)
        if not k.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)):
            return ""
        return buf.value
    finally:
        k.CloseHandle(h)


def _image_dir(pid):
    return os.path.normcase(os.path.dirname(image_path(pid)))


def open_command_pipe(name):
    """The main app's commands as a text stream, or None. Only a GazeFace
    from our own folder is listened to: this process may draw over
    everything, so it must not do that for just anyone."""
    global server_pid
    import msvcrt
    if not name.startswith(PREFIX):
        _clog("pipe: refused the name %r" % name[:80])
        return None
    k = _k32()
    deadline = time.monotonic() + 5.0
    while True:
        h = k.CreateFileW("\\\\.\\pipe\\" + name, _GENERIC_READ, 0, None,
                          _OPEN_EXISTING, _SQOS_IDENTIFICATION, None)
        if h and h != _INVALID:
            break
        err = ctypes.get_last_error()
        if err != _ERROR_BUSY or time.monotonic() > deadline:
            _clog("pipe: not opened, WinError %d" % err)
            return None
        time.sleep(0.02)
    pid = wintypes.DWORD()
    k.GetNamedPipeServerProcessId(h, ctypes.byref(pid))
    server_pid = pid.value
    if getattr(sys, "frozen", False):
        mine = os.path.normcase(os.path.dirname(
            os.path.abspath(sys.executable)))
        if _image_dir(pid.value) != mine:
            _clog("pipe: refused, pid %s is not our app" % pid.value)
            k.CloseHandle(h)
            return None
    fd = msvcrt.open_osfhandle(h, os.O_RDONLY)
    return os.fdopen(fd, "r", encoding="utf-8")
