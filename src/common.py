"""
Helpers shared by ``image_download.py`` and ``read_plot_snowstakes.py``:
project paths, config-value parsing, atomic file writes and logging setup.
"""
import logging
import logging.handlers
import os
from pathlib import Path

# src/ (this file's folder). Relative paths in cameras.json ("../data/...")
# are relative to it, regardless of the directory the script is run from.
SRC_DIR = Path(__file__).resolve().parent
PROJECT_DIR = SRC_DIR.parent
DATA_DIR = PROJECT_DIR / "data"
LOG_DIR = PROJECT_DIR / "log"

# Log files rotate at this size; this many old files are kept (.1, .2, ...).
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUP_COUNT = 3


def src_path(path):
    """Return ``path`` as a string, resolved against ``src/`` if relative."""
    return os.path.normpath(os.path.join(SRC_DIR, path))


def as_bool(value):
    """
    Interpret a config value as a boolean.

    Accepts JSON booleans and numbers, and the strings "true"/"false",
    "yes"/"no", "1"/"0" in any case. ``None`` and "" count as False.
    Raises ``ValueError`` for anything else, rather than silently treating
    a string such as "False" as true.
    """
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        v = value.strip().lower()
        if v in ("true", "yes", "1"):
            return True
        if v in ("false", "no", "0", ""):
            return False
    raise ValueError(f"Not a boolean config value: {value!r}")


def atomic_write_text(path, text):
    """
    Write ``text`` to a temp file next to ``path``, then rename it over
    ``path``, so readers (cron runs, the web server) never see a partial file.
    """
    path = str(path)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def setup_logging(log_name, verbose=False):
    """
    Log to ``log/<log_name>`` with size-based rotation.

    Level is INFO, or DEBUG when ``verbose``. Library debug output
    (urllib3, matplotlib, etc.) is kept at WARNING so it doesn't flood the log.
    """
    LOG_DIR.mkdir(exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(
        LOG_DIR / log_name, maxBytes=LOG_MAX_BYTES,
        backupCount=LOG_BACKUP_COUNT, encoding="utf-8")
    handler.setFormatter(
        logging.Formatter("%(asctime)s - %(levelname)s:%(message)s"))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    for noisy in ("urllib3", "paramiko", "sshtunnel", "PIL", "matplotlib"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
