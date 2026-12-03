"""
Read snow depth from snow stake camera images and publish snowfall plots.

For every camera in ``cameras.json`` that has a folder under ``data/``:

0. Skip the camera (log a WARNING) if its image is older than
   ``max image age`` minutes (default 60), i.e. the download is failing.
1. Read the snow depth (HNS) from the latest downloaded image by finding the
   snow/stake transition inside the camera's region of interest (ROI). If
   the camera has a ``registration`` block, the image is first aligned to
   the camera's reference frame (see ``registration.py``); if that isn't
   possible the reading is skipped with a WARNING.
2. Append the reading to the camera's ``.dat`` CSV history file (the full
   history is kept as an archive).
3. Take the last ``PROCESS_WINDOW_HOURS`` of readings, smooth them
   (3-reading rolling median) and compute accumulated new snow (sum of
   positive depth changes; settlement is ignored).
4. Write ``<target>/<camera>.html`` with the latest image and 24/48/72/168 h
   plots. For cameras with ``"plot SWE": true`` the 168 h plot uses
   accumulated SWE from the ``obsHydro`` MySQL table instead of the stake
   reading.
5. Send SMS/e-mail alerts to contacts in ``contacts.json`` whose threshold
   is reached.

An error in one camera is logged to ``log/image_read.log`` with a traceback
and the remaining cameras still run; the exit code is 1 if any camera failed.

Images are fetched separately by ``image_download.py``. Both scripts are run
every 15 minutes by ``run_snow_stakes.sh`` (see README.md).

Usage::

    uv run python src/read_plot_snowstakes.py -t /path/to/html/output/ [-c CAMERA] [-v]

Relative paths inside the config files are relative to ``src/``; paths given
on the command line are relative to the current directory.
"""
import argparse
import datetime
import getpass
import html
import json
import logging
import os
import warnings

import cv2
import numpy as np
import pandas as pd
import plotly.express as px
import sqlalchemy
from dotenv import load_dotenv
from plotly.subplots import make_subplots
from sqlalchemy.engine import URL
from sshtunnel import SSHTunnelForwarder

from common import (DATA_DIR, SRC_DIR, as_bool, atomic_write_text,
                    setup_logging, src_path)
from registration import RegistrationError, align_frame, rotated_to_frame
from sms_util import sms

warnings.simplefilter(action='ignore', category=FutureWarning)


# Timestamp format of the DateTime column in the .dat history files.
TS_FORMAT = "%Y-%m-%d %H:%M:%S"
# Format of las_notified in contacts.json.
NOTIFY_TS_FORMAT = "%Y-%m-%d %H:%M"
# Images older than this (minutes) are not read. A camera can override it
# with "max image age" in cameras.json.
DEFAULT_MAX_IMAGE_AGE_MIN = 60
# Look-back windows (hours) plotted on each page.
TIME_FRAMES = (24, 48, 72, 168)
# Hours of history loaded for smoothing/plotting: the largest plot window
# plus a margin so the rolling median is settled at the window start.
PROCESS_WINDOW_HOURS = max(TIME_FRAMES) + 2
# Time zone the readings are recorded in (the server's local time). SWE
# timestamps are converted from UTC to this zone, DST-aware.
LOCAL_TZ = "America/Denver"
# Fail fast instead of hanging the cron run if MySQL is unreachable.
DB_CONNECT_ARGS = {"connect_timeout": 10, "read_timeout": 60}
SWE_QUERY = sqlalchemy.text(
    "SELECT * FROM obsHydro WHERE time > :start AND staname = :station")

CAMERAS_FILE = SRC_DIR / "cameras.json"
CONTACTS_FILE = SRC_DIR / "contacts.json"
DESCRIPTION_FILE = SRC_DIR / "description.html"
ENV_FILE = SRC_DIR / ".env"
DEFAULT_TARGET = "/home/www/html/ron/snow_stake_reading/output/"


