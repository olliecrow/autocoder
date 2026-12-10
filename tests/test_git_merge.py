from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from autocoder._runner import SubprocessRunner
from autocoder.git import GitClient


@pytest.fixture
def repo(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for key in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
        monkeypatch.setenv(key, "test")
    for key in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(key, "test@example.com")
    path = tmp_path / "repo"
    path.mkdir()
    _git(path, "init", "-q", "-b", "main")
    (path / "f.txt").write_text("base\n", encoding="utf-8")
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "base")
    _git(path, "branch", "issue")
    return path


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


def _commit_file(repo: Path, branch: str, name: str, text: str) -> None:
    _git(repo, "checkout", "-q", branch)
    (repo / name).write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", f"{branch} change")


def test_merge_creates_merge_commit_when_clean(repo: Path) -> None:
    _commit_file(repo, "main", "main.txt", "main\n")
    _commit_file(repo, "issue", "issue.txt", "issue\n")
    git = GitClient(runner=SubprocessRunner())

    assert git.merge(cwd=repo, ref="main") is True
    assert len(_git(repo, "rev-list", "--parents", "-n1", "HEAD").split()) == 3
    assert git.is_ancestor(cwd=repo, ancestor="main", descendant="issue")


def test_merge_leaves_conflicts_for_resolution_then_commit_completes_it(repo: Path) -> None:
    _commit_file(repo, "main", "f.txt", "main\n")
    _commit_file(repo, "issue", "f.txt", "issue\n")
    git = GitClient(runner=SubprocessRunner())

    assert git.merge(cwd=repo, ref="main") is False
    assert git.has_in_progress_operation(cwd=repo)
    # Codex edits the file content only; autocoder stages and commits outside the sandbox.
    (repo / "f.txt").write_text("resolved\n", encoding="utf-8")
    git.add_all(cwd=repo)
    git.commit(cwd=repo, message="resolve")

    assert not git.has_in_progress_operation(cwd=repo)
    assert git.is_ancestor(cwd=repo, ancestor="main", descendant="issue")


def test_scan_excludes_upstream_blobs_but_keeps_conflict_resolutions(repo: Path) -> None:
    _commit_file(repo, "main", "f.txt", "from main\n")
    _commit_file(repo, "main", "upstream.txt", "already on the default branch\n")
    _commit_file(repo, "issue", "f.txt", "from issue\n")
    _git(repo, "branch", "pushed")  # what the remote issue branch already has
    _commit_file(repo, "issue", "new.txt", "new outgoing line\n")
    git = GitClient(runner=SubprocessRunner())
    assert git.merge(cwd=repo, ref="main") is False
    (repo / "f.txt").write_text("resolved line\n", encoding="utf-8")
    git.add_all(cwd=repo)
    git.commit(cwd=repo, message="merge main")

    added = "\n".join(git.outgoing_scan_text(cwd=repo, exclude_refs=["main", "pushed"])).splitlines()

    assert "new outgoing line" in added
    assert "resolved line" in added
    assert "already on the default branch" not in added
    assert "from issue" not in added


def test_conflict_guard_accepts_codex_edits_without_staging(repo):
    _commit_file(repo, "main", "f.txt", "main\n")
    _commit_file(repo, "issue", "f.txt", "issue\n")
    git = GitClient(runner=SubprocessRunner())
    assert not git.merge(cwd=repo, ref="main")
    assert git.unresolved_conflict_paths(cwd=repo) == ["f.txt"]
    # Sandboxed Codex edits file contents only; the index stays unmerged.
    (repo / "f.txt").write_text("Title\n=======\nissue\nmain\n")  # a lone ======= is a heading underline
    assert git.unresolved_conflict_paths(cwd=repo) == []
    for leftover in ("<<<<<<< HEAD\n", ">>>>>>> main\r\n", "||||||| base\n", "<<<<<<<\n"):
        (repo / "f.txt").write_text("issue\n" + leftover)
        assert git.unresolved_conflict_paths(cwd=repo) == ["f.txt"], leftover
    (repo / "f.txt").write_text("resolved\n")
    git.add_all(cwd=repo)
    assert git.unresolved_conflict_paths(cwd=repo) == []
    git.commit(cwd=repo, message="merge main")
    assert len(_git(repo, "rev-list", "--parents", "-n1", "HEAD").split()) == 3


