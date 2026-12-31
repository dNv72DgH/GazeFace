# What the light gaze overlay draws (light_overlay.py puts it on screen).
#
# Everything here paints with the CPU into a QImage and knows nothing about
# windows, so it can be checked picture against picture. Each picture is
# painted once; how the pieces are put together, moved and faded is up to
# light_overlay.py. Sizes and colours are those of overlay.qml, the Qt Quick
# version it has to look like.
import itertools
import math
import os
import sys
from collections import OrderedDict

from PySide6.QtCore import QPointF, QRect, QRectF, Qt
from PySide6.QtGui import (
    QColor, QFont, QFontMetricsF, QImage, QPainter, QPainterPath, QPen,
    QRadialGradient, QTextLayout, QTextOption)

# Qt Quick's MultiEffect blurs over 32 * blur px. Measured against it, a
# plain Gaussian of this many px per px of that radius looks the same.
SIGMA_PER_PX = 0.32
BLUR_PX = 32
BACKDROP_SIGMA = 7.0            # px of the small snapshot of the screen

TEXT = "#F3F3F3"
FONT = "Segoe UI Variable Display"
# Where the characters come from that FONT does not have, for a language
# that needs one in particular (see qt_gaze_grid._font_arg).
CJK_FONT = next((a.split("=", 1)[1] for a in sys.argv
                 if a.startswith("--ui-font=")), "")
SEL_SCALE = 1.085               # selected grid tile
BODY, SEL_BODY = 0.72, 0.95     # opacity of a tile: at rest, selected
SEL_ARROW = 2.1                 # focused gaze-move arrow
DIM_ARROW = 0.55                # opacity of the others

DIRS = {"N": (0, -1), "NE": (1, -1), "E": (1, 0), "SE": (1, 1),
        "S": (0, 1), "SW": (-1, 1), "W": (-1, 0), "NW": (-1, -1)}

PM = QImage.Format_ARGB32_Premultiplied


def qround(v):
    """Math.round, as the QML expressions use it."""
    return int(math.floor(v + 0.5))


def rgba(color, alpha=1.0):
    c = QColor(color)
    c.setAlphaF(max(0.0, min(1.0, c.alphaF() * alpha)))
    return c


def painter(img):
    p = QPainter(img)
    p.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform
                     | QPainter.TextAntialiasing)
    return p


def blurred(mask, sigma):
    """An 8-bit mask blurred with a Gaussian of `sigma` px, as a picture
    that paints black with that opacity."""
    from PIL import Image, ImageFilter
    w, h = mask.width(), mask.height()
    a = mask.convertToFormat(QImage.Format_Alpha8)
    raw = Image.frombuffer("L", (w, h), bytes(a.constBits()), "raw", "L",
                           a.bytesPerLine(), 1)
    out = raw.filter(ImageFilter.GaussianBlur(sigma)).tobytes()
    return (QImage(out, w, h, w, QImage.Format_Alpha8).copy()
            .convertToFormat(PM))


def soft_shadow(paint, w, h, pad, sigma, opacity):
    """Shadow of what `paint(painter)` draws in a w x h box, all in px. The
    picture is shrunk (a blur has no detail to lose) and covers the box
    plus `pad` on every side; draw it scaled to that."""
    k = min(1.0, 3.0 / max(0.1, sigma))         # sigma of 3 px is plenty
    img = QImage(max(1, math.ceil((w + 2 * pad) * k)),
                 max(1, math.ceil((h + 2 * pad) * k)), PM)
    img.fill(Qt.transparent)
    p = painter(img)
    p.scale(img.width() / (w + 2.0 * pad), img.height() / (h + 2.0 * pad))
    p.translate(pad, pad)
    paint(p)
    p.end()
    out = blurred(img, sigma * k)
    p = QPainter(out)
    p.setCompositionMode(QPainter.CompositionMode_DestinationIn)
    p.fillRect(out.rect(), QColor(0, 0, 0, round(255 * opacity)))
    p.end()
    return out


# --- gaze-move arrows -------------------------------------------------- #

def arrow_path(size, dx, dy):
    """The arrow for one direction in a size x size box at 0,0."""
    pts = ((.50, .06), (.84, .48), (.645, .48), (.645, .94), (.355, .94),
           (.355, .48), (.16, .48))
    a = math.atan2(dx, -dy)
    ca, sa = math.cos(a), math.sin(a)
    path = QPainterPath()
    for i, (x, y) in enumerate(pts):
        x, y = x - .5, y - .5
        q = QPointF((x * ca - y * sa + .5) * size, (x * sa + y * ca + .5) * size)
        path.lineTo(q) if i else path.moveTo(q)
    path.closeSubpath()
    return path