def image_age_minutes(path):
    """Minutes since ``path`` was last modified (i.e. downloaded)."""
    mtime = os.path.getmtime(path)
    return (datetime.datetime.now().timestamp() - mtime) / 60


def _clean_depths(depths, source_path):
    """
    Drop unparseable DateTime rows, dedupe, and sort.

    Returns a DataFrame with valid DateTime strings (TS_FORMAT) as a column,
    sorted ascending, with no duplicate timestamps. Default integer index.
    """
    if depths.empty:
        return depths

    parsed = pd.to_datetime(depths['DateTime'], errors='coerce',
                            format=TS_FORMAT)
    bad = parsed.isna()
    if bad.any():
        logging.warning(
            f"Dropping {bad.sum()} corrupt row(s) from {source_path}"
        )

    depths = depths.loc[~bad].copy()
    depths['DateTime'] = parsed[~bad].dt.strftime(TS_FORMAT)
    depths = (depths
              .drop_duplicates(subset='DateTime', keep='last')
              .sort_values('DateTime')
              .reset_index(drop=True))
    return depths


def get_snow_depth_from_image(cam, image=None, **params):
    """
    Read the snow depth from the camera's latest image and append it to the
    camera's history file.

    The image is preprocessed with :func:`arrange_img` (grayscale, rotate,
    blur, adaptive threshold) and cropped to the ROI. The snow line is the
    lowest ROI row that contains a "dark" pixel (below mean - std, or below
    mean + std for mostly dark stakes). Depth is linear in pixel rows::

        depth = max_depth * (roi_rows - snow_line) / roi_rows

    so the ROI must span exactly 0 (``ymax``) to ``max depth`` (``ymin``)
    on the stake.

    Parameters
    ----------
    cam : str
        Camera/location name (key in ``cameras.json``), used in messages.
    image : numpy.ndarray, optional
        BGR image to read instead of ``image path``, e.g. a frame already
        aligned to the camera's reference (see ``registration.py``).
    **params
        The camera's entry from ``cameras.json``. Keys used here:
        ``image path``, ``output file`` (both relative to ``src/``),
        ``roi``, ``max depth``, ``dominant color`` and ``rotation``.

    Returns
    -------
    pandas.DataFrame
        The full reading history with a ``HNS`` column (inches), indexed by
        ``DateTime`` strings in ``TS_FORMAT``, sorted and de-duplicated.

    Raises
    ------
    ValueError
        If the image can't be read, the ROI is empty (outside the image),
        or no snow line is found. Nothing is written in that case.

    Notes
    -----
    The reading is time-stamped with the current time, not the image time.
    Callers should check the image age first (see :func:`image_age_minutes`)
    so an image that stopped updating isn't recorded again.
    """
    image_path = src_path(params['image path'])
    img = cv2.imread(image_path) if image is None else image
    if img is None:
        raise ValueError(f"{cam}: cannot read image {image_path!r}")

    imgt = arrange_img(img, params)
    _roi = params['roi']
    roi = imgt[_roi['ymin']: _roi['ymax'],
               _roi['xmin']:_roi['xmax']]
    if roi.size == 0:
        raise ValueError(f"{cam}: ROI {_roi} is outside the {img.shape[1]}x"
                         f"{img.shape[0]} image {image_path!r}")
    try:  # Mostly white stake
        snow_line = np.where(roi < roi.mean() - roi.std())[0][-1]
    except IndexError:  # Mostly dark stake
        try:
            snow_line = np.where(roi < roi.mean() + roi.std())[0][-1]
        except IndexError:
            raise ValueError(f"{cam}: no snow line found in the ROI of "
                             f"{image_path!r}") from None

    rows = roi.shape[0]
    depth = np.round(params['max depth'] * (rows - snow_line) / rows, 1)

    output_file = src_path(params['output file'])
    try:
        depths = pd.read_csv(output_file)
    except (FileNotFoundError, ValueError) as e:
        logging.warning(f"Starting a new history file {output_file} ({e})")
        depths = pd.DataFrame(columns=["DateTime", "HNS"])

    depths = _clean_depths(depths, output_file)

    new_ts = datetime.datetime.now().strftime(TS_FORMAT)
    new_row = pd.DataFrame([{"DateTime": new_ts, "HNS": depth}])
    depths = pd.concat([depths, new_row], ignore_index=True)
    # Dedupe again in case the new timestamp collides with an existing one.
    depths = (depths
              .drop_duplicates(subset='DateTime', keep='last')
              .sort_values('DateTime')
              .reset_index(drop=True))

    atomic_write_text(output_file, depths.to_csv(index=False))
    logging.info(f"{cam}: HNS {depth} in")

    return depths.set_index("DateTime")


