from __future__ import annotations

import os
import tempfile
import uuid
from pathlib import Path


def _read_existing_instance_id(path: Path) -> str:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    fd_owned = True
    try:
        os.fchmod(fd, 0o600)
        handle = os.fdopen(fd, "rb")
        fd_owned = False
        with handle:
            raw = handle.read().decode("utf-8").strip()
    finally:
        if fd_owned:
            os.close(fd)
    if not raw:
        raise ValueError(f"instance id file is empty: {path}")
    return raw


def ensure_instance_id(path: Path) -> str:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.parent.chmod(0o700)
    try:
        return _read_existing_instance_id(path)
    except FileNotFoundError:
        pass

    inst = str(uuid.uuid4())
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as temp_file:
            temp_path = Path(temp_file.name)
            os.fchmod(temp_file.fileno(), 0o600)
            temp_file.write(inst + "\n")
            temp_file.flush()
            os.fsync(temp_file.fileno())
        try:
            os.link(temp_path, path)
        except FileExistsError:
            return _read_existing_instance_id(path)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
    return inst

