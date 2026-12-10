from __future__ import annotations

import fcntl
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class LockStatus:
    exists: bool
    active: bool
    pid: int | None = None
    instance_id: str | None = None
    created_at_epoch: int | None = None
    repo: str | None = None


@dataclass
class SessionLock:
    path: Path
    fd: int | None

    def release(self) -> None:
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


def inspect_session_lock(*, path: Path) -> LockStatus:
    """
    Inspect a repository session lock without creating or modifying it.

    Uses a non-blocking shared `flock` probe so it is safe to run while an active
    session holds an exclusive lock.
    """
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return LockStatus(exists=False, active=False)

    acquired_shared = False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            acquired_shared = True
            active = False
        except BlockingIOError:
            active = True

        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 4096)
            if not chunk:
                break
            chunks.append(chunk)
        raw = b"".join(chunks).decode("utf-8", errors="replace").strip()
    finally:
        if acquired_shared:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)

    pid: int | None = None
    instance_id: str | None = None
    created_at_epoch: int | None = None
    repo: str | None = None
    if raw:
        try:
            data = json.loads(raw)
        except Exception:
            data = None
        if isinstance(data, dict):
            raw_pid = data.get("pid")
            if isinstance(raw_pid, int) and not isinstance(raw_pid, bool):
                pid = raw_pid
            raw_inst = data.get("instance_id")
            if isinstance(raw_inst, str) and raw_inst.strip():
                instance_id = raw_inst.strip()
            raw_created = data.get("created_at_epoch")
            if isinstance(raw_created, int) and not isinstance(raw_created, bool):
                created_at_epoch = raw_created
            raw_repo = data.get("repo")
            if isinstance(raw_repo, str) and raw_repo.strip():
                repo = raw_repo.strip()

    return LockStatus(
        exists=True,
        active=active,
        pid=pid,
        instance_id=instance_id,
        created_at_epoch=created_at_epoch,
        repo=repo,
    )


def acquire_session_lock(*, path: Path, metadata: dict[str, Any] | None = None) -> SessionLock:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.fchmod(fd, 0o600)
        data = {**(metadata or {}), 'pid': os.getpid(), 'created_at_epoch': int(time.time())}
        os.ftruncate(fd, 0)
        os.write(fd, (json.dumps(data, sort_keys=True) + '\n').encode())
    except BlockingIOError as exc:
        os.close(fd)
        raise RuntimeError('autocoder session already running for this repo') from exc
    except BaseException:
        os.close(fd)
        raise
    return SessionLock(path=path, fd=fd)
