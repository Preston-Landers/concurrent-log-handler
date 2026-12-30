# Change Log

- 0.9.32

  - **Compatibility note for subclasses.** If you installed the Windows locking workaround from
    [Issue #90](https://github.com/Preston-Landers/concurrent-log-handler/issues/90#issuecomment-6318824347),
    remove the override before upgrading. Version 0.9.31 fixed the delay in the built-in handler.

    The private `ConcurrentRotatingFileHandler._do_lock()` method now returns a boolean. `True` means this call
    acquired the locks and must release them. A nested call returns `False` and leaves rotation and unlocking
    to the outer call. If your override wraps the base implementation, use `return super()._do_lock()`.
    Discarding the return value can skip rotation and leave the file locked after the first write.

  - Fix loss of recent backups in `ConcurrentRotatingFileHandler` when `use_gzip` is turned off and later on again.
    [Issue #93](https://github.com/Preston-Landers/concurrent-log-handler/issues/93)

    While `use_gzip` is off, the handler leaves existing `.gz` backups alone, so `app.log.1` and `app.log.1.gz` can
    both exist. After `use_gzip` was turned on again, the next rotation kept the older `.gz` file and deleted the
    newer plain file. The handler now counts each file separately and uses modification times to order the two
    sets when backup numbers overlap. See the [README](README.md#changing-use_gzip-with-existing-log-files)
    for limitations when timestamps tie or files are missing.

  - Fix loss of recent backups in `ConcurrentTimedRotatingFileHandler` when `maxBytes` triggers several rotations
    in the same period. After cleanup freed an earlier filename, the handler could reuse it and immediately
    delete the new backup as the oldest. Turning off `use_gzip` could also cause the handler to reuse a number
    already taken by a compressed backup.

    The handler now continues after the highest counter for that period, counting both plain and compressed
    backups regardless of the current `use_gzip` setting.

  - Fix a deadlock (new in 0.9.29) when a handler is closed while another thread writes a record.
    [Issue #92](https://github.com/Preston-Landers/concurrent-log-handler/issues/92)

    An explicit `close()` could leave the thread lock held indefinitely. For `ConcurrentTimedRotatingFileHandler`,
    calling `logging.config.dictConfig()` in another thread was enough to trigger the deadlock.

    `close()` now waits for the write in progress, including any wait for the file lock. If the writer itself
    calls `close()`, for example from a rotation callback, the handler defers cleanup until the write finishes.
    A failed lock attempt no longer releases another thread's lock. A partially initialized handler can also
    be closed safely if the application installs a fallback logging configuration.

    **Reload logging outside rotation callbacks.** If you call `dictConfig()` inside a `namer` or `rotator`,
    a replacement timed handler for the same log can wait indefinitely for the original handler's lock.
    Reusing a handler name can also break subsequent incremental configuration. Request the reload in the
    callback and apply it after the logging call returns.

    Thanks to @Me-Phew for the detailed report and proposed fix.

  - Fix early release of the file lock when a `namer` or `rotator` logs through the same handler during rotation.
    In `ConcurrentTimedRotatingFileHandler`, this could also trigger repeated rotations and a `RecursionError`.
    A nested write now leaves rotation, unlocking, and closing the outer write's stream to the outer call.

- 0.9.31

  - Fix a 1 second stall on Windows when a process waits for the lock that another process holds.
    [Issue #90](https://github.com/Preston-Landers/concurrent-log-handler/issues/90)

    portalocker 3.2.0 and later implement a blocking exclusive lock on Windows with `msvcrt.locking(LK_LOCK)`.
    If the lock is held, the C runtime sleeps 1 second before it tries again, even when the other process releases
    the lock a few milliseconds later. So an emit that met contention took about 1000 ms instead of a few. After
    10 seconds of contention, msvcrt raised an error and the handler started a new attempt. Records were not lost,
    but a busy log could slow down all of the processes that write to it.

    On Windows, the handler now requests a non-blocking lock and tries again every 1 ms while another process holds
    the lock. Thus it gets the lock almost as soon as the other process releases it. This works with all supported
    portalocker versions and does not depend on which locker portalocker uses. You can change the interval with the
    `lockPollInterval` attribute of the handler. Like the blocking lock on POSIX, the wait has no time limit, and
    waiting no longer uses up `maxLockAttempts`. A lock error other than contention still uses up an attempt.

    POSIX systems are not affected. They still use a blocking `flock()`, which wakes the waiter as soon as the lock
    is released.

- 0.9.30

  - Mark Python 3.15 as supported.

  - Fix permission race window between file create and chmod, when the `chmod` and/or `owner` kwargs are configured.
    [Issue #87](https://github.com/Preston-Landers/concurrent-log-handler/issues/87)

    The handler created files using the configured `umask` and applied `_do_chown_and_chmod()` afterward. In the
    window between create and chmod, the file was visible in the filesystem with umask-derived (potentially
    too-restrictive) permissions. A different-user process that opened the file during this window got
    `PermissionError`, breaking the cross-user log sharing scenario the `chmod`/`owner` kwargs exist to support.

    The lock file, the main log file, and rotated `.gz` files (from both handlers) are now pre-created atomically
    with the correct permissions: a hidden temp file gets the owner and mode, then `os.link()` (POSIX) or
    `os.rename()` (Windows) puts it in place. Other processes never see the public filename with intermediate
    perms. On filesystems without hard links (FAT/exFAT, many SMB/CIFS and FUSE mounts), the handler falls back to
    the previous create-then-chmod behavior. Handlers that don't configure `chmod`/`owner` are unaffected and pay
    no extra syscalls.

  - Fix lost records when a process opens a lock file or log file that another user owns, with `chmod` or `owner`
    configured. Only the owner of a file (or root) can chmod it, so every write from that process failed with
    `PermissionError`, even though the file was writable. The handler now skips chmod/chown when the file already
    has the configured mode and owner, and treats a failure as non-fatal (reported only in `debug` mode). Related
    to Issue #87.

  - `ConcurrentTimedRotatingFileHandler` no longer creates the log file in its constructor. The standard library
    created it there with the process umask, so the handler's `umask`, `chmod`, and `owner` settings did not apply
    until the first write. Until then, a process running as another user could fail to create its handler, with
    `PermissionError`. The file is now created on first write, as in `ConcurrentRotatingFileHandler`, and the
    `delay` argument is ignored.

  - `ConcurrentTimedRotatingFileHandler` now applies `chmod` and `owner` to rotated `.gz` files. Before, they kept
    umask-derived permissions.

  - Fix `do_gzip()` silently ignoring the configured `umask` parameter on rotated `.gz` files. The `gzip.open()`
    call previously ran outside the `_alter_umask()` context, so rotated archives picked up the process default
    umask instead of the handler's. Discovered while investigating Issue #87.

  - Fix a deadlock introduced in 0.9.29. If one thread was writing a log record when another thread called
    `fork()`, the child process hung on its first log call. The child now resets the handler's thread lock. In the
    same situation, a child that closed the handler before it logged (for example, through `logging.shutdown()`
    at exit) released the parent's file lock while the parent was still writing. The child now also clears the
    inherited lock state. Both fixes apply to Python 3.9 and later; on 3.7 and 3.8, logging holds handler locks
    across `fork()`, so these problems do not occur.

  - Fix loss of a rotated log file after a failed gzip (for example, disk full). The failure leaves the rotated
    file uncompressed. On the next rotation, `ConcurrentRotatingFileHandler` deleted that file (even when
    `backupCount` allowed more), and `ConcurrentTimedRotatingFileHandler` could overwrite it with a later file from
    the same period. Both handlers now keep it.

  - Remove a duplicate stale-file check from each write. On a local disk this cuts the time per write by about
    13% when `maxBytes` is set, for both handlers.

  Thanks to @jbfryar for a thorough bug report on Issue #87.

- 0.9.29

  - Fix race conditions when a handler created before `fork()` is used by multiple child processes. Child processes
    that inherit a handler now automatically reopen the lock file for independent lock isolation, and an in-process
    threading lock prevents concurrent threads from bypassing flock() serialization.
    - Re-initializing logging post-fork is still recommended (see README.md "Important Usage Guidelines")

  - Depend on portalocker >= 2.6.0 instead of 1.6.0. Earlier versions of portalocker on Windows can be problematic.

  - Add `finalize_handler_configuration()` hook to ConcurrentTimedRotatingFileHandler to allow customization of the
    handler before the first rollover.

- 0.9.28:

  - Fix missing rollovers when a worker was restarted before the next logging event,
    but after the last scheduled rollover.
    [Issue #81](https://github.com/Preston-Landers/concurrent-log-handler/issues/81):

    When restarting after missing scheduled rollover times, the handler was updating to the
    next future rollover without actually rotating accumulated logs. Now performs catch-up
    rollovers on initialization. Also adds a unit test to simulate this scenario.

  - Fix `NameError` when logging during Python shutdown.
    [Issue #80](https://github.com/Preston-Landers/concurrent-log-handler/issues/80):

    During Python interpreter shutdown, built-in functions like `open` can be
    cleaned up before `__del__` methods run, causing NameError when libraries (e.g.,
    `aiohttp`) attempt to log warnings about unclosed resources. This change stores
    references to `open` and `os.open` at module level (`_open` and `_os_open`) and
    uses these throughout the code, following the standard Python pattern for
    shutdown-safe code. Adds new unit tests that verify logging works correctly
    during shutdown scenarios, including extreme cases where even stored references
    might become None.

- 0.9.27:

  - Fixes [Issue #73](https://github.com/Preston-Landers/concurrent-log-handler/issues/73)

    Fixed a subtle bug in the timed handler where it could fail to delete the
    correct number of old log files during rotation.

    This could occur if a backup file had a name containing a date-like string
    that was not a valid calendar date (e.g., log.9999-99-99).

    The cleanup logic no longer falls back to using modification time in these
    cases. It now safely ignores anomalous files, ensuring the cleanup process
    is predictable and targets only valid, dated backups.

  - Fixes [Issue #79](https://github.com/Preston-Landers/concurrent-log-handler/issues/79)

    Greatly improved the resiliency of the timed rollover mechanism, hardening
    it against timestamp errors and state corruption. The handler now validates
    all timestamps from the system clock and the internal lock file against a
    reasonable minimum. This prevents rollover failures that could occur if the
    system time was set to an invalid value (e.g., the 1970 epoch) or if the
    lock file's state became corrupted.

  - Adds `DeprecationWarning` to `setup_logging_queues`:

    The `concurrent_log_handler.queue` module and `setup_logging_queues()` are deprecated
    and will be removed in a future version. This utility has known robustness and
    compatibility issues with complex logging setups. It is recommended to stop
    using this function and rely on the handlers' default synchronous behavior.
    Check the project README for additional developments.

- 0.9.26:

  - Significant performance improvements, especially on the POSIX side.
  - This is mainly from keeping the file handles open for both the log file and the lock file, reducing
    system calls and overhead.
  - You can revert to the old behavior by setting `keep_file_open=False` in the constructor. The default
    is `True`.
  - On Windows, the log file must be closed after each write to achieve rollovers, due to the
    behavior of the Windows filesystem APIs. However, the `keep_file_open` option still applies
    to the **lock** file and can improve performance when `True`.
  - Fixed some bugs in the Timed handler around file rotation (selecting files to delete). These
    would likely only arise with artificially low rotation intervals such as in the unit tests.
  - Make the gzip option slightly more robust to errors. In the future, we may offload this to a
    background process, and introduce additional compression options.
  - Developer items:
    - Updated the GitHub Actions CI test matrix:
      - Added Python 3.13 for testing.
      - GitHub Actions no longer supports runners for automated testing under Python 3.6 and 3.7.
      - **Note:** The package continues to target Python 3.6+ for runtime compatibility.
    - Ensure required packages like `black` are installed in "dev mode" (`pip install -e .[dev]`).
    - Added a `lint.sh` script to run Black, ruff, and mypy in one go.
    - Added additional unit tests for different scenarios, including the new `keep_file_open` option.
    - Better configuration of test coverage, which is now approx. 74% of the main file, with most
      non-covered code consisting of error conditions and fallbacks which aren't crucial to test.

- 0.9.25:

  - Improvements to project config (`pyproject.toml`) with `hatch` (PR #65), and the addition of
    Python typing hints (PR #69). Thanks @stumpylog.
  - Fixes [Issue #66](https://github.com/Preston-Landers/concurrent-log-handler/issues/66)
    Timed mode rollover fails if backupCount limit is hit and gzip is on. Thanks @moynihan.
  - Fixes [Issue #60](https://github.com/Preston-Landers/concurrent-log-handler/issues/60)
    Timed mode causes DeprecationWarning if you don't give the `delay` parameter. Thanks @platinops.

- 0.9.24:

  - Fixes #58 - Eliminate `use_2to3` kwarg causing problems in setup.py.

- 0.9.23:

  - Begin requiring Python 3.6 or higher.
  - Implements a `ConcurrentTimedRotatingFileHandler` class which provides both time and/or size
    based rotation. See the [README.md](./README.md#time-based-rotation-settings) for details.
  - Fix #56 - don't fail when setting `owner` on Windows, though it will have no effect.

- 0.9.22:

  - Fix Python 2.7 compatibility (yet again)
  - Important note: this is the FINAL release which will support Python 2.7.
    Future versions will support Python 3.6+ only.

- 0.9.21:

  - Added new optional parameter "lock_file_directory"
    - Creates given directory, if it does not exist.
    - Writes lock file into given directory, instead next to the logging file itself.
    - Useful when the log files reside in a cloud synced folder like Dropbox, Google Drive,
      OneDrive, etc. Sometimes these do not work correctly with the lock files.
  - Fix not replacing the last file (greatest backup number) when rotating. Thanks tzongw.
    - <https://github.com/Preston-Landers/concurrent-log-handler/pull/52>
  - Add support for "namer" function to customize the naming of rotated files. Thanks @dashedman.
  - Enhanced test suite using tox and pytest.

- 0.9.20: Threaded logging queue now uses asyncio and can be used after fork (PR#32).

  - The classifiers have been updated to indicate generic Python 3 support without needing to
    specify all sub-versions. (However, Python 3.0 to 3.4 support is not claimed.)
  - Better performance with large values for backupCount (number of rotated files to keep).
  - You can set the file owner / group to 'root' (uid 0)
  - Test script has been made more reliable.

- 0.9.19: Fix Python 2 compatibility (again), thanks @buddly27 Fix accidental detection of '
  darwin' (Mac OS) as Windows in setup.py

- 0.9.18: Remove ez_setup from the setup.py

- 0.9.17: Contains the following fixes:

  - Catch exceptions when unlocking the lock.
  - Clarify documentation, esp. with use of multiprocessing
  - In Python 2, don't request/allow portalocker 2.0 which won't work. (Require portalocker<
    =1.7.1)

  NOTE: the next release will likely be a 1.0 release candidate.

- 0.9.16: Fix publishing issue with incorrect code included in the wheel Affects Python 2 mainly -
  see Issue #21

- 0.9.15: Fix bug from last version on Python 2. (Issue #21) Thanks @condontrevor Also, on Python 2
  and 3, apply unicode_error_policy (default: ignore) to convert a log message to the output
  stream's encoding. I.e., by default it will filter out (remove) any characters in a log message
  which cannot be converted to the output logfile's encoding.

- 0.9.14: Fix writing LF line endings on Windows when encoding is specified. Added newline and
  terminator kwargs to allow customizing line ending behavior. Thanks to @vashek

- 0.9.13: Fixes Crashes with ValueError: I/O operation on closed file (issue #16)
  Also should fix issue #13 with crashes related to Windows file locking. Big thanks to
  @terencehonles, @nsmcan, @wkoot, @dismine for doing the hard parts

- 0.9.12: Add umask option (thanks to @blakehilliard)
  This adds the ability to control the permission flags when creating log files.

- 0.9.11: Fix issues with gzip compression option (use buffering)

- 0.9.10: Fix inadvertent lock sharing when forking Thanks to @eriktews for this fix

- 0.9.9: Fix Python 2 compatibility broken in last release

- 0.9.8: Bug fixes and permission features

  - Fix for issue #4 - AttributeError: 'NoneType' object has no attribute 'write' This error could
    be caused if a rollover occurred inside a logging statement that was generated from within
    another logging statement's format() call.
  - Fix for PyWin32 dependency specification (explicitly require PyWin32)
  - Ability to specify owner and permissions (mode) of rollover files [Unix only]

- 0.9.7/0.9.6: Fix platform specifier for PyPi

- 0.9.5: Add `use_gzip` option to compress rotated logs. Add an optional threaded logging queue
  handler based on the standard library's `logging.QueueHandler`.

- 0.9.4: Fix setup.py to not include tests in distribution.

- 0.9.3: Refactoring release

  - For publishing fork on pypi as `concurrent-log-handler` under new package name.
  - NOTE: PyWin32 is required on Windows but is not an explicit dependency because the PyWin32
    package is not currently installable through pip.
  - Fix lock behavior / race condition

- 0.9.2: Initial release of fork by Preston Landers based on a fork of Lowell Alleman's
  ConcurrentLogHandler 0.9.1
  - Fixes deadlocking issue with recent versions of Python
  - Puts `.__` prefix in front of lock file name
  - Use `secrets` or `SystemRandom` if available.
  - Add/fix Windows support
