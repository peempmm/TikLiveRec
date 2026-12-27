"""Logging setup with console and rotating file handlers."""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Optional

LOG = logging.getLogger("tikliverec")


def setup_logging(
    level: int = logging.INFO,
    log_dir: Optional[Path] = None,
    filename: str = "bot.log",
) -> None:
    """Configure root/bot logging with optional rotating file output."""
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    root = logging.getLogger()
    root.setLevel(level)

    if not root.handlers:
        console = logging.StreamHandler()
        console.setFormatter(fmt)
        root.addHandler(console)

    if log_dir is not None:
        try:
            log_dir.mkdir(parents=True, exist_ok=True)
            log_path = log_dir / filename
            already = any(
                isinstance(h, RotatingFileHandler)
                and getattr(h, "baseFilename", "") == str(log_path)
                for h in root.handlers
            )
            if not already:
                fh = RotatingFileHandler(
                    log_path,
                    maxBytes=10 * 1024 * 1024,
                    backupCount=5,
                    encoding="utf-8",
                )
                fh.setFormatter(fmt)
                root.addHandler(fh)
        except OSError as exc:
            LOG.warning("could not initialize file logger in %s: %s", log_dir, exc)

    # Keep noisy libraries quieter by default.
    logging.getLogger("telethon").setLevel(logging.WARNING)
    logging.getLogger("aiohttp").setLevel(logging.WARNING)