class Arrow:
    """One of the eight arrows, or the ring in the middle ("")."""

    OFFSET = 10.0                       # shadow drop, logical px
    PAD = 22.0                          # as far as the shadow reaches

    def __init__(self, name, size, color, dpr):
        self.name = name
        self.size = float(size)         # logical px, at scale 1
        self.color = QColor(color)
        self.dpr = dpr
        self._shadow = None

    def _shape(self, p, color):
        s = self.size
        if self.name:
            p.setPen(Qt.NoPen)
            p.setBrush(color)
            p.drawPath(arrow_path(s, *DIRS[self.name]))
        else:
            b = max(4.0, s * 0.16)
            p.setPen(QPen(color, b))
            p.setBrush(Qt.NoBrush)
            p.drawEllipse(QRectF(b / 2, b / 2, s - b, s - b))

    def box(self, scale):
        """Side of the picture at that scale, px (always even, so that the
        middle stays on the same spot)."""
        return 2 * math.ceil((self.size / 2 + self.PAD + self.OFFSET)
                             * scale * self.dpr)

    def draw(self, p, side, scale):
        """Paint it into the middle of a side x side square."""
        if self._shadow is None:
            # In px at scale 1, like the blur of overlay.qml.
            d = self.dpr
            def shape(q):
                q.scale(d, d)
                self._shape(q, QColor(0, 0, 0))
            self._shadow = soft_shadow(
                shape, self.size * d, self.size * d, self.PAD * d,
                SIGMA_PER_PX * BLUR_PX * 0.7, 0x5A / 255.0)
        p.save()
        p.translate(side / 2.0, side / 2.0)
        k = scale * self.dpr
        p.scale(k, k)
        p.translate(-self.size / 2, -self.size / 2)
        full = self.size + 2 * self.PAD
        p.drawImage(QRectF(-self.PAD, -self.PAD + self.OFFSET, full, full),
                    self._shadow)
        self._shape(p, self.color)
        p.restore()


def draw_ring(p, side, color, dpr):
    """The ring that goes with the pointer during a gaze move."""
    d, b = 60.0 * dpr, 7.0 * dpr
    p.setPen(QPen(QColor(color), b))
    p.setBrush(Qt.NoBrush)
    o = (side - d) / 2.0
    p.drawEllipse(QRectF(o + b / 2, o + b / 2, d - b, d - b))


def ring_side(dpr):
    return 2 * math.ceil(31.0 * dpr)


# --- jump ripple ------------------------------------------------------- #

JUMP_REACH = 235.0                      # half the window, units


def _erf_band(r, lo, hi, sigma):
    s = sigma * math.sqrt(2.0)
    return 0.5 * (math.erf((hi - r) / s) - math.erf((lo - r) / s))


def _round_shadow(p, cx, cy, lo, hi, sigma, alpha):
    """Blurred shadow of a disc (lo < 0) or of a ring from lo to hi."""
    if alpha <= 0.002 or hi <= 0:
        return
    reach = hi + 3.0 * sigma
    g = QRadialGradient(cx, cy, reach)
    start = max(0.0, lo - 3.0 * sigma)
    n = 14
    if start > 0:
        g.setColorAt(0.0, QColor(0, 0, 0, 0))
    for i in range(n + 1):
        r = start + (reach - start) * i / n
        a = alpha * _erf_band(r, lo, hi, sigma)
        c = QColor(0, 0, 0)
        c.setAlphaF(max(0.0, min(1.0, a if i < n else 0.0)))
        g.setColorAt(min(1.0, r / reach), c)
    p.setPen(Qt.NoPen)
    p.setBrush(g)
    path = QPainterPath()
    path.addEllipse(QPointF(cx, cy), reach, reach)
    if start > 1:
        path.addEllipse(QPointF(cx, cy), start, start)
    p.drawPath(path)


