# ruff: noqa: INP001

"""Regression tests: logging from inside emit(), in the same thread.

A namer, a rotator, or a signal handler can log through a handler that is
already rotating or writing. The nested emit() released the file lock of the
outer one. In the timed handler it also started another rotation, which called
the namer again, until Python raised RecursionError.
"""

import gzip
import logging
import os
import time
from pathlib import Path
from typing import List, Union

import portalocker
import pytest

from concurrent_log_handler import (
    ConcurrentRotatingFileHandler,
    ConcurrentTimedRotatingFileHandler,
)

AnyHandler = Union[ConcurrentRotatingFileHandler, ConcurrentTimedRotatingFileHandler]


def _make_handler(
    kind: str, directory: Path, use_gzip: bool, keep_file_open: bool
) -> AnyHandler:
    log_file = str(directory / "app.log")
    if kind == "timed":
        return ConcurrentTimedRotatingFileHandler(
            log_file,
            when="H",
            backupCount=5,
            use_gzip=use_gzip,
            keep_file_open=keep_file_open,
        )
    return ConcurrentRotatingFileHandler(
        log_file,
        maxBytes=1,
        backupCount=5,
        use_gzip=use_gzip,
        keep_file_open=keep_file_open,
    )


def _inner(handler: AnyHandler) -> ConcurrentRotatingFileHandler:
    if isinstance(handler, ConcurrentTimedRotatingFileHandler):
        return handler.clh
    return handler


def _emit(handler: AnyHandler, msg: str) -> None:
    handler.handle(logging.LogRecord("t", logging.INFO, __file__, 1, msg, None, None))


def _make_rollover_due(handler: AnyHandler) -> None:
    """The size-based handler has maxBytes=1, so it is always due."""
    if isinstance(handler, ConcurrentTimedRotatingFileHandler):
        owns_lock = handler.clh._do_lock()
        try:
            handler.rolloverAt = int(time.time()) - 1
            handler.write_rollover_time()
        finally:
            if owns_lock:
                handler.clh._do_unlock()


def _file_is_locked(handler: AnyHandler) -> bool:
    """Try to lock from a fresh open, which competes like another process."""
    with open(_inner(handler).lockFilename, "r+") as lock_file:
        try:
            portalocker.lock(lock_file, portalocker.LOCK_EX | portalocker.LOCK_NB)
        except portalocker.exceptions.LockException:
            return True
        portalocker.unlock(lock_file)
        return False


def _records(directory: Path) -> List[str]:
    records: List[str] = []
    for path in directory.glob("app.log*"):
        data = path.read_bytes()
        if path.name.endswith(".gz"):
            data = gzip.decompress(data)
        records.extend(data.decode().split())
    return sorted(records)


@pytest.fixture
def errors(monkeypatch: pytest.MonkeyPatch) -> List[str]:
    """Collect the records that handlers failed to write."""
    failed: List[str] = []
    monkeypatch.setattr(
        logging.Handler, "handleError", lambda _self, r: failed.append(r.getMessage())
    )
    return failed


@pytest.mark.parametrize("keep_file_open", [True, False], ids=["keep", "reopen"])
@pytest.mark.parametrize("kind", ["size", "timed"])
def test_close_from_namer(
    tmp_path: Path, errors: List[str], kind: str, keep_file_open: bool
) -> None:
    """A reentrant close must leave the rotation and write under the file lock."""
    handler = _make_handler(kind, tmp_path, False, keep_file_open)
    inner = _inner(handler)
    _emit(handler, "first")
    _make_rollover_due(handler)
    locked: List[bool] = []

    def namer(name: str) -> str:
        handler.namer = None
        handler.close()
        _emit(handler, "nested")
        locked.append(_file_is_locked(handler))
        return name

    handler.namer = namer
    _emit(handler, "second")
    assert locked == [True]
    assert not _file_is_locked(handler)
    assert inner.stream is None
    assert inner.stream_lock is None
    assert errors == []
    assert _records(tmp_path) == ["first", "nested", "second"]


