from __future__ import annotations

import stat
from pathlib import Path

import pytest

from autocoder._runner import CmdResult, CommandError, Runner
from autocoder.git import GitClient, ensure_local_excludes, ensure_worktree_env


class _StubRunner(Runner):
    def __init__(self, handler) -> None:
        self._handler = handler
        self.calls: list[tuple[list[str], Path | None, float | None]] = []

    def run(
        self,
        args,
        *,
        cwd: Path | None = None,
        env=None,
        input_text: str | None = None,
        timeout_s: float | None = None,
        check: bool = True,
    ) -> CmdResult:
        argv = list(args)
        self.calls.append((argv, cwd, timeout_s))
        res = self._handler(argv, cwd)
        if check and res.returncode != 0:
            raise CommandError(result=res)
        return res


def test_git_client_basic_queries_and_timeouts(tmp_path: Path) -> None:
    def _handle(argv: list[str], cwd: Path | None) -> CmdResult:
        if argv[:3] == ["git", "symbolic-ref", "--short"]:
            return CmdResult(args=argv, returncode=0, stdout="origin/main\n", stderr="")
        if argv[:2] == ["git", "show-ref"] and argv[-1] == "refs/heads/existing":
            return CmdResult(args=argv, returncode=0, stdout="", stderr="")
        if argv[:2] == ["git", "show-ref"] and argv[-1] == "refs/remotes/origin/remote-br":
            return CmdResult(args=argv, returncode=0, stdout="", stderr="")
        if argv[:2] == ["git", "show-ref"]:
            return CmdResult(args=argv, returncode=1, stdout="", stderr="")
        if argv[:3] == ["git", "merge-base", "--is-ancestor"]:
            target = argv[-1]
            rc = 0 if target == "yes" else (1 if target == "no" else 128)
            return CmdResult(args=argv, returncode=rc, stdout="", stderr="bad rev" if rc == 128 else "")
        return CmdResult(args=argv, returncode=0, stdout="", stderr="")

    runner = _StubRunner(_handle)
    git = GitClient(runner=runner)

    assert git.is_git_repo(tmp_path) is False
    (tmp_path / ".git").mkdir()
    assert git.is_git_repo(tmp_path) is True

    assert git.origin_head_branch(cwd=tmp_path) == "main"
    assert git.branch_exists(cwd=tmp_path, branch="existing") is True
    assert git.branch_exists(cwd=tmp_path, branch="missing") is False
    assert git.remote_branch_exists(cwd=tmp_path, remote="origin", branch="remote-br") is True
    assert git.remote_branch_exists(cwd=tmp_path, remote="origin", branch="missing") is False

    assert git.is_ancestor(cwd=tmp_path, ancestor="a", descendant="yes") is True
    assert git.is_ancestor(cwd=tmp_path, ancestor="a", descendant="no") is False
    with pytest.raises(CommandError):
        git.is_ancestor(cwd=tmp_path, ancestor="a", descendant="boom")


def test_git_client_worktree_add_resumes_local_or_remote_branch(tmp_path: Path) -> None:
    def _handle(argv: list[str], cwd: Path | None) -> CmdResult:
        if argv[:2] == ["git", "show-ref"]:
            ref = argv[-1]
            if ref in {"refs/heads/local-b", "refs/remotes/origin/remote-b"}:
                return CmdResult(args=argv, returncode=0, stdout="", stderr="")
            return CmdResult(args=argv, returncode=1, stdout="", stderr="")
        return CmdResult(args=argv, returncode=0, stdout="", stderr="")

    runner = _StubRunner(_handle)
    git = GitClient(runner=runner)

    git.worktree_add(repo_dir=tmp_path, worktree_path=tmp_path / "wt1", branch="local-b", base_ref="origin/main")
    git.worktree_add(repo_dir=tmp_path, worktree_path=tmp_path / "wt2", branch="remote-b", base_ref="origin/main")
    git.worktree_add(repo_dir=tmp_path, worktree_path=tmp_path / "wt3", branch="fresh-b", base_ref="origin/main")

    cmds = [argv for argv, _, _ in runner.calls]
    assert ["git", "worktree", "add", "--", str(tmp_path / "wt1"), "local-b"] in cmds
    assert ["git", "worktree", "add", "-b", "remote-b", "--", str(tmp_path / "wt2"), "origin/remote-b"] in cmds
    assert ["git", "worktree", "add", "-b", "fresh-b", "--", str(tmp_path / "wt3"), "origin/main"] in cmds