def arrange_img(img, params):
    """
    Convert a BGR image to a single-channel binary image ready for reading.

    Steps: pick one channel (or convert to grayscale), rotate around the
    image center, apply a 7x7 Gaussian blur, then an adaptive Gaussian
    threshold (block size 5, C=2).

    Parameters
    ----------
    img : numpy.ndarray of uint8, shape (rows, cols, 3)
        BGR image as returned by ``cv2.imread``.
    params : dict
        Camera config. Keys used:

        - ``dominant color`` (int): channel to use (0=B, 1=G, 2=R), or -1 to
          convert to grayscale.
        - ``rotation`` (float, optional): degrees, counter-clockwise
          positive, used to make the stake vertical. Default 0.

    Returns
    -------
    numpy.ndarray of uint8 or None
        Binary (0/255) image with the same rows/cols as ``img``, or None if
        ``img`` is None (unreadable image file).
    """
    try:
        rows, cols = img.shape[:2]
    except AttributeError:
        return None
    if (color := params['dominant color']) > -1:
        img = img[..., color]
    else:
        img = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    M = cv2.getRotationMatrix2D((cols/2, rows/2),
                                params.get('rotation', 0), 1)
    img = cv2.warpAffine(img, M, (cols, rows))
    img = cv2.GaussianBlur(img, (7, 7), 0)
    return cv2.adaptiveThreshold(img, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
                                 cv2.THRESH_BINARY, 5, 2)


def _db_url(host, port):
    """SQLAlchemy URL for the weather DB; credentials are escaped safely."""
    return URL.create("mysql+pymysql",
                      username=os.getenv('db_user'),
                      password=os.getenv('db_password'),
                      host=host, port=int(port),
                      database=os.getenv('db_name'))


def _read_swe(url, st_id, start_time):
    """Run the SWE query against ``url`` and dispose of the engine."""
    engine = sqlalchemy.create_engine(url, connect_args=DB_CONNECT_ARGS)
    try:
        with engine.connect() as con:
            return pd.read_sql_query(
                SWE_QUERY, con, params={"start": start_time,
                                        "station": st_id})
    finally:
        engine.dispose()