@pytest.mark.parametrize("keep_file_open", [True, False], ids=["keep", "reopen"])
@pytest.mark.parametrize("use_gzip", [False, True], ids=["plain", "gzip"])
@pytest.mark.parametrize(
    ("kind", "hook"), [("size", "namer"), ("timed", "namer"), ("timed", "rotator")]
)
def test_logging_from_rotation_hook(  # noqa: PLR0913, PLR0917
    tmp_path: Path,
    errors: List[str],
    kind: str,
    hook: str,
    use_gzip: bool,
    keep_file_open: bool,
) -> None:
    handler = _make_handler(kind, tmp_path, use_gzip, keep_file_open)
    nested: List[str] = []
    locked: List[bool] = []

    def log_nested() -> None:
        nested.append(f"nested{len(nested)}")
        _emit(handler, nested[-1])
        locked.append(_file_is_locked(handler))

    def namer(name: str) -> str:
        log_nested()
        return name

    def rotator(source: str, dest: str) -> None:
        log_nested()
        os.rename(source, dest)
        log_nested()

    _emit(handler, "first")
    _make_rollover_due(handler)
    if hook == "namer":
        handler.namer = namer
    else:
        handler.rotator = rotator
    _emit(handler, "second")
    handler.namer = None
    handler.rotator = None
    _emit(handler, "third")
    assert not _file_is_locked(handler)
    handler.close()

    assert errors == []
    assert locked
    assert all(locked), "The nested call released the file lock"
    assert _records(tmp_path) == sorted(["first", "second", "third", *nested])


@pytest.mark.parametrize("keep_file_open", [True, False], ids=["keep", "reopen"])
@pytest.mark.parametrize("kind", ["size", "timed"])
def test_logging_during_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    errors: List[str],
    kind: str,
    keep_file_open: bool,
) -> None:
    """For example, a signal handler that logs. It must not close, rotate, or
    unlock the file that the outer call is about to write to.
    """
    handler = _make_handler(kind, tmp_path, False, keep_file_open)
    inner = _inner(handler)
    _emit(handler, "first")
    open_stream = inner.do_open
    locked: List[bool] = []

    class InterruptedStream:
        """Logs a nested record just before the outer record is written."""

        def __init__(self) -> None:
            self.stream = open_stream()

        def write(self, msg: str) -> None:
            if msg.startswith("second"):
                _make_rollover_due(handler)
                _emit(handler, "nested")
                locked.append(_file_is_locked(handler))
            self.stream.write(msg)

        def __getattr__(self, name: str) -> object:
            return getattr(self.stream, name)

    inner._close()
    monkeypatch.setattr(inner, "do_open", lambda *_args: InterruptedStream())
    _emit(handler, "second")
    handler.close()

    assert errors == []
    assert locked == [True], "The nested call released the file lock"
    assert _records(tmp_path) == ["first", "nested", "second"]


@pytest.mark.parametrize("use_gzip", [False, True], ids=["plain", "gzip"])
@pytest.mark.parametrize("when", ["before", "after"])
def test_logging_around_size_rotation_rename(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    errors: List[str],
    when: str,
    use_gzip: bool,
) -> None:
    """For example, a signal handler that logs after doRollover() closed the
    stream. The nested record reopens the stream on the file that is about to
    be rotated. The outer record must not follow it there.
    """
    handler = _make_handler("size", tmp_path, use_gzip, True)
    _emit(handler, "first")
    rename = os.rename

    def interrupted_rename(source: str, dest: str) -> None:
        rotates_log = source == handler.baseFilename
        if rotates_log and when == "before":
            _emit(handler, "nested")
        rename(source, dest)
        if rotates_log and when == "after":
            _emit(handler, "nested")

    with monkeypatch.context() as patch:
        patch.setattr(os, "rename", interrupted_rename)
        _emit(handler, "second")
    handler.close()

    assert errors == []
    current = (tmp_path / "app.log").read_text().split()
    assert current == (["second"] if when == "before" else ["nested", "second"])
    assert _records(tmp_path) == ["first", "nested", "second"]
