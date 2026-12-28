"""Per-provider asyncio locks and the shared audit/dry-run advisory lock."""

import asyncio
import fcntl
import os
import threading
from pathlib import Path

_guard = threading.Lock()
_locks: dict[int, dict[str, asyncio.Lock]] = {}
JOB_LOCK_NAME = ".job.lock"


def provider_lock(provider: str) -> asyncio.Lock:
    """Return the lock for one provider on the running event loop.

    A lock is bound to the loop that acquires it, so each loop gets its own.
    """
    loop = asyncio.get_running_loop()
    with _guard:
        current = _locks.setdefault(id(loop), {})
        lock = current.get(provider)
        if lock is None:
            lock = asyncio.Lock()
            current[provider] = lock
        return lock


def try_acquire_job_lock(directory: Path) -> int | None:
    """Non-blocking exclusive lock shared by audit and dry-run jobs.

    One process may hold it. Callers treat a running row as abandoned only
    after this lock is acquired, so a live job is never failed by a restart
    recovery in another process.
    """
    directory.mkdir(parents=True, exist_ok=True)
    fd = os.open(directory / JOB_LOCK_NAME, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    except Exception:
        os.close(fd)
        raise
    return fd


def release_job_lock(fd: int | None) -> None:
    if fd is None:
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)
