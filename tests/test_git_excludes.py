from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from autocoder._runner import SubprocessRunner
from autocoder.git import GitClient, ensure_local_excludes, ensure_worktree_env


def test_ensure_local_excludes_appends_and_dedupes(tmp_path: Path) -> None:
    repo_dir = tmp_path / "repo"
    (repo_dir / ".git" / "info").mkdir(parents=True)
    exclude = repo_dir / ".git" / "info" / "exclude"
    exclude.write_text(".env\n", encoding="utf-8")

    ensure_local_excludes(repo_dir=repo_dir, patterns=[".env", ".autocoder/", ""])

    content = exclude.read_text(encoding="utf-8").splitlines()
    assert ".env" in content
    assert ".autocoder/" in content
    assert content.count(".env") == 1


def test_ensure_worktree_env_copies_with_owner_only_permissions(tmp_path: Path) -> None:
    managed_clone = tmp_path / "repo"
    worktree = tmp_path / "worktree"
    managed_clone.mkdir()
    worktree.mkdir()
    source = managed_clone / ".env"
    source.write_text("EXAMPLE=value\n", encoding="utf-8")
    source.chmod(0o600)

    ensure_worktree_env(managed_clone_dir=managed_clone, worktree_dir=worktree)

    destination = worktree / ".env"
    assert destination.read_text(encoding="utf-8") == "EXAMPLE=value\n"
    assert os.stat(destination).st_mode & 0o077 == 0


def test_ensure_worktree_env_preserves_existing_destination(tmp_path: Path) -> None:
    managed_clone = tmp_path / "repo"
    worktree = tmp_path / "worktree"
    managed_clone.mkdir()
    worktree.mkdir()
    (managed_clone / ".env").write_text("new\n", encoding="utf-8")
    destination = worktree / ".env"
    destination.write_text("existing\n", encoding="utf-8")

    ensure_worktree_env(managed_clone_dir=managed_clone, worktree_dir=worktree)

    assert destination.read_text(encoding="utf-8") == "existing\n"


def test_ensure_worktree_env_uses_fchmod_and_closes_fd_on_error(tmp_path: Path, monkeypatch) -> None:
    managed_clone = tmp_path / "repo"
    worktree = tmp_path / "worktree"
    managed_clone.mkdir()
    worktree.mkdir()
    source = managed_clone / ".env"
    source.write_text("SECRET=1\n", encoding="utf-8")

    monkeypatch.setattr(os, "chmod", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("os.chmod called")))
    ensure_worktree_env(managed_clone_dir=managed_clone, worktree_dir=worktree)
    assert (worktree / ".env").read_text(encoding="utf-8") == "SECRET=1\n"
    assert os.stat(worktree / ".env").st_mode & 0o077 == 0

    (worktree / ".env").unlink()
    closed: list[int] = []
    real_close = os.close

    def _track_close(fd: int) -> None:
        closed.append(fd)
        real_close(fd)

    monkeypatch.setattr(os, "close", _track_close)
    monkeypatch.setattr(os, "fchmod", lambda fd, mode: (_ for _ in ()).throw(OSError("fchmod failed")))

    with pytest.raises(OSError, match="fchmod failed"):
        ensure_worktree_env(managed_clone_dir=managed_clone, worktree_dir=worktree)
    assert len(closed) == 1
    assert not (worktree / ".env").exists()


def test_add_all_excludes_autocoder_and_env_despite_gitignore_negations(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for key in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
        monkeypatch.setenv(key, "test")
    for key in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(key, "test@example.com")

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    ensure_local_excludes(repo_dir=repo, patterns=[".autocoder/", ".env"])
    (repo / ".gitignore").write_text("!.env\n!.autocoder/\n!.autocoder/**\n", encoding="utf-8")
    (repo / ".env").write_text("TOKEN=example\n", encoding="utf-8")
    (repo / ".autocoder" / "artifacts").mkdir(parents=True)
    (repo / ".autocoder" / "artifacts" / "note.txt").write_text("scratch\n", encoding="utf-8")
    (repo / "app.py").write_text("print('ok')\n", encoding="utf-8")

    git = GitClient(runner=SubprocessRunner())
    git.add_all(cwd=repo)
    staged = git.staged_paths(cwd=repo)
    assert "app.py" in staged
    assert ".gitignore" in staged
    assert ".env" not in staged
    assert not any(p == ".autocoder" or p.startswith(".autocoder/") for p in staged)

    subprocess.run(["git", "add", "-f", ".env"], cwd=repo, check=True)
    with pytest.raises(RuntimeError, match="excluded local paths"):
        git.add_all(cwd=repo)
