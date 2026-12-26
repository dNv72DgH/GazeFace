"""Leave out camera pictures that arrived damaged.

Seen as a flicker of the picture with the enlarged view on. For it the
camera sends its larger picture (1440x1080) as JPEG, and now and then some
bytes get lost on the way: a few times a minute, at times far more often (11
pictures within the 9 seconds filmed). From the row where they are missing
down to the bottom the picture is then shifted sideways, of another colour
or brightness, or empty. The face was looked for in those pictures too.

Such a picture shows, against the last good one,
  * an edge that was not there before, straight across the picture between
    two rows of JPEG blocks (8 pixels high; it goes on a row or two lower
    where the loss came in the middle of a row), and
  * other things below that edge, but the same as before above it;
  * or other things everywhere, when the first bytes are missing.
It is looked for in the means of 8 x 8 pixels: noise is gone in them.

A change that is there to stay (a light switched on, the camera moved) looks
the same in the next picture and is taken then, and never more than ROW
pictures in a row are left out. A good one left out by mistake costs
nothing: the last one is used for 35 ms longer."""
import logging
from collections import deque

import cv2
import numpy as np

logger = logging.getLogger("PictureCheck")

BLOCK = 8           # pixels
CHANGE = 12         # grey levels: more is a change
NOISE = 3.0         # ... or this x the usual difference between pictures
EDGE = 0.35         # share of the width with a new edge
BELOW = 0.33        # share changed below the edge, more than above it
ALL = 0.6           # share changed everywhere
STAYS = 0.3         # share of the change that is not there again
ROW = 5


def _diff(a, b):
    """Largest difference of the three colours."""
    d = np.maximum(a, b) - np.minimum(a, b)     # (uint8: no overflow)
    return np.maximum(np.maximum(d[..., 0], d[..., 1]), d[..., 2])


class PictureCheck:
    def __init__(self):
        self._good = None       # (blocks, edges) of the last good picture
        self._odd = None        # (blocks, row) of the one just left out
        self._row = 0           # left out in a row
        self._usual = deque(maxlen=15)      # differences between pictures
        self._change = float(CHANGE)
        self._failed = False

    def damaged(self, frame) -> bool:
        """Is this picture (H x W x 3, as it came from the camera) to be
        left out? Never raises."""
        try:
            h, w = frame.shape[0] // BLOCK, frame.shape[1] // BLOCK
            return self._check(cv2.resize(
                frame[:h * BLOCK, :w * BLOCK], (w, h),
                interpolation=cv2.INTER_AREA))
        except Exception as e:
            if not self._failed:
                self._failed = True
                logger.error("camera pictures not checked: %s", e,
                             exc_info=e)
            return False

    def _check(self, blocks):
        edges = _diff(blocks[1:], blocks[:-1]).astype(np.int16)
        if self._good is not None and self._good[0].shape == blocks.shape:
            diff = _diff(blocks, self._good[0])
            at = self._odd_at(blocks, edges, diff)
            if at is not None and self._row < ROW:
                self._row += 1
                self._odd = (blocks, at)
                return True
            if at is not None:
                self._usual.clear()     # not damaged, they are like that now
            self._usual.append(float(np.median(diff)))
            self._change = max(CHANGE, NOISE * float(np.median(self._usual)))
        self._row = 0
        self._odd = None
        self._good = (blocks, edges)
        return False

    def _odd_at(self, blocks, edges, diff):
        """Row of blocks from which on it is damaged (-1: everywhere), or
        None."""
        was, was_edges = self._good
        changed = diff > self._change
        rows = changed.mean(axis=1)
        new = (edges > was_edges + self._change).mean(axis=1)
        n = len(new)
        # An edge from the middle of a row on goes on 8 or 16 pixels lower.
        new = new + np.maximum(np.append(new[1:], 0.0),
                               np.append(new[2:], (0.0, 0.0)))
        total = np.cumsum(rows)
        above = total[:-1] / np.arange(1, n + 1)
        below = (total[-1] - total[:-1]) / np.arange(n, 0, -1)
        found = np.nonzero((new > EDGE) & (below - above > BELOW))[0]
        if len(found):
            at = int(found[0])
        elif rows.mean() > ALL and (np.abs(
                blocks - was * (blocks.mean() / max(1.0, was.mean()))
                ).max(axis=2) > self._change).mean() > ALL:
            at = -1             # (more than just lighter or darker)
        else:
            return None
        if self._odd is not None and abs(at - self._odd[1]) <= 1:
            # The same change at the same place once more: it stays.
            again = _diff(blocks, self._odd[0]) <= self._change
            if (changed & ~again).sum() < STAYS * changed.sum():
                return None
        return at
