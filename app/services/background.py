"""
Start the folder watcher and scheduler in exactly one process.

Several web workers each running their own scheduler would upload the same
video twice, so the first process takes a lock file and the others serve only.
"""

from __future__ import annotations

import atexit
import logging
import os
from pathlib import Path

from app.services.folder_monitor import folder_monitor
from app.services.scheduler_service import scheduler_service
from app.services.upload_service import recover_interrupted_jobs

logger = logging.getLogger(__name__)

_lock_handle = None


def _acquire_lock(path: Path) -> bool:
    global _lock_handle
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a+")
    try:
        if os.name == "nt":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return False
    _lock_handle = handle  # held until the process exits
    return True


def start_background_services(app) -> bool:
    if not _acquire_lock(Path(app.config["BASE_DIR"]) / "instance" / "background.lock"):
        logger.warning("Another process already runs the background services; not starting a second set.")
        return False
    with app.app_context():
        recovered = recover_interrupted_jobs()
        if recovered:
            logger.warning("Recovered %d upload job(s) interrupted by a restart.", recovered)
    folder_monitor.start(app)
    atexit.register(folder_monitor.stop)
    scheduler_service.start(app)
    atexit.register(scheduler_service.stop)
    return True
