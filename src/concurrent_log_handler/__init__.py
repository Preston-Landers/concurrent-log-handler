#!/usr/bin/env python
#
# Copyright 2013, 2025 Lowell Alleman, Preston Landers, and contributors
#
#   Licensed under the Apache License, Version 2.0 (the "License"); you may not
#   use this file except in compliance with the License. You may obtain a copy
#   of the License at http://www.apache.org/licenses/LICENSE-2.0
#
#   Unless required by applicable law or agreed to in writing, software
#   distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#   WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#   License for the specific language governing permissions and limitations
#   under the License.

"""concurrent_log_handler: A smart replacement for the standard RotatingFileHandler

ConcurrentRotatingFileHandler:  This class is a log handler which is a drop-in
replacement for the python standard log handler 'RotateFileHandler', the primary
difference being that this handler will continue to write to the same file if
the file cannot be rotated for some reason, whereas the RotatingFileHandler will
strictly adhere to the maximum file size.  Unfortunately, if you are using the
RotatingFileHandler on Windows, you will find that once an attempted rotation
fails, all subsequent log messages are dropped.  The other major advantage of
this module is that multiple processes can safely write to a single log file.

To put it another way:  This module's top priority is preserving your log
records, whereas the standard library attempts to limit disk usage, which can
potentially drop log messages. If you are trying to determine which module to
use, there are number of considerations: What is most important: strict disk
space usage or preservation of log messages? What OSes are you supporting? Can
you afford to have processes blocked by file locks?

Concurrent access is handled by using file locks, which should ensure that log
messages are not dropped or clobbered. This means that a file lock is acquired
and released for every log message that is written to disk. (On Windows, you may
also run into a temporary situation where the log file must be opened and closed
for each log message.) This can have potentially performance implications. In my
testing, performance was more than adequate, but if you need a high-volume or
low-latency solution, I suggest you look elsewhere.

Warning: see notes in the README.md about changing rotation settings like maxBytes.
If different processes are writing to the same file, they should all have the same
settings at the same time, or unexpected behavior may result. This may mean that if you
change the logging settings at any point you may need to restart your app service
so that all processes are using the same settings at the same time.

This module currently only support the 'nt' and 'posix' platforms due to the
usage of the portalocker module.  I do not have access to any other platforms
for testing, patches are welcome.

See the README file for an example usage of this module.

This module supports Python 3.6 and later.
(Support for older version was dropped in 0.9.23.)
"""

import datetime as dt
import errno
import heapq
import logging
import os
import stat
import sys
import threading
import time
import traceback
import warnings
from contextlib import contextmanager, suppress
from io import TextIOWrapper
from logging.handlers import BaseRotatingHandler, TimedRotatingFileHandler
from typing import (
    TYPE_CHECKING,
    Callable,
    Dict,
    Generator,
    List,
    Optional,
    Tuple,
    Union,
)

from portalocker import LOCK_EX, LOCK_NB, AlreadyLocked, lock, unlock

try:
    import grp
    import pwd
except ImportError:
    pwd = grp = None  # type: ignore[assignment]

# Random numbers for rotation temp file names, using secrets module if available (Python 3.6).
# Otherwise use `random.SystemRandom` if available, then fall back on `random.Random`.
try:
    from secrets import randbits
except ImportError:
    import random

    if hasattr(random, "SystemRandom"):  # May not be present in all Python editions
        # Should be safe to reuse `SystemRandom` - not software state dependant
        randbits = random.SystemRandom().getrandbits
    else:

        def randbits(k: int) -> int:
            return random.Random().getrandbits(k)  # noqa: S311


try:
    import gzip
except ImportError:
    gzip = None  # type: ignore[assignment]

__all__ = [
    "ConcurrentRotatingFileHandler",
    "ConcurrentTimedRotatingFileHandler",
]

HAS_CHOWN: bool = hasattr(os, "chown")
HAS_CHMOD: bool = hasattr(os, "chmod")

LogFilenameType = Union[str, os.PathLike]

# Store references to built-in functions that we need during shutdown.
# During interpreter shutdown, these names might be set to None in the global namespace,
# causing NameError when code runs in __del__ or atexit handlers.
_open = open
_os_open = os.open


