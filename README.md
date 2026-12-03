# Snow Stake Reader

Reads snow depth from ski-area snow stake webcam images, keeps a history of
readings, and publishes one auto-refreshing HTML page of snowfall plots per
camera. It can also text contacts when a depth threshold is reached.

## How it works

Every 15 minutes, cron runs `run_snow_stakes.sh`, which does two steps:

```
image_download.py          read_plot_snowstakes.py
─────────────────          ───────────────────────────────────────────────
camera URL ──► data/<cam>/<cam>.jpg ──► read depth in ROI ──► data/<cam>/<cam>.dat
                                                         │
                                  3-reading rolling median, accumulated new snow
                                                         │
                     <target>/<cam>.html  ◄── plots (24/48/72/168 h) + image
                                                         │
                                  contacts.json ──► SMS alerts (sms_util.py)
```

1. **Download** (`src/image_download.py`): fetch each camera's image to
   `data/<camera>/temp.jpg`. It replaces `data/<camera>/<camera>.jpg` only if
   the download decodes and passes a sanity check, so a failed download leaves
   the previous image in place. Requests time out after 30 s, and a failure for
   one camera is logged without stopping the others.
2. **Read** (`src/read_plot_snowstakes.py`):
   - Skip the camera if its image is older than `max image age` (60 minutes
     by default). This keeps a camera whose download is failing from
     recording the same old image as new readings.
   - If the camera has a `registration` block, line the image up with the
     camera's reference image first, so the ROI stays on the stake when the
     camera pans, tilts or zooms (see [Camera movement](#camera-movement)).
   - Convert the image to grayscale, rotate it, blur it and apply an adaptive
     threshold. Crop it to the camera's ROI.
   - Find the snow line: the lowest dark row in the ROI.
   - Convert rows to inches: `depth = max_depth * (rows - snow_line) / rows`.
   - Append `DateTime,HNS` to `data/<camera>/<camera>.dat`. The write is
     atomic, and the full history is kept as an archive.
3. **Process**: load only the last 170 hours of readings (the 7-day plot
   window plus a margin). Smooth them with a 3-reading rolling median (with
   fewer than 3 readings, for a new camera or right after a gap, it uses the
   readings available), then
   compute accumulated snowfall as the sum of positive depth changes, which
   ignores settlement.
4. **Plot**: write `<target>/<camera>.html`. The page shows the latest image,
   then one dual-axis plot per window (stake height and accumulated snow).
   `src/description.html` is added at the bottom. If a camera has `plot SWE`,
   the 7-day plot shows accumulated SWE from the `obsHydro` MySQL table
   instead of stake height. SWE times are converted from UTC to
   `America/Denver` with DST handled. If the database is unreachable, the plot
   shows stake height instead and a one-line `WARNING` is logged. The page is
   written atomically, so the web server never serves a half-written file.
5. **Notify**: text each contact whose threshold is reached. A contact is
   texted at most once per `notifications_delay` hours, and only between
   17:00 and 07:00. `las_notified` is updated only if the message was
   actually sent.

Each camera is processed independently. If one fails (unreadable image, ROI
outside the image, no snow line found), the error and its traceback go to
`log/image_read.log`, the other cameras still run, and the script exits
with code 1. `run_snow_stakes.sh` then writes a line to `log/cron.log`.

## Setup

Requires [uv](https://docs.astral.sh/uv/) and Python ≥ 3.9.

```bash
cd ~/snow_stake_reader
uv sync
```

Create `src/.env`. The scripts load it by its full path, so it is found
whatever directory you run them from:

| Variable | Required | Purpose |
|---|---|---|
| `db_user`, `db_password`, `db_name`, `local_host`, `db_port` | for SWE plots | MySQL weather DB (direct connection) |
| `ssh_server`, `ssh_port`, `ssh_pw` | optional | SSH tunnel to try if the direct DB connection fails. Not set at the moment, so there is no fallback |
| `ssh_user` | optional | SSH user for the tunnel. Default: the user running the script |
| `db_remote_host` | optional | DB host as seen from the SSH server. Default `127.0.0.1` (MySQL on the SSH server itself) |
| `SMS_SEND_ADDRESS`, `SMS_APP_PW` | for alerts | Gmail account and app password used to send texts |

The SQLAlchemy URL escapes the credentials, so special characters in the
password are safe. Never commit `.env` or `contacts.json`.

## Running

```bash
# Full pipeline (this is what cron runs)
./run_snow_stakes.sh

# Individual steps (these work from any directory)
uv run python src/image_download.py   [-c CAMERAS_JSON] [-v]
uv run python src/read_plot_snowstakes.py -t /home/www/html/ron/snow_stake_reading/output/ \
    [-c CAMERA] [-cl CAMERAS_JSON] [-v]

# Send a test text message
uv run python src/sms_util.py <number>@vtext.com "Test message"
```

Options:
- `-c CAMERA` (reader only): process just that camera, e.g.
  `-c "Arapahoe Basin"`.
- `-v`: log at DEBUG level instead of INFO.
- `-cl` (reader) and `-c` (downloader): use a different camera config.
  Paths given on the command line are relative to the current directory;
  paths inside the config file are relative to `src/`.

Crontab entry:

```
0,15,30,45 * * * * /home/ron/snow_stake_reader/run_snow_stakes.sh >> /home/ron/snow_stake_reader/log/cron.log 2>&1
```

The script uses `flock` to skip a run if the previous one is still active.

Logs are rotated at 5 MB, keeping 3 old files (`.1`, `.2`, `.3`):

| File | Contents |
|---|---|
| `log/cron.log` | Run start times, plus a line when a step fails |
| `log/image_download.log` | Download status per camera. HTTP errors, timeouts and rejected images are `WARNING` |
| `log/image_read.log` | One `HNS` line per camera per run (`INFO`), stale-image skips and SWE/DB failures (`WARNING`), per-camera failures with tracebacks (`ERROR`), corrupt-row warnings, sent notifications |

### Troubleshooting

```bash
grep -E "WARNING|ERROR" log/image_download.log log/image_read.log | tail -20
```

| Symptom | Likely cause | Fix |
|---|---|---|
| `image is N h old ... skipping` | The camera's download is failing | Check `image_download.log`. If you see repeated `HTTP 404`, the camera URL has changed: find the new one on the resort's webcam page |
| `Rejected image ... looks incomplete` | Truncated download, or the camera is serving a placeholder image | Usually clears up on the next run. If it persists, check the image and the ROI |
| `ROI ... is outside the image` | The camera resolution changed | Recalibrate (see below) |
| `No snow line found` | The ROI doesn't contain the stake (the camera moved) or the image is blank | Add a `registration` block, or recalibrate |
| `can't align the frame ... reusing the alignment` | Night, fog or snow on the lens; the last good alignment is used | Nothing, if it clears up. If it persists in clear daylight, run `src/calibrate.py` |
| `can't align the frame ... skipping this reading` | No good alignment for `max fallback age` hours, or the camera moved so far the ROI is out of view | Run `src/calibrate.py` on a daytime image. If the scene changed, save a new reference |
| `camera moved; the ROI shifted N px` | Someone moved or bumped the camera. Readings follow it automatically | Check `calibration_check.png` once |
| Readings are off by a constant amount | `roi.ymax` isn't at the stake's 0 mark | Recalibrate |
| `SWE load ... failed` | The weather DB is unreachable | The page falls back to stake height; check the DB, or set up the SSH tunnel variables |
| `Failed to send message` | Gmail login or network problem (for example, the app password was revoked) | Check `SMS_APP_PW`, then test with `src/sms_util.py` |
| `Not a boolean config value` | A config flag has a typo | Use `true` or `false` |

## Configuration

### `src/cameras.json`

A dict keyed by camera name. The name is also used as the folder under
`data/` and as the output HTML file name. A camera is processed only if
`data/<name>/` exists.

| Key | Type | Used by | Meaning |
|---|---|---|---|
| `url.link` | str | download | Image URL |
| `url.add_time` | bool | download | Append the current Unix time to `link` (cache buster) |
| `url.update_by_date` | bool | download | Replace `****` in the URL with today's `YYYYMMDD` |
| `image path` | str | read | Image to read, relative to `src/` |
| `output file` | str | read | CSV reading history, relative to `src/` |
| `roi` | `{xmin, ymin, xmax, ymax}` | both | Pixel box around the stake *after rotation*. `ymax` must be the stake's 0 mark and `ymin` its `max depth` mark |
| `max depth` | float | read | Inches covered by the ROI height |
| `rotation` | float | read | Degrees counter-clockwise needed to make the stake vertical |
| `dominant color` | int | read | Channel to analyze: 0=B, 1=G, 2=R, -1 = grayscale |
| `draw depth lines` | bool | plot | Draw a green 1-inch scale on the image (useful when calibrating the ROI) |
| `plot SWE` | bool | plot | Use DB SWE in the 7-day plot. Needs `st_id`. Without it, a warning is logged and stake height is plotted |
| `st_id` | str | plot | Station id (`staname`) in `obsHydro` for SWE |
| `max image age` | int | read | Minutes before an image counts as stale and the camera is skipped. Default 60. Raise it for cameras that update less often |
| `registration` | dict | read, plot | Optional. Align each image to a reference frame before reading it; see [Camera movement](#camera-movement) |

Write the flags (`add_time`, `update_by_date`, `draw depth lines`,
`plot SWE`) as JSON `true`/`false`. The strings `"true"`/`"false"`,
`"yes"`/`"no"` and `1`/`0` are also accepted. Any other value is an error
for that camera; it is no longer silently treated as true. Unknown keys are
ignored.

**Calibrating a camera** (for a new camera, or when the stake or camera
changes):

1. Run `uv run python src/image_download.py` and open
   `data/<camera>/<camera>.jpg`.
2. Find the pixel row of the stake's 0 mark (`roi.ymax`) and of a high mark
   (`roi.ymin`). Set `max depth` to the inches between them. Set
   `xmin`/`xmax` to a narrow column on the stake.
3. Set `rotation` if the stake isn't vertical. The ROI is applied after
   rotation.
4. Set `"draw depth lines": true`, run the reader (for example
   `-c "<camera>"`), and check on the HTML page that
   the green 1-inch lines match the marks on the stake.

### Camera movement

A camera that moves (pan, tilt, zoom) shifts the stake out of a fixed ROI.
For a camera with a `registration` block, `src/registration.py` finds the
camera's movement since a saved reference frame and warps each new image
back into the reference's position, so `roi`, `rotation` and `max depth`
(all calibrated on the reference) stay valid.

```json
"registration": {
    "reference image": "references/Loveland Ski Area.jpg",
    "anchor": {"xmin": 270, "ymin": 40, "xmax": 650, "ymax": 470},
    "min inliers": 25,
    "max scale change": 0.5,
    "max rotation": 10,
    "max fallback age": 24
}
```

| Key | Default | Meaning |
|---|---|---|
| `reference image` | required | Frame the ROI was calibrated on, relative to `src/`. Kept in `src/references/` (tracked in git, unlike `data/`) |
| `anchor` | required | Box in the reference image (pixels) that never changes: the sign or board *above* the snow, without trees or sky. Features are matched only inside it |
| `min inliers` | 25 | Feature matches that must agree on the movement |
| `max scale change` | 0.5 | Reject zoom outside 1 ± this |
| `max rotation` | 10 | Reject rotation beyond this (degrees) |
| `max fallback age` | 24 | Hours to keep using the last good alignment when a frame can't be aligned |

Each run, SIFT features in the anchor are matched against the new image and
RANSAC fits a shift + zoom + rotation. The result is used only if enough
matches agree, zoom and rotation are within limits, and the whole ROI is
inside the image. Changes under 1.5 px are ignored so readings don't
jitter. The last good alignment is saved in `data/<camera>/registration.json`.

If an image can't be aligned (night, fog, snow on the lens), the last good
alignment is reused and a `WARNING` is logged. If there's none, or it's older
than `max fallback age`, the reading is skipped (`WARNING`, like a stale
image), so a bad alignment never records a wrong depth. A move of more than
20 px between alignments is logged as `camera moved`. Each run logs an
`aligned:` line with the stake's offset from the reference, zoom, rotation
and number of matches. With `draw depth lines`, the scale on the page is
drawn where the ROI actually is in the current image.

Check how the current image lines up with the reference (changes nothing;
writes `data/<camera>/calibration_check.png` with the ROI in red, the
1-inch scale in green and the anchor in blue):

```bash
uv run python src/calibrate.py -c "Loveland Ski Area" [--image PATH]
```

To start over from a new reference (for example after the stake is moved,
or the scene changes so much that alignment fails): pick a clear daytime
frame, recalibrate `roi` and `anchor` on it as described above, then

```bash
uv run python src/calibrate.py -c "Loveland Ski Area" --save-reference [--image PATH] [--force]
```

This copies the frame to the `reference image` path and clears the saved
alignment.

### Current cameras

| Camera | Image source | Calibration |
|---|---|---|
| Loveland Ski Area | `cams.skiloveland.com/snowcam/snowcam.jpg` | 800×600. Each number marks the middle of its 2-inch band (21 in = top of the "20" band, 19 in = the 20/18 edge, 6 in = middle of the "6" band, about 17.35 px/in). ROI x 525–620, y 172 (21 in) to 537 (0 in, under the snow), rotation 0.75° (the stake leans 0.75° clockwise), in the coordinates of the reference frame `src/references/Loveland Ski Area.jpg` (2026-12-03 09:25). In raw image rows the marks are 21 in at y 175, 19 in at 209, 6 in at 435. Recalibrated 2026-12-03, with registration on |
| Arapahoe Basin | Public latest-snapshot image (`watch.hdrelay.io/api/public/poster/<cam>`) from the "Snow Stake Time Lapse" player on arapahoebasin.com/mountain-cams. Updates about every 5 min | 1280×720. Dark ruler marked 5–18 in, about 20.4 px/in. ROI x 690–745, y 150 (18 in) to 517 (0 in). Recalibrated 2026-11-28 for the new stake. Registration on, reference frame `src/references/Arapahoe Basin.jpg` (2026-12-03 09:45, the camera hadn't moved since the 11-28 calibration). The anchor is the whole sign/stake/post column (x 380–900), since the scene has fewer fixed features than Loveland's sign. Unconfirmed: whether each number labels the line above it (assumed here) or below it. If readings are 1 in low compared with the resort's reports, use y 170–537 |

### `src/contacts.json`

```json
{
  "<name>": {
    "contact": "<number>@vtext.com",
    "location": "Loveland Ski Area",
    "Threshold": 6,
    "notifications_delay": 12,
    "las_notified": "2026-01-01 00:00"
  }
}
```

`las_notified` (the key name has a typo, kept for compatibility) is
optional; if it is missing, the contact has never been notified. The file is
rewritten, atomically, only when a message was sent. Phone numbers belong
only in this file, never in code.

### `src/description.html`

An HTML fragment added to the bottom of every page. Each `{location}` is
replaced with the camera name (HTML-escaped).

## Data format

`data/<camera>/<camera>.dat` is a CSV file:

```
DateTime,HNS
2026-11-28 08:15:03,1.1
```

`HNS` is the raw (unsmoothed) stake height in inches. The timestamp is in
local time and records when the image was *read*, not when it was taken.

## Project layout

```
run_snow_stakes.sh            cron entry point
src/image_download.py         step 1: download images
src/read_plot_snowstakes.py   steps 2-5: read, plot, notify
src/registration.py           aligns moved/zoomed camera images to a reference
src/calibrate.py              checks the alignment, saves reference frames
src/references/               reference frames for registration
src/common.py                 shared paths, config parsing, atomic writes, logging
src/sms_util.py               Gmail → SMS sender
src/cameras.json              camera config (active)
src/contacts.json             alert recipients (private)
src/description.html          page footer
data/<camera>/                latest image + reading history
log/                          logs
backups/                      old crontabs and file backups
archive/                      retired code and files (not used; safe to delete)
```

`archive/` holds the retired scripts (`old/`, `images_download.py` with the
OpenSnow scraper, `sql.py`, `temp.py`, `read_plot_snowstakes_wo_SWE.py`), the
retired `cameras1.json`, stray images and the 2024 `outputs/`.

## Known limitations

- The reading method assumes that snow is brighter than the stake and that the
  ROI is tightly fitted to the stake. Fog, night images, snow stuck to the stake
  and camera shifts all produce bad readings. The rolling median only removes
  single-reading spikes.
- A skipped camera's HTML page isn't regenerated, so it keeps showing the last
  good data. The page doesn't say that the data is stale.
- The SSH-tunnel fallback is fixed in code but untested, because no `ssh_*`
  variables are set in `.env`.
- If the camera's resolution or position changes, the ROI has to be
  recalibrated by hand, unless the camera has a `registration` block.
  Registration models shift, zoom and rotation, which covers small pan and
  tilt moves; a large change of viewing angle needs a new reference.

## Change history

- **2026-11-28**
  - Arapahoe Basin: switched to the new camera source and recalibrated for
    the new stake. Removed 9,303 frozen readings (2026-08-23 to 2026-11-28)
    that were taken from the stale image. The original file is in
    `backups/pre_docs_20261128/`.
  - The reader now skips stale images and isolates per-camera failures, and
    exits with code 1 when a camera fails.
  - Network calls now have timeouts (HTTP 30 s, SMTP 30 s, MySQL connect
    10 s).
  - Images are replaced atomically, and rejected downloads are logged.
  - SWE query: bound parameters, a correct UTC start time (it had a 2-digit
    year and used local time), DST-aware UTC-to-local conversion, a rebuilt
    SSH tunnel, and one-line logging of DB outages.
  - Config flags are parsed strictly (`"plot SWE": "False"` no longer
    counts as true). A missing `st_id` falls back to stake height instead of
    crashing. `description.html` uses a `{location}` placeholder.
  - Only the last 170 h of readings are processed. HTML pages are written
    atomically. Logs rotate at 5 MB and default to INFO, with `-v` for
    DEBUG.
  - Paths are resolved from the script location, so the `os.chdir` calls
    are gone and `.env` is loaded by its full path.
  - Phone numbers were removed from `sms_util.py`. `las_notified` is
    updated only after a successful send, and `contacts.json` is rewritten
    only when something changed. The SMS text no longer contains stray
    indentation.
  - The reader has a working `-c CAMERA` option.
  - Fixed: right after the 170 h window was added, A-Basin plotted empty
    stake height and 0 accumulation. With only 2 readings in the window, the
    3-reading median was NaN. The median now uses `min_periods=1`.
  - Unused files were moved to `archive/`, and the legacy keys were removed
    from `cameras.json`. Backups are in `backups/pre_fix4-7_20261128/`.
