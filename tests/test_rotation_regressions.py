# ruff: noqa: INP001

"""Regression tests for rotation edge cases found in the 0.9.30 review.

* A failed gzip (for example, disk full) leaves a rotated file uncompressed.
  The next rotation must keep that file, not delete or overwrite it.
* Turning use_gzip off and on again must not lose newer backups (Issue #93).
* The stale-handle check runs once per emit(), not twice.
* ConcurrentTimedRotatingFileHandler has a class docstring.
"""

import errno
import gzip
import itertools
import logging
import os
import time
from pathlib import Path
from typing import Dict, List, Tuple

import pytest

from concurrent_log_handler import (
    ConcurrentRotatingFileHandler,
    ConcurrentTimedRotatingFileHandler,
)


def _make_logger(name: str, handler: logging.Handler) -> logging.Logger:
    logger = logging.getLogger(name)
    logger.handlers.clear()
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    return logger


def _records_on_disk(directory: Path, markers: List[str]) -> List[str]:
    """Return the markers found in any log file in *directory*, compressed or not."""
    found = set()
    for path in directory.iterdir():
        if not path.name.startswith("app.log"):
            continue
        if path.name.endswith(".gz"):
            with gzip.open(path) as gz_file:
                data = gz_file.read()
        else:
            data = path.read_bytes()
        found.update(m for m in markers if m.encode() in data)
    return sorted(found)


def _fail_gzip(*_args: object, **_kwargs: object) -> None:
    raise OSError(errno.ENOSPC, "No space left on device")


def _force_timed_rollover(handler: ConcurrentTimedRotatingFileHandler, at: int) -> None:
    """Persist a past rollover time, so the next write rotates."""
    handler.clh._do_lock()
    try:
        handler.rolloverAt = at
        handler.write_rollover_time()
    finally:
        handler.clh._do_unlock()


def test_failed_gzip_backup_is_kept_on_next_rotation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    """After a failed gzip, "app.log.1" is uncompressed. The rotation chain
    only looked for ".N.gz", so the next rotation deleted "app.log.1" even
    though backupCount allowed more files.
    """
    handler = ConcurrentRotatingFileHandler(
        str(tmp_path / "app.log"), maxBytes=100, backupCount=5, use_gzip=True
    )
    logger = _make_logger(f"clh.gzfail.{request.node.name}", handler)
    padding = "x" * 120
    try:
        logger.info("record-A %s", padding)
        with monkeypatch.context() as patch:
            patch.setattr(gzip, "open", _fail_gzip)
            logger.info("record-B %s", padding)  # Rotation 1: gzip fails.
        logger.info("record-C %s", padding)  # Rotation 2.
    finally:
        handler.close()
        logger.handlers.clear()

    markers = ["record-A", "record-B", "record-C"]
    assert _records_on_disk(tmp_path, markers) == markers, sorted(
        p.name for p in tmp_path.iterdir()
    )


def _backups(directory: Path) -> Dict[str, str]:
    """Map each backup's suffix to its content."""
    result = {}
    for path in directory.glob("app.log.*"):
        data = path.read_bytes()
        if path.name.endswith(".gz"):
            data = gzip.decompress(data)
        result[path.name[len("app.log.") :]] = data.decode().strip()
    return result


def _write_records(
    directory: Path, records: str, use_gzip: bool, backup_count: int = 3
) -> None:
    """Write one-letter records. Each one rotates out the record before it."""
    handler = ConcurrentRotatingFileHandler(
        str(directory / "app.log"),
        maxBytes=1,
        backupCount=backup_count,
        use_gzip=use_gzip,
    )
    logger = _make_logger("clh.gzip_toggle", handler)
    try:
        for record in records:
            logger.info(record)
            _set_mtimes(directory)
    finally:
        handler.close()
        logger.handlers.clear()


def _set_mtimes(directory: Path) -> None:
    """Date each file by its record, so that a coarse clock cannot cause ties."""
    for path in directory.glob("app.log*"):
        data = path.read_bytes()
        if path.name.endswith(".gz"):
            data = gzip.decompress(data)
        os.utime(path, (1_000_000 + data[0], 1_000_000 + data[0]))


