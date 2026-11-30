"""Privacy-limited local diagnostics. Never write CLI output or vault data here."""
import logging
import os
from logging.handlers import RotatingFileHandler
from pathlib import Path


def _path():
    base = os.environ.get("LOCALAPPDATA")
    root = Path(base) if base else Path.home() / "AppData" / "Local"
    return root / "ProtonPassDuplicateManager" / "logs" / "app.log"


LOG_PATH = _path()
_logger = logging.getLogger("proton_pass_duplicate_manager")
_logger.setLevel(logging.INFO)
_logger.propagate = False
if not _logger.handlers:
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(LOG_PATH, maxBytes=1_000_000, backupCount=3,
                                      encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        _logger.addHandler(handler)
    except OSError:
        pass


def event(name, *, stage=None, duration_ms=None, result=None, return_code=None,
          exception_type=None, version=None, item_count=None, group_count=None):
    """Only write bounded, explicitly selected diagnostic fields."""
    fields = []
    for key, value in (("stage", stage), ("duration_ms", duration_ms),
                       ("result", result), ("return_code", return_code),
                       ("exception_type", exception_type), ("version", version)):
        if value is not None:
            fields.append(f"{key}={str(value)[:80]}")
    for key, value in (("item_count", item_count), ("group_count", group_count)):
        if value is not None and isinstance(value, int) and 0 <= value <= 10_000_000:
            fields.append(f"{key}={value}")
    try:
        _logger.info("%s%s", str(name)[:80], " " + " ".join(fields) if fields else "")
    except Exception:
        pass