def test_git_client_has_in_progress_operation_and_merge_outcomes(tmp_path: Path) -> None:
    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    state = {"merge_rc": 0, "merge_head": False}

    def _handle(argv: list[str], cwd: Path | None) -> CmdResult:
        if argv[:2] == ["git", "merge"]:
            return CmdResult(args=argv, returncode=state["merge_rc"], stdout="", stderr="err")
        if argv[:2] == ["git", "rev-parse"] and "--git-dir" in argv:
            return CmdResult(args=argv, returncode=0, stdout=".git\n", stderr="")
        if argv[:2] == ["git", "rev-parse"] and argv[-1] == "MERGE_HEAD":
            return CmdResult(args=argv, returncode=0 if state["merge_head"] else 1, stdout="", stderr="")
        if argv[:2] == ["git", "rev-parse"]:
            return CmdResult(args=argv, returncode=1, stdout="", stderr="")
        return CmdResult(args=argv, returncode=0, stdout="", stderr="")

    git = GitClient(runner=_StubRunner(_handle))

    assert git.has_in_progress_operation(cwd=tmp_path) is False
    (git_dir / "rebase-merge").mkdir()
    assert git.has_in_progress_operation(cwd=tmp_path) is True
    (git_dir / "rebase-merge").rmdir()

    assert git.merge(cwd=tmp_path, ref="origin/main") is True
    state["merge_rc"] = 1
    state["merge_head"] = True
    assert git.merge(cwd=tmp_path, ref="origin/main") is False

    state["merge_head"] = False
    with pytest.raises(CommandError):
        git.merge(cwd=tmp_path, ref="origin/main")


def test_git_client_add_all_rejects_staged_excluded_paths(tmp_path: Path) -> None:
    def _handle(argv: list[str], cwd: Path | None) -> CmdResult:
        if argv[:2] == ["git", "diff"]:
            return CmdResult(args=argv, returncode=0, stdout=".env\0", stderr="")
        return CmdResult(args=argv, returncode=0, stdout="", stderr="")

    git = GitClient(runner=_StubRunner(_handle))
    with pytest.raises(RuntimeError, match="refusing to stage excluded local paths"):
        git.add_all(cwd=tmp_path)


def test_ensure_local_excludes_is_idempotent_and_adds_missing_newline(tmp_path: Path) -> None:
    exclude = tmp_path / ".git" / "info" / "exclude"
    exclude.parent.mkdir(parents=True)
    exclude.write_text("*.pyc", encoding="utf-8")

    ensure_local_excludes(repo_dir=tmp_path, patterns=[".autocoder/", ".env", "*.pyc"])
    ensure_local_excludes(repo_dir=tmp_path, patterns=[".autocoder/", ".env"])

    assert exclude.read_text(encoding="utf-8") == "*.pyc\n.autocoder/\n.env\n"


def test_ensure_worktree_env_copies_with_0600_and_skips_symlinks(tmp_path: Path) -> None:
    managed = tmp_path / "managed"
    worktree = tmp_path / "worktree"
    managed.mkdir()
    worktree.mkdir()
    src = managed / ".env"
    src.write_text("TOKEN=abc\n", encoding="utf-8")
    src.chmod(0o644)

    ensure_worktree_env(managed_clone_dir=managed, worktree_dir=worktree)
    dst = worktree / ".env"
    assert dst.read_text(encoding="utf-8") == "TOKEN=abc\n"
    assert stat.S_IMODE(dst.stat().st_mode) == 0o600

    # Existing symlink destination is never overwritten.
    wt_sym = tmp_path / "wt_sym"
    wt_sym.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("keep\n", encoding="utf-8")
    (wt_sym / ".env").symlink_to(outside)
    ensure_worktree_env(managed_clone_dir=managed, worktree_dir=wt_sym)
    assert outside.read_text(encoding="utf-8") == "keep\n"


def test_status_porcelain_no_optional_locks_flag(tmp_path: Path) -> None:
    runner = _StubRunner(lambda argv, cwd: CmdResult(args=argv, returncode=0, stdout="", stderr=""))
    git = GitClient(runner=runner)

    git.status_porcelain(cwd=tmp_path)
    git.status_porcelain(cwd=tmp_path, no_optional_locks=True)

    assert [argv for argv, _, _ in runner.calls] == [
        ["git", "status", "--porcelain"],
        ["git", "--no-optional-locks", "status", "--porcelain"],
    ]


def test_stream_blobs_batch_enforces_timeout_during_streaming(tmp_path: Path, monkeypatch) -> None:
    import subprocess
    import sys
    import time

    import autocoder.git as gitmod
    from autocoder._runner import CommandTimeout

    started_procs: list[subprocess.Popen[bytes]] = []
    real_popen = subprocess.Popen

    def _stalling_popen(argv, **kwargs):  # type: ignore[no-untyped-def]
        proc = real_popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            cwd=kwargs.get("cwd"),
            stdin=kwargs.get("stdin"),
            stdout=kwargs.get("stdout"),
            stderr=kwargs.get("stderr"),
            start_new_session=kwargs.get("start_new_session", False),
        )
        started_procs.append(proc)
        return proc

    monkeypatch.setattr(gitmod, "_LOCAL_GIT_TIMEOUT_S", 0.15)
    monkeypatch.setattr(gitmod.subprocess, "Popen", _stalling_popen)

    git = GitClient(runner=_StubRunner(lambda argv, cwd: CmdResult(args=argv, returncode=0, stdout="", stderr="")))
    t0 = time.monotonic()
    with pytest.raises(CommandTimeout) as exc_info:
        list(git._stream_blobs_batch(cwd=tmp_path, blob_ids=["deadbeef" * 5]))
    elapsed = time.monotonic() - t0

    assert elapsed < 3.0
    assert exc_info.value.argv == ["git", "cat-file", "--batch"]
    assert exc_info.value.timeout_s == 0.15
    assert len(started_procs) == 1
    assert started_procs[0].poll() is not None
