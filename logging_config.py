"""Logging for BABFT Image Painter: one rotating log file plus the console."""
from __future__ import annotations

import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

# A long run writes about 1 MB; keep a few runs, never let the file grow forever.
LOG_FILE_BYTES = 5 * 1024 * 1024
LOG_BACKUPS = 2


def setup_logging(log_dir: Path, level: int = logging.INFO) -> logging.Logger:
    """Send the app's log to ``log_dir/painter.log`` (rotated) and the console."""
    log_dir.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("babft_painter")
    logger.setLevel(level)
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()
    file_handler = RotatingFileHandler(log_dir / "painter.log", maxBytes=LOG_FILE_BYTES,
                                       backupCount=LOG_BACKUPS, encoding="utf-8")
    file_handler.setFormatter(logging.Formatter(
        "%(asctime)s.%(msecs)03d | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S"))
    logger.addHandler(file_handler)
    # A windowed .exe has no console (sys.stdout is None).
    if sys.stdout is not None:
        console = logging.StreamHandler(sys.stdout)
        console.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
        logger.addHandler(console)
    logger.propagate = False
    return logger


def get_logger(name: str) -> logging.Logger:
    """Logger for one part of the app, e.g. ``get_logger("painting")``."""
    return logging.getLogger(f"babft_painter.{name}")