def test_gzip_off_then_on_keeps_newest_backups(tmp_path: Path) -> None:
    """Issue #93: "app.log.1" and "app.log.1.gz" both existed. The rotation
    moved only the .gz file and then deleted the newer plain file.
    """
    _write_records(tmp_path, "ABCDE", use_gzip=True)
    _write_records(tmp_path, "F", use_gzip=False)
    assert _backups(tmp_path) == {"1": "E", "1.gz": "D", "2.gz": "C", "3.gz": "B"}

    _write_records(tmp_path, "G", use_gzip=True)
    assert _backups(tmp_path) == {"1.gz": "F", "2": "E", "3.gz": "D"}

    _write_records(tmp_path, "HIJ", use_gzip=True)
    assert _backups(tmp_path) == {"1.gz": "I", "2.gz": "H", "3.gz": "G"}


def test_gzip_on_after_long_time_off_keeps_newest_backups(tmp_path: Path) -> None:
    """If every slot holds both forms, the plain files are the newest here."""
    _write_records(tmp_path, "ABCDE", use_gzip=True)
    _write_records(tmp_path, "FGH", use_gzip=False)
    assert sorted(_backups(tmp_path)) == ["1", "1.gz", "2", "2.gz", "3", "3.gz"]

    _write_records(tmp_path, "I", use_gzip=True)
    assert _backups(tmp_path) == {"1.gz": "H", "2": "G", "3": "F"}


def test_repeated_gzip_toggles_keep_newest_backups(tmp_path: Path) -> None:
    """A plain file can be older than the .gz file in a lower slot."""
    _write_records(tmp_path, "AB", use_gzip=False)
    _write_records(tmp_path, "C", use_gzip=True)
    _write_records(tmp_path, "D", use_gzip=False)
    assert _backups(tmp_path) == {"1": "C", "1.gz": "B", "2": "A"}

    _write_records(tmp_path, "E", use_gzip=True)
    assert _backups(tmp_path) == {"1.gz": "D", "2": "C", "3.gz": "B"}


def test_all_gzip_toggle_sequences_keep_newest_backups(tmp_path: Path) -> None:
    """After each rotation with use_gzip, exactly the newest backups remain."""
    records = "ABCDEFGH"
    for number, flags in enumerate(itertools.product([False, True], repeat=7)):
        directory = tmp_path / str(number)
        directory.mkdir()
        for index, use_gzip in enumerate((False, *flags)):
            _write_records(directory, records[index], use_gzip=use_gzip)
            if use_gzip:
                expected = sorted(records[max(0, index - 3) : index])
                assert sorted(_backups(directory).values()) == expected, flags


def test_backups_after_a_gap_are_kept(tmp_path: Path) -> None:
    """Do not delete a file in the last slot while a lower slot is free."""
    (tmp_path / "app.log").write_text("D\n")
    (tmp_path / "app.log.1").write_text("C\n")
    (tmp_path / "app.log.4").write_text("B\n")
    (tmp_path / "app.log.4.gz").write_bytes(gzip.compress(b"A\n"))

    _write_records(tmp_path, "E", use_gzip=True, backup_count=4)
    assert _backups(tmp_path) == {"1.gz": "D", "2": "C", "4": "B", "4.gz": "A"}


@pytest.mark.parametrize("use_gzip", [False, True])
def test_empty_slot_ends_the_shift(tmp_path: Path, use_gzip: bool) -> None:
    """A backup after an empty slot stays where it is."""
    ext = ".gz" if use_gzip else ""
    _write_records(tmp_path, "ABCD", use_gzip=use_gzip)
    (tmp_path / f"app.log.2{ext}").unlink()

    _write_records(tmp_path, "E", use_gzip=use_gzip)
    assert _backups(tmp_path) == {f"1{ext}": "D", f"2{ext}": "C", f"3{ext}": "A"}


@pytest.mark.parametrize(
    "settings",
    [
        (True, False, True),
        (False, True, False),
        (True, True, True),
        (False, False, False),
    ],
    ids=["off-then-on", "on-then-off", "gzip", "plain"],
)
def test_timed_retention_within_one_period(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, settings: Tuple[bool, bool, bool]
) -> None:
    """Each size rotation must sort after the previous one, even after cleanup
    frees the original name and even across restarts with different settings.
    """
    monkeypatch.setattr(
        ConcurrentTimedRotatingFileHandler,
        "_get_current_time",
        lambda _self: 1_735_689_600,
    )
    records = "ABCDEFGHIJKLMN"
    for use_gzip, indices in zip(settings, (range(4), range(4, 9), range(9, 14))):
        handler = ConcurrentTimedRotatingFileHandler(
            str(tmp_path / "app.log"),
            when="H",
            utc=True,
            maxBytes=1,
            backupCount=3,
            use_gzip=use_gzip,
        )
        logger = logging.Logger("timed")
        logger.addHandler(handler)
        try:
            for index in indices:
                record = records[index]
                logger.info(record)
                backups = _backups(tmp_path)
                expected = records[max(0, index - handler.backupCount) : index]
                assert sorted(backups.values()) == list(expected)
                assert (tmp_path / "app.log").read_text().strip() == record
                if index:
                    suffix = "2025-01-01_00" + (f".{index - 1}" if index > 1 else "")
                    assert backups[suffix + (".gz" if use_gzip else "")] == expected[-1]
        finally:
            handler.close()


