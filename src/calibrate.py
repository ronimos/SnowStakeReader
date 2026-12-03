"""
Set up or check a camera's registration (see ``registration.py``).

Check how a frame lines up with the camera's reference image (writes an
overlay PNG and prints the transform; nothing is changed)::

    uv run python src/calibrate.py -c "Loveland Ski Area" [--image PATH] [-o OUT.png]

Make a frame the camera's new reference (after recalibrating the ROI on it)::

    uv run python src/calibrate.py -c "Loveland Ski Area" --save-reference [--image PATH] [--force]

The overlay shows the ROI (red), the green 1-inch scale and the anchor
region (blue) where they fall in the frame. Exit code 1 if the frame can't
be aligned.
"""
import argparse
import datetime
import json
import os
import shutil
import sys

import cv2
import numpy as np

from common import SRC_DIR, src_path
from registration import (Alignment, estimate, load_reference, reset_state,
                          roi_corners, rotated_to_frame)


def _poly(img, points, color):
    pts = np.round(points).astype(np.int32).reshape(-1, 1, 2)
    cv2.polylines(img, [pts], True, color, 1, cv2.LINE_AA)


def overlay(frame, alignment, param):
    """Draw the ROI, the 1-inch scale and the anchor onto a copy of frame."""
    # Imported here: read_plot_snowstakes pulls in the plotting/DB stack.
    from read_plot_snowstakes import _draw_depth_lines

    img = frame.copy()
    cfg, roi = param["registration"], param["roi"]
    rotation = param.get("rotation", 0)
    a = cfg["anchor"]
    _poly(img, alignment.to_frame(roi_corners(a)), (255, 0, 0))
    _poly(img, alignment.to_frame(
        roi_corners(roi, rotation, alignment.ref_size)), (0, 0, 255))
    return _draw_depth_lines(
        img, roi, param["max depth"],
        lambda p: rotated_to_frame(p, alignment, rotation))


def parse():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("-c", "--camera", required=True, help="Camera name")
    ap.add_argument("-cl", "--cameras", default=str(SRC_DIR / "cameras.json"),
                    help="Camera config file (default: src/cameras.json)")
    ap.add_argument("--image", help="Frame to use (default: the camera's "
                                    "latest downloaded image)")
    ap.add_argument("--save-reference", action="store_true",
                    help="Make the frame the camera's reference image")
    ap.add_argument("--force", action="store_true",
                    help="With --save-reference: overwrite an existing one")
    ap.add_argument("-o", "--output", help="Overlay PNG (default: "
                    "calibration_check.png next to the camera's image)")
    return ap.parse_args()


def main(args):
    with open(args.cameras) as f:
        param = json.load(f)[args.camera]
    cfg = param.get("registration")
    if not cfg:
        sys.exit(f"{args.camera} has no 'registration' block in "
                 f"{args.cameras}")
    image = args.image or src_path(param["image path"])
    frame = cv2.imread(image)
    if frame is None:
        sys.exit(f"cannot read image {image!r}")
    output = args.output or os.path.join(
        os.path.dirname(src_path(param["image path"])),
        "calibration_check.png")
    ref_size = (frame.shape[1], frame.shape[0])
    now = datetime.datetime.now()

    if args.save_reference:
        dest = src_path(cfg["reference image"])
        if os.path.exists(dest) and not args.force:
            sys.exit(f"{dest} exists; use --force to replace it")
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        shutil.copyfile(image, dest)
        reset_state(param)
        print(f"Saved {image} as the reference {dest}. Check that 'roi' and "
              f"'anchor' in {args.cameras} are right for this frame.")
        identity = Alignment(np.eye(2, 3), "new", 0, now, ref_size)
        cv2.imwrite(output, overlay(frame, identity, param))
        print(f"Overlay: {output}")
        return 0

    reference = load_reference(cfg)
    roi, rotation = param["roi"], param.get("rotation", 0)
    matrix, inliers, reason = estimate(reference, frame, cfg, roi, rotation)
    if matrix is None:
        print(f"Can't align {image} to the reference: {reason}")
        return 1
    alignment = Alignment(matrix, "new", inliers, now,
                          (reference.shape[1], reference.shape[0]))
    print(f"{args.camera}: {alignment.describe(roi, rotation)}")
    cv2.imwrite(output, overlay(frame, alignment, param))
    print(f"Overlay: {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(parse()))
