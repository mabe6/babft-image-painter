"""Logging for BABFT Image Painter: an optional rotating log file plus the console."""
from __future__ import annotations

import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

# A long run writes about 1 MB; keep a few runs, never let the file grow forever.
LOG_FILE_BYTES = 5 * 1024 * 1024
LOG_BACKUPS = 2
LOG_FILE_NAME = "painter.log"

_file_handler: RotatingFileHandler | None = None


def setup_logging(log_dir: Path | None = None, level: int = logging.INFO,
                  enabled: bool = False) -> logging.Logger:
    """Set up the app's logger. The log *file* is off unless ``enabled``."""
    logger = logging.getLogger("babft_painter")
    logger.setLevel(level)
    global _file_handler
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()
    _file_handler = None
    # A windowed .exe has no console (sys.stdout is None).
    if sys.stdout is not None:
        console = logging.StreamHandler(sys.stdout)
        console.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
        logger.addHandler(console)
    logger.propagate = False
    if log_dir is not None:
        set_file_logging(log_dir, enabled)
    return logger


def set_file_logging(log_dir: Path, enabled: bool) -> Path | None:
    """Turn the rotating log file on or off; returns its path while it is on."""
    global _file_handler
    logger = logging.getLogger("babft_painter")
    if _file_handler is not None:
        logger.removeHandler(_file_handler)
        _file_handler.close()
        _file_handler = None
    if not enabled:
        return None
    log_dir.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(log_dir / LOG_FILE_NAME, maxBytes=LOG_FILE_BYTES,
                                  backupCount=LOG_BACKUPS, encoding="utf-8")
    handler.setFormatter(logging.Formatter(
        "%(asctime)s.%(msecs)03d | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S"))
    logger.addHandler(handler)
    _file_handler = handler
    return log_dir / LOG_FILE_NAME


def get_logger(name: str) -> logging.Logger:
    """Logger for one part of the app, e.g. ``get_logger("painting")``."""
    return logging.getLogger(f"babft_painter.{name}")
