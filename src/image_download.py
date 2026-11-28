# -*- coding: utf-8 -*-
"""
Download the latest snow stake camera images.

For every camera in ``cameras.json`` with a ``url`` entry, fetch the image
and save it as ``data/<camera>/<camera>.jpg``. The image is written to
``temp.jpg`` first and only replaces the previous image if it decodes and
passes a sanity check, so a failed download leaves the previous image in
place. The reader then skips that camera once the image is older than its
``max image age``.

Usage::

    uv run python src/image_download.py [-c CAMERAS_JSON] [-v]

Logs go to ``log/image_download.log`` (rotated at 5 MB). Run before
``read_plot_snowstakes.py`` (see ``run_snow_stakes.sh``).

The older OpenSnow page scraper (``get_updated_images``) was removed; it is
kept in ``archive/images_download.py``.

Created on Thu Dec  2 07:47:47 2021, @author: Avalanche
"""
import argparse
import datetime
import json
import logging
import os
import time

import cv2
import requests

from common import DATA_DIR, SRC_DIR, as_bool, setup_logging

# Seconds to wait for a camera server to connect / send data. Without a
# timeout a hung server would block the cron run (and, through the lock in
# run_snow_stakes.sh, every run after it).
REQUEST_TIMEOUT = 30
CAMERAS_FILE = SRC_DIR / "cameras.json"


def download_images_from_config(config_file=CAMERAS_FILE):
    """
    Download the current image for every camera that has a ``url`` entry.

    The ``url`` entry in the camera config supports:

    - ``link`` (str): image URL.
    - ``add_time`` (bool, optional): append the current Unix time to
      ``link`` (cache buster, e.g. ``...?time=``).
    - ``update_by_date`` (bool, optional): replace ``****`` in the URL with
      today's date as ``YYYYMMDD``.

    A downloaded image replaces ``data/<camera>/<camera>.jpg`` only if
    the HTTP status is 200, it decodes, and the rows below the ROI
    (``roi.ymax`` to the bottom) are not one solid color (a truncated JPEG
    usually shows up as a solid gray block at the bottom). Otherwise the
    previous image is kept and a WARNING is logged. Requests time out after
    ``REQUEST_TIMEOUT`` seconds, and a failure for one camera does not stop
    the others.

    Parameters
    ----------
    config_file : path-like, optional
        Path to the camera config, by default ``src/cameras.json``.

    Returns
    -------
    int
        Number of cameras whose image could not be updated.
    """
    with open(config_file, "r") as cf:
        locations = json.load(cf)
    failures = 0
    for loc, params in locations.items():
        if not params.get("url"):
            continue
        try:
            if not download_camera_image(loc, params):
                failures += 1
        except (requests.RequestException, OSError, ValueError) as e:
            logging.warning(f"Failed to download image for {loc}: {e}")
            failures += 1
    return failures


def build_image_url(url):
    """
    Build the request URL from a camera's ``url`` config entry (see
    :func:`download_images_from_config` for the supported keys).
    """
    get_url = url["link"]
    if as_bool(url.get("add_time", False)):
        get_url += str(int(time.time()))
    if as_bool(url.get("update_by_date", False)):
        get_url = get_url.replace("****",
                                  datetime.datetime.now().strftime("%Y%m%d"))
    return get_url


def download_camera_image(loc, params):
    """
    Download one camera's image and replace ``data/<loc>/<loc>.jpg`` if
    it passes the checks described in :func:`download_images_from_config`.

    Returns True if the image was replaced, False if it was rejected.
    Raises ``requests.RequestException`` on network errors and timeouts.
    """
    get_url = build_image_url(params["url"])
    logging.debug(f"Downloading image for {loc} from {get_url}")
    r = requests.get(get_url, stream=True, timeout=REQUEST_TIMEOUT)
    if r.status_code != 200:
        logging.warning(f"Failed to download image for {loc}: "
                        f"HTTP {r.status_code}")
        return False

    folder = DATA_DIR / loc
    folder.mkdir(parents=True, exist_ok=True)
    temp_img = str(folder / 'temp.jpg')
    with open(temp_img, "wb") as f:
        for chunk in r.iter_content(8192):
            f.write(chunk)

    # Sanity check for incomplete downloads: a truncated JPEG decodes with
    # a solid gray block at the bottom, so reject the image if everything
    # below the ROI is a single value.
    img = cv2.imread(temp_img, cv2.IMREAD_GRAYSCALE)
    if img is None:
        logging.warning(f"Failed to decode image for {loc}: {temp_img}")
        return False
    sub_img = img[params['roi']['ymax']:, :]
    if sub_img.size == 0 or sub_img.min() == sub_img.max():
        logging.warning(f"Rejected image for {loc}: looks incomplete "
                        f"(uniform below the ROI)")
        return False

    # Atomic replace, so the reader never sees a missing or partial file.
    os.replace(temp_img, folder / f'{loc}.jpg')
    logging.info(f"Image updated for {loc}")
    return True


def parse():
    """Parse command-line arguments."""
    ap = argparse.ArgumentParser(
        description="Download the latest snow stake camera images.")
    ap.add_argument('-c', '--cameras', default=str(CAMERAS_FILE),
                    help='Camera config file (default: src/cameras.json)')
    ap.add_argument('-v', '--verbose', action='store_true',
                    help='Log at DEBUG level')
    return ap.parse_args()


if __name__ == '__main__':
    args = parse()
    setup_logging('image_download.log', verbose=args.verbose)
    logging.info('Image download started')
    failed = download_images_from_config(args.cameras)
    # Exit 0 even if some cameras failed: the failures are logged, and the
    # reader handles stale images. A crash still gives a non-zero exit.
    if failed:
        logging.info(f"{failed} camera(s) not updated")
