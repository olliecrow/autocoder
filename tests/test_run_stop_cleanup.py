from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from autocoder.gh import IssueDetail
from autocoder.run import _run_one_iteration
from autocoder.state import IssueState, RepoState


class _GitStub:
    def fetch(self, *, cwd: Path) -> None:
        return None

    def rev_parse(self, *, cwd: Path, rev: str) -> str:
        return "abc123"

    def worktree_prune(self, *, repo_dir: Path) -> None:
        return None

    def delete_local_branch(self, *, cwd: Path, branch: str) -> None:
        return None


class _GhStub:
    def __init__(self, *, issue: IssueDetail) -> None:
        self._issue = issue
        self.removed: list[tuple[int, tuple[str, ...]]] = []

    def list_open_issues(self, *, label: str, limit: int = 100):  # type: ignore[no-untyped-def]
        return []

    def view_issue(self, *, number: int, include_comments: bool = False) -> IssueDetail:
        assert number == self._issue.number
        assert include_comments is False
        return self._issue

    def issue_remove_labels(self, *, number: int, labels):  # type: ignore[no-untyped-def]
        self.removed.append((number, tuple(labels)))


def test_run_one_iteration_removes_lock_labels_when_autocoder_label_removed(tmp_path: Path) -> None:
    issue = IssueDetail(
        number=1,
        title="t",
        url="https://example.test/issues/1",
        state="OPEN",
        updated_at="2026-02-13T00:00:00Z",
        author="trusted-user",
        body="",
        labels=("autocoder:claimed", "autocoder:needs-info"),
        comments=(),
    )
    gh = _GhStub(issue=issue)
    git = _GitStub()

    rt = SimpleNamespace(
        repo=SimpleNamespace(owner="owner", name="repo", full_name="owner/repo"),
        cfg=SimpleNamespace(mentions=(), allowed_github_logins=("trusted-user",)),
        default_branch="main",
        managed_dir=tmp_path / "managed",
        git=git,
        gh=gh,
    )

    state = RepoState(issues={1: IssueState(branch="autocoder/issue-1-test", pr=None)})

    _run_one_iteration(rt=rt, state=state)

    assert state.issues == {}
    assert gh.removed == [(1, ("autocoder:claimed", "autocoder:needs-info"))]


def test_run_one_iteration_removes_lock_labels_when_issue_author_not_allowlisted(tmp_path: Path) -> None:
    issue = IssueDetail(
        number=1,
        title="t",
        url="https://example.test/issues/1",
        state="OPEN",
        updated_at="2026-02-13T00:00:00Z",
        author="someoneelse",
        body="",
        labels=("autocoder", "autocoder:claimed", "autocoder:needs-info"),
        comments=(),
    )
    gh = _GhStub(issue=issue)
    git = _GitStub()

    rt = SimpleNamespace(
        repo=SimpleNamespace(owner="owner", name="repo", full_name="owner/repo"),
        cfg=SimpleNamespace(mentions=(), allowed_github_logins=("trusted-user",)),
        default_branch="main",
        managed_dir=tmp_path / "managed",
        git=git,
        gh=gh,
    )

    state = RepoState(issues={1: IssueState(branch="autocoder/issue-1-test", pr=None)})

    _run_one_iteration(rt=rt, state=state)

    assert state.issues == {}
    assert gh.removed == [(1, ("autocoder:claimed", "autocoder:needs-info"))]


def test_cleanup_local_logs_errors_removes_orphan_inside_worktrees_and_refuses_outside(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    import autocoder.run as runmod
    from autocoder._runner import CmdResult, CommandError

    wt_root = tmp_path / "worktrees"
    orphan = wt_root / "issue-1"
    orphan.mkdir(parents=True)
    (orphan / "leftover.txt").write_text("hi", encoding="utf-8")

    class _FailingGit(_GitStub):
        def worktree_remove(self, *, repo_dir: Path, worktree_path: Path) -> None:
            raise CommandError(result=CmdResult(args=["git", "worktree", "remove"], returncode=1, stdout="", stderr="not a worktree"))

        def delete_local_branch(self, *, cwd: Path, branch: str) -> None:
            raise CommandError(result=CmdResult(args=["git", "branch", "-D"], returncode=1, stdout="", stderr="not found"))

    rt = SimpleNamespace(
        repo=SimpleNamespace(owner="owner", name="repo", full_name="owner/repo"),
        managed_dir=tmp_path / "managed",
        git=_FailingGit(),
    )
    monkeypatch.setattr(runmod, "worktrees_dir", lambda repo: wt_root)
    monkeypatch.setattr(runmod, "issue_worktree_dir", lambda repo, num: orphan)

    runmod._cleanup_local(rt=rt, issue_number=1, issue_state=IssueState(branch="autocoder/issue-1-test"))

    assert not orphan.exists()
    err = capsys.readouterr().err
    assert "unable to remove git worktree" in err
    assert "unable to delete local issue branch" in err

    # Outside worktrees_dir must NEVER be deleted.
    outside = tmp_path / "outside-dir"
    outside.mkdir()
    (outside / "keep.txt").write_text("safe", encoding="utf-8")
    monkeypatch.setattr(runmod, "issue_worktree_dir", lambda repo, num: outside)
    runmod._cleanup_local(rt=rt, issue_number=2, issue_state=IssueState(branch="autocoder/issue-2-test"))
    assert outside.exists()
    assert (outside / "keep.txt").read_text(encoding="utf-8") == "safe"
