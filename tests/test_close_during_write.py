# ruff: noqa: INP001

"""Regression tests for Issue #92: close() while a write is in progress.

close() cleared ``is_locked`` and ``stream_lock`` without waiting for the
writer. ``_do_unlock()`` then skipped the release of ``_thread_lock``, and
every other thread that logged through the handler blocked forever.
"""

import logging
import threading
import weakref
from io import TextIOWrapper
from pathlib import Path
from typing import Callable, Generator, List, Union

import pytest

from concurrent_log_handler import (
    ConcurrentRotatingFileHandler,
    ConcurrentTimedRotatingFileHandler,
)

TIMEOUT = 10  # seconds

AnyHandler = Union[ConcurrentRotatingFileHandler, ConcurrentTimedRotatingFileHandler]


def _inner(handler: AnyHandler) -> ConcurrentRotatingFileHandler:
    """Return the handler that owns the locks and does the writes."""
    if isinstance(handler, ConcurrentTimedRotatingFileHandler):
        return handler.clh
    return handler


test_done = threading.Event()


@pytest.fixture(autouse=True)
def _end_threads() -> Generator[None, None, None]:
    """Let the writer threads exit, so that later tests can fork() safely."""
    test_done.clear()
    before = set(threading.enumerate())
    yield
    test_done.set()
    for thread in set(threading.enumerate()) - before:
        thread.join(1)


@pytest.fixture(params=["size", "timed"])
def handler(
    request: pytest.FixtureRequest, tmp_path: Path
) -> Generator[AnyHandler, None, None]:
    log_file = str(tmp_path / "app.log")
    new_handler: AnyHandler
    if request.param == "timed":
        new_handler = ConcurrentTimedRotatingFileHandler(log_file, when="midnight")
    else:
        new_handler = ConcurrentRotatingFileHandler(log_file)
    yield new_handler
    # If a test failed, a blocked thread can still hold these locks. Replace
    # them, or logging.shutdown() hangs when pytest exits.
    inner = _inner(new_handler)
    new_handler.createLock()
    inner.createLock()
    inner._thread_lock = threading.RLock()


def _emit(handler: AnyHandler, msg: str) -> None:
    handler.handle(logging.LogRecord("t", logging.INFO, __file__, 1, msg, None, None))


def _start(target: Callable[..., None], *args: object) -> threading.Thread:
    """Start a daemon thread, so that a deadlock fails the test and not the run."""
    thread = threading.Thread(target=target, args=args, daemon=True)
    thread.start()
    return thread


def _run_during_write(
    handler: AnyHandler, monkeypatch: pytest.MonkeyPatch, action: Callable[[], None]
) -> None:
    """Write "first" in a thread, and call *action* there before the write."""
    inner = _inner(handler)
    do_write = inner.do_write

    def patched(msg: str) -> None:
        if msg == "first":
            action()
        do_write(msg)

    monkeypatch.setattr(inner, "do_write", patched)
    done = threading.Event()

    def write() -> None:
        _emit(handler, "first")
        done.set()
        # Stay alive, like a server's worker thread. The next thread could get
        # the ID of a dead one, and then an RLock that leaked lets it in.
        test_done.wait()

    _start(write)
    assert done.wait(TIMEOUT), "The writer is blocked"


def _assert_another_thread_can_log(handler: AnyHandler) -> None:
    thread = _start(_emit, handler, "second")
    thread.join(TIMEOUT)
    assert not thread.is_alive(), "_thread_lock was never released"
    lines = Path(handler.baseFilename).read_text().splitlines()
    assert lines == ["first", "second"]
    handler.close()


@pytest.mark.parametrize("use_shutdown", [False, True], ids=["close", "shutdown"])
def test_close_from_another_thread_waits_for_write(
    handler: AnyHandler, monkeypatch: pytest.MonkeyPatch, use_shutdown: bool
) -> None:
    """dictConfig() calls logging.shutdown(), which closes the inner handler of
    the timed handler directly.
    """
    inner = _inner(handler)
    closers: List[threading.Thread] = []

    def close() -> None:
        if use_shutdown:
            logging.shutdown([weakref.ref(handler), weakref.ref(inner)])
        else:
            handler.close()

    def close_in_thread() -> None:
        closers.append(_start(close))
        closers[0].join(0.2)
        assert closers[0].is_alive(), "close() did not wait for the write"
        assert inner.is_locked

    _run_during_write(handler, monkeypatch, close_in_thread)
    closers[0].join(TIMEOUT)
    assert not closers[0].is_alive(), "close() is blocked"
    _assert_another_thread_can_log(handler)


