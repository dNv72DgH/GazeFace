"""A short text label that follows the pointer (e.g. the function a long
press of a click gesture would run now, src/longpress.py).

Same kind of window as the wheel rotation badge (src/gui/wheel_indicator.py,
whose Win32 helpers it uses): one layered popup, borderless, topmost,
click-through and never activated, moved every POLL_MS. Tk main thread only.
"""

import ctypes
import logging
import os

from src.gui import wheel_indicator as wi

logger = logging.getLogger("PointerLabel")

OFFSET = (22, 22)          # from the pointer's hot spot
POLL_MS = 30
RAISE_EVERY = 30
# Text size: profile setting FONT_KEY (long-press settings), px.
FONT_KEY = "pointer_label_font_px"
FONT_PX_DEFAULT = 20
FONT_PX_MIN = 10
FONT_PX_MAX = 60
# White box, black frame, black text, in the app's own font (2026-12-21
# "テキスト背景は白、黒枠、フォントは他と同じ物に").
BG = (255, 255, 255, 255)
BORDER = (0, 0, 0, 255)
FG = (0, 0, 0, 255)
APP_FONT = "IBMPlexSansJP-Medium.ttf"      # theme CTkFont family
FALLBACK_FONTS = ("YuGothM.ttc", "meiryo.ttc", "msgothic.ttc")

_root = None
_hwnd = None
_after = None
_polls = 0
_last_pos = None
_text = None
_size = (0, 0)
_fonts = {}


def font_px(cfg=None) -> int:
    try:
        if cfg is None:
            from src.config_manager import ConfigManager
            cfg = ConfigManager().config
        v = int((cfg or {}).get(FONT_KEY, FONT_PX_DEFAULT))
    except Exception:
        v = FONT_PX_DEFAULT
    return max(FONT_PX_MIN, min(FONT_PX_MAX, v))


def _get_font(px):
    f = _fonts.get(px)
    if f is None:
        from PIL import ImageFont
        from src import i18n, paths
        cands = [str(paths.install_dir() / "assets" / "fonts" / APP_FONT)]
        d = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts")
        if i18n.font_file():
            cands.insert(0, os.path.join(d, i18n.font_file()))
        cands += [os.path.join(d, n) for n in FALLBACK_FONTS]
        for c in cands:
            try:
                f = ImageFont.truetype(c, px)
                break
            except Exception:
                continue
        if f is None:
            f = ImageFont.load_default()
        _fonts[px] = f
    return f