class ConcurrentRotatingFileHandler(BaseRotatingHandler):
    """Handler for logging to a set of files, which switches from one file to the
    next when the current file reaches a certain size. Multiple processes can
    write to the log file concurrently, but this may mean that the file will
    exceed the given size.
    """

    def __init__(  # noqa: PLR0913, PLR0917
        self,
        filename: LogFilenameType,
        mode: str = "a",
        maxBytes: int = 0,
        backupCount: int = 0,
        encoding: Optional[str] = None,
        debug: bool = False,
        delay: None = None,
        use_gzip: bool = False,
        owner: Optional[Tuple[str, str]] = None,
        chmod: Optional[int] = None,
        umask: Optional[int] = None,
        newline: Optional[str] = None,
        terminator: str = "\n",
        unicode_error_policy: str = "ignore",
        lock_file_directory: Optional[str] = None,
        keep_file_open: bool = True,  # New parameter, default to True for better performance
    ):
        """Open the specified file and use it as the stream for logging.

        :param filename: name of the log file to output to.
        :param mode: write mode: defaults to 'a' for text append
        :param maxBytes: rotate the file at this size in bytes
        :param backupCount: number of rotated files to keep before deleting.
            Avoid setting this very high, probably 20 or less, and prefer setting maxBytes higher.
            A very large number of rollover files can slow down the rollover enough to cause
            problems due to the mass file renaming while the main lock is held.
        :param encoding: text encoding for logfile
        :param debug: add extra debug statements to this class (for development)
        :param delay: DEPRECATED: value is ignored
        :param use_gzip: automatically gzip rotated logs if available.
        :param owner: 2 element sequence with (user owner, group owner) of log files.  (Unix only)
        :param chmod: permission of log files.  (Unix only)
        :param umask: umask settings to temporarily make when creating log files.
            This is an alternative to chmod. It is mainly for Unix systems but
            can also be used on Windows. The Windows security model is more complex
            and this is not the same as changing access control entries.
        :param newline: None (default): use CRLF on Windows, LF on Unix. Set to '' for
        no translation, in which case the 'terminator' argument determines the line ending.
        :param terminator: set to '\r\n' along with newline='' to force Windows style
        newlines regardless of OS platform.
        :param unicode_error_policy: should be one of 'ignore', 'replace', 'strict'
        Determines what happens when a message is written to the log that the stream encoding
        doesn't support. Default is to ignore, i.e., drop the unusable characters.
        :param lock_file_directory: name of directory for all lock files as alternative
        living space; this is useful for when the main log files reside in a cloud synced
        drive like Dropbox, OneDrive, Google Docs, etc., which may prevent the lock files
        from working correctly. The lock file must be accessible to all processes writing
        to a shared log, including across all different hosts (machines).
        :param keep_file_open: keep the log file and lock file open between writes for better
        performance (default: True). When set to False, reverts to the original behavior
        of opening and closing the file for each log message.

        By default, the file grows indefinitely. You can specify particular
        values of maxBytes and backupCount to allow the file to rollover at
        a predetermined size.

        Rollover occurs whenever the current log file is nearly maxBytes in
        length. If backupCount is >= 1, the system will successively create
        new files with the same pathname as the base file, but with extensions
        ".1", ".2" etc. appended to it. For example, with a backupCount of 5
        and a base file name of "app.log", you would get "app.log",
        "app.log.1", "app.log.2", ... through to "app.log.5". The file being
        written to is always "app.log" - when it gets filled up, it is closed
        and renamed to "app.log.1", and if files "app.log.1", "app.log.2" etc.
        exist, then they are renamed to "app.log.2", "app.log.3" etc.
        respectively.

        If maxBytes is zero, rollover never occurs.

        This log handler assumes that all concurrent processes logging to a
        single file will are using only this class, and that the exact same
        parameters are provided to each instance of this class.  If, for
        example, two different processes are using this class, but with
        different values for 'maxBytes' or 'backupCount', then odd behavior is
        expected. The same is true if this class is used by one application, but
        the RotatingFileHandler is used by another.
        """
        self._debug = debug

        # Save user preference and set platform-specific behavior
        self.user_keep_file_open_preference = keep_file_open
        # Determine if the main LOG stream should actually be kept open
        self._actual_keep_log_stream_open = self.user_keep_file_open_preference
        self._windows_override_warning = None
        if os.name == "nt" and self.user_keep_file_open_preference:
            # On Windows, keeping the main log stream open by multiple processes
            # prevents renaming during rollover. Force it closed after a write.
            self._actual_keep_log_stream_open = False
            if self._debug:
                # Store message for potential later logging if needed
                self._windows_override_warning = (
                    "Note: On Windows, 'keep_file_open=True' for the main log stream "
                    "is overridden to 'False' internally to allow file rotation. "
                    "The lock file may still be kept open based on this preference."
                )

        # For the LOCK file, we try to honor the user's preference
        self._actual_keep_lock_file_open = self.user_keep_file_open_preference

        # logging.Handler registers us for shutdown during super().__init__().
        # If setup fails later, dictConfig() can still call close() on us.
        # noinspection PyTypeChecker
        self.stream: Optional[TextIOWrapper] = None  # type: ignore[assignment]
        self.stream_lock: Optional[TextIOWrapper] = None
        self.is_locked = False
        # Include time spent acquiring the file lock, before is_locked is set.
        self._lock_depth = 0
        self._pending_closes: Tuple[Callable[[], None], ...] = ()
        # In-process thread serialisation.  flock() is per-open-file-description
        # and does NOT serialise threads that share the same FD.  The RLock here
        # fills that gap and makes emit() safe to call directly from concurrent
        # threads (the standard Logger→Handler.handle() path also uses an RLock
        # from logging.Handler, but we can't rely on that always being held).
        # RLock (rather than Lock) lets the same thread re-enter _do_lock() via
        # recursive logging without deadlocking.
        self._thread_lock: threading.RLock = threading.RLock()

        self.owner = owner
        self.chmod = chmod
        self.umask = umask
        self._set_uid: Optional[int] = None
        self._set_gid: Optional[int] = None
        self.maxBytes = maxBytes
        self.backupCount = backupCount
        self.newline = newline
        self.is_posix = os.name == "posix"

        self.use_gzip = bool(gzip and use_gzip)
        self.gzip_buffer = 8096
        self.maxLockAttempts = 20
        # Windows only: seconds to sleep between lock attempts while another
        # process holds the lock. See _lock_stream_lock().
        self.lockPollInterval = 0.001

        if unicode_error_policy not in ("ignore", "replace", "strict"):
            unicode_error_policy = "ignore"
            warnings.warn(
                "Invalid unicode_error_policy for concurrent_log_handler: "
                "must be ignore, replace, or strict. Defaulting to ignore.",
                UserWarning,
                stacklevel=3,
            )
        self.unicode_error_policy = unicode_error_policy

        if delay not in (None, True):
            warnings.warn(
                "concurrent_log_handler parameter `delay` is now ignored and implied as True, "
                "please remove from your config.",
                DeprecationWarning,
                stacklevel=3,
            )

        # Construct the handler with the given arguments in "delayed" mode
        # because we will handle opening the file as needed. File name
        # handling is done by FileHandler since Python 2.5.
        super(ConcurrentRotatingFileHandler, self).__init__(
            filename, mode, encoding=encoding, delay=True
        )

        self.terminator = terminator or "\n"

        if self.owner and HAS_CHOWN and pwd and grp:
            self._set_uid = pwd.getpwnam(  # pyright: ignore[reportAttributeAccessIssue]
                self.owner[0]
            ).pw_uid
            self._set_gid = grp.getgrnam(  # pyright: ignore[reportAttributeAccessIssue]
                self.owner[1]
            ).gr_gid

        self.lockFilename = self.getLockFilename(lock_file_directory)
        # Capture the PID at creation so we can detect if this handler is later
        # used in a forked child process.  flock() locks are per-open-file-
        # description; when a child inherits the parent's lock-file FD the two
        # processes share the same description and therefore appear to both hold
        # the lock simultaneously.  We detect the fork in _do_lock() and reopen
        # the file to obtain an independent description.
        self._creation_pid: int = os.getpid()

        # This is primarily for the benefit of the unit tests.
        self.num_rollovers = 0

        # Log the Windows warning now if debug is enabled
        if self._debug and self._windows_override_warning:
            self._console_log(self._windows_override_warning, stack=False)

    def getLockFilename(self, lock_file_directory: Optional[str]) -> str:
        """
        Decide the lock filename. If the logfile is file.log, then we use `.__file.lock` and
        not `file.log.lock`. This only removes the extension if it's `*.log`.

        :param lock_file_directory: name of the directory for alternative living space of lock files
        :return: the path to the lock file.
        """
        lock_path, lock_name = self.baseLockFilename(self.baseFilename)
        if lock_file_directory:
            self.__create_lock_directory__(lock_file_directory)
            return os.path.join(lock_file_directory, lock_name)
        return os.path.join(lock_path, lock_name)

    @staticmethod
    def baseLockFilename(baseFilename: str) -> Tuple[str, str]:
        lock_file = baseFilename[:-4] if baseFilename.endswith(".log") else baseFilename
        lock_file += ".lock"
        lock_path, lock_name = os.path.split(lock_file)
        # hide the file on Unix and generally from file completion
        return lock_path, ".__" + lock_name

    @staticmethod
    def __create_lock_directory__(lock_file_directory: str) -> None:
        if not os.path.exists(lock_file_directory):
            try:
                os.makedirs(lock_file_directory)
            except OSError as err:
                if err.errno != errno.EEXIST:
                    # If directory already exists, then we're done. Everything else is fishy...
                    raise

    def _open_lockfile(self) -> None:
        if self.stream_lock and not self.stream_lock.closed:
            self._console_log("Lockfile already open in this process")
            return
        lock_file = self.lockFilename
        # self._console_log(
        #     f"concurrent-log-handler {hash(self)} opening {lock_file}",
        #     stack=False,
        # )

        # Pre-create the lockfile with correct perms so cross-user openers
        # never see it with umask-derived (too restrictive) perms. No-op
        # when no chmod/owner is configured or the file already exists.
        self._atomic_create_with_perms(lock_file)

        with self._alter_umask():
            self.stream_lock = self.atomic_open(lock_file)

        self._do_chown_and_chmod(lock_file)

    def atomic_open(self, file_path: str) -> TextIOWrapper:
        # During shutdown, even our stored references might be None
        if _open is None:
            raise RuntimeError("Cannot open file during Python shutdown")

        try:
            # Attempt to open the file in "r+" mode
            file = _open(file_path, "r+", encoding=self.encoding, newline=self.newline)
        except FileNotFoundError as e:
            # If the file doesn't exist, create it atomically and open in "r+" mode
            if _os_open is None:
                self._console_log(  # type: ignore[unreachable]
                    "Cannot create file during Python shutdown", stack=True
                )
                raise RuntimeError("Cannot create file during Python shutdown") from e
            try:
                fd = _os_open(file_path, os.O_CREAT | os.O_EXCL | os.O_RDWR)
                file = _open(fd, "r+", encoding=self.encoding, newline=self.newline)
            except FileExistsError:
                # If the file was created between the first check and our attempt to create it, open it in "r+" mode
                file = _open(
                    file_path, "r+", encoding=self.encoding, newline=self.newline
                )
        return file

    def _open(self, mode: None = None) -> None:  # type: ignore[override]  # noqa: ARG002
        # Normally we don't hold the stream open. Only do_open does that
        # which is called from do_write().
        return None

    def do_open(self, mode: Optional[str] = None) -> TextIOWrapper:
        """
        Open the current base file with the (original) mode and encoding.
        Return the resulting stream.

        Note:  Copied from stdlib.  Added option to override 'mode'
        """
        if mode is None:
            mode = self.mode

        # During shutdown, even our stored references might be None
        if _open is None:
            raise RuntimeError("Cannot open file during Python shutdown")

        # Pre-create the log file with correct perms so cross-user openers
        # never see it with umask-derived (too restrictive) perms. No-op
        # when no chmod/owner is configured or the file already exists.
        self._atomic_create_with_perms(self.baseFilename)

        with self._alter_umask():
            stream = _open(
                self.baseFilename,
                mode=mode,
                encoding=self.encoding,
                newline=self.newline,
            )
        if TYPE_CHECKING:
            assert isinstance(stream, TextIOWrapper)

        self._do_chown_and_chmod(self.baseFilename)

        return stream

    @contextmanager
    def _alter_umask(self) -> Generator:
        """Temporarily alter umask to custom setting, if applicable"""
        if self.umask is None:
            yield  # nothing to do
        else:
            prev_umask = os.umask(self.umask)
            try:
                yield
            finally:
                os.umask(prev_umask)

    def _close(self) -> None:
        """Close file stream. The stream will be reopened as needed."""
        if self.stream:
            try:
                if not self.stream.closed:
                    self.stream.flush()
                    self.stream.close()
            except Exception as e:
                if self._debug:
                    self._console_log(f"Exception during _close: {e}", stack=False)
            finally:
                # noinspection PyTypeChecker
                self.stream = None

    def _console_log(self, msg: str, stack: bool = False) -> None:
        if not self._debug:
            return
        import threading

        tid = threading.current_thread().name
        pid = os.getpid()
        stack_str = ""
        if stack:
            stack_str = ":\n" + "".join(traceback.format_stack())
        asctime = time.asctime()
        print(f"[{tid} {pid} {asctime}] {msg}{stack_str}")

    def emit(self, record: logging.LogRecord) -> None:
        """Emit a record.

        Override from parent class to handle file locking for the duration of rollover and write.
        This also does the formatting *before* locks are obtained, in case the format itself does
        logging calls from within. Rollover also occurs while the lock is held.
        """
        try:
            msg = self.format(record)
            # Not inside the try block: if this fails, another thread may hold
            # the lock, and _do_unlock() would release it.
            owns_lock = self._do_lock() is not False
            try:
                # Perform stale handle check if we are keeping the file open on POSIX
                self._check_stream()

                try:
                    # A nested call must not rotate: the outer call may be
                    # in the middle of a rotation or a write.
                    if owns_lock and self.shouldRollover(record):
                        self.doRollover()
                except Exception as e:
                    self._console_log(
                        f"Unable to do rollover: {e}\n{traceback.format_exc()}"
                    )
                    # Continue on anyway

                self.do_write(msg)

            finally:
                if owns_lock:
                    self._do_unlock()
        except (KeyboardInterrupt, SystemExit):
            raise
        except Exception:
            self.handleError(record)

    def _check_stream(self) -> None:
        """
        Check that the stream is still valid on POSIX if keep_file_open is active.
        If stale (inode/device changed), close it to force reopen in do_write.
        """
        # Only run if we are *actually* keeping the log stream open AND on POSIX
        if (
            self._actual_keep_log_stream_open
            and self.is_posix
            and self.stream
            and not self.stream.closed
        ):
            try:
                # Get stats for the file path we expect to be writing to
                sbuf = os.stat(self.baseFilename)
                # Get stats for the currently open file descriptor
                fbuf = os.fstat(self.stream.fileno())

                if sbuf.st_ino != fbuf.st_ino or sbuf.st_dev != fbuf.st_dev:
                    # The file has changed (e.g., rotated by another process, original deleted)
                    if self._debug:
                        self._console_log(
                            f"Detected stale file handle for {self.baseFilename}. Reopening.",
                            stack=False,
                        )
                    self.stream.close()
                    # Force reopen in do_write
                    # noinspection PyTypeChecker
                    self.stream = None
            except OSError as e:
                # Could happen if baseFilename was deleted and not yet recreated,
                # or self.stream.fileno() is bad.
                if self._debug:
                    self._console_log(
                        f"Error during stale handle check for {self.baseFilename}: {e}. Reopening.",
                        stack=False,
                    )
                # Ensure close if error occurred
                if self.stream and not self.stream.closed:
                    with suppress(OSError):
                        # Already bad
                        self.stream.close()
                # Force reopen
                # noinspection PyTypeChecker
                self.stream = None

    def flush(self) -> None:
        """Flush the stream if it exists."""
        if self.stream and not self.stream.closed:
            self.stream.flush()

    def do_write(self, msg: str) -> None:
        """Handling writing an individual record; we do a fresh open every time
        if not keeping the file open, otherwise reuse the existing stream.
        This assumes emit() has already locked the file."""

        # Open the stream if it's not already open
        stream = self.stream
        opened_here = False
        if stream is None or stream.closed:
            stream = self.stream = self.do_open()
            opened_here = True

        msg = msg + self.terminator

        try:
            try:
                stream.write(msg)
            except UnicodeError:
                # Try to emit in a form acceptable to the output encoding
                # The unicode_error_policy determines whether this is lossy.
                encoding = getattr(stream, "encoding", self.encoding or "us-ascii")
                msg_bin = msg.encode(encoding, self.unicode_error_policy)
                msg = msg_bin.decode(encoding, self.unicode_error_policy)
                stream.write(msg)

            stream.flush()
        finally:
            # Only close the stream if we're not keeping it open (platform-aware).
            # If it was already open, this is a nested call (for example, from a
            # signal handler), and the outer call still has to write to it.
            if opened_here and not self._actual_keep_log_stream_open:
                self._close()

    def _do_lock(self) -> bool:
        """Take the thread lock and the file lock.

        Return True if this call took them. Then the caller must call
        _do_unlock(). Return False for a nested call, for example if a namer
        logs during a rotation. This thread already holds the locks then, and
        only the outer call may release them.

        Callers must check for `is not False`. Before 0.9.32 this method
        returned None, and an override in a subclass may still do so.
        """
        # Acquire the in-process threading RLock first.
        # flock() is per-open-file-description and does NOT prevent two threads
        # in the same process (sharing the same FD) from both "holding" the lock
        # simultaneously.  The RLock here serialises concurrent threads.
        # RLock (not Lock) lets the same thread re-enter _do_lock() via recursive
        # logging without deadlocking; the is_locked guard still causes those
        # recursive calls to return immediately.
        self._thread_lock.acquire()
        self._lock_depth += 1

        # Local flag: should the finally block below release the RLock?
        # True for every early-exit path (recursive call, no stream_lock, error).
        # False only when the flock is also acquired; in that case _do_unlock()
        # owns the matching release.
        release_in_finally = True
        try:
            # Detect fork: flock() locks are per-open-file-description, so a
            # child process that inherits the parent's lock-file FD shares the
            # same lock object.  Both the parent and all forked siblings appear
            # to already hold the lock, meaning flock() never blocks them
            # against each other.  Reopening the file gives this process its
            # own independent description.
            current_pid = os.getpid()
            if current_pid != self._creation_pid:
                self._console_log(
                    f"Fork detected (handler created in PID {self._creation_pid}, "
                    f"now running in PID {current_pid}). "
                    "Reopening lock file for independent lock isolation.",
                    stack=False,
                )
                if self.stream_lock and not self.stream_lock.closed:
                    with suppress(Exception):
                        self.stream_lock.close()
                self.stream_lock = None
                self.is_locked = False  # child does not inherit parent's lock state
                self._pending_closes = ()
                self._creation_pid = current_pid

            if self.is_locked:
                # Recursive call from the same thread (e.g. formatter triggered
                # a log message).  Return without re-acquiring; the finally
                # block releases the thread lock we just acquired.
                return False

            # Open the lock file if it's not already open
            if self.stream_lock is None or self.stream_lock.closed:
                self._open_lockfile()

            if self.stream_lock:
                # maxLockAttempts limits retries after errors. Waiting for
                # another process to release the lock is not an error and
                # does not use up attempts.
                for _i in range(self.maxLockAttempts):
                    try:
                        self._lock_stream_lock(self.stream_lock)
                        self.is_locked = True
                        # Success: _do_unlock() is now responsible for releasing
                        # the thread lock; the finally block must not do so.
                        release_in_finally = False
                        # self._console_log("Acquired lock")
                        break
                    except Exception:
                        time.sleep(0.001)  # Small delay to reduce CPU spinning
                        continue
                else:
                    raise RuntimeError(
                        f"Cannot acquire lock after {self.maxLockAttempts} attempts"
                    )
            else:
                self._console_log("No self.stream_lock to lock", stack=True)
            return not release_in_finally
        finally:
            if release_in_finally:
                # Recursive call, no stream_lock, or lock acquisition failed:
                # release the thread lock we acquired at the top.
                self._release_thread_lock()

    def _lock_stream_lock(self, stream_lock: TextIOWrapper) -> None:
        """Take the exclusive lock on the lock file. Wait while another process
        holds it.

        On POSIX, a blocking flock() waits in the kernel and returns as soon as
        the other process releases the lock.

        On Windows, a blocking lock is not safe to use. portalocker 3.2.0 and
        later implement it with ``msvcrt.locking(LK_LOCK)``. If the lock is
        held, the C runtime sleeps 1 second before it tries again, even if the
        other process releases the lock after a few milliseconds. After 10
        tries it raises. So each emit that meets contention waits about 1 s
        (issue #90). Thus on Windows we request a non-blocking lock and poll
        every ``lockPollInterval`` seconds. This works the same with the older
        LockFileEx locker and with any locker set in
        ``portalocker.portalocker.LOCKER``.

        Like the blocking lock on POSIX, the poll has no time limit. The OS
        releases a lock when the process that holds it exits, so only a holder
        that is alive but stuck can make us wait for a long time. A time limit
        would drop the record. Any error other than contention goes to the
        caller.
        """
        if self.is_posix:
            lock(stream_lock, LOCK_EX)
            return
        while True:
            try:
                lock(stream_lock, LOCK_EX | LOCK_NB)
                return
            except AlreadyLocked:
                # Another process holds the lock.
                time.sleep(self.lockPollInterval)

    def _do_unlock(self) -> None:
        if not self.stream_lock:
            self._console_log("No self.stream_lock to unlock", stack=True)
            return
        if not self.is_locked:
            return

        try:
            unlock(self.stream_lock)
        finally:
            self.is_locked = False
            try:
                if not self._actual_keep_lock_file_open:
                    self.stream_lock.close()
                    self.stream_lock = None
            finally:
                self._release_thread_lock()

    def _release_thread_lock(self) -> None:
        """Finish a deferred close on the way out of the outermost write."""
        # An override that replaces _do_lock() may not increment the depth. Below
        # zero, it would look like a write in progress, and defer every close().
        self._lock_depth = max(0, self._lock_depth - 1)
        if self._lock_depth or not self._pending_closes:
            self._thread_lock.release()
            return

        pending = self._pending_closes
        self._pending_closes = ()
        try:
            self._close_streams()
        finally:
            self._thread_lock.release()
            # The base close methods take logging locks. A thread holding
            # one of them may itself be waiting for _thread_lock.
            for finish_close in pending:
                finish_close()

    def _at_fork_reinit(self) -> None:
        """Reset locks in a forked child. Python 3.9+ logging calls this.

        logging resets self.lock in the child, but not our _thread_lock. If
        another thread was inside emit() when the process forked, the child
        gets _thread_lock in the held state, with no thread to release it, and
        its first log call blocks forever.

        Python 3.7.4 to 3.8 call createLock() in the child and never call this
        method, so they do not get this reset. Python 3.6 does nothing at fork.

        The parent's in-progress write and any deferred close belong to the
        parent alone. The child must be able to close its copy immediately
        without unlocking the parent's file. The fork check in _do_lock()
        reopens the lock file on the child's first write.
        """
        super()._at_fork_reinit()  # type: ignore[misc]  # private; not in typeshed
        self._thread_lock = threading.RLock()
        self.is_locked = False
        self._lock_depth = 0
        self._pending_closes = ()

    def _defer_close(self, finish_close: Callable[[], None]) -> bool:
        """Only the writing thread can re-enter the RLock during a write.

        Both the timed handler and its inner handler can be closed by shutdown().
        Remember each base close method once, even if close() is called repeatedly.
        """
        with self._thread_lock:
            if not self._lock_depth:
                return False
            if finish_close not in self._pending_closes:
                self._pending_closes += (finish_close,)
            return True

    def _close_streams(self) -> None:
        """Close both streams under _thread_lock, after releasing the file lock."""
        try:
            if self.stream and not self.stream.closed:
                self.stream.close()
        finally:
            self.stream = None
            if self.stream_lock and not self.stream_lock.closed:
                self.stream_lock.close()
            self.stream_lock = None

    def close(self) -> None:
        """Close log stream and stream_lock.

        Wait for a write in another thread. If the writer itself calls close(),
        defer cleanup until it finishes. Otherwise close() can release the file
        lock early and leave other threads blocked forever (Issue #92).
        """
        # Skip FileHandler.close(). It could close a stream another thread
        # reopened after we released _thread_lock.
        finish_close = super(logging.FileHandler, self).close
        if self._defer_close(finish_close):
            return
        try:
            with self._thread_lock:
                self._close_streams()
        finally:
            finish_close()

    def doRollover(self) -> None:  # noqa: C901, PLR0912
        """
        Do a rollover, as described in __init__().
        """
        # Always close the stream before rotation
        if self.stream and not self.stream.closed:
            # fsync paranoia for gzip + POSIX
            if self.use_gzip and self.is_posix:
                self.stream.flush()
                try:
                    os.fsync(self.stream.fileno())
                except OSError as e:
                    if self._debug:
                        self._console_log(
                            f"fsync before close failed in doRollover: {e}", stack=False
                        )
            self.stream.close()
            # noinspection PyTypeChecker
            self.stream = None

        if self.backupCount <= 0:
            # Don't keep any backups, just overwrite the existing backup file
            # Locking doesn't much matter here; since we are overwriting it anyway
            self.stream = self.do_open("w")
            # Use adaptive flag here
            if not self._actual_keep_log_stream_open:
                self._close()
            # The increment of num_rollovers is mostly for testing purposes. Here's the explanation:
            # When backupCount <= 0, the handler truncates the file by reopening it in "w" mode, but it does
            # not increment its internal self.num_rollovers counter before returning.
            # Therefore, even though the file is effectively "rolling over" by truncation, the num_rollovers
            # attribute of each handler instance remains 0. The worker_process in stresstest.py then adds
            # these zeros to the SharedCounter, resulting in a total of 0 reported rollovers.
            self.num_rollovers += 1
            if self._debug:
                self._console_log(
                    f"Rotation completed by truncation (backupCount={self.backupCount})"
                )
                return
            return

        # Determine if we can rename the log file or not. Windows refuses to
        # rename an open file, Unix is inode based, so it doesn't care.

        # Attempt to rename logfile to tempname:
        # There is a slight race-condition here, but it seems unavoidable
        while True:
            temp_file_name = f"{self.baseFilename}.rotate.{randbits(64):08}"
            if not os.path.exists(temp_file_name):
                break
        try:
            # Do a rename test to determine if we can successfully rename the log file
            os.rename(self.baseFilename, temp_file_name)
            # A nested record (for example, from a signal handler) may have
            # reopened the stream before the rename. It then points to the
            # rotated file, and the outer record would go there too.
            self._close()

            if self.use_gzip:
                # do_gzip() gives the temp .gz the configured owner and mode
                # before it is renamed into ".1.gz" below. Renaming keeps
                # them, so the public name never has the wrong perms.
                self.do_gzip(temp_file_name)
        except OSError as e:
            self._console_log(f"rename failed.  File in use? e={e}", stack=True)
            return

        # Q: Is there some way to protect this code from a KeyboardInterrupt?
        # This isn't necessarily a data loss issue, but it certainly does
        # break the rotation process during stress testing.

        # There is currently no mechanism in place to handle the situation
        # where one of these log files cannot be renamed. (Example, user
        # opens "logfile.3" in notepad); we could test rename each file, but
        # nobody's complained about this being an issue; so the additional
        # code complexity isn't warranted.

        self._shift_backups()

        dfn = self.rotation_filename(f"{self.baseFilename}.1")
        # A failed gzip leaves the temp file uncompressed. Keep it that way.
        if self.use_gzip and os.path.exists(temp_file_name + ".gz"):
            self._rename_backup(temp_file_name + ".gz", dfn + ".gz")
        else:
            self._rename_backup(temp_file_name, dfn)

        self.num_rollovers += 1
        self._console_log("Rotation completed (on size)")

    def _rename_backup(self, source_fn: str, dest_fn: str) -> None:
        self._console_log(f"Rename {source_fn} -> {dest_fn}")
        # Windows refuses to rename onto an existing file.
        if os.path.exists(dest_fn):
            os.remove(dest_fn)
        os.rename(source_fn, dest_fn)

    def _shift_backups(self) -> None:  # noqa: C901
        """Free slot 1 for the new backup, and delete backups over backupCount.

        With use_gzip, slot N can hold ".N.gz", ".N" (after a failed gzip, or
        from a time when use_gzip was off), or both. Both exist if use_gzip was
        on, then off, then on again, because without use_gzip we leave ".gz"
        files alone. Each file needs its own slot, or we lose one (Issue #93).
        """
        backups = []  # Newest to oldest: (slot, name, extension)
        has_both_forms = False
        for slot in range(1, self.backupCount + 1):
            name = self.rotation_filename(f"{self.baseFilename}.{slot}")
            has_plain = os.path.exists(name)
            has_gzip = self.use_gzip and os.path.exists(name + ".gz")
            if has_plain:
                backups.append((slot, name, ""))
            if has_gzip:
                backups.append((slot, name + ".gz", ".gz"))
            has_both_forms = has_both_forms or (has_plain and has_gzip)
            # The files found so far move to slot 2 and up. If they fit in the
            # slots up to this one, later files can stay where they are.
            if len(backups) < slot:
                break

        if has_both_forms:
            # The names cannot tell us which form is newer, so compare the
            # modification times, which renames keep. Each form is already in
            # order, so merge the two lists. On a tie, the plain file is first.
            backups = list(
                heapq.merge(
                    [b for b in backups if not b[2]],
                    [b for b in backups if b[2]],
                    key=lambda b: -os.stat(b[1]).st_mtime_ns,
                )
            )

        moves_up = []
        moves_down = []
        for dest_slot, (slot, source_fn, ext) in enumerate(backups, start=2):
            if dest_slot > self.backupCount:
                self._console_log(f"Remove old backup {source_fn}")
                os.remove(source_fn)
                continue
            dest_fn = self.rotation_filename(f"{self.baseFilename}.{dest_slot}") + ext
            if dest_slot > slot:
                moves_up.append((source_fn, dest_fn))
            elif dest_slot < slot:  # Only possible after a merge
                moves_down.append((source_fn, dest_fn))

        # In this order, each destination is free by the time we need it.
        for source_fn, dest_fn in moves_up[::-1] + moves_down:
            self._rename_backup(source_fn, dest_fn)

    def shouldRollover(self, record: logging.LogRecord) -> bool:  # noqa: ARG002
        """
        Determine if rollover should occur.

        For those that are keeping track. This differs from the standard
        library's RotatingLogHandler class. Because there is no promise to keep
        the file size under maxBytes we ignore the length of the current record.
        TODO: should we reconsider this and make it more exact?
        """
        return self._shouldRollover()

    def _shouldRollover(self) -> bool:
        if self.maxBytes <= 0:  # are we rolling over?
            return False

        # No stale-handle check here: emit() (in both handlers) calls
        # _check_stream() just before this, while holding the same lock.

        # Now attempt to use the stream if it's available and we *intend* to keep it open
        if self._actual_keep_log_stream_open and self.stream and not self.stream.closed:
            try:
                self.stream.flush()  # Vital to ensure the file pointer is at the end
                self.stream.seek(0, 2)  # Seek to end
                return self.stream.tell() >= self.maxBytes
            except OSError as e:
                # Handle error accessing the supposedly open stream
                if self._debug:
                    self._console_log(
                        f"Error accessing open stream in _shouldRollover: {e}. Falling back.",
                        stack=False,
                    )
                if self.stream and not self.stream.closed:
                    with suppress(OSError):
                        self.stream.close()
                # noinspection PyTypeChecker
                self.stream = (  # pyright: ignore[reportIncompatibleVariableOverride]
                    None
                )
                # Fall through to the fallback logic

        # Fallback logic: Try getsize first, then temporary open/seek/close
        try:
            # Try getting size without opening file first
            size = os.path.getsize(self.baseFilename)
            if size >= self.maxBytes:
                return True
        except OSError:
            # Fallback to original method if getsize() fails
            stream = None
            try:
                stream = self.do_open()
                stream.seek(0, 2)  # Seek to end
                return stream.tell() >= self.maxBytes
            finally:
                if stream:  # Always close this temporary stream
                    stream.close()

        return False

    def do_gzip(self, input_filename: str) -> None:
        if not gzip:
            self._console_log("#no gzip available", stack=False)
            return

        # Check if we can still open files during shutdown
        if _open is None:
            self._console_log(  # type: ignore[unreachable]
                "Cannot open files during Python shutdown, skipping gzip", stack=False
            )
            return

        out_filename = input_filename + ".gz"
        success = False
        try:
            # Pre-create the .gz with the configured owner and mode, so it
            # never appears with umask-derived perms. The timed handler
            # gzips straight to the public name. gzip.open(..., "wb")
            # truncates the existing file and keeps its owner and mode.
            self._atomic_create_with_perms(out_filename)
            # Honor the configured umask if gzip.open() creates the file
            # (no chmod/owner configured, or the pre-create fell back).
            with self._alter_umask(), _open(
                input_filename, "rb"
            ) as input_fh, gzip.open(out_filename, "wb") as gzip_fh:
                while True:
                    data = input_fh.read(self.gzip_buffer)
                    if not data:
                        break
                    gzip_fh.write(data)
            # No-op if the pre-create worked; applies the perms if it fell back.
            self._do_chown_and_chmod(out_filename)
            success = True  # Mark success only if all writes complete
        except Exception as e:
            self._console_log(
                f"Error during gzip of {input_filename} to {out_filename}: {e}. Rolled back if possible.",
                stack=True,
            )
            # Attempt to remove potentially incomplete .gz file
            if os.path.exists(out_filename):
                try:
                    os.remove(out_filename)
                except Exception as e_rem:
                    self._console_log(
                        f"Could not remove incomplete/problematic gz file {out_filename}: {e_rem}",
                        stack=False,
                    )
        finally:
            if success:
                try:
                    os.remove(input_filename)  # Only remove original if gzip succeeded
                    self._console_log(f"#gzipped: {out_filename}", stack=False)
                except Exception as e_rem_orig:
                    self._console_log(
                        f"Failed to remove original file {input_filename} after successful gzip: {e_rem_orig}",
                        stack=True,
                    )
            # else: original input_filename is preserved if gzip failed

    def _do_chown_and_chmod(self, filename: str) -> None:
        """Apply the configured owner and mode to *filename* where they differ.

        This is best-effort. Only the owner of a file (or root) can chmod it,
        and only root can chown it. When several users share a log, a process
        often opens a file that another user created. That file is writable,
        so an error here must not drop the record (Issue #87). Errors are only
        reported in debug mode, like other non-fatal problems in this class.
        """
        if self.chmod is None and self._set_uid is None:
            return
        try:
            st = os.stat(filename)
        except OSError as e:
            self._console_log(f"Cannot stat {filename} to set owner/mode: {e}")
            return

        uid, gid = self._set_uid, self._set_gid
        if (
            HAS_CHOWN
            and uid is not None
            and gid is not None
            and (st.st_uid, st.st_gid) != (uid, gid)
        ):
            try:
                os.chown(  # pyright: ignore[reportAttributeAccessIssue]
                    filename, uid, gid
                )
            except OSError as e:
                self._console_log(f"Cannot chown {filename}: {e}")

        if (
            HAS_CHMOD
            and self.chmod is not None
            and stat.S_IMODE(st.st_mode) != self.chmod
        ):
            try:
                os.chmod(filename, self.chmod)
            except OSError as e:
                self._console_log(f"Cannot chmod {filename}: {e}")

    def _atomic_create_with_perms(self, target_path: str) -> bool:
        """Pre-create *target_path* atomically with the configured ownership
        and permissions, so the file never appears in the filesystem with
        intermediate (umask-derived) perms.

        Without this, _open_lockfile() / do_open() / do_gzip() all create
        files using the configured umask and call _do_chown_and_chmod()
        afterward to apply the target perms. Between creation and chmod, a
        different-user process that opens the file gets PermissionError
        because the umask-derived perms are too restrictive. See
        tests/test_perm_race.py.

        Strategy: create a hidden temp file in the same directory (so it
        lands on the same filesystem), apply chown/chmod to it, then
        atomically link it into place under the target name. POSIX
        guarantees os.link() is atomic and refuses to overwrite. Other
        processes therefore only ever see the file with correct perms or not
        at all.

        The temp file path is then unlinked: on POSIX the inode survives
        because the target name still references it; on Windows os.rename()
        is used instead and the temp file is consumed by the rename.

        Returns True if this call created the target file, False otherwise
        (no perms configured, file already exists, another process won the
        race, or the filesystem can't do this). Callers always proceed with
        their normal open afterward, so on False they fall back to creating
        the file and applying the perms after, as in 0.9.29 and earlier.
        """
        # Skip the work entirely when no perm config applies. This keeps
        # the syscall cost at zero for the vast majority of users who
        # don't set chmod or owner.
        if self.chmod is None and self._set_uid is None:
            return False
        # Skip if the file already exists. Once a file is on disk with
        # the right perms (from a prior process or a prior call), there's
        # nothing to fix and the link() below would just FileExistsError.
        if os.path.exists(target_path):
            return False

        dir_name, base_name = os.path.split(target_path)
        tmp_path = os.path.join(dir_name, f".{base_name}.{randbits(64):08}.tmp")
        try:
            # Create the temp file with mode 0o666 under the configured umask,
            # the same way open() creates the log file. This matters when only
            # `owner` is set: tempfile.mkstemp() always uses 0o600, which
            # ignored the umask.
            with self._alter_umask():
                fd = os.open(tmp_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666)
            os.close(fd)
        except OSError as e:
            self._console_log(f"Cannot create temp file {tmp_path}: {e}")
            return False

        try:
            self._do_chown_and_chmod(tmp_path)
            if os.name == "nt":
                # Hard links on Windows have surprising semantics on some
                # filesystems; rename is the portable choice. os.rename()
                # refuses to overwrite on Windows. The temp file is consumed
                # by the rename, so the unlink in the finally block raises
                # FileNotFoundError, which we suppress below.
                os.rename(tmp_path, target_path)
            else:
                os.link(tmp_path, target_path)
        except FileExistsError:
            # Another process won the create race. That's fine; we
            # leave their file alone and let the caller open it.
            return False
        except OSError as e:
            # Some filesystems have no hard links (FAT/exFAT, many SMB/CIFS
            # and FUSE mounts), so os.link() fails with EOPNOTSUPP or EPERM.
            # Let the caller fall back to create-then-chmod.
            self._console_log(f"Cannot link {tmp_path} to {target_path}: {e}")
            return False
        finally:
            # A stray hidden temp file is better than a lost record, so
            # ignore any error here.
            with suppress(OSError):
                os.unlink(tmp_path)
        return True