def get_SWE_from_sql_db(st_id="CALVP", start_time=None):
    """
    Load hourly precipitation (SWE) for a weather station from MySQL.

    Queries the ``obsHydro`` table for rows of station ``st_id`` newer than
    ``start_time``, using bound parameters. Connection settings come from
    ``.env``: ``db_user``, ``db_password``, ``db_name``, ``local_host``,
    ``db_port``.

    If the direct connection fails and ``ssh_server`` is set, it retries
    through an SSH tunnel to
    ``ssh_server``:``ssh_port`` (user ``ssh_user``, default: the current
    user; password ``ssh_pw``). The tunnel forwards to ``db_remote_host``
    (default ``127.0.0.1``, i.e. MySQL on the SSH server itself) port
    ``db_port``.

    Parameters
    ----------
    st_id : str, optional
        Station id (``staname`` column). Default ``"CALVP"``.
    start_time : str, optional
        Lower time bound, ``"YYYY-mm-dd HH:MM:SS"`` in UTC (the database's
        time zone). Default: 168 hours (7 days) ago.

    Returns
    -------
    pandas.DataFrame
        All ``obsHydro`` columns (``pcp1`` is hourly precipitation in
        0.01 in), indexed by ``time`` converted from UTC to naive local time
        (``LOCAL_TZ``), so it lines up with the stake readings.
    """
    load_dotenv(ENV_FILE)
    if start_time is None:
        start = (datetime.datetime.now(datetime.timezone.utc)
                 - datetime.timedelta(hours=168))
        start_time = start.strftime("%Y-%m-%d %H:00:00")

    db_port = os.getenv('db_port')
    try:
        df = _read_swe(_db_url(os.getenv('local_host'), db_port),
                       st_id, start_time)
    except sqlalchemy.exc.OperationalError as e:
        if not os.getenv('ssh_server'):
            # No tunnel configured in .env: report the direct failure.
            raise
        logging.warning(f"Direct DB connection failed ({e.orig}); "
                        f"trying the SSH tunnel")
        with SSHTunnelForwarder(
                (os.getenv('ssh_server'), int(os.getenv('ssh_port'))),
                ssh_username=os.getenv('ssh_user') or getpass.getuser(),
                ssh_password=os.getenv('ssh_pw'),
                remote_bind_address=(
                    os.getenv('db_remote_host', '127.0.0.1'), int(db_port)),
        ) as tunnel:
            df = _read_swe(_db_url('127.0.0.1', tunnel.local_bind_port),
                           st_id, start_time)

    # DB times are UTC; convert DST-aware to local time, then drop the tz
    # so it compares with the (naive, local) stake readings.
    df['time'] = (pd.to_datetime(df['time'])
                  .dt.tz_localize('UTC')
                  .dt.tz_convert(LOCAL_TZ)
                  .dt.tz_localize(None))
    return df.set_index('time')


def _swe_figure(location, st_id):
    """Accumulated-SWE line figure, or None (logged) if it can't be loaded."""
    try:
        swe = get_SWE_from_sql_db(st_id)
    except sqlalchemy.exc.SQLAlchemyError as e:
        # Expected during DB outages: one line, no traceback.
        logging.warning(f"{location}: SWE load for station {st_id} failed "
                        f"({getattr(e, 'orig', None) or e}); plotting stake "
                        f"height instead")
        return None
    except Exception:
        logging.exception(f"{location}: SWE load for station {st_id} failed; "
                          f"plotting stake height instead")
        return None
    if swe.empty:
        logging.warning(f"{location}: no SWE data for station {st_id}")
        return None
    swe['acc SWE'] = np.cumsum(swe['pcp1'])
    return px.line(swe['acc SWE'])


def _draw_depth_lines(img, roi, max_depth, to_image=None):
    """
    Draw a green 1-inch scale over the ROI (for checking calibration).

    ``to_image`` maps (N, 2) ROI coordinates to ``img`` pixels; use it when
    the camera has moved and ``img`` is the raw (unaligned) frame. Without
    it the ROI coordinates are drawn as they are.
    """
    xmin, xmax = roi['xmin'], roi['xmax']
    heights = np.linspace(roi['ymax'], roi['ymin'], int(max_depth + 1))
    for inch, y in enumerate(heights):
        left, right, label = [(xmin, y), (xmax, y), (xmax + 10, y)]
        if to_image is not None:
            left, right, label = to_image([left, right, label])
        img = cv2.line(img, _px(left), _px(right), (0, 255, 0), 2)
        img = cv2.putText(img, f"{inch}.0", _px(label),
                          cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 255, 0), 1,
                          cv2.LINE_AA)
    return img


def _px(point):
    """Round a point to integer pixel coordinates for cv2 drawing."""
    return int(round(point[0])), int(round(point[1]))


