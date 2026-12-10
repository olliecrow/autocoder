from __future__ import annotations

import os
import stat
import uuid
from pathlib import Path

import pytest

from autocoder.instance import ensure_instance_id


def test_ensure_instance_id_creates_owner_only_file_and_dir(tmp_path: Path) -> None:
    inst_dir = tmp_path / "state"
    inst_path = inst_dir / "instance_id"

    first = ensure_instance_id(inst_path)
    assert str(uuid.UUID(first)) == first
    assert stat.S_IMODE(inst_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(inst_path.stat().st_mode) == 0o600
    assert ensure_instance_id(inst_path) == first


def test_ensure_instance_id_tightens_existing_permissions(tmp_path: Path) -> None:
    inst_dir = tmp_path / "state"
    inst_dir.mkdir(mode=0o755)
    inst_path = inst_dir / "instance_id"
    inst_path.write_text("existing-id\n", encoding="utf-8")
    inst_path.chmod(0o644)

    assert ensure_instance_id(inst_path) == "existing-id"
    assert stat.S_IMODE(inst_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(inst_path.stat().st_mode) == 0o600


def test_ensure_instance_id_rejects_empty_file(tmp_path: Path) -> None:
    inst_path = tmp_path / "state" / "instance_id"
    inst_path.parent.mkdir()
    inst_path.write_text("   \n", encoding="utf-8")

    with pytest.raises(ValueError, match="empty"):
        ensure_instance_id(inst_path)


def test_ensure_instance_id_rejects_symlink(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.write_text("not-an-instance-id\n", encoding="utf-8")
    target.chmod(0o644)
    inst_dir = tmp_path / "state"
    inst_dir.mkdir()
    inst_path = inst_dir / "instance_id"
    inst_path.symlink_to(target)

    with pytest.raises(OSError):
        ensure_instance_id(inst_path)
    assert stat.S_IMODE(target.stat().st_mode) == 0o644


def test_ensure_instance_id_handles_concurrent_file_exists_race(tmp_path: Path, monkeypatch) -> None:
    inst_path = tmp_path / "state" / "instance_id"
    winner = str(uuid.uuid4())
    real_link = os.link

    def _race_link(src: os.PathLike[str] | str, dst: os.PathLike[str] | str) -> None:
        inst_path.write_text(winner + "\n", encoding="utf-8")
        inst_path.chmod(0o600)
        real_link(src, dst)

    monkeypatch.setattr(os, "link", _race_link)

    assert ensure_instance_id(inst_path) == winner
    assert stat.S_IMODE(inst_path.stat().st_mode) == 0o600
    assert list(inst_path.parent.glob("*.tmp")) == []