def test_conflict_guard_blocks_wide_diff3_markers(repo):
    # The marker size has to be on the branch that is merged into. Git reads it
    # from that worktree while it writes the conflict.
    (repo / ".gitattributes").write_text("f.txt conflict-marker-size=10\n", encoding="utf-8")
    _git(repo, "add", ".gitattributes")
    _git(repo, "commit", "-qm", "attrs")
    _git(repo, "checkout", "-q", "issue")
    _git(repo, "checkout", "main", "--", ".gitattributes")
    _git(repo, "commit", "-qm", "attrs")
    _git(repo, "checkout", "-q", "main")
    _git(repo, "config", "merge.conflictStyle", "diff3")
    _commit_file(repo, "main", "f.txt", "main\n")
    _commit_file(repo, "issue", "f.txt", "issue\n")
    git = GitClient(runner=SubprocessRunner())

    assert not git.merge(cwd=repo, ref="main")
    text = (repo / "f.txt").read_text(encoding="utf-8")
    assert "||||||||||" in text  # diff3 base marker at the configured width
    assert git.unresolved_conflict_paths(cwd=repo) == ["f.txt"]
    # Six marker characters are below the default and this file's configured size.
    (repo / "f.txt").write_text("issue\n<<<<<< note\n", encoding="utf-8")
    assert git.unresolved_conflict_paths(cwd=repo) == []
    (repo / "f.txt").write_text(text, encoding="utf-8")
    _git(repo, "add", "f.txt")  # staging must not hide the original conflict path
    assert git.unresolved_conflict_paths(cwd=repo, also=["f.txt"]) == ["f.txt"]


def test_conflict_guard_ignores_heading_underlines_outside_a_merge(repo):
    (repo / "README.md").write_text("Install\n=======\n\nRun it.\n")
    _git(repo, "add", "README.md")
    assert GitClient(runner=SubprocessRunner()).unresolved_conflict_paths(cwd=repo) == []


@pytest.mark.parametrize("location", ["filename", "message", "binary", "text"])
def test_outgoing_scan_catches_secret_in_each_surface(repo, location):
    from autocoder.security import contains_likely_secret
    base = _git(repo, "rev-parse", "HEAD").strip()
    token = "ghp_" + "A" * 30
    name = token if location == "filename" else "new"
    content = b"\x00" + token.encode() if location == "binary" else (
        token.encode() if location == "text" else b"base\n")
    (repo / name).write_bytes(content)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", token if location == "message" else "change")
    git = GitClient(runner=SubprocessRunner())
    assert any(contains_likely_secret(text) for text in git.outgoing_scan_text(cwd=repo, exclude_refs=[base]))


@pytest.mark.parametrize("prefix", [b"\xff\x00", b"x" * (2 * 1024 * 1024)])
def test_outgoing_scan_reads_binary_and_large_blobs(repo, prefix, monkeypatch):
    from autocoder.security import contains_likely_secret
    base = _git(repo, "rev-parse", "HEAD").strip()
    (repo / "image.bin").write_bytes(prefix + b"\x89PNG\x00\xfe")
    (repo / "secret.bin").write_bytes(prefix + b"\x00" + ("ghp_" + "A" * 30).encode())
    (repo / "notes.txt").write_text("caf\u00e9 " + "pass\u00e9-value-123\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "change")
    texts = list(GitClient(runner=SubprocessRunner()).outgoing_scan_text(cwd=repo, exclude_refs=[base]))
    assert sum(contains_likely_secret(text) for text in texts) == 1
    monkeypatch.setenv("NOTES_PASSWORD", "pass\u00e9-value-123")  # a non-ASCII value still matches UTF-8 text
    assert sum(contains_likely_secret(text) for text in texts) == 2


def test_outgoing_scan_blocks_files_over_github_limit(repo, monkeypatch):
    import autocoder.git as git_module
    monkeypatch.setattr(git_module, "_MAX_BLOB_BYTES", 10)
    base = _git(repo, "rev-parse", "HEAD").strip()
    (repo / "new").write_bytes(b"x" * 11)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "change")
    with pytest.raises(RuntimeError, match="100 MiB"):
        list(GitClient(runner=SubprocessRunner()).outgoing_scan_text(cwd=repo, exclude_refs=[base]))


def test_outgoing_scan_fails_on_git_error(repo):
    from autocoder._runner import CommandError
    with pytest.raises(CommandError):
        list(GitClient(runner=SubprocessRunner()).outgoing_scan_text(cwd=repo, exclude_refs=["missing-ref"]))