def plot_snowfall(location, df, img, output_path, *time_frames,
                  alignment=None, **kwargs):
    """
    Write ``<output_path>/<location>.html`` with the stake image and plots.

    The page has the latest image first, then one dual-axis plot per time
    frame: stake height (HNS, left axis) and accumulated new snow from the
    start of the window (right axis). The page uses the dark Plotly theme,
    loads plotly.js from the CDN, reloads itself every 60 s, and ends with
    ``description.html``, in which ``{location}`` is replaced with the
    location name. The file is written atomically.

    Parameters
    ----------
    location : str
        Location name, used in titles and the output file name.
    df : pandas.DataFrame
        Readings indexed by time (strings or datetimes) with columns ``HNS``
        and ``acc snow``.
    img : numpy.ndarray of uint8
        Latest BGR image of the stake.
    output_path : str
        Directory to write the HTML file to.
    *time_frames : int
        Look-back windows in hours, measured from the last reading.
    alignment : registration.Alignment, optional
        How ``img`` maps to the camera's reference, so depth lines are drawn
        where the ROI actually is in ``img``.
    **kwargs
        The camera's ``cameras.json`` entry. Keys used:

        - ``draw depth lines`` (bool): draw a green 1-inch scale over the ROI.
        - ``roi``, ``max depth``: needed when drawing depth lines.
        - ``plot SWE`` (bool) and ``st_id`` (str): replace HNS in the largest
          time frame with accumulated SWE from :func:`get_SWE_from_sql_db`.
          If ``st_id`` is missing or the DB fails, HNS is plotted instead.
    """
    df.index = pd.to_datetime(df.index)
    # Defensive: guarantee a monotonic, unique DatetimeIndex before any .loc
    # range slicing. Cheap insurance against upstream pathologies.
    if df.index.has_duplicates or not df.index.is_monotonic_increasing:
        df = df[~df.index.duplicated(keep='last')].sort_index()

    if as_bool(kwargs.get("draw depth lines", False)):
        to_image = None
        if alignment is not None:
            def to_image(points):
                return rotated_to_frame(points, alignment,
                                        kwargs.get("rotation", 0))
        img = _draw_depth_lines(img, kwargs["roi"], kwargs["max depth"],
                                to_image)

    swe_frame = None
    if as_bool(kwargs.get("plot SWE", False)):
        if kwargs.get("st_id"):
            swe_frame = max(time_frames)
        else:
            logging.warning(f"{location}: 'plot SWE' is set but 'st_id' is "
                            f"missing; plotting stake height instead")

    fig_list = []
    fig_img = px.imshow(img[..., ::-1])
    fig_img.update_layout(
        title=f"Accumulated snowfall amounts for {location}",
        font=dict(size=26), template="plotly_dark")
    fig_img.update_xaxes(showticklabels=False)
    fig_img.update_yaxes(showticklabels=False)
    fig_list.append(fig_img.to_html(full_html=False, include_plotlyjs='cdn'))

    end = df.index[-1]
    for dt in sorted(time_frames):
        start = end - datetime.timedelta(hours=dt)
        _df = df.loc[start:, :]
        fig1, fig1_ytitle = None, "Height of snow on the snow stake (In)"
        if dt == swe_frame:
            fig1 = _swe_figure(location, kwargs["st_id"])
            if fig1 is not None:
                fig1_ytitle = "Seven days acc SWE (0.01 In)"
        if fig1 is None:
            fig1 = px.line(_df["HNS"])
        fig2 = px.line(_df["acc snow"] - _df["acc snow"].min())
        fig2.update_traces(yaxis="y2")

        fig = make_subplots(specs=[[{'secondary_y': True}]])
        fig.add_traces(fig1.data + fig2.data)
        fig.for_each_trace(lambda t: t.update(line={'color': t.marker.color}))
        fig.update_layout(
            yaxis1=dict(title=fig1_ytitle, side='left'),
            yaxis2=dict(title="ACC snow (In)"),
            title=(f'{dt} hrs snowfall ({start:%Y-%m-%d %H:00} - '
                   f'{end:%Y-%m-%d %H:00})'),
            font=dict(size=20), template="plotly_dark",
            xaxis=dict(rangeslider=dict(visible=True), type="date"))
        fig_list.append(fig.to_html(full_html=False, include_plotlyjs='cdn'))

    safe_location = html.escape(location)
    description = DESCRIPTION_FILE.read_text(encoding="utf-8")
    description = description.replace("{location}", safe_location)

    # RFC 1123 timestamp, so browsers revalidate on refresh
    last_modified = datetime.datetime.now(datetime.timezone.utc).strftime(
        "%a, %d %b %Y %H:%M:%S GMT")

    page = f"""
    <html>
        <head>
            <title>{safe_location} Snowfall Plots</title>
            <meta http-equiv="Cache-Control" content="no-store, no-cache, must-revalidate, max-age=0">
            <meta http-equiv="Pragma" content="no-cache">
            <meta http-equiv="Expires" content="0">
            <meta http-equiv="Last-Modified" content="{last_modified}">
            <script>
                setTimeout(() => location.reload(true), 60000);  // Auto-refresh every 60 sec
            </script>
        </head>
        <body style="background-color:black">
            {os.linesep.join(fig_list)}
            <br>
            {description}
        </body>
    </html>
    """
    atomic_write_text(os.path.join(output_path, f"{location}.html"), page)