def test_timed_counter_skips_gaps_and_resets_for_new_period(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only backups for the current period contribute to its next counter."""
    now = 1_735_689_600  # 2025-01-01 00:00 UTC
    monkeypatch.setattr(
        ConcurrentTimedRotatingFileHandler, "_get_current_time", lambda _self: now
    )
    (tmp_path / "app.log.2025-01-01_00.2").write_text("A")
    (tmp_path / "app.log.2025-01-01_00.10.gz").write_bytes(gzip.compress(b"B"))
    handler = ConcurrentTimedRotatingFileHandler(
        str(tmp_path / "app.log"), when="H", utc=True, maxBytes=1, backupCount=0
    )
    logger = logging.Logger("timed")
    logger.addHandler(handler)
    try:
        logger.info("C")
        logger.info("D")
        now += 3600
        logger.info("E")  # Close the previous period.
        logger.info("F")  # First size rotation in the next period.
    finally:
        handler.close()
    assert _backups(tmp_path) == {
        "2025-01-01_00.2": "A",
        "2025-01-01_00.10.gz": "B",
        "2025-01-01_00.11": "C",
        "2025-01-01_00.12": "D",
        "2025-01-01_01": "E",
    }


def test_timed_failed_gzip_file_is_not_overwritten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    """After a failed gzip, the timed handler leaves "app.log.<period>"
    uncompressed. A second rotation in the same period checked only for
    "app.log.<period>.gz", so rename() replaced the uncompressed file.
    """
    handler = ConcurrentTimedRotatingFileHandler(
        str(tmp_path / "app.log"), when="H", backupCount=5, use_gzip=True
    )
    logger = _make_logger(f"clh.timed_gzfail.{request.node.name}", handler)
    past = int(time.time()) - 1  # Same value twice gives the same period name.
    try:
        logger.info("record-A")
        _force_timed_rollover(handler, past)
        with monkeypatch.context() as patch:
            patch.setattr(gzip, "open", _fail_gzip)
            logger.info("record-B")  # Rotation 1: gzip fails.
        _force_timed_rollover(handler, past)
        logger.info("record-C")  # Rotation 2, same period name.
    finally:
        handler.close()
        logger.handlers.clear()

    markers = ["record-A", "record-B", "record-C"]
    assert _records_on_disk(tmp_path, markers) == markers, sorted(
        p.name for p in tmp_path.iterdir()
    )


@pytest.mark.parametrize("timed", [False, True], ids=["size", "timed"])
def test_stale_handle_checked_once_per_emit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
    timed: bool,
) -> None:
    """emit() calls _check_stream() before shouldRollover(). _shouldRollover()
    called it again, which cost a second stat() and fstat() on every write.
    """
    log_file = str(tmp_path / "app.log")
    handler: logging.Handler
    if timed:
        handler = ConcurrentTimedRotatingFileHandler(
            log_file, when="H", maxBytes=1_000_000
        )
    else:
        handler = ConcurrentRotatingFileHandler(log_file, maxBytes=1_000_000)

    calls: List[int] = []
    real_check = ConcurrentRotatingFileHandler._check_stream

    def counting_check(self: ConcurrentRotatingFileHandler) -> None:
        calls.append(1)
        real_check(self)

    monkeypatch.setattr(ConcurrentRotatingFileHandler, "_check_stream", counting_check)

    num_records = 5
    logger = _make_logger(f"clh.checks.{request.node.name}", handler)
    try:
        for i in range(num_records):
            logger.info("record %d", i)
    finally:
        handler.close()
        logger.handlers.clear()

    assert len(calls) == num_records


def test_timed_handler_has_docstring() -> None:
    assert ConcurrentTimedRotatingFileHandler.__doc__
