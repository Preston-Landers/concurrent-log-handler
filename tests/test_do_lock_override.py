# ruff: noqa: INP001

"""Subclasses written before 0.9.32 can override _do_lock() and return None.

The method is private, but the workaround in Issue #90 replaced it. If emit()
took None for a nested call, it would never rotate or release the locks, and
every other thread and process would block.
"""

import logging
import threading
from pathlib import Path
from typing import Type

import portalocker
import pytest

from concurrent_log_handler import (
    ConcurrentRotatingFileHandler,
    ConcurrentTimedRotatingFileHandler,
)

TIMEOUT = 10  # seconds


class WrapsDoLock(ConcurrentRotatingFileHandler):
    def _do_lock(self) -> None:  # type: ignore[override]
        super()._do_lock()


class ReplacesDoLock(ConcurrentRotatingFileHandler):
    """Like the Issue #90 workaround. It does not know about _lock_depth."""

    def _do_lock(self) -> None:  # type: ignore[override]
        self._thread_lock.acquire()
        if self.is_locked:
            self._thread_lock.release()
            return
        if self.stream_lock is None or self.stream_lock.closed:
            self._open_lockfile()
        assert self.stream_lock is not None
        self._lock_stream_lock(self.stream_lock)
        self.is_locked = True


@pytest.mark.parametrize("timed", [False, True], ids=["size", "timed"])
@pytest.mark.parametrize("handler_class", [WrapsDoLock, ReplacesDoLock])
def test_do_lock_override_that_returns_none(
    tmp_path: Path,
    handler_class: Type[ConcurrentRotatingFileHandler],
    timed: bool,
) -> None:
    log_file = str(tmp_path / "app.log")
    inner = handler_class(log_file, maxBytes=1, backupCount=5)
    handler: logging.Handler = inner
    if timed:
        timed_handler = ConcurrentTimedRotatingFileHandler(
            log_file, when="H", maxBytes=1, backupCount=5
        )
        timed_handler.clh.close()
        timed_handler.clh = inner
        timed_handler.initialize_rollover_time()
        handler = timed_handler

    def write_and_close() -> None:
        # Call emit() directly, so that only _thread_lock can block us.
        handler.emit(logging.makeLogRecord({"msg": "C"}))
        handler.close()

    for msg in "AB":
        handler.emit(logging.makeLogRecord({"msg": msg}))

    # Another process could take the lock now.
    with open(inner.lockFilename, "r+") as lock_file:
        portalocker.lock(lock_file, portalocker.LOCK_EX | portalocker.LOCK_NB)
        portalocker.unlock(lock_file)

    thread = threading.Thread(target=write_and_close, daemon=True)
    thread.start()
    thread.join(TIMEOUT)
    if thread.is_alive():
        # Replace the locks, or logging.shutdown() hangs when pytest exits.
        inner._thread_lock = threading.RLock()
        pytest.fail("The locks were never released")

    assert inner.stream_lock is None, "close() was deferred with no write in progress"
    contents = [path.read_text().strip() for path in tmp_path.glob("app.log*")]
    assert sorted(contents) == ["A", "B", "C"], "The handler did not rotate"