def send_notifications(df, location, contacts_file=CONTACTS_FILE):
    """
    Text contacts whose snow depth threshold is reached at ``location``.

    A contact in ``contacts.json`` is notified when all of these are true:

    - ``location`` matches the contact's ``location``;
    - the latest ``HNS`` is >= the contact's ``Threshold`` (inches);
    - more than ``notifications_delay`` hours passed since ``las_notified``
      (a missing ``las_notified`` means "never");
    - local time is between 17:00 and 07:00.

    ``las_notified`` is updated only when the message was sent, and
    ``contacts.json`` is rewritten (atomically) only if something changed.
    Messages are sent with :class:`sms_util.sms`.

    Parameters
    ----------
    df : pandas.DataFrame
        Readings with an ``HNS`` column; the last row is used.
    location : str
        Camera/location name.
    contacts_file : path-like, optional
        Contacts file, by default ``src/contacts.json``.
    """
    if not os.path.exists(contacts_file):
        return
    hs = df["HNS"].iloc[-1]
    if pd.isna(hs):
        return
    with open(contacts_file, "r") as cf:
        contacts = json.load(cf)

    now = datetime.datetime.now()
    in_hours = now.hour >= 17 or now.hour < 7
    changed = False
    for name, contact in contacts.items():
        if contact.get('location') != location or hs < contact['Threshold']:
            continue
        last = contact.get("las_notified")
        last = (datetime.datetime.strptime(last, NOTIFY_TS_FORMAT)
                if last else datetime.datetime.min)
        if now - last <= datetime.timedelta(
                hours=contact["notifications_delay"]):
            continue
        if not in_hours:
            continue
        text = (f"Time: {now:%Y-%m-%d %H:%M}\n"
                f"Hi {name}, the {location} snow stake is at {hs:.1f} in.")
        if sms().send(contact["contact"], text=text):
            logging.info(f"{location}: notified {name} (HNS {hs:.1f}, "
                         f"previous notification {last:%Y-%m-%d %H:%M})")
            contact["las_notified"] = now.strftime(NOTIFY_TS_FORMAT)
            changed = True

    if changed:
        atomic_write_text(contacts_file, json.dumps(contacts, indent=4))