def _render(text):
    """(w, h, premultiplied top-down BGRA bytes) for `text`."""
    from PIL import Image, ImageDraw
    px = font_px()
    font = _get_font(px)
    pad = (max(6, px * 3 // 5), max(4, px * 7 // 20))
    probe = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
    l, tp, r, b = probe.textbbox((0, 0), text, font=font)
    w = int(r - l) + pad[0] * 2
    h = int(b - tp) + pad[1] * 2
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    dr = ImageDraw.Draw(img)
    dr.rounded_rectangle((0, 0, w - 1, h - 1), radius=max(4, px * 2 // 5),
                         fill=BG, outline=BORDER, width=2)
    dr.text((pad[0] - l, pad[1] - tp), text, font=font, fill=FG)
    out = bytearray(w * h * 4)
    j = 0
    for rr, gg, bb, a in img.getdata():
        out[j] = bb * a // 255
        out[j + 1] = gg * a // 255
        out[j + 2] = rr * a // 255
        out[j + 3] = a
        j += 4
    return w, h, bytes(out)


def _paint(hwnd, x, y, w, h, data):
    u, g = wi._api()
    screen = u.GetDC(None)
    mem = g.CreateCompatibleDC(screen)
    bmi = wi._BITMAPINFOHEADER()
    bmi.biSize = ctypes.sizeof(wi._BITMAPINFOHEADER)
    bmi.biWidth = w
    bmi.biHeight = -h
    bmi.biPlanes = 1
    bmi.biBitCount = 32
    bits = ctypes.c_void_p()
    dib = g.CreateDIBSection(mem, ctypes.byref(bmi), 0, ctypes.byref(bits),
                             None, 0)
    ok = False
    try:
        if dib and bits.value:
            ctypes.memmove(bits.value, data, len(data))
            old = g.SelectObject(mem, dib)
            blend = wi._BLEND(wi.AC_SRC_OVER, 0, 255, wi.AC_SRC_ALPHA)
            ok = bool(u.UpdateLayeredWindow(
                hwnd, screen, ctypes.byref(wi._POINT(x, y)),
                ctypes.byref(wi._SIZE(w, h)), mem,
                ctypes.byref(wi._POINT(0, 0)), 0, ctypes.byref(blend),
                wi.ULW_ALPHA))
            g.SelectObject(mem, old)
    finally:
        if dib:
            g.DeleteObject(dib)
        g.DeleteDC(mem)
        u.ReleaseDC(None, screen)
    return ok


def _place(pos):
    u, _g = wi._api()
    w, h = _size
    x, y = pos[0] + OFFSET[0], pos[1] + OFFSET[1]
    try:
        mi = wi._MONITORINFO()
        mi.cbSize = ctypes.sizeof(wi._MONITORINFO)
        mon = u.MonitorFromPoint(wi._POINT(pos[0], pos[1]),
                                 wi.MONITOR_DEFAULTTONEAREST)
        if mon and u.GetMonitorInfoW(mon, ctypes.byref(mi)):
            r = mi.rcMonitor
            if x + w > r.right:
                x = pos[0] - OFFSET[0] - w
            if y + h > r.bottom:
                y = pos[1] - OFFSET[1] - h
            x = max(r.left, min(x, r.right - w))
            y = max(r.top, min(y, r.bottom - h))
    except Exception:
        pass
    return x, y


def _poll():
    global _after, _polls, _last_pos
    _after = None
    if _hwnd is None or _root is None:
        return
    try:
        pos = wi._cursor()
        if pos is not None:
            xy = _place(pos)
            if xy != _last_pos:
                u, _g = wi._api()
                u.SetWindowPos(_hwnd, None, xy[0], xy[1], 0, 0,
                               wi.SWP_NOSIZE | wi.SWP_NOZORDER
                               | wi.SWP_NOACTIVATE)
                _last_pos = xy
        _polls += 1
        if _polls % RAISE_EVERY == 0:
            try:
                from src.gui.qt_overlay.win_effects import force_top
                force_top(_hwnd)
            except Exception:
                pass
    except Exception as e:
        logger.debug("pointer label poll failed: %s", e)
    try:
        _after = _root.after(POLL_MS, _poll)
    except Exception:
        _after = None


def show(root, text):
    """Show `text` beside the pointer, or change the text shown (tk
    thread)."""
    global _root, _hwnd, _polls, _last_pos, _text, _size
    try:
        from src import lite_mode
        if lite_mode.ACTIVE:
            return
    except Exception:
        pass
    if _hwnd is not None and text == _text:
        return
    try:
        w, h, data = _render(text)
        _size = (w, h)
        pos = wi._cursor() or (0, 0)
        x, y = _place(pos)
        if _hwnd is None:
            if not wi._register_class():
                return
            u, _g = wi._api()
            hwnd = u.CreateWindowExW(
                wi.WS_EX_LAYERED | wi.WS_EX_TRANSPARENT | wi.WS_EX_TOOLWINDOW
                | wi.WS_EX_NOACTIVATE | wi.WS_EX_TOPMOST,
                wi.CLASS_NAME, "", wi.WS_POPUP, x, y, w, h,
                None, None, wi._hinst, None)
            if not hwnd:
                logger.warning("pointer label window creation failed (%d)",
                               ctypes.get_last_error())
                return
            if not _paint(hwnd, x, y, w, h, data):
                u.DestroyWindow(hwnd)
                return
            u.ShowWindow(hwnd, wi.SW_SHOWNOACTIVATE)
            _root, _hwnd = root, hwnd
            _polls = 0
            _last_pos = (x, y)
            _text = text
            _poll()
        else:
            _paint(_hwnd, x, y, w, h, data)
            _last_pos = (x, y)
            _text = text
    except Exception as e:
        logger.error("pointer label show failed: %s", e)
        hide()


def hide():
    """Remove the label (tk thread)."""
    global _root, _hwnd, _after, _text
    h, root = _hwnd, _root
    _hwnd = _root = None
    _text = None
    try:
        if _after is not None and root is not None:
            root.after_cancel(_after)
    except Exception:
        pass
    _after = None
    if h:
        try:
            wi._api()[0].DestroyWindow(h)
        except Exception:
            pass