@pytest.mark.parametrize("name", ["*.txt", "[ab].txt"])
def test_merge_staging_treats_glob_names_as_literal_paths(repo, name):
    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    (repo / "keep.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "a.txt", "keep.txt")
    _git(repo, "commit", "-qm", "base files")
    _git(repo, "branch", "-f", "issue")
    _commit_file(repo, "main", "f.txt", "main\n")
    _commit_file(repo, "main", "a.txt", "a-main\n")
    _commit_file(repo, "main", "keep.txt", "main\n")
    _git(repo, "checkout", "-q", "issue")
    (repo / "f.txt").write_text("issue\n", encoding="utf-8")
    _git(repo, "commit", "-qam", "issue change")
    git = GitClient(runner=SubprocessRunner())
    assert git.merge(cwd=repo, ref="main") is False
    conflict = git.unmerged_paths(cwd=repo)
    already = [path for path in git.staged_paths(cwd=repo) if path not in set(conflict)]
    (repo / "f.txt").write_text("resolved\n", encoding="utf-8")
    (repo / name).write_text("junk\n", encoding="utf-8")
    _git(repo, "add", "--", f":(literal){name}")
    git.stage_merge_resolution(cwd=repo, conflict_paths=conflict, already_staged=already)
    git.commit(cwd=repo, message="merge main")
    assert _git(repo, "show", "HEAD:f.txt") == "resolved\n"
    assert _git(repo, "show", "HEAD:a.txt") == "a-main\n"
    assert _git(repo, "show", "HEAD:keep.txt") == "main\n"
    assert name not in _git(repo, "ls-tree", "-r", "--name-only", "HEAD").splitlines()
    assert (repo / "f.txt").read_text(encoding="utf-8") == "resolved\n"
    assert (repo / name).read_text(encoding="utf-8") == "junk\n"
    assert _git(repo, "status", "--porcelain=v1", "-uall").splitlines() == [f"?? {name}"]
    assert len(_git(repo, "rev-list", "--parents", "-n1", "HEAD").split()) == 3


def test_subprocess_runner_utf8_under_ascii_locale_and_fchmod_error_closes_fd(tmp_path: Path, monkeypatch) -> None:
    import os
    import sys

    runner = SubprocessRunner()
    ascii_env = {"LC_ALL": "C", "LANG": "C", "PYTHONUTF8": "0"}
    res = runner.run(
        [sys.executable, "-c", "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read() + b'\\xff')"],
        input_text="caf\u00e9 \u2014 ok",
        env=ascii_env,
    )
    assert res.stdout.startswith("caf\u00e9 \u2014 ok")
    assert "\ufffd" in res.stdout

    log_path = tmp_path / "logged.txt"
    runner.run(
        [sys.executable, "-c", "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())"],
        input_text="caf\u00e9 \u2014 logged",
        env=ascii_env,
        log_path=log_path,
    )
    assert log_path.read_text(encoding="utf-8") == "caf\u00e9 \u2014 logged"

    closed_fds: list[int] = []
    real_close = os.close

    def _boom_fchmod(fd: int, mode: int) -> None:
        raise OSError("fchmod failed")

    def _track_close(fd: int) -> None:
        closed_fds.append(fd)
        real_close(fd)

    monkeypatch.setattr(os, "fchmod", _boom_fchmod)
    monkeypatch.setattr(os, "close", _track_close)
    with pytest.raises(OSError, match="fchmod failed"):
        runner.run([sys.executable, "-c", "pass"], log_path=tmp_path / "fail.log")
    assert len(closed_fds) == 1


def test_is_ancestor_raises_on_non_1_exit_code_and_timeouts_passed(repo: Path) -> None:
    from autocoder._runner import CmdResult, CommandError, Runner
    from autocoder.git import _CLONE_TIMEOUT_S, _LOCAL_GIT_TIMEOUT_S, _NETWORK_GIT_TIMEOUT_S

    git = GitClient(runner=SubprocessRunner())
    _commit_file(repo, "main", "m.txt", "m\n")
    assert git.is_ancestor(cwd=repo, ancestor="issue", descendant="main") is True
    assert git.is_ancestor(cwd=repo, ancestor="main", descendant="issue") is False
    with pytest.raises(CommandError):
        git.is_ancestor(cwd=repo, ancestor="refs/heads/does-not-exist", descendant="HEAD")

    seen_timeouts: list[tuple[list[str], float | None]] = []

    class _TimeoutRunner(Runner):
        def run(self, args, *, timeout_s=None, **kwargs) -> CmdResult:  # type: ignore[no-untyped-def]
            argv = list(args)
            seen_timeouts.append((argv, timeout_s))
            stdout = "origin/main\n" if argv[:2] == ["git", "symbolic-ref"] else ""
            return CmdResult(args=argv, returncode=0, stdout=stdout, stderr="")

    mocked = GitClient(runner=_TimeoutRunner())
    mocked.clone(repo_url="git@github.com:owner/repo.git", dest=repo / "c")
    mocked.fetch(cwd=repo)
    mocked.push(cwd=repo, branch="issue")
    assert mocked.origin_head_branch(cwd=repo) == "main"
    assert seen_timeouts[0][1] == _CLONE_TIMEOUT_S
    assert seen_timeouts[1][1] == _NETWORK_GIT_TIMEOUT_S
    assert seen_timeouts[2][1] == _NETWORK_GIT_TIMEOUT_S
    assert seen_timeouts[3][1] == _LOCAL_GIT_TIMEOUT_S


def test_worktree_add_prunes_stale_metadata_and_stage_merge_handles_predeleted_conflict(repo: Path, tmp_path: Path) -> None:
    import shutil

    git = GitClient(runner=SubprocessRunner())
    wt1 = tmp_path / "wt-stale"
    git.worktree_add(repo_dir=repo, worktree_path=wt1, branch="issue", base_ref="main")
    shutil.rmtree(wt1)
    wt2 = tmp_path / "wt-fresh"
    git.worktree_add(repo_dir=repo, worktree_path=wt2, branch="issue", base_ref="main")
    assert wt2.exists()

    # Create a modify/delete conflict and resolve by deleting the conflicted file (even after index removal).
    _commit_file(repo, "main", "gone.txt", "base\n")
    _git(repo, "checkout", "-q", "-B", "del-branch", "main")
    _commit_file(repo, "main", "gone.txt", "main-edit\n")
    _git(repo, "checkout", "-q", "del-branch")
    (repo / "gone.txt").unlink()
    _git(repo, "add", "-u")
    _git(repo, "commit", "-qm", "delete gone")
    assert git.merge(cwd=repo, ref="main") is False
    conflict = git.unmerged_paths(cwd=repo)
    assert conflict == ["gone.txt"]
    (repo / "gone.txt").unlink(missing_ok=True)
    # Also simulate pre-removed index entry (e.g. partial retry).
    _git(repo, "rm", "--cached", "--force", "gone.txt")
    git.stage_merge_resolution(cwd=repo, conflict_paths=conflict, already_staged=[])
    git.commit(cwd=repo, message="resolve delete")
    assert not (repo / "gone.txt").exists()
    assert not git.merge_in_progress(cwd=repo)


def test_outgoing_scan_streams_single_cat_file_batch_and_detects_cross_chunk_secret(
    repo: Path,
    monkeypatch,
) -> None:
    import autocoder.git as git_module
    from autocoder.security import contains_likely_secret

    monkeypatch.setattr(git_module, "_SCAN_CHUNK_BYTES", 128)
    monkeypatch.setattr(git_module, "_SCAN_OVERLAP_BYTES", 64)

    base = _git(repo, "rev-parse", "HEAD").strip()
    token = "ghp_" + "Z" * 32
    # Place token directly across the 128-byte chunk boundary (with a non-word delimiter before it).
    (repo / "a.txt").write_bytes(b"a" * 115 + b" " + token.encode("ascii") + b"\n" + b"b" * 100)
    (repo / "b.txt").write_text("clean file one\n", encoding="utf-8")
    (repo / "c.txt").write_text("clean file two\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "three blobs")

    real_popen = git_module.subprocess.Popen
    popen_argvs: list[list[str]] = []

    def _spy_popen(argv, *args, **kwargs):
        popen_argvs.append(list(argv))
        return real_popen(argv, *args, **kwargs)

    monkeypatch.setattr(git_module.subprocess, "Popen", _spy_popen)

    git = GitClient(runner=SubprocessRunner())
    chunks = list(git.outgoing_scan_text(cwd=repo, exclude_refs=[base]))

    batch_calls = [argv for argv in popen_argvs if argv[:3] == ["git", "cat-file", "--batch"]]
    blob_calls = [argv for argv in popen_argvs if argv[:3] == ["git", "cat-file", "blob"]]
    assert len(batch_calls) == 1
    assert blob_calls == []
    assert any(contains_likely_secret(chunk) for chunk in chunks)


def test_unresolved_conflict_paths_batches_check_attr_for_multiple_files(repo: Path) -> None:
    _commit_file(repo, "main", "x.txt", "main-x\n")
    _commit_file(repo, "main", "y.txt", "main-y\n")
    _commit_file(repo, "issue", "x.txt", "issue-x\n")
    _commit_file(repo, "issue", "y.txt", "issue-y\n")

    seen_cmds: list[list[str]] = []
    real_runner = SubprocessRunner()

    class _SpyRunner(SubprocessRunner):
        def run(self, args, **kwargs):
            seen_cmds.append(list(args))
            return real_runner.run(args, **kwargs)

    git = GitClient(runner=_SpyRunner())
    assert git.merge(cwd=repo, ref="main") is False
    seen_cmds.clear()
    unresolved = git.unresolved_conflict_paths(cwd=repo)
    assert unresolved == ["x.txt", "y.txt"]
    check_attr_calls = [cmd for cmd in seen_cmds if cmd[:2] == ["git", "check-attr"]]
    assert len(check_attr_calls) == 1
    assert "x.txt" in check_attr_calls[0] and "y.txt" in check_attr_calls[0]