def parse():
    """Parse command-line arguments."""
    ap = argparse.ArgumentParser(
        description="Read snow depth from snow stake images and write "
                    "HTML snowfall plots.")
    ap.add_argument('-cl', '--cameras', default=str(CAMERAS_FILE),
                    help='Camera config file (default: src/cameras.json)')
    ap.add_argument('-c', '--camera', default=None,
                    help='Process only this camera (default: all)')
    ap.add_argument('-t', '--target', default=DEFAULT_TARGET,
                    help='Directory for the output HTML files')
    ap.add_argument('-v', '--verbose', action='store_true',
                    help='Log at DEBUG level')
    return ap.parse_args()


def process_camera(cam, param, target):
    """
    Read, smooth, accumulate, plot and notify for one camera.

    Returns False (and records nothing) if the camera's image is older than
    its ``max image age``, or if the camera has a ``registration`` block and
    the image can't be aligned to its reference (see ``registration.py``).
    Returns True otherwise. Raises on any other failure.
    """
    image_path = src_path(param["image path"])
    max_age = param.get("max image age", DEFAULT_MAX_IMAGE_AGE_MIN)
    age = image_age_minutes(image_path)
    if age > max_age:
        logging.warning(
            f"{cam}: image is {age / 60:.1f} h old (limit {max_age} min); "
            f"skipping. Check log/image_download.log for download errors.")
        return False

    img = cv2.imread(image_path)
    if img is None:
        raise ValueError(f"{cam}: cannot read image {image_path!r}")
    # If the camera can move, line the frame up with its reference first so
    # the ROI is on the stake.
    alignment = None
    frame = img
    if param.get("registration"):
        try:
            frame, alignment = align_frame(cam, img, param)
        except RegistrationError as e:
            logging.warning(f"{cam}: {e}; skipping this reading.")
            return False

    # Append the new reading; the full history comes back
    reading = get_snow_depth_from_image(cam, image=frame, **param)
    # Only the recent window is needed for the plots
    reading.index = pd.to_datetime(reading.index)
    window_start = reading.index[-1] - datetime.timedelta(
        hours=PROCESS_WINDOW_HOURS)
    reading = reading.loc[window_start:].copy()
    # Remove single-reading noise with a 3-reading rolling median.
    # min_periods=1: use the readings available while there are fewer
    # than 3 (new camera, or right after a gap); otherwise they'd be NaN
    # and the plots would be empty.
    reading = reading.rolling(window=3, min_periods=1).median()
    # Accumulated snowfall = cumulative sum of depth increases only
    # (decreases are settlement or melt and are ignored)
    dhs = np.maximum(0, reading["HNS"] - reading["HNS"].shift(1))
    reading["acc snow"] = np.cumsum(dhs).fillna(0)
    plot_snowfall(cam, reading, img, target, *TIME_FRAMES,
                  alignment=alignment, **param)
    send_notifications(reading, cam)
    return True


def main(args):
    """
    Process every camera in the config that has a folder in ``data/`` (or
    only ``args.camera`` if given).

    A failure in one camera is logged and does not stop the others.

    Returns
    -------
    int
        Process exit code: 0 if every camera succeeded or was skipped as
        stale, 1 if any camera failed.
    """
    with open(args.cameras, 'r') as cf:
        locations = json.load(cf)
    os.makedirs(args.target, exist_ok=True)
    cam_list = os.listdir(DATA_DIR)
    failed = []
    for cam, param in locations.items():
        if cam not in cam_list or (args.camera and cam != args.camera):
            continue
        try:
            process_camera(cam, param, args.target)
        except Exception:
            logging.exception(f"{cam}: processing failed")
            failed.append(cam)
    if failed:
        print(f"read_plot_snowstakes: failed for {', '.join(failed)} "
              f"(see log/image_read.log)")
        return 1
    return 0


if __name__ == '__main__':
    args = parse()
    setup_logging('image_read.log', verbose=args.verbose)
    logging.info('Image readings started')
    raise SystemExit(main(args))
