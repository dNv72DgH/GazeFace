"""Head pose from face mesh points: MediaPipe's face geometry step, redone
in numpy.

MediaPipe works out the head's 4x4 transformation matrix (canonical face ->
camera space, cm) from the points as they lie in the picture it was given.
With the enlarged view (src/camera_zoom.py) that picture is only a part of
the camera's, so the same head reads as nearer, straight ahead and turned
differently. Here the matrix is computed from the points put back to their
place in the whole picture, so everything built on it (direction correction,
head position compensation, gaze calibration) goes on as before.

Same steps and the same camera model as mediapipe/modules/face_geometry
(vertical field of view 63 degrees, origin top left). The canonical face and
its weights are read from the model file the detector uses anyway.
"""
import logging
import struct
import zipfile

import numpy as np

logger = logging.getLogger("FaceGeometry")

METADATA = "geometry_pipeline_metadata_landmarks.binarypb"
N_POINTS = 468
FOV_DEG = 63.0
NEAR = 1.0


def _fields(buf):
    """(field number, wire type, value) of a protobuf message."""
    i, n = 0, len(buf)

    def varint(i):
        v = shift = 0
        while True:
            b = buf[i]
            i += 1
            v |= (b & 0x7F) << shift
            if not b & 0x80:
                return v, i
            shift += 7
    while i < n:
        tag, i = varint(i)
        kind = tag & 7
        if kind == 0:
            v, i = varint(i)
        elif kind == 5:
            v, i = buf[i:i + 4], i + 4
        elif kind == 1:
            v, i = buf[i:i + 8], i + 8
        elif kind == 2:
            size, i = varint(i)
            v, i = buf[i:i + size], i + size
        else:
            raise ValueError("wire type %d" % kind)
        yield tag >> 3, kind, v


def _floats(kind, v):
    return struct.unpack("<%df" % (len(v) // 4), v)


class Geometry:
    def __init__(self, task_file):
        with zipfile.ZipFile(task_file) as z:
            data = z.read(METADATA)
        verts, weights = [], np.zeros(N_POINTS)
        for no, _kind, v in _fields(data):
            if no == 1:                         # canonical_mesh
                for n2, k2, v2 in _fields(v):
                    if n2 == 3:                 # vertex_buffer: x y z u v
                        verts.extend(_floats(k2, v2))
            elif no == 2:                       # procrustes_landmark_basis
                idx, w = 0, 0.0
                for n2, k2, v2 in _fields(v):
                    if n2 == 1:
                        idx = v2
                    elif n2 == 2:
                        w = _floats(k2, v2)[0]
                weights[idx] = w
        mesh = np.array(verts, dtype=np.float64).reshape(-1, 5)[:, :3]
        if mesh.shape != (N_POINTS, 3) or not weights.any():
            raise ValueError("unexpected face model: %s" % (mesh.shape,))
        use = np.nonzero(weights)[0]
        self._use = use                         # only these carry weight
        self._w = weights[use]
        self._src = mesh[use]
        self._src_mean = self._w @ self._src / self._w.sum()
        self._src_c = self._src - self._src_mean
        self._src_n = float((self._w[:, None] * self._src_c
                             * self._src).sum())

    def _solve(self, dst):
        """Weighted Procrustes: scale, rotation, translation that take the
        canonical points onto dst."""
        U, _, Vt = np.linalg.svd((self._w[:, None] * dst).T @ self._src_c)
        if np.linalg.det(U) * np.linalg.det(Vt) < 0:
            U[:, 2] *= -1.0
        R = U @ Vt
        scale = float((self._w[:, None] * (self._src_c @ R.T)
                       * dst).sum()) / self._src_n
        t = self._w @ (dst - scale * self._src @ R.T) / self._w.sum()
        return scale, R, t

    def matrix(self, points, aspect):
        """4x4 matrix for `points` (N x 3, x / y as fractions of the whole
        picture from its top left, z in the scale of x), picture width /
        height `aspect`."""
        p = np.asarray(points, dtype=np.float64)
        high = 2.0 * NEAR * np.tan(np.radians(FOV_DEG) / 2.0)
        wide = high * aspect
        depth = float(p[:N_POINTS, 2].mean()) * wide
        q = p[self._use]
        x = q[:, 0] * wide - wide / 2.0
        y = (1.0 - q[:, 1]) * high - high / 2.0
        z = q[:, 2] * wide

        def metric(scale):
            d = (z - depth + NEAR) / scale
            return np.stack([x * d / NEAR, y * d / NEAR, -d], axis=1)
        s1 = self._solve(np.stack([x, y, -z], axis=1))[0]
        s2 = self._solve(metric(s1))[0]
        scale, R, t = self._solve(metric(s1 * s2))
        M = np.eye(4)
        M[:3, :3] = scale * R
        M[:3, 3] = t
        return M
