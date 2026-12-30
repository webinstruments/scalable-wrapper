import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Set
from zoneinfo import ZoneInfo

from loguru import logger

# Zentrale Loguru Sink-Konfiguration (identisch zu broker_utils, damit send_*.py ebenfalls in slogs schreiben)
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

RESULTS_DIR = Path("sresults")
NOTI_LOG_DIR = Path("snoti")
LOCAL_TZ = ZoneInfo("Europe/Vienna")
TERMUX_NOTI_BIN = "/data/data/com.termux/files/usr/bin/termux-notification"
SEPARATOR = "\n--------\n"

_INITIALIZED_LOGS: Set[Path] = set()


def get_json_path(script_file: str) -> Path:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    stem = Path(script_file).stem.removeprefix("send_")
    return RESULTS_DIR / f"{stem}.json"


def log_notification(script_file: str, title: str, content: str) -> None:
    date_folder = datetime.now(LOCAL_TZ).strftime("%Y%m%d")
    target_dir = NOTI_LOG_DIR / date_folder
    target_dir.mkdir(parents=True, exist_ok=True)

    script_name = Path(script_file).stem.removeprefix("send_")
    log_file = target_dir / script_name

    entry = f"[{title}]\n{content}"
    if log_file not in _INITIALIZED_LOGS:
        # Erster Schreibvorgang in diesem Skriptlauf: Datei neu erstellen
        with open(log_file, "w", encoding="utf-8") as f:
            f.write(entry)
        _INITIALIZED_LOGS.add(log_file)
        logger.debug(f"Notification-Log erstellt: {log_file} [{title}]")
    else:
        # Weitere Blöcke im selben Skriptlauf mit Separator anhängen
        with open(log_file, "a", encoding="utf-8") as f:
            f.write(SEPARATOR + entry)
        logger.debug(f"Notification-Log ergänzt: {log_file} [{title}]")


def send_notification(
    script_file: str,
    noti_id: str,
    title: str,
    content: str,
    log_content: bool = True,
) -> None:
    logger.info(f"Sende Termux-Notification [{noti_id}]: {title} -> {content}")
    subprocess.run(
        [
            TERMUX_NOTI_BIN,
            "--id", noti_id,
            "--title", title,
            "--content", content,
        ],
        check=True,
    )
    if log_content:
        log_notification(script_file, title, content)
