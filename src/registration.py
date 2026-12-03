"""
Camera registration: line up each new frame with a saved reference frame,
so the ROI calibrated on the reference stays on the stake when the camera
pans, tilts, rotates slightly or zooms.

How it works
------------
1. SIFT features are found in the *anchor* region of the reference image
   (a part of the scene that never changes, e.g. the sign above the snow
   line) and in the whole new frame. Both images are contrast-equalized
   (CLAHE) first, so sun vs overcast matters less.
2. Matches that pass Lowe's ratio test are fed to RANSAC, which fits a
   similarity transform (shift + zoom + rotation) from frame to reference.
3. The fit is accepted only if enough matches agree (``min inliers``), the
   zoom and rotation are within limits, and the whole ROI is inside the
   frame. Tiny changes (the ROI moves less than ``DEADBAND_PX``) keep the
   previous transform, so the readings don't jitter.
4. The frame is warped into reference coordinates, and the normal reading
   (``roi``, ``rotation``, ``max depth``) runs on it unchanged.

The last accepted transform is saved in ``registration.json`` next to the
camera's image. If a frame can't be aligned (night, fog, snow on the lens),
that transform is reused for up to ``max fallback age`` hours; after that
:class:`RegistrationError` is raised and the caller skips the reading.

Config (``registration`` block of a camera in ``cameras.json``)::

    "registration": {
        "reference image": "references/Loveland Ski Area.jpg",
        "anchor": {"xmin": 270, "ymin": 40, "xmax": 650, "ymax": 470},
        "min inliers": 25,
        "max scale change": 0.5,
        "max rotation": 10,
        "max fallback age": 24
    }

Only ``reference image`` and ``anchor`` are required. The ROI and the anchor
are pixel coordinates in the reference image (the ROI after ``rotation``,
as everywhere else).
"""
import datetime
import hashlib
import json
import logging
import math
import os
from dataclasses import dataclass

import cv2
import numpy as np

from common import atomic_write_text, src_path

DEFAULTS = {
    "min inliers": 25,        # matches that must agree on the transform
    "max scale change": 0.5,  # accept zoom in [1 - x, 1 + x]
    "max rotation": 10.0,     # degrees
    "max fallback age": 24.0,  # hours to keep using the last good transform
}
# If the new transform moves the ROI corners less than this (pixels), keep
# the previous one: sub-pixel estimate noise would otherwise jitter readings.
DEADBAND_PX = 1.5
# A ROI move larger than this between accepted transforms is logged as a
# WARNING ("camera moved").
MOVE_WARN_PX = 20.0
LOWE_RATIO = 0.75
RANSAC_REPROJ_PX = 3.0
SIFT_FEATURES = 4000
STATE_FILE = "registration.json"
TS_FORMAT = "%Y-%m-%d %H:%M:%S"


class RegistrationError(Exception):
    """The frame can't be aligned and there is no recent alignment to reuse."""


@dataclass
class Alignment:
    """
    A frame-to-reference transform and how it was obtained.

    ``matrix`` (2x3) maps frame pixels to reference pixels. ``source`` is
    ``"new"`` (just estimated), ``"kept"`` (estimate within the deadband of
    the previous one, so the previous one is kept) or ``"fallback"`` (this
    frame failed; the last good transform is reused). ``inliers`` is the
    number of agreeing matches in this frame (0 for a fallback).
    ``ref_size`` is the reference image's (width, height).
    """
    matrix: np.ndarray
    source: str
    inliers: int
    estimated_at: datetime.datetime
    ref_size: tuple

    @property
    def zoom(self):
        """Frame scale relative to the reference (>1: camera zoomed in)."""
        return 1.0 / math.hypot(self.matrix[0, 0], self.matrix[1, 0])

    @property
    def rotation(self):
        """Camera roll relative to the reference, degrees."""
        return -math.degrees(math.atan2(self.matrix[1, 0], self.matrix[0, 0]))

    def to_frame(self, points):
        """Map (N, 2) reference pixel coordinates into the frame."""
        inv = cv2.invertAffineTransform(self.matrix)
        return _apply(inv, points)

    def describe(self, roi, rotation=0):
        """One-line summary: where the ROI center is now, zoom, rotation."""
        center = roi_corners(roi, rotation, self.ref_size).mean(axis=0)
        moved = self.to_frame(center[None])[0] - center
        return (f"stake offset {moved[0]:+.1f},{moved[1]:+.1f} px, "
                f"zoom {self.zoom:.3f}, rotation {self.rotation:+.2f} deg, "
                f"{self.inliers} inliers, {self.source}")


