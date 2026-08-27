"""Windows read/replace semantics that POSIX rename provides without extra work."""

from __future__ import annotations

import io
import os
import threading
from pathlib import Path

import pytest

import platform_lock
import store


class _WindowsError(OSError):
    def __init__(self, winerror: int, message: str):
        super().__init__(message)
        self.winerror = winerror


def _staging_files(target: Path) -> list[Path]:
    return list(target.parent.glob(f"{target.name}.*.tmp*"))


def test_retry_sharing_accepts_a_short_conflict(monkeypatch):
    attempts = 0
    sleeps = []

    def operation():
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise _WindowsError(32, "destination is briefly shared")
        return "ready"

    monkeypatch.setattr(platform_lock.time, "sleep", sleeps.append)

    assert platform_lock._retry_sharing(operation, {32}) == "ready"
    assert attempts == 3
    assert sleeps == [platform_lock._RETRY_SECONDS] * 2


def test_retry_sharing_stops_at_deadline_with_original_error(monkeypatch):
    busy = _WindowsError(32, "destination stayed shared")
    ticks = iter([10.0, 11.0, 12.0])
    attempts = 0
    sleeps = []

    def operation():
        nonlocal attempts
        attempts += 1
        raise busy

    monkeypatch.setattr(platform_lock.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(platform_lock.time, "sleep", sleeps.append)

    with pytest.raises(_WindowsError) as caught:
        platform_lock._retry_sharing(operation, {32})

    assert caught.value is busy
    assert attempts == 2
    assert sleeps == [platform_lock._RETRY_SECONDS]


def test_retry_sharing_does_not_retry_an_unlisted_error(monkeypatch):
    denied = _WindowsError(87, "invalid parameter")
    sleeps = []

    monkeypatch.setattr(platform_lock.time, "sleep", sleeps.append)

    with pytest.raises(_WindowsError) as caught:
        platform_lock._retry_sharing(lambda: (_ for _ in ()).throw(denied), {32})

    assert caught.value is denied
    assert sleeps == []


def test_posix_open_and_replace_do_not_enter_retry_loop(tmp_path, monkeypatch):
    source = tmp_path / "source"
    target = tmp_path / "target"
    source.write_bytes(b"new")
    target.write_bytes(b"old")

    def unexpected(*_args):
        raise AssertionError("the POSIX path must not use the Windows retry loop")

    monkeypatch.setattr(platform_lock, "_WINDOWS", False)
    monkeypatch.setattr(platform_lock.time, "monotonic", unexpected)
    monkeypatch.setattr(platform_lock.time, "sleep", unexpected)

    with platform_lock.open_read(target) as file:
        assert file.read() == b"old"
    assert platform_lock.replace(source, target) is None
    assert target.read_bytes() == b"new"


def test_replace_does_not_retry_partial_move_error_1176(tmp_path, monkeypatch):
    source = tmp_path / "source"
    target = tmp_path / "target"
    source.write_bytes(b"new")
    target.write_bytes(b"old")
    failed = _WindowsError(1176, "replacement name was not moved")
    attempts = 0
    sleeps = []

    def partial(_src, _dst, _backup):
        nonlocal attempts
        attempts += 1
        raise failed

    monkeypatch.setattr(platform_lock, "_WINDOWS", True)
    monkeypatch.setattr(platform_lock, "_replace_existing", partial, raising=False)
    monkeypatch.setattr(platform_lock.time, "sleep", sleeps.append)

    with pytest.raises(_WindowsError) as caught:
        platform_lock.replace(source, target)

    assert caught.value is failed
    assert attempts == 1
    assert sleeps == []
    assert target.read_bytes() == b"old"
    assert source.read_bytes() == b"new"


def test_replace_restores_old_file_after_error_1177(tmp_path, monkeypatch):
    source = tmp_path / "source"
    target = tmp_path / "target"
    source.write_bytes(b"new")
    target.write_bytes(b"old")
    failed = _WindowsError(1177, "replacement installed with merge errors")

    def partial(_src, dst, backup):
        os.replace(dst, backup)
        raise failed

    monkeypatch.setattr(platform_lock, "_WINDOWS", True)
    monkeypatch.setattr(platform_lock, "_replace_existing", partial, raising=False)

    with pytest.raises(_WindowsError) as caught:
        platform_lock.replace(source, target)

    assert caught.value is failed
    assert target.read_bytes() == b"old"
    assert source.read_bytes() == b"new"
    assert not Path(f"{source}.bak").exists()


def test_replace_preserves_backup_when_error_1177_restore_fails(tmp_path, monkeypatch):
    source = tmp_path / "source"
    target = tmp_path / "target"
    source.write_bytes(b"new")
    target.write_bytes(b"old")
    backup = Path(f"{source}.bak")
    real_replace = os.replace

    def partial(_src, dst, backup_path):
        real_replace(dst, backup_path)
        raise _WindowsError(1177, "replacement installed with merge errors")

    def denied(_src, _dst):
        raise _WindowsError(5, "restore denied")

    monkeypatch.setattr(platform_lock, "_WINDOWS", True)
    monkeypatch.setattr(platform_lock, "_replace_existing", partial, raising=False)
    monkeypatch.setattr(platform_lock.os, "replace", denied)
    monkeypatch.setattr(
        platform_lock,
        "_retry_sharing",
        lambda operation, _errors: operation(),
    )

    with pytest.raises(OSError, match="old file preserved at"):
        platform_lock.replace(source, target)

    assert not target.exists()
    assert backup.read_bytes() == b"old"
    assert source.read_bytes() == b"new"


def test_replace_falls_back_when_destination_is_missing(tmp_path, monkeypatch):
    source = tmp_path / "source"
    target = tmp_path / "target"
    source.write_bytes(b"new")

    monkeypatch.setattr(platform_lock, "_WINDOWS", True)
    monkeypatch.setattr(
        platform_lock,
        "_replace_existing",
        lambda *_args: (_ for _ in ()).throw(FileNotFoundError("no destination")),
        raising=False,
    )

    assert platform_lock.replace(source, target) is None
    assert target.read_bytes() == b"new"


def test_true_missing_read_does_not_create_a_sidecar(tmp_path, monkeypatch):
    target = tmp_path / "missing"
    monkeypatch.setattr(store, "_WINDOWS", True)

    with pytest.raises(FileNotFoundError), store._open_read(target):
        pass

    assert not store._lock_path(target).exists()


def test_transient_missing_name_gets_one_immediate_reopen(monkeypatch):
    calls = 0

    def opened(_path):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise FileNotFoundError("ReplaceFileW is between names")
        return io.BytesIO(b"new")

    monkeypatch.setattr(store, "_WINDOWS", True)
    monkeypatch.setattr(platform_lock, "open_read", opened)
    monkeypatch.setattr(
        platform_lock,
        "acquire",
        lambda _file: (_ for _ in ()).throw(AssertionError("lock should not be needed")),
    )

    with store._open_read(Path("value")) as file:
        assert file.read() == b"new"
    assert calls == 2


def test_repeated_missing_name_waits_on_existing_sidecar(tmp_path, monkeypatch):
    target = tmp_path / "value"
    store._lock_path(target).touch()
    calls = 0
    events = []

    def opened(_path):
        nonlocal calls
        calls += 1
        if calls < 3:
            raise FileNotFoundError("ReplaceFileW is between names")
        return io.BytesIO(b"new")

    monkeypatch.setattr(store, "_WINDOWS", True)
    monkeypatch.setattr(platform_lock, "open_read", opened)
    monkeypatch.setattr(platform_lock, "acquire", lambda _file: events.append("acquire"))
    monkeypatch.setattr(platform_lock, "release", lambda _file: events.append("release"))

    with store._open_read(target) as file:
        assert file.read() == b"new"

    assert calls == 3
    assert events == ["acquire", "release"]


def test_missing_read_under_held_lock_does_not_reacquire(tmp_path, monkeypatch):
    target = tmp_path / "value"
    acquires = 0
    releases = 0
    real_acquire = platform_lock.acquire
    real_release = platform_lock.release

    def acquire(file):
        nonlocal acquires
        acquires += 1
        real_acquire(file)

    def release(file):
        nonlocal releases
        releases += 1
        real_release(file)

    monkeypatch.setattr(store, "_WINDOWS", True)
    monkeypatch.setattr(platform_lock, "acquire", acquire)
    monkeypatch.setattr(platform_lock, "release", release)
    monkeypatch.setattr(
        platform_lock,
        "open_read",
        lambda _path: (_ for _ in ()).throw(FileNotFoundError("not created yet")),
    )

    with store._locked(target):
        with pytest.raises(FileNotFoundError), store._open_read(target):
            pass

    assert acquires == 1
    assert releases == 1


def test_store_lock_is_reentrant_in_one_thread(tmp_path, monkeypatch):
    target = tmp_path / "value"
    acquires = 0
    releases = 0
    real_acquire = platform_lock.acquire
    real_release = platform_lock.release

    def acquire(file):
        nonlocal acquires
        acquires += 1
        real_acquire(file)

    def release(file):
        nonlocal releases
        releases += 1
        real_release(file)

    monkeypatch.setattr(platform_lock, "acquire", acquire)
    monkeypatch.setattr(platform_lock, "release", release)

    with store._locked(target), store._locked(target):
        assert os.path.abspath(store._lock_path(target)) in store._held_locks()

    assert acquires == 1
    assert releases == 1


def test_windows_lock_refreshes_sidecar_before_replacement(tmp_path, monkeypatch):
    target = tmp_path / "value"
    lock = store._lock_path(target)
    lock.touch()
    os.utime(lock, (1, 1))
    monkeypatch.setattr(store, "_WINDOWS", True)

    with store._locked(target):
        store._replace(target, b"value")
    assert lock.stat().st_mtime > 1


def test_windows_note_create_uses_only_authoritative_gated_cap_check(tmp_path, monkeypatch):
    (tmp_path / ".reaped").touch()
    checks = 0
    real_check = store._check_note_total

    def counted_check(root):
        nonlocal checks
        checks += 1
        return real_check(root)

    monkeypatch.setattr(store, "_WINDOWS", True)
    monkeypatch.setattr(store, "_check_note_total", counted_check)

    store.note_set(tmp_path, "ns", "key", "value")

    assert checks == 1
    assert store.note_get(tmp_path, "ns", "key") == "value"


def test_namespace_count_does_not_gain_a_persistent_target_lock(tmp_path):
    (tmp_path / ".reaped").touch()
    store.note_set(tmp_path, "ns", "key", "value")
    ns_dir = store._note_ns_dir(tmp_path, "ns")

    assert not store._lock_path(ns_dir / store.NOTES_FILE).exists()


def test_note_get_treats_only_file_not_found_as_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(
        store,
        "_read_text",
        lambda _path: (_ for _ in ()).throw(FileNotFoundError("reaped")),
    )

    assert store.note_get(tmp_path, "ns", "key") is None


def test_note_get_propagates_permission_errors(tmp_path, monkeypatch):
    denied = PermissionError("read denied")
    monkeypatch.setattr(store, "_read_text", lambda _path: (_ for _ in ()).throw(denied))

    with pytest.raises(PermissionError) as caught:
        store.note_get(tmp_path, "ns", "key")

    assert caught.value is denied


@pytest.mark.skipif(os.name != "nt", reason="exercises native Windows replacement")
def test_windows_open_reader_keeps_old_bytes_while_path_gets_new_bytes(tmp_path):
    target = tmp_path / "value"
    source = tmp_path / "value.writer.tmp"
    target.write_bytes(b"old")
    source.write_bytes(b"new")

    reader = platform_lock.open_read(target)
    try:
        assert platform_lock.replace(source, target) is None
        assert reader.read() == b"old"
        assert target.read_bytes() == b"new"
    finally:
        reader.close()

    assert _staging_files(target) == []


@pytest.mark.skipif(os.name != "nt", reason="exercises native Windows coordination")
def test_windows_first_note_room_and_counter_do_not_self_deadlock(tmp_path):
    (tmp_path / ".reaped").touch()
    errors = []

    def create():
        try:
            store.note_set(tmp_path, "ns", "key", "value")
            store._write_record(tmp_path, "new-room", "bot", "hello")
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=create)
    thread.start()
    thread.join(10)

    assert not thread.is_alive()
    assert errors == []
    assert store.note_get(tmp_path, "ns", "key") == "value"
    assert store.last_seq(tmp_path, "new-room") == 1