def jump_ring(p, cx, cy, R, b, unit, color):
    """One of the two rings that run outwards, R px to its outer edge and
    b px thick, with its shadow."""
    _round_shadow(p, cx, cy + 4 * unit, R - b, R,
                  SIGMA_PER_PX * BLUR_PX * 0.8, 128 / 255.0)
    box = QRectF(cx - R + b / 2, cy - R + b / 2, 2 * R - b, 2 * R - b)
    p.setBrush(Qt.NoBrush)
    # No shadow under the ring itself, which is shown see-through.
    p.setCompositionMode(QPainter.CompositionMode_DestinationOut)
    p.setPen(QPen(QColor(0, 0, 0), b))
    p.drawEllipse(box)
    p.setCompositionMode(QPainter.CompositionMode_SourceOver)
    p.setPen(QPen(QColor(color), b))
    p.drawEllipse(box)


def jump_dot(p, cx, cy, k, unit, color):
    """The dot in the middle at k times its size."""
    R, b = 15.0 * unit * k, 3.0 * unit * k
    _round_shadow(p, cx, cy + 5 * unit * k, -1e6, R,
                  SIGMA_PER_PX * BLUR_PX * 0.9 * k, 128 / 255.0)
    p.setCompositionMode(QPainter.CompositionMode_DestinationOut)
    p.setPen(Qt.NoPen)
    p.setBrush(QColor(0, 0, 0))
    p.drawEllipse(QPointF(cx, cy), R, R)
    p.setCompositionMode(QPainter.CompositionMode_SourceOver)
    p.setBrush(QColor(color))
    p.drawEllipse(QPointF(cx, cy), R - b, R - b)
    p.setBrush(Qt.NoBrush)
    p.setPen(QPen(QColor("#FFFFFF"), b))
    p.drawEllipse(QPointF(cx, cy), R - b / 2, R - b / 2)


def jump_side(R, unit, k=1.0):
    """Side of the square that holds a ring or dot of radius R px and its
    shadow (always even: the middle stays on the same spot)."""
    return 2 * math.ceil(R + 5 * unit * k
                         + 3 * 0.9 * SIGMA_PER_PX * BLUR_PX * max(k, 1.0)
                         + 2)


# --- grid -------------------------------------------------------------- #

def _font(px, bold=True):
    f = QFont(FONT)
    if CJK_FONT:
        f.setFamilies([FONT, CJK_FONT])
    f.setPixelSize(max(1, int(px)))
    f.setBold(bold)
    f.setHintingPreference(QFont.PreferNoHinting)
    return f


def _chars(text, units):
    """How many characters of `text` make up that many UTF-16 units: Qt
    counts an emoji as two, Python as one."""
    n = 0
    for c in text:
        if units <= 0:
            break
        units -= 2 if ord(c) > 0xFFFF else 1
        n += 1
    return n


class Text:
    """Text laid out as QML's Text does it: centred lines, wrapped at
    words, the last allowed line cut off with an ellipsis."""

    def __init__(self, text, px, width, max_lines=0, spacing=1.0,
                 anywhere=False):
        """`anywhere`: a word too long for a line goes on in the next one;
        otherwise it is cut off."""
        self.font = _font(px)
        self.width = width
        self.wrap = (QTextOption.WrapAtWordBoundaryOrAnywhere if anywhere
                     else QTextOption.WordWrap)
        self.lines = []                 # (layout, its width, y)
        fm = QFontMetricsF(self.font)
        y = w = 0.0
        # (Half an emoji, as cut-off clipboard texts may end in: "?".)
        text = (text or "").encode("utf-16", "surrogatepass").decode(
            "utf-16", "replace")
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        n = 0
        for para in text.split("\n"):
            pos = 0
            while True:
                last = max_lines and n == max_lines - 1
                lay, line = self._line(para[pos:], width)
                end = pos + max(1, _chars(para[pos:], line.textLength()))
                if last and end < len(para):
                    end = len(para)
                    cut = True
                else:
                    cut = line.naturalTextWidth() > width + 0.5
                if cut:
                    lay, line = self._line(fm.elidedText(
                        para[pos:end], Qt.ElideRight, width), 1e6)
                tw = line.naturalTextWidth()
                self.lines.append((lay, tw, y + line.height()
                                   * (spacing - 1.0)))
                y += line.height() * spacing
                w = max(w, tw)
                n += 1
                pos = end
                if pos >= len(para) or last:
                    break
            if max_lines and n >= max_lines:
                break
        self.height = y
        self.natural_width = w

    def _line(self, text, width):
        lay = QTextLayout(text, self.font)
        o = QTextOption(Qt.AlignLeft | Qt.AlignAbsolute)
        o.setWrapMode(self.wrap if width < 1e5 else QTextOption.NoWrap)
        o.setUseDesignMetrics(True)
        lay.setTextOption(o)
        lay.beginLayout()
        line = lay.createLine()
        line.setLineWidth(max(1.0, width))
        line.setPosition(QPointF(0, 0))
        lay.endLayout()
        return lay, line

    def draw(self, p, x, y, color=TEXT):
        """Centred in self.width, its top at y."""
        p.setPen(QColor(color))
        for lay, tw, dy in self.lines:
            lay.draw(p, QPointF(x + (self.width - tw) / 2.0, y + dy))


