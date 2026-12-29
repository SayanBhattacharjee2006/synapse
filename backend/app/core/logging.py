import os
from pathlib import Path
import sys

from loguru import logger

from app.core.config import settings


def configure_logging():
    # remove default logger
    logger.remove()

    is_production = settings.APP_ENV.lower() in {"production", "prod"}
    if is_production:
        log_level = os.getenv("LOG_LEVEL", "INFO").upper()
        logger.add(
            sys.stdout,
            format=(
                "{time:YYYY-MM-DD HH:mm:ss.SSS} | "
                "{level:<8} | "
                "{name}:{function}:{line} | "
                "{message} | "
                "{extra}"
            ),
            level=log_level,
            colorize=False,
        )
        return

    Path("log").mkdir(exist_ok=True)

    # Logger configuration 1 for development
    logger.add(
        sys.stdout,
        format=(
            "<green>{time:YYYY-MM-DD HH:mm:ss.SSS}</green> | "
            "<level>{level:<8}</level> | "
            "<cyan>{name}</cyan>:<cyan>{function}</cyan>:<cyan>{line}</cyan> | "
            "<level>{message}</level> |"
            "<magenta>{extra}</magenta>"
        ),
        level="DEBUG",
        colorize=True,
    )
    # Logger configuration 2 for local structured log files
    logger.add(
        "log/synapse_{time}.log",
        format="{message}",
        rotation="25 MB",
        compression="zip",
        serialize=True,
        retention="5 days",
        level="INFO",
    )

    # Logger configuration 3 for error handling
    logger.add(
        "log/synapse_error_{time}.log",
        format="{message}",
        rotation="30 MB",
        compression="zip",
        serialize=True,
        retention="15 days",
        level="WARNING",
    )


__all__ = ["logger", "configure_logging"]
