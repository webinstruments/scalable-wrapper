import os
import sys
from pathlib import Path
from loguru import logger

LOG_DIR = Path("slogs")
LOG_DIR.mkdir(parents=True, exist_ok=True)

logger.remove()
logger.add(
    sys.stderr,
    level=os.getenv("LOGURU_LEVEL", "INFO").upper(),
    format="<green>{time:YYYY-MM-DD HH:mm:ss}</green> | <level>{level: <8}</level> | <cyan>{module}</cyan>:<cyan>{function}</cyan> - <level>{message}</level>",
)
logger.add(
    LOG_DIR / "sc_broker.log",
    level="DEBUG",
    rotation="00:00",
    retention="1 day",
    encoding="utf-8",
    format="{time:YYYY-MM-DD HH:mm:ss.SSS} | {level: <8} | {module}:{function}:{line} - {message}",
)
logger.add(
    LOG_DIR / "sc_broker_error.log",
    level="WARNING",
    rotation="00:00",
    retention="1 day",
    encoding="utf-8",
    format="{time:YYYY-MM-DD HH:mm:ss.SSS} | {level: <8} | {module}:{function}:{line} - {message}",
)