class Icons:
    """Icon pictures scaled to the size they are shown at. Reading and
    scaling one takes a few ms and a grid has up to 30, so they are kept
    between uses (a changed file is read again)."""

    KEEP = 120
    FILES = 40

    def __init__(self):
        self._d = OrderedDict()
        self._files = OrderedDict()     # as read, for the second size

    def _read(self, key):
        img = self._files.get(key)
        if img is None:
            img = QImage(key[0])
            if img.isNull():
                return img
            if max(img.width(), img.height()) > 512:
                img = img.scaled(512, 512, Qt.KeepAspectRatio,
                                 Qt.SmoothTransformation)
            img = self._files[key] = img.convertToFormat(PM)
            while len(self._files) > self.FILES:
                self._files.popitem(last=False)
        return img

    def get(self, path, side_w, side_h):
        try:
            key = (path, os.path.getmtime(path), side_w, side_h)
        except OSError:
            return None
        img = self._d.get(key)
        if img is None:
            src = self._read(key[:2])
            if src.isNull() or side_w < 1 or side_h < 1:
                return None
            img = src.scaled(side_w, side_h, Qt.KeepAspectRatio,
                             Qt.SmoothTransformation).convertToFormat(PM)
            self._d[key] = img
            while len(self._d) > self.KEEP:
                self._d.popitem(last=False)
        else:
            self._d.move_to_end(key)
        return img