def _apply(m, points):
    """Apply a 2x3 affine matrix to (N, 2) points."""
    points = np.asarray(points, dtype=np.float64).reshape(-1, 2)
    return points @ m[:, :2].T + m[:, 2]


def roi_corners(roi, rotation=0, ref_size=None):
    """
    ROI corners (4, 2) in *unrotated* reference coordinates.

    The ROI is defined after ``arrange_img`` rotates the image by
    ``rotation`` degrees around its center, so the corners are rotated back.
    ``ref_size`` is the reference (width, height); needed if ``rotation``.
    """
    pts = np.array([[roi["xmin"], roi["ymin"]], [roi["xmax"], roi["ymin"]],
                    [roi["xmax"], roi["ymax"]], [roi["xmin"], roi["ymax"]]],
                   dtype=np.float64)
    if not rotation:
        return pts
    w, h = ref_size
    rot = cv2.getRotationMatrix2D((w / 2, h / 2), rotation, 1)
    return _apply(cv2.invertAffineTransform(rot), pts)


def rotated_to_frame(points, alignment, rotation):
    """
    Map points in ROI coordinates (the reference after ``rotation``) into
    the frame that ``alignment`` was estimated for.
    """
    pts = np.asarray(points, dtype=np.float64).reshape(-1, 2)
    if rotation:
        w, h = alignment.ref_size
        rot = cv2.getRotationMatrix2D((w / 2, h / 2), rotation, 1)
        pts = _apply(cv2.invertAffineTransform(rot), pts)
    return alignment.to_frame(pts) if alignment is not None else pts


def _gray(img):
    gray = img if img.ndim == 2 else cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    return cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(gray)


def load_reference(cfg):
    """Read the reference image named in a ``registration`` config block."""
    path = src_path(cfg["reference image"])
    ref = cv2.imread(path)
    if ref is None:
        raise ValueError(f"cannot read reference image {path!r}")
    return ref


def estimate(reference, frame, cfg, roi, rotation=0):
    """
    Estimate the frame-to-reference transform without touching any state.

    Returns
    -------
    (numpy.ndarray or None, int, str)
        The 2x3 matrix (None if the fit failed a check), the number of
        inliers, and a reason ("" if accepted).
    """
    limits = {**DEFAULTS, **cfg}
    a = cfg["anchor"]
    mask = np.zeros(reference.shape[:2], np.uint8)
    mask[a["ymin"]:a["ymax"], a["xmin"]:a["xmax"]] = 255

    sift = cv2.SIFT_create(nfeatures=SIFT_FEATURES)
    kp_r, des_r = sift.detectAndCompute(_gray(reference), mask)
    kp_f, des_f = sift.detectAndCompute(_gray(frame), None)
    if des_r is None or des_f is None or len(kp_r) < 2 or len(kp_f) < 2:
        return None, 0, "no features found (dark or blank frame?)"

    pairs = cv2.BFMatcher(cv2.NORM_L2).knnMatch(des_f, des_r, k=2)
    good = [p[0] for p in pairs
            if len(p) == 2 and p[0].distance < LOWE_RATIO * p[1].distance]
    if len(good) < 3:
        return None, 0, f"only {len(good)} feature matches"
    src = np.float32([kp_f[m.queryIdx].pt for m in good])
    dst = np.float32([kp_r[m.trainIdx].pt for m in good])
    matrix, inl = cv2.estimateAffinePartial2D(
        src, dst, method=cv2.RANSAC, ransacReprojThreshold=RANSAC_REPROJ_PX,
        maxIters=5000, confidence=0.999)
    n = int(inl.sum()) if inl is not None else 0
    if matrix is None or n < limits["min inliers"]:
        return None, n, (f"{n} inliers (need {limits['min inliers']})")

    ref_size = (reference.shape[1], reference.shape[0])
    al = Alignment(matrix, "new", n, datetime.datetime.now(), ref_size)
    if abs(al.zoom - 1) > limits["max scale change"]:
        return None, n, f"zoom {al.zoom:.2f} is outside the limit"
    if abs(al.rotation) > limits["max rotation"]:
        return None, n, f"rotation {al.rotation:+.1f} deg is outside the limit"
    reason = _roi_outside(al, roi, rotation, frame)
    if reason:
        return None, n, reason
    return matrix, n, ""


