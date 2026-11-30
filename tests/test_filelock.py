"""Tests for the portable advisory lock.

Regression guard: `treasury` and `notifications` used to import `fcntl` directly,
which is Unix-only and made the whole package unimportable on Windows. These
tests assert the portable path works and that a second acquirer is actually
excluded on this platform.
"""

from __future__ import annotations

import io
import os
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path

import pytest

from solvent import _filelock


class TestFileLock(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.lock_path = Path(self._tmp.name) / "thing.lock"
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_acquire_and_release_file_object(self) -> None:
        with open(self.lock_path, "w") as handle:
            _filelock.acquire(handle)
            _filelock.release(handle)

    def test_acquire_and_release_raw_fd(self) -> None:
        import os

        fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR)
        try:
            _filelock.acquire(fd)
            _filelock.release(fd)
        finally:
            os.close(fd)

    def test_non_blocking_acquire_raises_when_held(self) -> None:
        with open(self.lock_path, "w") as first:
            _filelock.acquire(first)
            with open(self.lock_path, "w") as second:
                with self.assertRaises(BlockingIOError):
                    _filelock.acquire(second, blocking=False)
            _filelock.release(first)

    def test_release_is_idempotent(self) -> None:
        with open(self.lock_path, "w") as handle:
            _filelock.acquire(handle)
            _filelock.release(handle)
            _filelock.release(handle)  # must not raise

    def test_lock_is_reacquirable_after_release(self) -> None:
        with open(self.lock_path, "w") as handle:
            _filelock.acquire(handle)
            _filelock.release(handle)
            _filelock.acquire(handle, blocking=False)
            _filelock.release(handle)

    def test_timeout_raises_when_lock_held(self) -> None:
        with open(self.lock_path, "w") as first:
            _filelock.acquire(first)
            with open(self.lock_path, "w") as second:
                with self.assertRaises(BlockingIOError):
                    _filelock.acquire(second, timeout=0.1)
            _filelock.release(first)


if __name__ == "__main__":
    unittest.main()


# ---- Windows lock path, on any OS ----------------------------------------
#
# CI runs only on Linux, so the msvcrt branch never ran. These tests drive it
# with a stand-in msvcrt that behaves like a one-byte range lock: a second
# non-blocking lock on a held byte fails with OSError, as the real one does.


class _FakeMsvcrt:
    LK_NBLCK, LK_UNLCK = 2, 0

    def __init__(self) -> None:
        self.holder: int | None = None
        self.offsets: list[int] = []
        self._mutex = threading.Lock()

    def locking(self, fd: int, mode: int, nbytes: int) -> None:
        assert nbytes == _filelock._LOCK_BYTES
        with self._mutex:
            if mode == self.LK_NBLCK:
                self.offsets.append(os.lseek(fd, 0, os.SEEK_CUR))
                if self.holder is not None:
                    raise OSError(36, "Resource deadlock avoided")
                self.holder = fd
            elif mode == self.LK_UNLCK:
                if self.holder != fd:
                    raise OSError(13, "Permission denied")
                self.holder = None


@pytest.fixture
def windows(monkeypatch):
    """Run _filelock's Windows branch against the stand-in msvcrt."""
    fake = _FakeMsvcrt()
    nt_os = types.SimpleNamespace(
        name="nt", lseek=os.lseek, SEEK_SET=os.SEEK_SET, SEEK_CUR=os.SEEK_CUR
    )
    monkeypatch.setattr(_filelock, "os", nt_os)
    monkeypatch.setattr(_filelock, "msvcrt", fake, raising=False)
    monkeypatch.setattr(_filelock, "_POLL_SECONDS", 0.01)
    return fake


def _open(tmp_path, name="w.lock"):
    handle = open(tmp_path / name, "a+b")
    handle.write(b"some contents")
    return handle


def test_windows_locks_the_same_byte_from_any_file_offset(windows, tmp_path):
    with _open(tmp_path) as handle:
        handle.seek(0, io.SEEK_END)  # an append handle sits at the end
        _filelock.acquire(handle)
        _filelock.release(handle)
        _filelock.acquire(handle.fileno())  # raw fd path rewinds with lseek
    assert windows.offsets == [0, 0]


def test_windows_non_blocking_acquire_raises_when_held(windows, tmp_path):
    with _open(tmp_path, "a") as first, _open(tmp_path, "b") as second:
        _filelock.acquire(first)
        with pytest.raises(BlockingIOError):
            _filelock.acquire(second, blocking=False)


def test_windows_timeout_gives_up_after_waiting(windows, tmp_path):
    with _open(tmp_path, "a") as first, _open(tmp_path, "b") as second:
        _filelock.acquire(first)
        started = time.monotonic()
        with pytest.raises(BlockingIOError):
            _filelock.acquire(second, timeout=0.1)
        assert time.monotonic() - started >= 0.1
        assert len(windows.offsets) > 2  # it polled, rather than failing at once


def test_windows_blocking_acquire_waits_for_the_holder(windows, tmp_path):
    with _open(tmp_path, "a") as first, _open(tmp_path, "b") as second:
        _filelock.acquire(first)
        threading.Timer(0.05, _filelock.release, args=(first,)).start()
        _filelock.acquire(second, timeout=5)
        assert windows.holder == second.fileno()


def test_windows_release_of_an_unheld_lock_is_a_no_op(windows, tmp_path):
    with _open(tmp_path) as handle:
        _filelock.release(handle)
        _filelock.release(handle)


def test_unseekable_handles_are_locked_without_a_rewind(windows):
    read_end, write_end = os.pipe()
    try:
        with os.fdopen(write_end, "wb", closefd=False) as pipe:
            assert _filelock._rewind(pipe, write_end) is None  # seek fails, swallowed
    finally:
        os.close(read_end)
        os.close(write_end)


def test_posix_release_swallows_a_closed_descriptor(tmp_path):
    if os.name == "nt":
        pytest.skip("POSIX branch")
    handle = open(tmp_path / "p.lock", "w")
    fd = handle.fileno()
    handle.close()
    _filelock.release(fd)  # EBADF from flock is ignored