def test_close_from_the_writing_thread(
    handler: AnyHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """For example, a signal handler that calls logging.shutdown()."""
    inner = _inner(handler)
    attempted = threading.Event()
    finished = threading.Event()
    acquired: List[bool] = []

    def compete() -> None:
        # Probe the lock without relying on the scheduler to run us in time.
        acquired.append(inner._thread_lock.acquire(blocking=False))
        if acquired[0]:
            inner._thread_lock.release()
        attempted.set()
        # Direct emit() relies on _thread_lock alone for serialization.
        handler.emit(logging.makeLogRecord({"msg": "competing"}))
        finished.set()
        test_done.wait()

    def close_during_write() -> None:
        handler.close()
        _start(compete)
        attempted.wait(TIMEOUT)

    _run_during_write(handler, monkeypatch, close_during_write)
    assert acquired == [False], "close() released the writer's thread lock"
    assert finished.wait(TIMEOUT), "The competing writer is blocked"
    assert inner._thread_lock.acquire(timeout=TIMEOUT)
    inner._thread_lock.release()
    assert Path(handler.baseFilename).read_text().splitlines() == ["first", "competing"]
    handler.close()


def test_close_during_lock_acquisition(
    handler: AnyHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A signal can arrive before _do_lock() sets is_locked."""
    inner = _inner(handler)
    lock = inner._lock_stream_lock
    still_open: List[bool] = []

    def interrupted_lock(stream: TextIOWrapper) -> None:
        lock(stream)
        handler.close()
        still_open.append(not stream.closed)

    with monkeypatch.context() as patch:
        patch.setattr(inner, "_lock_stream_lock", interrupted_lock)
        _emit(handler, "first")
    assert still_open == [True]
    assert inner.stream_lock is None
    assert not inner.is_locked
    _assert_another_thread_can_log(handler)


def test_shutdown_from_the_writing_thread(
    handler: AnyHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """shutdown() closes both the timed handler and its inner handler."""
    inner = _inner(handler)
    closed: List[logging.Handler] = []
    close = logging.Handler.close

    def track_close(target: logging.Handler) -> None:
        if target is handler or target is inner:
            closed.append(target)
        close(target)

    def shutdown() -> None:
        logging.shutdown([weakref.ref(handler), weakref.ref(inner)])
        assert not closed, "Base close ran while the writer still held the locks"

    monkeypatch.setattr(logging.Handler, "close", track_close)
    _run_during_write(handler, monkeypatch, shutdown)
    assert closed == ([inner] if inner is handler else [inner, handler])
    assert inner.stream is None
    assert inner.stream_lock is None
    _assert_another_thread_can_log(handler)


def test_close_during_failed_write(
    handler: AnyHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The deferred close must also run when the write raises."""
    inner = _inner(handler)
    errors: List[str] = []

    def fail(msg: str) -> None:
        handler.close()
        raise OSError(msg)

    with monkeypatch.context() as patch:
        patch.setattr(inner, "do_write", fail)
        patch.setattr(handler, "handleError", lambda r: errors.append(r.getMessage()))
        _emit(handler, "failed")
    assert errors == ["failed"]
    assert inner.stream_lock is None
    _emit(handler, "first")
    _assert_another_thread_can_log(handler)


def test_failed_lock_does_not_release_another_threads_lock(
    handler: AnyHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If _do_lock() fails, emit() must not call _do_unlock()."""
    inner = _inner(handler)
    monkeypatch.setattr(handler, "handleError", lambda _record: None)

    def fail() -> None:
        raise RuntimeError("Cannot acquire lock")

    def log_in_thread_without_lock() -> None:
        with monkeypatch.context() as patch:
            patch.setattr(inner, "_do_lock", fail)
            # Call emit() directly, because the writer holds the handler lock.
            record = logging.LogRecord("t", logging.INFO, "", 1, "lost", None, None)
            thread = _start(handler.emit, record)
            thread.join(TIMEOUT)
        assert inner.is_locked, "Another thread released the lock"

    _run_during_write(handler, monkeypatch, log_in_thread_without_lock)
    _assert_another_thread_can_log(handler)


def test_close_leaves_reopened_stream_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After close() releases _thread_lock, a new write can reopen the stream.
    FileHandler.close() would then close it during that write. The timed handler
    is at risk, because its emit() does not hold the inner handler's own lock.
    """
    handler = ConcurrentTimedRotatingFileHandler(
        str(tmp_path / "app.log"), when="midnight"
    )
    inner = handler.clh
    stream_reopened = threading.Event()
    still_open: List[bool] = []

    # FileHandler.close() needs this lock, so it would wait here.
    inner.acquire()
    closer = _start(inner.close)
    closer.join(0.2)

    def finish_close_during_write() -> None:
        inner.stream = inner.do_open()
        stream_reopened.set()
        closer.join(TIMEOUT)
        assert not closer.is_alive(), "close() is blocked"
        still_open.append(inner.stream is not None and not inner.stream.closed)

    writer = _start(
        lambda: _run_during_write(handler, monkeypatch, finish_close_during_write)
    )
    assert stream_reopened.wait(TIMEOUT)
    inner.release()
    writer.join(TIMEOUT)
    assert still_open == [True]
    handler.close()


def test_repeated_close_does_not_lose_records(
    handler: AnyHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """close() must not close a stream that a new write has just reopened."""
    errors: List[str] = []
    monkeypatch.setattr(handler, "handleError", lambda r: errors.append(r.getMessage()))
    expected = [str(number) for number in range(5000)]

    def write() -> None:
        for msg in expected:
            _emit(handler, msg)

    writer = _start(write)
    while writer.is_alive():
        closer = _start(_inner(handler).close)
        closer.join(TIMEOUT)
        assert not closer.is_alive(), "close() is blocked"
    handler.close()

    assert errors == []
    assert Path(handler.baseFilename).read_text().splitlines() == expected