# noinspection PyProtectedMember
class ConcurrentTimedRotatingFileHandler(TimedRotatingFileHandler):
    """A time-based rotating log handler that supports concurrent access across
    multiple processes or hosts (using logs on a shared network drive).

    You can also include size-based rotation by setting maxBytes > 0.
    WARNING: if you only want time-based rollover and NOT also size-based, set maxBytes=0,
    which is already the default.
    Please note that when size-based rotation is done, it still uses the naming scheme
    of the time-based rotation. If multiple rotations had to be done within the timeframe of
    the time-based rollover name, then a number like ".1" will be appended to the end of the name.

    Note that `errors` is ignored unless using Python 3.9 or later. `delay` is
    ignored; the log file is always created when the first record is written.
    """

    # Define a reasonable minimum timestamp, e.g., Jan 1, 2000 00:00:00 UTC
    MIN_VALID_TIMESTAMP = 946684800

    def __init__(  # type: ignore[no-untyped-def] # noqa: PLR0913, PLR0917
        self,
        filename: LogFilenameType,
        when: str = "h",
        interval: int = 1,
        backupCount: int = 0,
        encoding: Optional[str] = None,
        delay: bool = False,  # noqa: ARG002
        utc: bool = False,
        atTime: Optional[dt.time] = None,
        errors: Optional[str] = None,
        maxBytes: int = 0,
        use_gzip: bool = False,
        owner: Optional[Tuple[str, str]] = None,
        chmod: Optional[int] = None,
        umask: Optional[int] = None,
        newline: Optional[str] = None,
        terminator: str = "\n",
        unicode_error_policy: str = "ignore",
        lock_file_directory: Optional[str] = None,
        keep_file_open: bool = True,  # New parameter, default to True for better performance
        **kwargs,
    ):
        kwargs.pop("mode", None)
        trfh_kwargs: Dict[str, Optional[str]] = {}
        if sys.version_info >= (3, 9):
            trfh_kwargs["errors"] = errors
        TimedRotatingFileHandler.__init__(
            self,
            filename,
            when=when,
            interval=interval,
            backupCount=backupCount,
            encoding=encoding,
            # Always delay, whatever the caller passed. Otherwise the stdlib
            # creates the log file here, with the process umask and without
            # the configured chmod/owner. The stream would be closed right
            # below anyway; self.clh opens the file when it first writes.
            delay=True,
            utc=utc,
            atTime=atTime,
            **trfh_kwargs,
        )
        self.clh = ConcurrentRotatingFileHandler(
            filename,
            mode="a",
            backupCount=backupCount,
            encoding=encoding,
            delay=None,
            maxBytes=maxBytes,
            use_gzip=use_gzip,
            owner=owner,
            chmod=chmod,
            umask=umask,
            newline=newline,
            terminator=terminator,
            unicode_error_policy=unicode_error_policy,
            lock_file_directory=lock_file_directory,
            keep_file_open=keep_file_open,  # Pass through to the ConcurrentRotatingFileHandler
            **kwargs,
        )
        self.num_rollovers = 0
        self.__internal_close()
        self.finalize_handler_configuration()
        self.initialize_rollover_time()

    def __internal_close(self) -> None:
        # Don't need or want to hold the main logfile handle open unless we're actively writing to it.
        if self.stream:
            if not self.stream.closed:
                try:
                    self.stream.flush()
                except Exception as e_flush:  # Catch potential flush errors
                    # Check if clh and its _debug attribute exist, common during initialization/teardown
                    if (
                        hasattr(self, "clh")
                        and hasattr(self.clh, "_debug")
                        and self.clh._debug
                    ):
                        self._console_log(
                            f"Exception during self.stream flush in __internal_close: {e_flush}",
                            stack=False,
                        )
                try:
                    self.stream.close()
                except Exception as e_close:
                    if (
                        hasattr(self, "clh")
                        and hasattr(self.clh, "_debug")
                        and self.clh._debug
                    ):
                        self._console_log(
                            f"Exception during self.stream close in __internal_close: {e_close}",
                            stack=False,
                        )
            self.stream = None

    def _console_log(self, msg: str, stack: bool = False) -> None:
        self.clh._console_log(msg, stack=stack)

    def _get_current_time(self) -> int:
        """Gets the current time as an integer timestamp, with validation and a recovery attempt."""
        current_time = int(time.time())
        if current_time < self.MIN_VALID_TIMESTAMP:
            self._console_log(
                f"CRITICAL: time.time() returned an unexpected low value: {current_time}. "
                "Attempting recovery with datetime.datetime.now().",
                stack=True,
            )
            # Recovery attempt
            try:
                if self.utc:
                    current_time = int(dt.datetime.now(dt.timezone.utc).timestamp())
                else:
                    current_time = int(dt.datetime.now().timestamp())  # noqa: DTZ005
            except Exception as e_recovery:
                self._console_log(
                    f"Recovery attempt with datetime.now() failed: {e_recovery}",
                )
                # If recovery also fails, the check below will catch it.

            if current_time < self.MIN_VALID_TIMESTAMP:  # Re-check after recovery
                self._console_log(
                    f"CRITICAL: System time still invalid ({current_time}) after recovery attempt. Raising error.",
                )
                raise RuntimeError(
                    f"System time ({current_time}) is invalid and recovery failed."
                )
        return current_time

    def emit(self, record: logging.LogRecord) -> None:
        """
        Emit a record.

        Override from parent class to handle file locking for the duration of rollover and write.
        This also does the formatting *before* locks are obtained, in case the format itself does
        logging calls from within. Rollover also occurs while the lock is held.
        """
        try:
            msg = self.format(record)
            # Not inside the try block: if this fails, another thread may hold
            # the lock, and _do_unlock() would release it.
            owns_lock = self.clh._do_lock() is not False
            try:
                # CRITICAL: Call the check method on the composed handler
                self.clh._check_stream()

                try:
                    # A nested call must not rotate: the outer call may be
                    # in the middle of a rotation or a write.
                    if owns_lock and self.shouldRollover(record):
                        self.doRollover()
                except Exception as e:
                    self._console_log(
                        "Unable to do rollover: {}\n{}".format(
                            e, traceback.format_exc()
                        )
                    )
                    # time.sleep(1000)

                self.clh.do_write(msg)

            finally:
                if owns_lock:
                    self.clh._do_unlock()
        except (KeyboardInterrupt, SystemExit):
            raise
        except Exception:
            self.handleError(record)

    def read_rollover_time(self) -> None:
        # Lock must be held before calling this method
        lock_file = self.clh.stream_lock
        if not lock_file:
            self._console_log(
                "No lock file object (self.clh.stream_lock is None). Cannot read rollover time. Re-computing.",
            )
            current_time = self._get_current_time()
            self.rolloverAt = self.computeRollover(current_time)
            self._console_log(
                f"No lock_file object, computed new rolloverAt: {self.rolloverAt}"
            )
            return

        if not self.clh.is_locked:
            self._console_log(
                "Lock not held while trying to read rollover time. This is unsafe. Re-computing.",
            )
            # This situation implies a deeper issue if called without a lock.
            current_time = self._get_current_time()
            self.rolloverAt = self.computeRollover(current_time)
            self._console_log(
                f"Lock not held, computed new rolloverAt: {self.rolloverAt}"
            )
            return

        raw_time_str = ""  # Initialize for logging in case of early OSError
        try:
            lock_file.seek(0)
            raw_time_str = lock_file.read().strip()
            if not raw_time_str:  # Empty file content
                raise ValueError("Lock file content is empty.")

            parsed_time = int(raw_time_str)
            # Validate the parsed time against an absolute minimum
            if parsed_time >= self.MIN_VALID_TIMESTAMP:
                self.rolloverAt = parsed_time
                # Can be verbose
                # self._console_log(f"Read rollover time: {self.rolloverAt} from lock file.")
            else:
                # Parsed time is too old or invalid (e.g., 0 or negative)
                self._console_log(
                    f"Invalid or too old rollover time ({parsed_time}) found in lock file. Re-computing.",
                )
                current_time = self._get_current_time()  # Use validated time
                self.rolloverAt = self.computeRollover(current_time)
        except (OSError, ValueError) as e:
            self._console_log(
                f"Couldn't read or parse rollover time from lock file (content: '{raw_time_str}'): {e}. "
                "Computing a new rollover time.",
            )
            current_time = self._get_current_time()  # Use validated time
            self.rolloverAt = self.computeRollover(current_time)

    def write_rollover_time(self) -> None:
        """Write the next rollover time (current value of self.rolloverAt) to the lock file."""
        # Callers (doRollover, initialize_rollover_time) are responsible for ensuring
        # self.rolloverAt is valid before this method is called.

        lock_file = self.clh.stream_lock
        if not lock_file or not self.clh.is_locked:
            self._console_log(
                "No rollover time (lock) file to write to or lock not held. Cannot persist rolloverTime.",
                stack=True,
            )
            return

        lock_file.seek(0)
        lock_file.write(str(self.rolloverAt))
        lock_file.truncate()
        lock_file.flush()
        os.fsync(lock_file.fileno())
        self._console_log(f"Wrote rollover time: {self.rolloverAt}")

    def finalize_handler_configuration(self) -> None:
        """Hook method called during initialization, after parent class setup but
        before the first potential rollover.

        Subclasses can override this method to customize handler configuration such as
        self.suffix, self.namer, or other attributes before initialize_rollover_time()
        is called (which may trigger an initial rollover if the time is in the past).

        Example:
            class CustomHandler(ConcurrentTimedRotatingFileHandler):
                def finalize_handler_configuration(self):
                    super().finalize_handler_configuration()
                    self.suffix = "%Y-%m-%d_%H-%M-%S.log"
        """

    def initialize_rollover_time(self) -> None:
        """Run by the __init__ to read an existing rollover time from the lockfile,
        and if it can't do that, compute and write a new one."""
        owns_lock = self.clh._do_lock() is not False
        try:
            self.read_rollover_time()
            self._console_log(
                f"Initializing; current self.rolloverAt after read_rollover_time: {self.rolloverAt}"
            )

            current_time_for_init = self._get_current_time()

            # If the rollover time is in the past, perform rollovers until we are caught up.
            while self.rolloverAt <= current_time_for_init:
                # The doRollover method will use the current (past) self.rolloverAt to name the rotated file,
                # and then it will automatically compute and write the next rollover time.
                self.doRollover()

            # Always validate and ensure we have a future rolloverAt
            if self.rolloverAt <= current_time_for_init:
                self._console_log(
                    f"Rollover time {self.rolloverAt} is in the past or current. Re-calculating to future."
                )
                new_rollover_at = self.computeRollover(current_time_for_init)
                while new_rollover_at <= current_time_for_init:
                    new_rollover_at += self.interval
                self.rolloverAt = new_rollover_at

            # Always write if valid (handles both new computation and empty file cases)
            if self.rolloverAt >= self.MIN_VALID_TIMESTAMP:
                self.write_rollover_time()
                self._console_log(
                    f"Initialized and wrote rollover time: {self.rolloverAt}"
                )
            else:
                self._console_log(
                    f"CRITICAL: rolloverAt ({self.rolloverAt}) is invalid. Not writing.",
                    stack=True,
                )
        finally:
            if owns_lock:
                self.clh._do_unlock()

    def shouldRollover(self, record: logging.LogRecord) -> bool:
        """
        Determine if the rollover should occur. This implementation uses the
        validated _get_current_time() for the time-based check.
        """
        self.read_rollover_time()  # Syncs self.rolloverAt from shared state

        # 1. Check for time-based rollover using our safe time function
        t = self._get_current_time()
        time_rollover_needed = t >= self.rolloverAt

        # 2. Check for size-based rollover
        size_rollover_needed = self.clh.shouldRollover(record)

        return time_rollover_needed or size_rollover_needed

    def _next_rotation_filename(self, period_name: str) -> str:
        """Choose a name that sorts after every backup for this period.

        Cleanup can leave gaps, including the unnumbered name. Reusing a gap
        would make getFilesToDelete() treat the new backup as an old one.
        Both plain and compressed backups share the counter across restarts.
        """
        directory, basename = os.path.split(period_name)
        prefix = basename + "."
        counter = 0
        # A custom rotator may create its own directory, or may only have
        # write access. In that case fall back to checking individual names.
        with suppress(FileNotFoundError, PermissionError):
            for name in os.listdir(directory or "."):
                if not name.startswith(prefix):
                    continue
                suffix = name[len(prefix) :]
                if suffix.endswith(".gz"):
                    suffix = suffix[:-3]
                if suffix.isdecimal():
                    counter = max(counter, int(suffix) + 1)

        candidate = f"{period_name}.{counter}" if counter else period_name
        while os.path.exists(candidate) or os.path.exists(candidate + ".gz"):
            counter += 1
            candidate = f"{period_name}.{counter}"
        return candidate

    def doRollover(self) -> None:  # noqa: C901, PLR0912, PLR0915
        """
        do a rollover; in this case, a date/time stamp is appended to the filename
        when the rollover happens.  However, you want the file to be named for the
        start of the interval, not the current time.  If there is a backup count,
        then we have to get a list of matching filenames, sort them and remove
        the one with the oldest suffix.

        This code was adapted from the TimedRotatingFileHandler class from Python 3.11.
        """
        # Make sure we close both our own stream and the ConcurrentHandler's stream
        if self.stream:
            self.stream.close()
            self.stream = None

        # Some of this code is duplicated in parent class, could be refactored out
        if self.clh.stream:
            # fsync paranoia for gzip + POSIX
            if not self.clh.stream.closed:
                try:
                    self.clh.stream.flush()
                    if self.clh.use_gzip and self.clh.is_posix:
                        os.fsync(self.clh.stream.fileno())
                except OSError as e_fsync:  # More specific for fsync
                    if self.clh._debug:
                        self.clh._console_log(
                            f"Error during clh.stream flush/fsync in doRollover: {e_fsync}",
                        )
                except Exception as e_flush:  # Catch other potential flush errors
                    if self.clh._debug:
                        self.clh._console_log(
                            f"Exception during clh.stream flush in doRollover: {e_flush}",
                        )
                try:
                    self.clh.stream.close()
                except Exception as e_close:  # Catch potential close errors
                    if self.clh._debug:
                        self.clh._console_log(
                            f"Exception during clh.stream close in doRollover: {e_close}",
                        )
            self.clh.stream = None

        self.__internal_close()

        # get the time that this sequence started at and make it a TimeTuple
        currentTime = self._get_current_time()  # Use validated current time

        # Early validation of self.rolloverAt (which should have been sanitized by read_rollover_time)
        if self.rolloverAt < self.MIN_VALID_TIMESTAMP:
            self._console_log(
                f"CRITICAL: At start of doRollover, self.rolloverAt ({self.rolloverAt}) is still invalid "
                f"despite prior sanitization attempts. currentTime={currentTime}. Skipping this rollover.",
                stack=True,
            )
            # Streams should already be closed by calls above.
            return  # Skip this rollover attempt

        dstNow = time.localtime(currentTime)[-1]
        t = self.rolloverAt - self.interval
        if self.utc:
            timeTuple = time.gmtime(t)
        else:
            timeTuple = time.localtime(t)
            dstThen = timeTuple[-1]
            if dstNow != dstThen:
                addend = 3600 if dstNow else -3600
                timeTuple = time.localtime(t + addend)

        if t < 0:  # Warn if the calculated period start is before epoch UTC
            # Get the year from the potentially adjusted timeTuple for more accurate logging
            year_for_log = time.strftime("%Y", timeTuple)
            self._console_log(
                f"Warning: Calculated timestamp 't' for filename is negative ({t}), "
                f"derived from self.rolloverAt={self.rolloverAt} and self.interval={self.interval}. "
                f"Resulting year for filename: {year_for_log}",
                stack=False,
            )

        dfn = self.rotation_filename(
            self.baseFilename + "." + time.strftime(self.suffix, timeTuple)
        )

        dfn = self._next_rotation_filename(dfn)

        self.rotate(self.baseFilename, dfn)
        # If the namer or rotator logged a record, that reopened the stream,
        # which now points to the rotated file.
        self.clh._close()

        if self.clh.use_gzip:
            self.clh.do_gzip(dfn)

        if self.backupCount > 0:
            # File will already have gzip extension here if applicable
            # Thanks to @moynihan
            for file in self.getFilesToDelete():
                os.remove(file)

        newRolloverAt = self.computeRollover(currentTime)
        while newRolloverAt <= currentTime:
            newRolloverAt = newRolloverAt + self.interval
        # If DST changes and midnight or weekly rollover, adjust for this.
        if (self.when == "MIDNIGHT" or self.when.startswith("W")) and not self.utc:
            dstAtRollover = time.localtime(newRolloverAt)[-1]
            if dstNow != dstAtRollover:
                if not dstNow:  # noqa: SIM108
                    # DST kicks in before next rollover, so we need to deduct an hour
                    addend = -3600
                else:
                    # DST bows out before next rollover, so we need to add an hour
                    addend = 3600
                newRolloverAt += addend

        # Validate newRolloverAt before persisting
        if newRolloverAt < self.MIN_VALID_TIMESTAMP:
            self._console_log(
                f"CRITICAL: Calculated newRolloverAt for next period ({newRolloverAt}) is invalid "
                f"(based on currentTime={currentTime}). NOT updating lock file. "
                f"Rotated file is {dfn}.",
                stack=True,
            )
            # self.num_rollovers not incremented as full cycle isn't clean
        else:
            self.num_rollovers += 1
            self.rolloverAt = newRolloverAt
            self.write_rollover_time()  # Write the validated new rollover time
            self._console_log(
                f"Rotation completed. Next rollover at: {self.rolloverAt} ({dfn})"
            )

    def getFilesToDelete(self) -> List[str]:  # noqa: C901
        """
        Determine the files to delete when rolling over.
        This version correctly parses filenames with date/time stamps and optional
        counters, and safely ignores files with malformed dates instead of
        falling back to modification time.

        NOTE: Only files matching the current rotation format will be considered
        for deletion. If you change the rotation interval (e.g., from daily to
        hourly), old files with different formats will be preserved and must be
        manually cleaned up.
        """
        dirName, baseName = os.path.split(self.baseFilename)
        fileNames = os.listdir(dirName)
        file_data_for_sorting = []

        for fileName in fileNames:
            # Huh... interesting. PyCharm detected a 20 line duplicate here
            # with code in portalocker/__init__.py. That may suggest this is a common pattern.
            if fileName == baseName or not fileName.startswith(baseName + "."):
                continue

            candidate_path = os.path.join(dirName, fileName)
            time_part = ""
            counter_part = 0
            parse_name = fileName
            if parse_name.endswith(".gz"):
                parse_name = parse_name[:-3]

            parts = parse_name[len(baseName) + 1 :].split(".")

            for i, part in enumerate(parts):
                if self.extMatch.match(part):
                    time_part = part
                    if i + 1 < len(parts) and parts[i + 1].isdigit():
                        counter_part = int(parts[i + 1])
                    break

            if not time_part:
                continue

            try:
                time_tuple = time.strptime(time_part, self.suffix)
                timestamp = time.mktime(time_tuple)
                file_data_for_sorting.append((timestamp, counter_part, candidate_path))
            except (ValueError, TypeError):
                # If a file has a part that looks like a date but doesn't parse, it's invalid.
                # Log it and SKIP it rather than guessing its age from mtime.
                if self.clh._debug:
                    self._console_log(
                        f"Could not parse date from {fileName}. Skipping from cleanup."
                    )
                continue

        if len(file_data_for_sorting) <= self.backupCount:
            return []

        file_data_for_sorting.sort()
        num_to_delete = len(file_data_for_sorting) - self.backupCount
        files_to_delete = [item[2] for item in file_data_for_sorting][:num_to_delete]

        if self.clh._debug:
            self._console_log(
                f"Found {len(file_data_for_sorting)} valid log files, keeping {self.backupCount}, "
                f"deleting {num_to_delete} files: {files_to_delete}"
            )

        return files_to_delete

    def close(self) -> None:
        """Close all resources."""
        # Make sure we properly close the CLH instance too
        if hasattr(self, "clh") and self.clh:
            with suppress(Exception):
                self.clh.close()
                if self.clh._defer_close(super().close):
                    return
        super(ConcurrentTimedRotatingFileHandler, self).close()


# Publish these classes to the "logging.handlers" module, so they can be used
# from a logging config file via logging.config.fileConfig().
import logging.handlers  # noqa: E402

logging.handlers.ConcurrentRotatingFileHandler = ConcurrentRotatingFileHandler  # type: ignore[attr-defined]
logging.handlers.ConcurrentTimedRotatingFileHandler = ConcurrentTimedRotatingFileHandler  # type: ignore[attr-defined]
