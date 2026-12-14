"""Names of the DirectShow video capture devices, in DirectShow order.

cv2.VideoCapture(cv2.CAP_DSHOW + i) opens the i-th device of the
DirectShow video input category, so entry i here names camera id i.

Used to keep learned corrections per camera (2026-12-03 "補正値をカメラ
ごとに保存"): the id alone changes when cameras are plugged in another
order, the device path does not.
"""
import ctypes
import logging
import re
import threading
from ctypes import HRESULT, POINTER, c_ulong, c_void_p

logger = logging.getLogger("CameraNames")

_lock = threading.Lock()
_cache = None

try:
    import comtypes
    from comtypes import COMMETHOD, GUID, IUnknown
    from comtypes.automation import VARIANT
    from comtypes.persist import IPropertyBag

    CLSID_SystemDeviceEnum = GUID("{62BE5D10-60EB-11d0-BD3B-00A0C911CE86}")
    CLSID_VideoInputDeviceCategory = GUID(
        "{860BB310-5D01-11d0-BD3B-00A0C911CE86}")

    class IMoniker(IUnknown):
        _iid_ = GUID("{0000000f-0000-0000-C000-000000000046}")

    # Only the vtable up to BindToStorage (IPersist, IPersistStream first).
    IMoniker._methods_ = [
        COMMETHOD([], HRESULT, "GetClassID",
                  (["out"], POINTER(GUID), "pClassID")),
        COMMETHOD([], HRESULT, "IsDirty"),
        COMMETHOD([], HRESULT, "Load", (["in"], c_void_p, "pStm")),
        COMMETHOD([], HRESULT, "Save", (["in"], c_void_p, "pStm"),
                  (["in"], ctypes.c_int, "fClearDirty")),
        COMMETHOD([], HRESULT, "GetSizeMax",
                  (["out"], POINTER(ctypes.c_ulonglong), "pcbSize")),
        COMMETHOD([], HRESULT, "BindToObject",
                  (["in"], c_void_p, "pbc"), (["in"], c_void_p, "pmkToLeft"),
                  (["in"], POINTER(GUID), "riidResult"),
                  (["out"], POINTER(c_void_p), "ppvResult")),
        COMMETHOD([], HRESULT, "BindToStorage",
                  (["in"], c_void_p, "pbc"), (["in"], c_void_p, "pmkToLeft"),
                  (["in"], POINTER(GUID), "riid"),
                  (["out"], POINTER(POINTER(IUnknown)), "ppvObj")),
    ]

    class IEnumMoniker(IUnknown):
        _iid_ = GUID("{00000102-0000-0000-C000-000000000046}")

    IEnumMoniker._methods_ = [
        COMMETHOD([], HRESULT, "Next", (["in"], c_ulong, "celt"),
                  (["out"], POINTER(POINTER(IMoniker)), "rgelt"),
                  (["out"], POINTER(c_ulong), "pceltFetched")),
        COMMETHOD([], HRESULT, "Skip", (["in"], c_ulong, "celt")),
        COMMETHOD([], HRESULT, "Reset"),
        COMMETHOD([], HRESULT, "Clone",
                  (["out"], POINTER(POINTER(IUnknown)), "ppenum")),
    ]

    class ICreateDevEnum(IUnknown):
        _iid_ = GUID("{29840822-5B84-11D0-BD3B-00A0C911CE86}")
        _methods_ = [
            COMMETHOD([], HRESULT, "CreateClassEnumerator",
                      (["in"], POINTER(GUID), "clsidDeviceClass"),
                      (["out"], POINTER(POINTER(IEnumMoniker)),
                       "ppEnumMoniker"),
                      (["in"], c_ulong, "dwFlags")),
        ]
    _OK = True
except Exception as e:      # pragma: no cover - comtypes missing
    logger.info("camera names unavailable: %s", e)
    _OK = False


def _read(bag, prop):
    try:
        v = bag.Read(prop, VARIANT(), None)
        return v if isinstance(v, str) else None
    except Exception:
        return None


def _enumerate():
    out = []
    try:
        comtypes.CoInitialize()
    except Exception:
        pass
    dev_enum = comtypes.CoCreateInstance(CLSID_SystemDeviceEnum,
                                         interface=ICreateDevEnum)
    em = dev_enum.CreateClassEnumerator(CLSID_VideoInputDeviceCategory, 0)
    if not em:
        return out                # S_FALSE: no device of this category
    while True:
        try:
            mon, fetched = em.Next(1)
        except Exception:
            break
        if not fetched or not mon:
            break
        name = path = None
        try:
            unk = mon.BindToStorage(None, None, IPropertyBag._iid_)
            bag = unk.QueryInterface(IPropertyBag)
            name = _read(bag, "FriendlyName")
            path = _read(bag, "DevicePath")
        except Exception as e:
            logger.debug("camera property bag: %s", e)
        out.append((name or "", path or ""))
    return out


def devices(refresh=False):
    """[(friendly name, device path), ...] in DirectShow order ([] if
    unknown)."""
    global _cache
    if not _OK:
        return []
    with _lock:
        if _cache is None or refresh:
            try:
                _cache = _enumerate()
                logger.info("cameras: %s", [n for n, _p in _cache])
            except Exception as e:
                logger.info("camera names not read: %s", e)
                _cache = []
        return list(_cache)


def key_from(name, path):
    """A stable key for a device: its USB vendor / product (/ interface)
    when the path has one, else the whole path, else the friendly name.

    In a path like usb#vid_046d&pid_085c&mi_00#7&2b8a...&0&0000#{guid}, the
    instance part after the second # changes with the USB port, so it is
    left out; two identical cameras then share one entry, the rarer case."""
    if path:
        m = re.search(r"vid_[0-9a-f]{4}&pid_[0-9a-f]{4}(&mi_[0-9a-f]{2})?",
                      path.lower())
        return "usb:" + m.group(0) if m else "path:" + path.lower()
    return "name:" + name if name else ""


def camera_key(cam_id, refresh=False):
    """The key for camera id `cam_id`; "cam<id>" when it cannot be read."""
    try:
        i = int(cam_id)
    except Exception:
        return "cam?"
    devs = devices(refresh)
    if 0 <= i < len(devs):
        k = key_from(*devs[i])
        if k:
            return k
    return "cam%d" % i


def camera_name(cam_id):
    """The friendly name of camera id `cam_id`, or ""."""
    try:
        i = int(cam_id)
    except Exception:
        return ""
    devs = devices()
    return devs[i][0] if 0 <= i < len(devs) else ""


# The camera in use (set by camera_manager.ThreadCameras.curr_id).
_current_id = None
_current_key = None


def set_current(cam_id):
    """Note the camera id now in use; reads the device list again when it
    changes, so a camera plugged in since start is named."""
    global _current_id, _current_key
    if cam_id == _current_id and _current_key is not None:
        return
    _current_id = cam_id
    _current_key = None if cam_id is None else camera_key(cam_id,
                                                          refresh=True)
    logger.info("camera in use: %s (%s)", _current_key,
                camera_name(cam_id) if cam_id is not None else "-")


def current_key():
    """The key of the camera in use, or None before one is open."""
    return _current_key


def current_name():
    """The friendly name of the camera in use, or ""."""
    return "" if _current_id is None else camera_name(_current_id)