class Geometry:
    """Where the tiles go, as overlay.qml works it out. Logical px come in
    and whole device px go out."""

    def __init__(self, w_px, h_px, dpr, rows, cols):
        self.w_px, self.h_px, self.dpr = w_px, h_px, dpr
        self.rows, self.cols = max(1, rows), max(1, cols)
        W, H = w_px / dpr, h_px / dpr
        self.W, self.H = W, H
        self.gutter = qround(min(W, H) * 0.022)
        self.margin_x = qround(W * 0.06)
        self.margin_y = qround(H * 0.08)
        self.cell_w = ((W - self.margin_x * 2 - self.gutter
                        * (self.cols - 1)) / self.cols)
        self.cell_h = ((H - self.margin_y * 2 - self.gutter
                        * (self.rows - 1)) / self.rows)
        self.radius = qround(min(self.cell_w, self.cell_h) * 0.10)

    def cell(self, i):
        d = self.dpr
        x = self.margin_x + (i % self.cols) * (self.cell_w + self.gutter)
        y = self.margin_y + (i // self.cols) * (self.cell_h + self.gutter)
        return QRect(qround(x * d), qround(y * d),
                     qround(self.cell_w * d), qround(self.cell_h * d))


class Tile:
    """One cell: icon and title, at the two sizes it is shown in."""

    _count = itertools.count()

    def __init__(self, geo, data, icons):
        self.uid = next(self._count)
        self.geo, self.icons = geo, icons
        self.title = str(data.get("title") or "")
        self.icon = str(data.get("icon") or "")
        self.app = bool(data.get("app"))
        self._parts = {}
        self._boxes = {}

    def boxes(self, scale):
        """Where the pictures of parts() lie, as QRects. Still known after
        the pictures are gone."""
        if scale not in self._boxes:
            self.parts(scale)
        return self._boxes[scale]

    def forget(self, scale):
        """The pictures are no longer needed here."""
        self._parts.pop(scale, None)

    def parts(self, scale):
        """[(picture, x, y)] of the tile's contents, device px from the
        tile's corner, for a tile drawn at `scale`."""
        got = self._parts.get(scale)
        if got is not None:
            return got
        g, k = self.geo, self.geo.dpr * scale
        m = qround(g.cell_h * 0.10)
        gap = qround(g.cell_h * 0.04)
        lw, lh = g.cell_w - 2 * m, g.cell_h - 2 * m
        px = max(14, qround(lh * (0.11 if self.icon else 0.22)))
        text = Text(self.title, px, lw, max_lines=2)
        out = []
        ty = m + lh - text.height if self.icon else m + (lh - text.height) / 2
        if self.icon:
            ih = max(0.0, lh - gap - text.height)
            img = self.icons.get(self.icon, int(lw * k), int(ih * k))
            if img is not None:
                out.append((img, qround((m + lw / 2) * k - img.width() / 2),
                            qround((m + ih / 2) * k - img.height() / 2)))
        if self.title:
            w, h = math.ceil(lw * k) + 2, math.ceil(text.height * k) + 2
            # As wide as the longest line, not as the tile, and a little
            # more: letters may reach out of their own width.
            free = max(0, math.floor(((lw - text.natural_width) / 2
                                      - px * 0.3) * k))
            img = QImage(w - 2 * free, h, PM)
            img.fill(Qt.transparent)
            p = painter(img)
            y0 = ty * k
            p.translate(1 + (m * k - math.floor(m * k)) - free,
                        1 + (y0 - math.floor(y0)))
            p.scale(k, k)
            text.draw(p, 0, 0)
            p.end()
            out.append((img, math.floor(m * k) - 1 + free,
                        math.floor(y0) - 1))
        self._parts[scale] = out
        self._boxes[scale] = [QRect(x, y, img.width(), img.height())
                              for img, x, y in out]
        return out


def _strip(img, part, x, y, ky=1.0):
    """The part of `img` in the QRect `part`, to be shown at x, y and ky
    times as high: (picture, QRect of the part in it, x, y, ky). One px of
    what lies around comes along, for enlarging it smoothly."""
    g = part.adjusted(-1, -1, 1, 1).intersected(img.rect())
    return img.copy(g), part.translated(-g.topLeft()), x, y, ky


class TileStyle:
    """The look all tiles of a grid share: body and shadow, at rest and
    selected.

    Each comes in a few strips instead of as one picture: a shadow is empty
    in the middle, where the tile is, and the sides are the same all the
    way down, so that one short piece can be stretched."""

    def __init__(self, geo, cell_color, hl_color):
        self.geo = geo
        self.colors = QColor(cell_color), QColor(hl_color)
        r = geo.cell(0)
        self.w, self.h = r.width(), r.height()
        self.r = geo.radius * geo.dpr

    def _shadow(self, blur, drop, dark, body):
        """(picture, pad): the shadow with the tile's own shape cut out,
        so that it does not darken the see-through tile."""
        sigma = SIGMA_PER_PX * BLUR_PX * blur
        drop *= self.geo.dpr
        pad = math.ceil(3 * sigma + drop)
        w, h = self.w, self.h

        def shape(p):
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(0, 0, 0, round(255 * body)))
            p.drawRoundedRect(QRectF(0, 0, w, h), self.r, self.r)
        soft = soft_shadow(shape, w, h, pad, sigma, dark / 255.0)
        img = QImage(w + 2 * pad, h + 2 * pad, PM)
        img.fill(Qt.transparent)
        p = painter(img)
        p.drawImage(QRectF(0, drop, img.width(), img.height()), soft)
        p.setCompositionMode(QPainter.CompositionMode_DestinationOut)
        p.translate(pad, pad)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(0, 0, 0))
        p.drawRoundedRect(QRectF(0, 0, w, h), self.r, self.r)
        p.end()
        return img, pad

    def shadow(self, selected):
        """The strips of a shadow, places from the tile's corner."""
        img, pad = (self._shadow(0.95, 16, 0x73, SEL_BODY) if selected
                    else self._shadow(0.5, 8, 0x5A, BODY))
        W, H = img.width(), img.height()
        # The corners, with all that the blur and the drop make of them.
        c = 2 * pad + math.ceil(self.r) + 1
        if H - 2 * c < 4:
            c = H // 2
            return [_strip(img, QRect(0, 0, W, c), -pad, -pad),
                    _strip(img, QRect(0, c, W, H - c), -pad, c - pad)]
        side, m, ky = pad + 2, H // 2 - 2, (H - 2 * c) / 4.0
        return [_strip(img, QRect(0, 0, W, c), -pad, -pad),
                _strip(img, QRect(0, H - c, W, c), -pad, H - c - pad),
                _strip(img, QRect(0, m, side, 4), -pad, c - pad, ky),
                _strip(img, QRect(W - side, m, side, 4), W - side - pad,
                       c - pad, ky)]

    def body(self, app):
        """The strips of the body, not see-through yet, for a program's
        tile or an ordinary one."""
        e = 2                           # clear px around, for smooth edges
        W, H = self.w + 2 * e, self.h + 2 * e
        img = QImage(W, H, PM)
        img.fill(Qt.transparent)
        p = painter(img)
        p.setPen(Qt.NoPen)
        p.setBrush(self.colors[bool(app)])
        p.drawRoundedRect(QRectF(e, e, self.w, self.h), self.r, self.r)
        p.end()
        c = e + math.ceil(self.r) + 1
        return [_strip(img, QRect(0, 0, W, c), -e, -e),
                _strip(img, QRect(0, H // 2 - 2, W, 4), -e, c - e,
                       (H - 2 * c) / 4.0),
                _strip(img, QRect(0, H - c, W, c), -e, H - c - e)]


def frost(snap, tint):
    """The blurred, tinted picture behind the grid, as small as the
    snapshot of the screen it is made from."""
    from PIL import Image, ImageFilter
    s = snap.convertToFormat(QImage.Format_RGB32)
    im = Image.frombuffer("RGB", (s.width(), s.height()),
                          bytes(s.constBits()), "raw", "BGRX",
                          s.bytesPerLine(), 1)
    im = im.filter(ImageFilter.GaussianBlur(BACKDROP_SIGMA))
    raw = im.convert("RGBA").tobytes("raw", "BGRA")
    small = QImage(raw, s.width(), s.height(), s.width() * 4,
                   QImage.Format_RGB32).copy()
    p = QPainter(small)
    p.fillRect(small.rect(), QColor(tint))
    p.end()
    return small


def _framed(p, rect, radius, border, color, fill):
    """QML's Rectangle: the border lies inside the edge."""
    p.setPen(Qt.NoPen)
    outer, inner = QPainterPath(), QPainterPath()
    outer.addRoundedRect(rect, radius, radius)
    r = rect.adjusted(border, border, -border, -border)
    k = max(0.0, radius - border)
    inner.addRoundedRect(r, k, k)
    p.setBrush(fill)
    p.drawPath(inner)
    p.setBrush(color)
    p.drawPath(outer.subtracted(inner))


def draw_flash(p, geo, rect, border, color):
    """The glow of a cell in the notice colour, its edge `border` logical
    px thick. It is shown swelling and fading."""
    d = geo.dpr
    _framed(p, QRectF(rect), geo.radius * d, border * d, QColor(color),
            rgba(color, 0.45))


class Toast:
    """The short message in the top margin."""

    def __init__(self, geo, text, color):
        h = max(40, qround(geo.margin_y * 0.66))
        self.text = Text(text, qround(h * 0.46), 1e6)
        w = self.text.natural_width + h * 1.2
        self.text.width = w
        self.color, self.dpr = color, geo.dpr
        self.box = QRectF((geo.W - w) / 2, qround((geo.margin_y - h) / 2),
                          w, h)
        d = geo.dpr
        self.rect = QRectF(self.box.x() * d, self.box.y() * d, w * d,
                           h * d).toAlignedRect().adjusted(-1, -1, 1, 1)

    def draw(self, p):
        p.save()
        p.scale(self.dpr, self.dpr)
        b = self.box
        _framed(p, b, b.height() / 2, 3, QColor(self.color),
                QColor("#E6202124"))
        self.text.draw(p, b.x(), b.y() + (b.height() - self.text.height) / 2)
        p.restore()


class Card:
    """The message in the middle of a grid that cannot be used yet."""

    def __init__(self, geo, text, color):
        w = qround(geo.W * 0.6)
        self.text = Text(text, max(16, qround(geo.H * 0.03)),
                         w - qround(geo.H * 0.08), spacing=1.25,
                         anywhere=True)
        h = self.text.height + qround(geo.H * 0.08)
        self.box = QRectF((geo.W - w) / 2, (geo.H - h) / 2, w, h)
        self.radius = qround(geo.H * 0.025)
        self.color, self.dpr = color, geo.dpr
        d = geo.dpr
        self.rect = QRectF(self.box.x() * d, self.box.y() * d, w * d,
                           h * d).toAlignedRect().adjusted(-1, -1, 1, 1)

    def draw(self, p):
        p.save()
        p.scale(self.dpr, self.dpr)
        b = self.box
        _framed(p, b, self.radius, 3, QColor(self.color),
                QColor("#F0202124"))
        self.text.draw(p, b.x() + (b.width() - self.text.width) / 2,
                       b.y() + (b.height() - self.text.height) / 2)
        p.restore()