def _roi_outside(alignment, roi, rotation, frame):
    """A reason string if the ROI doesn't fit inside the frame, else ""."""
    corners = alignment.to_frame(
        roi_corners(roi, rotation, alignment.ref_size))
    h, w = frame.shape[:2]
    if (corners.min(axis=0) < 0).any() or (corners[:, 0] > w).any() \
            or (corners[:, 1] > h).any():
        return "the ROI is partly outside the frame (camera moved too far)"
    return ""


def _state_path(params):
    return os.path.join(os.path.dirname(src_path(params["image path"])),
                        STATE_FILE)


def _file_digest(path):
    with open(path, "rb") as f:
        return hashlib.sha1(f.read()).hexdigest()


def _load_state(path, ref_digest, ref_size):
    """Last accepted Alignment, or None (missing, corrupt, other reference)."""
    try:
        with open(path) as f:
            state = json.load(f)
        if state.get("reference sha1") != ref_digest:
            return None
        return Alignment(np.array(state["matrix"], dtype=np.float64), "kept",
                         int(state.get("inliers", 0)),
                         datetime.datetime.strptime(state["time"], TS_FORMAT),
                         ref_size)
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _save_state(path, alignment, ref_digest):
    atomic_write_text(path, json.dumps({
        "matrix": alignment.matrix.tolist(),
        "inliers": alignment.inliers,
        "time": alignment.estimated_at.strftime(TS_FORMAT),
        "reference sha1": ref_digest,
    }, indent=4))


def reset_state(params):
    """Forget the saved transform (call after replacing the reference)."""
    try:
        os.remove(_state_path(params))
    except FileNotFoundError:
        pass


def align_frame(cam, frame, params, now=None):
    """
    Warp ``frame`` into the camera's reference coordinates.

    Parameters
    ----------
    cam : str
        Camera name, used in log messages.
    frame : numpy.ndarray
        The new BGR frame.
    params : dict
        The camera's ``cameras.json`` entry; uses ``registration``, ``roi``,
        ``rotation`` and ``image path`` (to locate ``registration.json``).
    now : datetime.datetime, optional
        Current time (for tests).

    Returns
    -------
    (numpy.ndarray, Alignment)
        The warped frame (reference size) and the transform used.

    Raises
    ------
    RegistrationError
        If this frame can't be aligned and the last good transform is
        missing or older than ``max fallback age`` hours.
    """
    now = now or datetime.datetime.now()
    cfg = params["registration"]
    limits = {**DEFAULTS, **cfg}
    roi, rotation = params["roi"], params.get("rotation", 0)
    reference = load_reference(cfg)
    h_ref, w_ref = reference.shape[:2]
    ref_size = (w_ref, h_ref)
    ref_digest = _file_digest(src_path(cfg["reference image"]))
    state_path = _state_path(params)
    previous = _load_state(state_path, ref_digest, ref_size)

    matrix, inliers, reason = estimate(reference, frame, cfg, roi, rotation)
    if matrix is not None:
        alignment = Alignment(matrix, "new", inliers, now, ref_size)
        if previous is not None:
            corners = roi_corners(roi, rotation, ref_size)
            shift = np.abs(alignment.to_frame(corners)
                           - previous.to_frame(corners)).max()
            if shift < DEADBAND_PX:
                alignment = Alignment(previous.matrix, "kept", inliers, now,
                                      ref_size)
            elif shift > MOVE_WARN_PX:
                logging.warning(f"{cam}: camera moved; the ROI shifted "
                                f"{shift:.0f} px since the last alignment")
        _save_state(state_path, alignment, ref_digest)
    else:
        age_h = (None if previous is None else
                 (now - previous.estimated_at).total_seconds() / 3600)
        if age_h is None or age_h > limits["max fallback age"]:
            last = ("no earlier alignment" if age_h is None else
                    f"last good alignment is {age_h:.1f} h old")
            raise RegistrationError(f"can't align the frame to the reference "
                                    f"({reason}; {last})")
        alignment = Alignment(previous.matrix, "fallback", 0,
                              previous.estimated_at, ref_size)
        if _roi_outside(alignment, roi, rotation, frame):
            raise RegistrationError(
                f"can't align the frame ({reason}) and the last good "
                f"alignment doesn't fit this frame")
        logging.warning(f"{cam}: can't align the frame ({reason}); reusing "
                        f"the alignment from {age_h:.1f} h ago")

    logging.info(f"{cam}: aligned: "
                 f"{alignment.describe(roi, rotation)}")
    warped = cv2.warpAffine(frame, alignment.matrix, ref_size,
                            flags=cv2.INTER_LINEAR,
                            borderMode=cv2.BORDER_REPLICATE)
    return warped, alignment