@pytest.mark.skipif(os.name != "nt", reason="exercises native Windows coordination")
def test_windows_note_readers_keep_a_value_during_repeated_writes(tmp_path):
    (tmp_path / ".reaped").touch()
    store.note_set(tmp_path, "shared", "key", "seed")
    start = threading.Event()
    done = threading.Event()
    remaining = 2
    guard = threading.Lock()
    errors = []

    def writer(tag):
        nonlocal remaining
        start.wait()
        try:
            for index in range(25):
                store.note_set(tmp_path, "shared", "key", f"{tag}:{index}")
        except BaseException as exc:
            errors.append(exc)
        finally:
            with guard:
                remaining -= 1
                if remaining == 0:
                    done.set()

    def reader():
        start.wait()
        try:
            while not done.is_set():
                assert store.note_get(tmp_path, "shared", "key") is not None
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=reader) for _ in range(4)]
    threads += [threading.Thread(target=writer, args=(tag,)) for tag in range(2)]
    for thread in threads:
        thread.start()
    start.set()
    for thread in threads:
        thread.join(10)

    assert all(not thread.is_alive() for thread in threads)
    assert errors == []
    assert store.note_get(tmp_path, "shared", "key") is not None


@pytest.mark.skipif(os.name != "nt", reason="exercises native Windows handle ownership")
def test_open_shared_closes_handle_when_fd_conversion_fails(monkeypatch):
    closed = []
    monkeypatch.setattr(platform_lock, "_create_file", lambda *_args: 123)
    monkeypatch.setattr(
        platform_lock.msvcrt,
        "open_osfhandle",
        lambda *_args: (_ for _ in ()).throw(OSError("conversion failed")),
    )
    monkeypatch.setattr(platform_lock, "_close_handle", closed.append)

    with pytest.raises(OSError, match="conversion failed"):
        platform_lock._open_shared(Path("value"))

    assert closed == [123]


@pytest.mark.skipif(os.name != "nt", reason="exercises native Windows handle ownership")
def test_open_shared_closes_fd_when_stream_conversion_fails(monkeypatch):
    closed_fds = []
    closed_handles = []
    monkeypatch.setattr(platform_lock, "_create_file", lambda *_args: 123)
    monkeypatch.setattr(platform_lock.msvcrt, "open_osfhandle", lambda *_args: 456)
    monkeypatch.setattr(
        platform_lock.os,
        "fdopen",
        lambda *_args: (_ for _ in ()).throw(OSError("stream conversion failed")),
    )
    monkeypatch.setattr(platform_lock.os, "close", closed_fds.append)
    monkeypatch.setattr(platform_lock, "_close_handle", closed_handles.append)

    with pytest.raises(OSError, match="stream conversion failed"):
        platform_lock._open_shared(Path("value"))

    assert closed_fds == [456]
    assert closed_handles == []
