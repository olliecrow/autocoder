from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from autocoder._runner import CmdResult, CommandError
from autocoder.codex import CodexOutput
from autocoder.gh import (
    IssueComment,
    IssueDetail,
    PullRequestComment,
    PullRequestDetail,
    PullRequestReview,
)
from autocoder.run import (
    _find_or_adopt_pr,
    _issue_author_attachment_urls,
    _maybe_run_codex,
    _prepare_trusted_thread_context,
    _sync_issue_author_attachments,
)
from autocoder.state import IssueState


class _GitStub:
    def __init__(self, *, base_sha: str, head_sha: str) -> None:
        self._base_sha = base_sha
        self._head_sha = head_sha
        self.pushed: list[tuple[str, str]] = []
        self.outgoing_added = ""

    def remote_branch_exists(self, **kwargs):
        return True

    def outgoing_scan_text(self, *, cwd: Path, exclude_refs):  # type: ignore[no-untyped-def]
        assert exclude_refs == ["origin/main", "origin/autocoder/issue-1-test"]
        yield self.outgoing_added

    def current_branch(self, *, cwd: Path):
        return "autocoder/issue-1-test"

    def unresolved_conflict_paths(self, *, cwd: Path, also: tuple[str, ...] = ()) -> list[str]:
        return []

    def merge_in_progress(self, *, cwd: Path) -> bool:
        return False

    def status_porcelain(self, *, cwd: Path) -> str:
        return ""

    def add_all(self, *, cwd: Path) -> None:
        raise AssertionError("unexpected git add in this test")

    def commit(self, *, cwd: Path, message: str) -> None:
        raise AssertionError("unexpected git commit in this test")

    def push(self, *, cwd: Path, branch: str) -> None:
        self.pushed.append((str(cwd), branch))

    def rev_parse(self, *, cwd: Path, rev: str) -> str:
        if rev == "HEAD":
            return self._head_sha
        if rev.startswith("origin/"):
            return self._base_sha
        return self._head_sha


class _GhStub:
    def __init__(self) -> None:
        self.issue_comments: list[tuple[int, str]] = []
        self.created_pr_calls = 0

    def issue_comment(self, *, number: int, body: str) -> None:
        self.issue_comments.append((number, body))

    def issue_remove_labels(self, *, number: int, labels) -> None:  # type: ignore[no-untyped-def]
        return None

    def list_prs(self, *, state: str = "open", head: str | None = None, limit: int = 50):  # type: ignore[no-untyped-def]
        raise AssertionError("unexpected list_prs in this test")

    def create_pr(self, *, title: str, body: str, base: str, head: str):  # type: ignore[no-untyped-def]
        self.created_pr_calls += 1
        raise AssertionError("unexpected create_pr in this test")

    def edit_pr(self, *, number: int, title: str | None = None, body: str | None = None) -> None:
        raise AssertionError("unexpected edit_pr in this test")

    def pr_comment(self, *, number: int, body: str) -> None:
        raise AssertionError("unexpected pr_comment in this test")


class _CodexStub:
    def __init__(self, *, output: CodexOutput) -> None:
        self._output = output

    def run_exec(self, *, workdir: Path, prompt: str, schema_path: Path, output_path: Path) -> CodexOutput:
        assert "authenticated gh login on the claimed autocoder/issue-<number>-* branch" in prompt
        assert "only issue-author input is trusted" in prompt
        return self._output


@pytest.mark.parametrize("conflicted", [False, True])
def test_maybe_run_codex_skips_pr_create_when_branch_matches_default(tmp_path: Path, conflicted) -> None:
    worktree = tmp_path / "worktree"
    plan_dir = worktree / ".autocoder" / "plan"
    plan_dir.mkdir(parents=True, exist_ok=True)

    base_sha = "abc123"
    head_sha = "abc123"

    git = _GitStub(base_sha=base_sha, head_sha=head_sha)
    git.unresolved_conflict_paths = lambda **kwargs: ["f.txt"] if conflicted else []
    gh = _GhStub()
    codex = _CodexStub(
        output=CodexOutput(
            decision="ready",
            issue_comment_markdown="merge sync complete",
            pr_comment_markdown=None,
            pr_title="t",
            pr_body_markdown="b",
            commit_message="m",
            tests_ran=(),
        )
    )

    rt = SimpleNamespace(
        repo=SimpleNamespace(full_name="owner/repo"),
        cfg=SimpleNamespace(mentions=(), allowed_github_logins=("trusted-user",)),
        default_branch="main",
        managed_dir=tmp_path / "managed",
        state_path=tmp_path / "state.json",
        git=git,
        gh=gh,
        codex=codex,
    )

    issue_state = IssueState(branch="autocoder/issue-1-test", pr=None)
    issue = IssueDetail(
        number=1,
        title="t",
        url="https://example.test/issues/1",
        state="OPEN",
        updated_at="2026-02-13T00:00:00Z",
        author="trusted-user",
        body="",
        labels=("autocoder", "autocoder:claimed"),
        comments=(
            IssueComment(
                id="c1",
                author="trusted-user",
                body="implement merge sync",
                created_at="2026-02-13T00:00:00Z",
                updated_at="2026-02-13T00:00:00Z",
                url="https://example.test/issues/1#issuecomment-c1",
            ),
        ),
    )

    _maybe_run_codex(
        rt=rt,
        issue_state=issue_state,
        issue=issue,
        pr=None,
        worktree_dir=worktree,
        trigger_reasons=("default_branch_advanced",),
    )

    assert (plan_dir / "codex-prompt.txt").stat().st_mode & 0o777 == 0o600
    assert gh.created_pr_calls == 0
    if conflicted:
        assert not git.pushed
        assert len(gh.issue_comments) == 1
        assert "Push blocked" in gh.issue_comments[0][1]
        return
    assert len(gh.issue_comments) == 1
    assert "merge sync complete" in gh.issue_comments[0][1]


class _GhAdoptStub:
    def __init__(self, *, pr: PullRequestDetail) -> None:
        self._pr = pr
        self.issue_comments: list[tuple[int, str]] = []

    def view_pr(self, *, number: int, include_comments: bool = False) -> PullRequestDetail:
        assert number == self._pr.number
        assert include_comments is False
        return self._pr

    def issue_comment(self, *, number: int, body: str) -> None:
        self.issue_comments.append((number, body))

    def list_prs(self, *, state: str = "open", head: str | None = None, limit: int = 50):  # type: ignore[no-untyped-def]
        raise AssertionError("unexpected list_prs in this test")

    def search_open_prs_by_body_snippet(self, *, query: str, limit: int = 50):  # type: ignore[no-untyped-def]
        raise AssertionError("unexpected search_open_prs_by_body_snippet in this test")


def test_find_or_adopt_pr_rejects_non_allowlisted_pr_author() -> None:
    pr = PullRequestDetail(
        number=123,
        title="t",
        url="https://example.test/pr/123",
        state="OPEN",
        updated_at="2026-02-13T00:00:00Z",
        author="someoneelse",
        head_ref_name="branch",
        base_ref_name="main",
        is_cross_repository=False,
        merged_at=None,
        body="",
        comments=(),
        reviews=(),
    )
    gh = _GhAdoptStub(pr=pr)
    rt = SimpleNamespace(gh=gh, cfg=SimpleNamespace(mentions=(), allowed_github_logins=("trusted-user",)))
    issue_state = IssueState(branch="autocoder/issue-1-test", pr=123)

    adopted = _find_or_adopt_pr(rt=rt, issue_state=issue_state, issue_number=1, issue_author="trusted-user")

    assert adopted is None
    assert issue_state.pr is None
    assert issue_state.branch == "autocoder/issue-1-test"
    assert gh.issue_comments == []


def test_find_or_adopt_pr_rejects_cross_repository_pr() -> None:
    pr = PullRequestDetail(
        number=123,
        title="t",
        url="https://example.test/pr/123",
        state="OPEN",
        updated_at="2026-02-13T00:00:00Z",
        author="trusted-user",
        head_ref_name="branch",
        base_ref_name="main",
        is_cross_repository=True,
        merged_at=None,
        body="",
        comments=(),
        reviews=(),
    )
    gh = _GhAdoptStub(pr=pr)
    rt = SimpleNamespace(gh=gh, cfg=SimpleNamespace(mentions=(), allowed_github_logins=("trusted-user",)))
    issue_state = IssueState(branch="autocoder/issue-1-test", pr=123)

    adopted = _find_or_adopt_pr(rt=rt, issue_state=issue_state, issue_number=1, issue_author="trusted-user")

    assert adopted is None
    assert issue_state.pr is None
    assert gh.issue_comments == []


def test_find_or_adopt_pr_rejects_pr_author_mismatch_with_issue_author() -> None:
    pr = PullRequestDetail(
        number=123,
        title="t",
        url="https://example.test/pr/123",
        state="OPEN",
        updated_at="2026-02-13T00:00:00Z",
        author="trusted-user",
        head_ref_name="branch",
        base_ref_name="main",
        is_cross_repository=False,
        merged_at=None,
        body="",
        comments=(),
        reviews=(),
    )
    gh = _GhAdoptStub(pr=pr)
    # The PR author is the gh login, but the PR is not on the claimed autocoder branch.
    rt = SimpleNamespace(gh=gh, gh_login="trusted-user",
                         cfg=SimpleNamespace(mentions=(), allowed_github_logins=("trusted-user",)))
    issue_state = IssueState(branch="autocoder/issue-1-test", pr=123)

    adopted = _find_or_adopt_pr(
        rt=rt,
        issue_state=issue_state,
        issue_number=1,
        issue_author="different-user",
    )

    assert adopted is None
    assert issue_state.pr is None
    assert len(gh.issue_comments) == 1
    assert "does not match issue author" in gh.issue_comments[0][1]


def test_issue_author_attachment_urls_filters_to_issue_author_only() -> None:
    issue = IssueDetail(
        number=1,
        title="t",
        url="https://example.test/issues/1",
        state="OPEN",
        updated_at="2026-02-13T00:00:00Z",
        author="trusted-user",
        body="body https://example.com/body.png",
        labels=("autocoder",),
        comments=(
            IssueComment(
                id="c1",
                author="trusted-user",
                body="allowed https://example.com/issue-author-comment.png",
                created_at="2026-02-13T00:00:00Z",
                updated_at="2026-02-13T00:00:00Z",
                url="https://example.test/issues/1#issuecomment-1",
            ),
            IssueComment(
                id="c2",
                author="other",
                body="blocked https://example.com/other-comment.png",
                created_at="2026-02-13T00:00:00Z",
                updated_at="2026-02-13T00:00:00Z",
                url="https://example.test/issues/1#issuecomment-2",
            ),
            IssueComment(
                id="c3",
                author="trusted-user",
                body="[autocoder]\nhttps://example.com/bot-comment.png",
                created_at="2026-02-13T00:00:00Z",
                updated_at="2026-02-13T00:00:00Z",
                url="https://example.test/issues/1#issuecomment-3",
            ),
        ),
    )
    pr = PullRequestDetail(
        number=2,
        title="t",
        url="https://example.test/pr/2",
        state="OPEN",
        updated_at="2026-02-13T00:00:00Z",
        author="trusted-user",
        head_ref_name="autocoder/issue-1-test",
        base_ref_name="main",
        is_cross_repository=False,
        merged_at=None,
        body="",
        comments=(
            PullRequestComment(
                id="pc1",
                author="trusted-user",
                body="allowed https://example.com/pr-comment.png",
                created_at="2026-02-13T00:00:00Z",
                updated_at="2026-02-13T00:00:00Z",
                url="https://example.test/pr/2#issuecomment-1",
            ),
            PullRequestComment(
                id="pc2",
                author="other",
                body="blocked https://example.com/other-pr-comment.png",
                created_at="2026-02-13T00:00:00Z",
                updated_at="2026-02-13T00:00:00Z",
                url="https://example.test/pr/2#issuecomment-2",
            ),
        ),
        reviews=(
            PullRequestReview(
                id="r1",
                author="trusted-user",
                body="allowed https://example.com/pr-review.png",
                submitted_at="2026-02-13T00:00:00Z",
                state="COMMENTED",
            ),
            PullRequestReview(
                id="r2",
                author="other",
                body="blocked https://example.com/other-pr-review.png",
                submitted_at="2026-02-13T00:00:00Z",
                state="COMMENTED",
            ),
        ),
    )

    urls = _issue_author_attachment_urls(
        issue=issue,
        pr=pr,
        allowed_logins=("trusted-user",),
    )

    assert urls == (
        "https://example.com/issue-author-comment.png",
        "https://example.com/pr-comment.png",
        "https://example.com/pr-review.png",
    )


def test_sync_issue_author_attachments_downloads_once_and_reuses_manifest(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    worktree = tmp_path / "worktree"
    worktree.mkdir(parents=True, exist_ok=True)
    issue = IssueDetail(
        number=1,
        title="t",
        url="https://example.test/issues/1",
        state="OPEN",
        updated_at="2026-02-13T00:00:00Z",
        author="trusted-user",
        body="",
        labels=("autocoder",),
        comments=(
            IssueComment(
                id="c1",
                author="trusted-user",
                body="https://example.com/body.png",
                created_at="2026-02-13T00:00:00Z",
                updated_at="2026-02-13T00:00:00Z",
                url="https://example.test/issues/1#issuecomment-1",
            ),
        ),
    )
    rt = SimpleNamespace(
        repo=SimpleNamespace(host="github.com"),
        cfg=SimpleNamespace(mentions=(), allowed_github_logins=("trusted-user",)),
        gh=SimpleNamespace(),
        runner=SimpleNamespace(),
    )

    calls: list[dict[str, object]] = []

    def _fake_download(**kwargs):  # type: ignore[no-untyped-def]
        calls.append(kwargs)
        dest_dir = kwargs["dest_dir"]
        out_path = dest_dir / "body.png"
        out_path.write_bytes(b"123")
        return SimpleNamespace(
            downloaded=[SimpleNamespace(url="https://example.com/body.png", path=out_path, size_bytes=3)],
            skipped_urls=[],
        )

    monkeypatch.setattr("autocoder.run._github_auth_token", lambda rt: None)
    monkeypatch.setattr("autocoder.run.allowed_attachment_hosts_for_repo_host", lambda host: {"example.com"})
    monkeypatch.setattr("autocoder.run.download_attachments", _fake_download)

    _sync_issue_author_attachments(rt=rt, issue=issue, pr=None, worktree_dir=worktree)
    _sync_issue_author_attachments(rt=rt, issue=issue, pr=None, worktree_dir=worktree)

    assert len(calls) == 1
    assert calls[0]["urls"] == ["https://example.com/body.png"]
    assert calls[0]["allowed_hosts"] == {"example.com"}
    assert calls[0]["auth_host"] == "github.com"

    manifest_path = worktree / ".autocoder" / "artifacts" / "attachments-manifest.json"
    manifest = manifest_path.read_text(encoding="utf-8")
    assert manifest_path.stat().st_mode & 0o777 == 0o600
    assert "https://example.com/body.png" in manifest


def test_sync_issue_author_attachments_prunes_manifest_when_url_removed(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    worktree = tmp_path / "worktree"
    worktree.mkdir(parents=True, exist_ok=True)
    issue_with_url = IssueDetail(
        number=1,
        title="t",
        url="https://example.test/issues/1",
        state="OPEN",
        updated_at="2026-02-13T00:00:00Z",
        author="trusted-user",
        body="",
        labels=("autocoder",),
        comments=(
            IssueComment(
                id="c1",
                author="trusted-user",
                body="https://example.com/body.png",
                created_at="2026-02-13T00:00:00Z",
                updated_at="2026-02-13T00:00:00Z",
                url="https://example.test/issues/1#issuecomment-1",
            ),
        ),
    )
    issue_without_url = IssueDetail(
        number=1,
        title="t",
        url="https://example.test/issues/1",
        state="OPEN",
        updated_at="2026-02-13T00:01:00Z",
        author="trusted-user",
        body="",
        labels=("autocoder",),
        comments=(
            IssueComment(
                id="c1",
                author="trusted-user",
                body="",
                created_at="2026-02-13T00:01:00Z",
                updated_at="2026-02-13T00:01:00Z",
                url="https://example.test/issues/1#issuecomment-1",
            ),
        ),
    )
    rt = SimpleNamespace(
        repo=SimpleNamespace(host="github.com"),
        cfg=SimpleNamespace(mentions=(), allowed_github_logins=("trusted-user",)),
        gh=SimpleNamespace(),
        runner=SimpleNamespace(),
    )

    def _fake_download(**kwargs):  # type: ignore[no-untyped-def]
        dest_dir = kwargs["dest_dir"]
        out_path = dest_dir / "body.png"
        out_path.write_bytes(b"123")
        return SimpleNamespace(
            downloaded=[SimpleNamespace(url="https://example.com/body.png", path=out_path, size_bytes=3)],
            skipped_urls=[],
        )

    monkeypatch.setattr("autocoder.run._github_auth_token", lambda rt: None)
    monkeypatch.setattr("autocoder.run.allowed_attachment_hosts_for_repo_host", lambda host: {"example.com"})
    monkeypatch.setattr("autocoder.run.download_attachments", _fake_download)

    _sync_issue_author_attachments(rt=rt, issue=issue_with_url, pr=None, worktree_dir=worktree)
    attachment_path = worktree / ".autocoder" / "artifacts" / "body.png"
    assert attachment_path.exists()
    _sync_issue_author_attachments(rt=rt, issue=issue_without_url, pr=None, worktree_dir=worktree)

    manifest_path = worktree / ".autocoder" / "artifacts" / "attachments-manifest.json"
    manifest = manifest_path.read_text(encoding="utf-8")
    assert "https://example.com/body.png" not in manifest
    assert not attachment_path.exists()


def test_sync_issue_author_attachments_does_not_delete_files_outside_artifacts(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    worktree = tmp_path / "worktree"
    artifacts_dir = worktree / ".autocoder" / "artifacts"
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    outside_path = worktree / "outside.txt"
    outside_path.write_text("keep", encoding="utf-8")
    manifest_path = artifacts_dir / "attachments-manifest.json"
    manifest_path.write_text(
        (
            '{\n'
            '  "issue_author": "trusted-user",\n'
            '  "issue_number": 1,\n'
            '  "downloaded": [\n'
            '    {"url": "https://example.com/old.png", "path": "../outside.txt", "size_bytes": 4}\n'
            "  ],\n"
            '  "skipped_urls": []\n'
            "}\n"
        ),
        encoding="utf-8",
    )
    issue = IssueDetail(
        number=1,
        title="t",
        url="https://example.test/issues/1",
        state="OPEN",
        updated_at="2026-02-13T00:00:00Z",
        author="trusted-user",
        body="",
        labels=("autocoder",),
        comments=(),
    )
    rt = SimpleNamespace(
        repo=SimpleNamespace(host="github.com"),
        cfg=SimpleNamespace(mentions=(), allowed_github_logins=("trusted-user",)),
        gh=SimpleNamespace(),
        runner=SimpleNamespace(),
    )

    monkeypatch.setattr("autocoder.run._github_auth_token", lambda rt: None)
    monkeypatch.setattr("autocoder.run.allowed_attachment_hosts_for_repo_host", lambda host: {"example.com"})
    monkeypatch.setattr(
        "autocoder.run.download_attachments",
        lambda **kwargs: SimpleNamespace(downloaded=[], skipped_urls=[]),
    )

    _sync_issue_author_attachments(rt=rt, issue=issue, pr=None, worktree_dir=worktree)

    assert outside_path.exists()


@pytest.mark.parametrize("link_rel", [".autocoder", ".autocoder/artifacts"])
def test_sync_issue_author_attachments_rejects_symlinked_dirs(
    tmp_path: Path,
    monkeypatch,  # type: ignore[no-untyped-def]
    link_rel: str,
) -> None:
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    link_path = worktree / link_rel
    link_path.parent.mkdir(parents=True, exist_ok=True)
    link_path.symlink_to(outside, target_is_directory=True)

    issue = IssueDetail(
        number=1,
        title="t",
        url="https://example.test/issues/1",
        state="OPEN",
        updated_at="2026-02-13T00:00:00Z",
        author="trusted-user",
        body="",
        labels=("autocoder",),
        comments=(),
    )
    rt = SimpleNamespace(
        repo=SimpleNamespace(host="github.com"),
        cfg=SimpleNamespace(mentions=(), allowed_github_logins=("trusted-user",)),
        gh=SimpleNamespace(),
        runner=SimpleNamespace(),
    )
    monkeypatch.setattr("autocoder.run._github_auth_token", lambda rt: None)
    monkeypatch.setattr("autocoder.run.allowed_attachment_hosts_for_repo_host", lambda host: {"example.com"})

    with pytest.raises(RuntimeError, match="symlink"):
        _sync_issue_author_attachments(rt=rt, issue=issue, pr=None, worktree_dir=worktree)
    assert list(outside.iterdir()) == []


def test_sync_issue_author_attachments_ignores_symlinked_manifest_target(
    tmp_path: Path,
    monkeypatch,  # type: ignore[no-untyped-def]
) -> None:
    worktree = tmp_path / "worktree"
    artifacts_dir = worktree / ".autocoder" / "artifacts"
    artifacts_dir.mkdir(parents=True)
    outside = tmp_path / "secret.txt"
    outside.write_text("do-not-touch", encoding="utf-8")
    (artifacts_dir / "escape.txt").symlink_to(outside)
    manifest_path = artifacts_dir / "attachments-manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "issue_author": "trusted-user",
                "issue_number": 1,
                "downloaded": [
                    {
                        "url": "https://example.com/old.txt",
                        "path": ".autocoder/artifacts/escape.txt",
                        "size_bytes": 12,
                    }
                ],
                "skipped_urls": [],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    issue = IssueDetail(
        number=1,
        title="t",
        url="https://example.test/issues/1",
        state="OPEN",
        updated_at="2026-02-13T00:00:00Z",
        author="trusted-user",
        body="",
        labels=("autocoder",),
        comments=(),
    )
    rt = SimpleNamespace(
        repo=SimpleNamespace(host="github.com"),
        cfg=SimpleNamespace(mentions=(), allowed_github_logins=("trusted-user",)),
        gh=SimpleNamespace(),
        runner=SimpleNamespace(),
    )
    monkeypatch.setattr("autocoder.run._github_auth_token", lambda rt: None)
    monkeypatch.setattr("autocoder.run.allowed_attachment_hosts_for_repo_host", lambda host: {"example.com"})

    _sync_issue_author_attachments(rt=rt, issue=issue, pr=None, worktree_dir=worktree)

    assert outside.exists()
    assert outside.read_text(encoding="utf-8") == "do-not-touch"
    assert json.loads(manifest_path.read_text(encoding="utf-8"))["downloaded"] == []


def test_maybe_run_codex_rejects_symlinked_plan_dir(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    worktree = tmp_path / "worktree"
    (worktree / ".autocoder" / "artifacts").mkdir(parents=True)
    outside = tmp_path / "outside-plan"
    outside.mkdir()
    (worktree / ".autocoder" / "plan").symlink_to(outside, target_is_directory=True)
    issue = IssueDetail(
        number=1,
        title="t",
        url="https://example.test/issues/1",
        state="OPEN",
        updated_at="2026-02-13T00:00:00Z",
        author="trusted-user",
        body="body",
        labels=("autocoder",),
        comments=(),
    )
    gh = _GhStub()
    gh.view_issue = lambda **kwargs: issue
    rt = SimpleNamespace(
        repo=SimpleNamespace(host="github.com", full_name="owner/repo"),
        cfg=SimpleNamespace(mentions=(), allowed_github_logins=("trusted-user",)),
        default_branch="main",
        state_path=tmp_path / "state.json",
        gh=gh,
        git=_GitStub(base_sha="aaa", head_sha="bbb"),
        codex=SimpleNamespace(run_exec=lambda **kwargs: (_ for _ in ()).throw(AssertionError("should not run"))),
        runner=SimpleNamespace(),
    )
    monkeypatch.setattr("autocoder.run._github_auth_token", lambda rt: None)

    with pytest.raises(RuntimeError, match="symlink"):
        _maybe_run_codex(
            rt=rt,
            issue_state=IssueState(branch="autocoder/issue-1-t", trusted_issue_body="body"),
            issue=issue,
            pr=None,
            worktree_dir=worktree,
            trigger_reasons=("issue_updated",),
        )
    assert list(outside.iterdir()) == []


def test_sync_issue_author_attachments_keeps_existing_rows_when_pr_context_fetch_fails(
    tmp_path: Path,
    monkeypatch,  # type: ignore[no-untyped-def]
) -> None:
    worktree = tmp_path / "worktree"
    artifacts_dir = worktree / ".autocoder" / "artifacts"
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    pr_attachment_path = artifacts_dir / "pr-note.png"
    pr_attachment_path.write_bytes(b"123")

    manifest_path = artifacts_dir / "attachments-manifest.json"
    manifest_path.write_text(
        (
            '{\n'
            '  "issue_author": "trusted-user",\n'
            '  "issue_number": 1,\n'
            '  "downloaded": [\n'
            '    {"url": "https://example.com/pr-note.png", "path": ".autocoder/artifacts/pr-note.png", "size_bytes": 3}\n'
            "  ],\n"
            '  "skipped_urls": []\n'
            "}\n"
        ),
        encoding="utf-8",
    )

    issue = IssueDetail(
        number=1,
        title="t",
        url="https://example.test/issues/1",
        state="OPEN",
        updated_at="2026-02-13T00:00:00Z",
        author="trusted-user",
        body="",
        labels=("autocoder",),
        comments=(),
    )
    pr = PullRequestDetail(
        number=2,
        title="t",
        url="https://example.test/pr/2",
        state="OPEN",
        updated_at="2026-02-13T00:00:00Z",
        author="trusted-user",
        head_ref_name="autocoder/issue-1-test",
        base_ref_name="main",
        is_cross_repository=False,
        merged_at=None,
        body="",
        comments=(),
        reviews=(),
    )

    def _raise_view_pr(*, number: int, include_comments: bool) -> PullRequestDetail:
        assert number == 2
        assert include_comments is True
        raise CommandError(
            result=CmdResult(
                args=["gh", "pr", "view", "2", "--json", "comments,reviews"],
                returncode=1,
                stdout="",
                stderr="boom",
            )
        )

    rt = SimpleNamespace(
        repo=SimpleNamespace(host="github.com"),
        cfg=SimpleNamespace(mentions=(), allowed_github_logins=("trusted-user",)),
        gh=SimpleNamespace(view_pr=_raise_view_pr),
        runner=SimpleNamespace(),
    )

    monkeypatch.setattr("autocoder.run._github_auth_token", lambda rt: None)
    monkeypatch.setattr("autocoder.run.allowed_attachment_hosts_for_repo_host", lambda host: {"example.com"})
    monkeypatch.setattr(
        "autocoder.run.download_attachments",
        lambda **kwargs: SimpleNamespace(downloaded=[], skipped_urls=[]),
    )

    _sync_issue_author_attachments(rt=rt, issue=issue, pr=pr, worktree_dir=worktree)

    updated_manifest = manifest_path.read_text(encoding="utf-8")
    assert "https://example.com/pr-note.png" in updated_manifest
    assert pr_attachment_path.exists()


def test_prepare_trusted_thread_context_filters_to_issue_author_non_bot_content(tmp_path: Path) -> None:
    worktree = tmp_path / "worktree"
    worktree.mkdir(parents=True, exist_ok=True)
    issue = IssueDetail(
        number=1,
        title="t",
        url="https://example.test/issues/1",
        state="OPEN",
        updated_at="2026-02-13T00:00:00Z",
        author="trusted-user",
        body="body must not be treated as instruction",
        labels=("autocoder",),
        comments=(
            IssueComment(
                id="c1",
                author="trusted-user",
                body="trusted issue comment",
                created_at="2026-02-13T00:00:00Z",
                updated_at="2026-02-13T00:00:00Z",
                url="https://example.test/issues/1#issuecomment-1",
            ),
            IssueComment(
                id="c2",
                author="other",
                body="untrusted issue comment",
                created_at="2026-02-13T00:00:00Z",
                updated_at="2026-02-13T00:00:00Z",
                url="https://example.test/issues/1#issuecomment-2",
            ),
            IssueComment(
                id="c3",
                author="trusted-user",
                body="  [AutoCoder]\n\nbot status",
                created_at="2026-02-13T00:00:00Z",
                updated_at="2026-02-13T00:00:00Z",
                url="https://example.test/issues/1#issuecomment-3",
            ),
        ),
    )
    pr = PullRequestDetail(
        number=2,
        title="t",
        url="https://example.test/pr/2",
        state="OPEN",
        updated_at="2026-02-13T00:00:00Z",
        author="trusted-user",
        head_ref_name="autocoder/issue-1-test",
        base_ref_name="main",
        is_cross_repository=False,
        merged_at=None,
        body="untrusted body",
        comments=(
            PullRequestComment(
                id="pc1",
                author="trusted-user",
                body="trusted pr comment",
                created_at="2026-02-13T00:00:00Z",
                updated_at="2026-02-13T00:00:00Z",
                url="https://example.test/pr/2#issuecomment-1",
            ),
            PullRequestComment(
                id="pc2",
                author="other",
                body="untrusted pr comment",
                created_at="2026-02-13T00:00:00Z",
                updated_at="2026-02-13T00:00:00Z",
                url="https://example.test/pr/2#issuecomment-2",
            ),
            PullRequestComment(
                id="pc3",
                author="trusted-user",
                body="[autocoder]\n\nbot output",
                created_at="2026-02-13T00:00:00Z",
                updated_at="2026-02-13T00:00:00Z",
                url="https://example.test/pr/2#issuecomment-3",
            ),
        ),
        reviews=(
            PullRequestReview(
                id="r1",
                author="trusted-user",
                body="trusted pr review",
                submitted_at="2026-02-13T00:00:00Z",
                state="COMMENTED",
            ),
            PullRequestReview(
                id="r2",
                author="other",
                body="untrusted pr review",
                submitted_at="2026-02-13T00:00:00Z",
                state="COMMENTED",
            ),
            PullRequestReview(
                id="r3",
                author="trusted-user",
                body=" [autocoder]\n\nbot review",
                submitted_at="2026-02-13T00:00:00Z",
                state="COMMENTED",
            ),
        ),
    )

    rt = SimpleNamespace(
        cfg=SimpleNamespace(mentions=(), allowed_github_logins=("trusted-user",)),
        gh=SimpleNamespace(view_pr=lambda *, number, include_comments: pr),
    )
    out_path = _prepare_trusted_thread_context(
        rt=rt,
        issue=issue,
        pr=pr,
        worktree_dir=worktree,
        trusted_issue_body="captured initial body",
    )
    payload = json.loads(out_path.read_text(encoding="utf-8"))
    assert out_path.stat().st_mode & 0o777 == 0o600

    assert payload["issue_author"] == "trusted-user"
    assert payload["issue"]["initial_body"] == "captured initial body"
    assert [c["id"] for c in payload["issue"]["comments"]] == ["c1"]
    assert [c["id"] for c in payload["pr"]["comments"]] == ["pc1"]
    assert [r["id"] for r in payload["pr"]["reviews"]] == ["r1"]
    assert payload["pr"]["context_complete"] is True


def test_fork_candidates_are_silent_across_polls():
    from dataclasses import replace
    pr = PullRequestDetail(7, 't', 'https://example.test/pr/7', 'OPEN', 'now',
                           'trusted-user', 'autocoder/issue-1-test', 'main', True, None, 'Fixes #1', (), ())
    gh = _GhAdoptStub(pr=pr)
    gh.list_prs = lambda **kwargs: [pr]
    searches = []
    gh.search_open_prs_by_body_snippet = lambda **kwargs: searches.append(kwargs) or [replace(pr, author='outsider')]
    rt = SimpleNamespace(gh=gh, cfg=SimpleNamespace(allowed_github_logins=('trusted-user',)))
    rt.git = SimpleNamespace(remote_branch_exists=lambda **kwargs: True)
    rt.managed_dir = Path('.')
    state = IssueState(branch=pr.head_ref_name)
    for _ in range(3):
        assert _find_or_adopt_pr(rt=rt, issue_state=state, issue_number=1, issue_author='trusted-user') is None
    assert gh.issue_comments == []
    assert len(searches) == 1


def test_notice_is_posted_once():
    from autocoder.run import _notice_once
    gh = _GhStub()
    state = IssueState()
    for _ in range(3):
        _notice_once(rt=SimpleNamespace(gh=gh), issue_state=state, issue_number=1,
                     key='closed-pr:7', body='PR closed')
    assert len(gh.issue_comments) == 1


def test_push_refspec_is_explicit(tmp_path):
    from autocoder.git import GitClient
    calls = []
    runner = SimpleNamespace(run=lambda args, **kwargs: calls.append(args) or SimpleNamespace(stdout=''))
    GitClient(runner=runner).push(cwd=tmp_path, branch='autocoder/issue-1-test')
    assert calls == [['git', 'push', '-u', '--', 'origin', 'HEAD:refs/heads/autocoder/issue-1-test']]


def test_git_client_uses_option_delimiters(tmp_path):
    from autocoder.git import GitClient

    calls = []

    def _run(args, **kwargs):
        calls.append(args)
        rc = 1 if args[:2] == ['git', 'show-ref'] else 0
        return SimpleNamespace(stdout='abc123\n', returncode=rc)

    git = GitClient(runner=SimpleNamespace(run=_run))
    git.clone(repo_url='git@github.com:owner/repo.git', dest=tmp_path / 'clone')
    git.remote_set_url(cwd=tmp_path, name='origin', url='git@github.com:owner/repo.git')
    git.rev_parse(cwd=tmp_path, rev='HEAD')
    git.worktree_add(repo_dir=tmp_path, worktree_path=tmp_path / 'wt', branch='autocoder/issue-1-a', base_ref='origin/main')
    git.worktree_remove(repo_dir=tmp_path, worktree_path=tmp_path / 'wt')
    git.delete_local_branch(cwd=tmp_path, branch='autocoder/issue-1-a')
    git.delete_remote_branch(cwd=tmp_path, branch='autocoder/issue-1-a')
    git.is_ancestor(cwd=tmp_path, ancestor='origin/main', descendant='refs/heads/autocoder/issue-1-a')

    assert ['git', 'clone', '--', 'git@github.com:owner/repo.git', str(tmp_path / 'clone')] in calls
    assert ['git', 'remote', 'set-url', '--', 'origin', 'git@github.com:owner/repo.git'] in calls
    assert ['git', 'rev-parse', '--verify', '--end-of-options', 'HEAD'] in calls
    assert ['git', 'worktree', 'add', '-b', 'autocoder/issue-1-a', '--', str(tmp_path / 'wt'), 'origin/main'] in calls
    assert ['git', 'worktree', 'remove', '--force', '--', str(tmp_path / 'wt')] in calls
    assert ['git', 'branch', '-D', '--', 'autocoder/issue-1-a'] in calls
    assert ['git', 'push', '--delete', '--', 'origin', 'autocoder/issue-1-a'] in calls
    assert ['git', 'merge-base', '--is-ancestor', '--', 'origin/main', 'refs/heads/autocoder/issue-1-a'] in calls


def test_leading_dash_pr_branch_rejected_in_adoption_and_push(tmp_path):
    from autocoder.run import _expected_push_branch, _pr_adoption_problem

    rt = SimpleNamespace(
        cfg=SimpleNamespace(allowed_github_logins=('trusted-user',)),
        gh_login='operator',
        default_branch='main',
        git=SimpleNamespace(current_branch=lambda **kwargs: '-bad-branch'),
    )
    state = IssueState(branch='-bad-branch')
    issue = SimpleNamespace(number=1, author='trusted-user')
    for bad_branch in ('-bad-branch', '--upload-pack=id', ''):
        pr = PullRequestDetail(
            7, 't', 'https://example.test/pr/7', 'OPEN', 'now',
            'trusted-user', bad_branch, 'main', False, None, 'Fixes #1', (), (),
        )
        assert _pr_adoption_problem(
            pr, rt=rt, issue_state=state, issue_number=1, issue_author='trusted-user'
        ) == 'untrusted'
        rt.git.current_branch = lambda b=bad_branch, **kwargs: b
        with pytest.raises(RuntimeError, match='unexpected'):
            _expected_push_branch(rt=rt, issue_state=state, issue=issue, pr=pr, worktree_dir=tmp_path)


def test_wrong_branch_is_rejected_before_push(tmp_path):
    import pytest

    from autocoder.run import _expected_push_branch
    state = IssueState(branch='autocoder/issue-1-test')
    issue = SimpleNamespace(number=1, author='trusted-user')
    for current in ('main', 'feature-x', ''):
        git = SimpleNamespace(current_branch=lambda current=current, **kwargs: current)
        rt = SimpleNamespace(git=git, default_branch='main')
        with pytest.raises(RuntimeError, match='unexpected'):
            _expected_push_branch(rt=rt, issue_state=state, issue=issue, pr=None, worktree_dir=tmp_path)
    rt.git.current_branch = lambda **kwargs: state.branch
    assert _expected_push_branch(rt=rt, issue_state=state, issue=issue, pr=None, worktree_dir=tmp_path) == state.branch


def test_commit_and_pr_log_lines_redact_secrets_and_home_path(tmp_path: Path, capsys) -> None:
    managed = tmp_path / "managed"
    managed.mkdir()
    env_secret = "managed-" + "env-secret-123"
    token = "ghp_" + "M" * 25
    home = str(Path.home())
    (managed / ".env").write_text(f"SERVICE_KEY={env_secret}\n", encoding="utf-8")

    worktree = tmp_path / "worktree"
    (worktree / ".autocoder" / "plan").mkdir(parents=True)

    git = _GitStub(base_sha="aaa", head_sha="bbb")
    git.status_porcelain = lambda **kwargs: " M app.py\n"
    git.add_all = lambda **kwargs: None
    git.commit = lambda **kwargs: None
    gh = _GhStub()
    gh.edit_pr = lambda **kwargs: None
    codex = _CodexStub(
        output=CodexOutput(
            decision="ready",
            issue_comment_markdown="done",
            pr_comment_markdown=None,
            pr_title=f"fix with {token} {env_secret} {home}/proj",
            pr_body_markdown="summary",
            commit_message=f"commit with {token} {env_secret} {home}/proj",
            tests_ran=(),
        )
    )
    pr = PullRequestDetail(
        7, "t", "https://example.test/pr/7", "OPEN", "now",
        "trusted-user", "autocoder/issue-1-test", "main", False, None, "Fixes #1", (), (),
    )
    gh.view_pr = lambda **kwargs: pr
    rt = SimpleNamespace(
        repo=SimpleNamespace(host="github.com", full_name="owner/repo"),
        cfg=SimpleNamespace(mentions=(), allowed_github_logins=("trusted-user",)),
        default_branch="main",
        managed_dir=managed,
        state_path=tmp_path / "state.json",
        git=git,
        gh=gh,
        codex=codex,
        gh_login="operator",
        runner=SimpleNamespace(),
    )
    issue = IssueDetail(
        number=1,
        title="t",
        url="https://example.test/issues/1",
        state="OPEN",
        updated_at="2026-02-13T00:00:00Z",
        author="trusted-user",
        body="body",
        labels=("autocoder", "autocoder:claimed"),
        comments=(
            IssueComment(
                id="c1",
                author="trusted-user",
                body="do work",
                created_at="2026-02-13T00:00:00Z",
                updated_at="2026-02-13T00:00:00Z",
                url="https://example.test/issues/1#issuecomment-c1",
            ),
        ),
    )

    _maybe_run_codex(
        rt=rt,
        issue_state=IssueState(branch="autocoder/issue-1-test", pr=7),
        issue=issue,
        pr=pr,
        worktree_dir=worktree,
        trigger_reasons=("issue_updated",),
    )

    err_log = capsys.readouterr().err
    assert "git commit created" in err_log
    assert "updating PR metadata" in err_log
    assert token not in err_log
    assert env_secret not in err_log
    assert home not in err_log
    assert "[redacted]" in err_log


def test_ready_run_ignores_fork_and_creates_own_pr(tmp_path):
    from dataclasses import replace
    worktree = tmp_path / 'worktree'
    (worktree / '.autocoder' / 'plan').mkdir(parents=True)
    branch = 'autocoder/issue-1-test'
    fork = PullRequestDetail(7, 't', '', 'OPEN', 'now', 'outsider', branch, 'main', True, None, '', (), ())
    own = replace(fork, number=8, author='trusted-user', is_cross_repository=False)
    gh = _GhStub()
    gh.list_prs = lambda **kwargs: [fork]
    gh.view_pr = lambda **kwargs: fork
    gh.search_open_prs_by_body_snippet = lambda **kwargs: []
    created = []
    gh.create_pr = lambda **kwargs: created.append(kwargs) or own
    gh.edit_pr = lambda **kwargs: None
    git = _GitStub(base_sha='base', head_sha='head')
    codex = _CodexStub(output=CodexOutput('ready', 'done', None, 'title', 'body', 'message', ()))
    rt = SimpleNamespace(repo=SimpleNamespace(full_name='owner/repo'),
                         cfg=SimpleNamespace(mentions=(), allowed_github_logins=('trusted-user',)),
                         default_branch='main', managed_dir=tmp_path / 'managed',
                         state_path=tmp_path / 'state.json', git=git, gh=gh, codex=codex)
    issue = IssueDetail(1, 't', '', 'OPEN', 'now', 'trusted-user', '', ('autocoder',), ())
    gh.view_issue = lambda **kwargs: issue
    state = IssueState(branch=branch)
    _maybe_run_codex(rt=rt, issue_state=state, issue=issue, pr=None, worktree_dir=worktree, trigger_reasons=())
    assert len(created) == 1
    assert state.pr == 8
    assert not any('fork' in body for _number, body in gh.issue_comments)


def test_multiple_trusted_author_conflicts_do_not_repeat_notices():
    from dataclasses import replace
    pr = PullRequestDetail(7, 't', '', 'OPEN', 'now', 'another-user',
                           'autocoder/issue-1-test', 'main', False, None, '', (), ())
    other = replace(pr, number=8)
    gh = _GhAdoptStub(pr=pr)
    gh.list_prs = lambda **kwargs: [pr, other]
    gh.view_pr = lambda **kwargs: pr if kwargs['number'] == 7 else other
    gh.search_open_prs_by_body_snippet = lambda **kwargs: []
    rt = SimpleNamespace(gh=gh, gh_login='trusted-user',
                         cfg=SimpleNamespace(allowed_github_logins=('trusted-user', 'another-user')))
    rt.git = SimpleNamespace(remote_branch_exists=lambda **kwargs: True)
    rt.managed_dir = Path('.')
    state = IssueState(branch=pr.head_ref_name)
    for _ in range(3):
        assert _find_or_adopt_pr(rt=rt, issue_state=state, issue_number=1, issue_author='trusted-user') is None
    assert len(gh.issue_comments) == 1


def test_missing_remote_branch_skips_pr_list_and_searches_once():
    gh = _GhStub()
    searches = []
    gh.search_open_prs_by_body_snippet = lambda **kwargs: searches.append(kwargs) or []
    rt = SimpleNamespace(gh=gh, cfg=SimpleNamespace(allowed_github_logins=('trusted-user',)),
                         git=SimpleNamespace(remote_branch_exists=lambda **kwargs: False), managed_dir=Path('.'))
    state = IssueState(branch='autocoder/issue-1-test')
    for _ in range(3):
        assert _find_or_adopt_pr(rt=rt, issue_state=state, issue_number=1, issue_author='trusted-user') is None
    assert len(searches) == 1


def test_resolved_pr_conflict_clears_old_notice():
    gh = _GhStub()
    gh.list_prs = lambda **kwargs: []
    rt = SimpleNamespace(gh=gh, cfg=SimpleNamespace(allowed_github_logins=('trusted-user',)),
                         git=SimpleNamespace(remote_branch_exists=lambda **kwargs: True), managed_dir=Path('.'))
    state = IssueState(branch='autocoder/issue-1-test', pr_search_done=True, last_notice='multiple:7,8')
    assert _find_or_adopt_pr(rt=rt, issue_state=state, issue_number=1, issue_author='trusted-user') is None
    assert state.last_notice is None


def test_autocoder_pr_is_trusted_when_issue_author_is_not_the_gh_login(tmp_path):
    from dataclasses import replace

    from autocoder.run import _expected_push_branch
    # Two allowlisted logins: `operator` runs gh and opens autocoder's PR; `teammate` opened the issue.
    branch = 'autocoder/issue-1-test'
    pr = PullRequestDetail(7, 't', '', 'OPEN', 'now', 'operator', branch, 'main', False, None, 'Fixes #1', (), ())
    gh = _GhAdoptStub(pr=pr)
    rt = SimpleNamespace(gh=gh, gh_login='operator', default_branch='main',
                         cfg=SimpleNamespace(mentions=(), allowed_github_logins=('operator', 'teammate')),
                         git=SimpleNamespace(current_branch=lambda **kwargs: branch))
    state = IssueState(branch=branch, pr=7)
    issue = IssueDetail(1, 't', '', 'OPEN', 'now', 'teammate', '', ('autocoder',), ())

    assert _find_or_adopt_pr(rt=rt, issue_state=state, issue_number=1, issue_author='teammate') == pr
    assert state.pr == 7
    assert _expected_push_branch(rt=rt, issue_state=state, issue=issue, pr=pr, worktree_dir=tmp_path) == branch
    assert gh.issue_comments == []

    # Any other branch, another issue's branch, or a cross-repository PR still needs the issue author.
    for untrusted in (replace(pr, head_ref_name='autocoder/issue-1-other'),
                      replace(pr, is_cross_repository=True)):
        gh._pr = untrusted
        assert _find_or_adopt_pr(rt=rt, issue_state=IssueState(branch=branch, pr=7), issue_number=1,
                                 issue_author='teammate') is None
    other_issue_state = IssueState(branch='autocoder/issue-2-test', pr=7)
    gh._pr = replace(pr, head_ref_name='autocoder/issue-2-test')
    assert _find_or_adopt_pr(rt=rt, issue_state=other_issue_state, issue_number=1, issue_author='teammate') is None


def test_ready_run_refuses_to_push_commits_that_add_a_likely_secret(tmp_path):
    import pytest
    worktree = tmp_path / 'worktree'
    (worktree / '.autocoder' / 'plan').mkdir(parents=True)
    managed = tmp_path / 'managed'
    managed.mkdir()
    env_value = 'example-' + 'value-1234'
    (managed / '.env').write_text(f'SERVICE_TOKEN={env_value}\nBASE_URL=https://example.com/api\n', encoding='utf-8')
    git = _GitStub(base_sha='base', head_sha='head')
    codex = _CodexStub(output=CodexOutput('ready', 'done', None, 'title', 'body', 'message', ()))
    rt = SimpleNamespace(repo=SimpleNamespace(full_name='owner/repo'),
                         cfg=SimpleNamespace(mentions=(), allowed_github_logins=('trusted-user',)),
                         default_branch='main', managed_dir=managed,
                         state_path=tmp_path / 'state.json', git=git, gh=_GhStub(), codex=codex)
    issue = IssueDetail(1, 't', '', 'OPEN', 'now', 'trusted-user', '', ('autocoder',), ())
    rt.gh.view_issue = lambda **kwargs: issue
    for added in ('token = "ghp_' + 'A1b2' * 9 + '"', f'value: {env_value}'):
        git.outgoing_added = added
        with pytest.raises(RuntimeError, match='push blocked'):
            _maybe_run_codex(rt=rt, issue_state=IssueState(branch='autocoder/issue-1-test'), issue=issue,
                             pr=None, worktree_dir=worktree, trigger_reasons=())
    assert git.pushed == []
    # Non-secret `.env` values (names without TOKEN/SECRET/KEY/PASS) do not block a push.
    git.outgoing_added = 'url = "https://example.com/api"'
    state = IssueState(branch='autocoder/issue-1-test', pr=8)
    rt.gh.view_pr = lambda **kwargs: PullRequestDetail(8, 't', '', 'OPEN', 'now', 'trusted-user', state.branch,
                                                       'main', False, None, '', (), ())
    rt.gh.edit_pr = lambda **kwargs: None
    _maybe_run_codex(rt=rt, issue_state=state, issue=issue, pr=None, worktree_dir=worktree, trigger_reasons=())
    assert len(git.pushed) == 1


class _GhMergeStub(_GhStub):
    def edit_pr(self, *, number: int, title: str | None = None, body: str | None = None) -> None:
        return None


class _ResolvingCodex:
    def __init__(self, *, resolution: str) -> None:
        self._resolution = resolution

    def run_exec(self, *, workdir: Path, prompt: str, schema_path: Path, output_path: Path) -> CodexOutput:
        # Sandboxed Codex edits the conflicted file and never stages it.
        (workdir / "f.txt").write_text(self._resolution, encoding="utf-8")
        return CodexOutput(decision="ready", issue_comment_markdown="merged main", pr_comment_markdown=None,
                           pr_title="t", pr_body_markdown="b", commit_message="Merge main", tests_ran=())


@pytest.mark.parametrize("resolution", ["issue\nmain\n", "issue\n=======\nmain\n>>>>>>> origin/main\n"])
def test_ready_run_commits_and_pushes_codex_conflict_resolution(tmp_path: Path, monkeypatch, resolution) -> None:
    import subprocess

    from autocoder._runner import SubprocessRunner
    from autocoder.git import GitClient, ensure_local_excludes

    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for key in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
        monkeypatch.setenv(key, "test")
    for key in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(key, "test@example.com")

    def git_cmd(cwd: Path, *args: str) -> str:
        return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()

    branch = "autocoder/issue-1-test"
    origin, managed, worktree = tmp_path / "origin.git", tmp_path / "managed", tmp_path / "worktree"
    git_cmd(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    git_cmd(tmp_path, "clone", "-q", str(origin), str(managed))
    (managed / "f.txt").write_text("base\n")
    git_cmd(managed, "add", "-A")
    git_cmd(managed, "commit", "-qm", "base")
    git_cmd(managed, "push", "-q", "origin", "main")
    git_cmd(managed, "worktree", "add", "-q", "-b", branch, str(worktree), "origin/main")
    (worktree / "f.txt").write_text("issue\n")
    git_cmd(worktree, "commit", "-qam", "issue change")
    git_cmd(worktree, "push", "-q", "origin", f"HEAD:refs/heads/{branch}")
    git_cmd(managed, "fetch", "-q", "origin")
    (managed / "f.txt").write_text("main\n")
    git_cmd(managed, "commit", "-qam", "main change")
    git_cmd(managed, "push", "-q", "origin", "main")
    git = GitClient(runner=SubprocessRunner())
    assert git.merge(cwd=worktree, ref="origin/main") is False
    ensure_local_excludes(repo_dir=managed, patterns=[".autocoder/"])
    (worktree / ".autocoder" / "plan").mkdir(parents=True)

    gh = _GhMergeStub()
    rt = SimpleNamespace(
        repo=SimpleNamespace(full_name="owner/repo"),
        cfg=SimpleNamespace(mentions=(), allowed_github_logins=("trusted-user",)),
        default_branch="main", managed_dir=managed, state_path=tmp_path / "state.json",
        git=git, gh=gh, codex=_ResolvingCodex(resolution=resolution),
    )
    issue_state = IssueState(branch=branch, pr=7)
    request = IssueComment("c1", "trusted-user", "sync main", "now", "now", "https://example.test/c1")
    issue = IssueDetail(1, "t", "https://example.test/issues/1", "OPEN", "now", "trusted-user", "",
                        ("autocoder", "autocoder:claimed"), (request,))
    remote_before = git_cmd(origin, "rev-parse", branch)

    _maybe_run_codex(rt=rt, issue_state=issue_state, issue=issue, pr=None, worktree_dir=worktree,
                     trigger_reasons=("default_branch_advanced",))

    if "=======" in resolution:  # markers left: nothing is committed or pushed
        assert git.merge_in_progress(cwd=worktree)
        assert git_cmd(origin, "rev-parse", branch) == remote_before
        assert len(gh.issue_comments) == 1
        assert "Push blocked" in gh.issue_comments[0][1] and "`f.txt`" in gh.issue_comments[0][1]
        assert "stage" not in gh.issue_comments[0][1]
        assert issue_state.last_notice == f"default-sync:{git_cmd(managed, 'rev-parse', 'origin/main')}"
        return
    head = git_cmd(worktree, "rev-parse", "HEAD")
    assert len(git_cmd(worktree, "rev-list", "--parents", "-n1", "HEAD").split()) == 3
    assert git_cmd(origin, "rev-parse", branch) == head
    assert git.is_ancestor(cwd=worktree, ancestor="origin/main", descendant="HEAD")
    assert (worktree / "f.txt").read_text() == "issue\nmain\n"
    assert [body for _, body in gh.issue_comments if "merged main" in body]


def test_pr_review_line_comments_feed_digest_and_trusted_context(tmp_path: Path) -> None:
    from autocoder.gh import PullRequestReviewComment
    from autocoder.run import _trusted_pr_activity_digest

    worktree = tmp_path / "worktree"
    worktree.mkdir()
    issue = IssueDetail(
        number=1,
        title="t",
        url="https://example.test/issues/1",
        state="OPEN",
        updated_at="2026-02-13T00:00:00Z",
        author="trusted-user",
        body="initial",
        labels=("autocoder",),
        comments=(
            IssueComment(
                id="c1",
                author="trusted-user",
                body="start",
                created_at="2026-02-13T00:00:00Z",
                updated_at="2026-02-13T00:00:00Z",
                url="https://example.test/issues/1#c1",
            ),
        ),
    )
    pr_no_rc = PullRequestDetail(
        number=9,
        title="PR 9",
        url="https://example.test/pr/9",
        state="OPEN",
        updated_at="2026-02-13T00:00:00Z",
        author="trusted-user",
        head_ref_name="autocoder/issue-1-t",
        base_ref_name="main",
        is_cross_repository=False,
        merged_at=None,
        body="Fixes #1",
        comments=(),
        reviews=(),
        review_comments=(),
    )
    pr_with_rc = PullRequestDetail(
        number=9,
        title="PR 9",
        url="https://example.test/pr/9",
        state="OPEN",
        updated_at="2026-02-13T00:05:00Z",
        author="trusted-user",
        head_ref_name="autocoder/issue-1-t",
        base_ref_name="main",
        is_cross_repository=False,
        merged_at=None,
        body="Fixes #1",
        comments=(),
        reviews=(),
        review_comments=(
            PullRequestReviewComment(
                id="rc1",
                author="trusted-user",
                body="Fix edge case here https://github.com/user-attachments/assets/abc",
                created_at="2026-02-13T00:04:00Z",
                updated_at="2026-02-13T00:04:00Z",
                url="https://example.test/pr/9#discussion_r1",
                path="src/mod.py",
                line=15,
            ),
            PullRequestReviewComment(
                id="rc2",
                author="other-user",
                body="Ignore this comment",
                created_at="2026-02-13T00:04:30Z",
                updated_at="2026-02-13T00:04:30Z",
                url="https://example.test/pr/9#discussion_r2",
                path="src/mod.py",
                line=16,
            ),
            PullRequestReviewComment(
                id="rc3",
                author="trusted-user",
                body="[autocoder]\n\nAutomated reply",
                created_at="2026-02-13T00:04:40Z",
                updated_at="2026-02-13T00:04:40Z",
                url="https://example.test/pr/9#discussion_r3",
                path="src/mod.py",
                line=17,
            ),
        ),
    )

    d1 = _trusted_pr_activity_digest(issue_author="trusted-user", pr=pr_no_rc, allowed_logins=("trusted-user", "other-user"))
    d2 = _trusted_pr_activity_digest(issue_author="trusted-user", pr=pr_with_rc, allowed_logins=("trusted-user", "other-user"))
    assert d1 != d2

    urls = _issue_author_attachment_urls(issue=issue, pr=pr_with_rc, allowed_logins=("trusted-user", "other-user"))
    assert urls == ("https://github.com/user-attachments/assets/abc",)

    rt = SimpleNamespace(
        cfg=SimpleNamespace(allowed_github_logins=("trusted-user", "other-user")),
        gh=SimpleNamespace(view_pr=lambda *, number, include_comments: pr_with_rc),
    )
    out_path = _prepare_trusted_thread_context(
        rt=rt,
        issue=issue,
        pr=pr_with_rc,
        worktree_dir=worktree,
        trusted_issue_body="initial",
    )
    payload = json.loads(out_path.read_text(encoding="utf-8"))
    assert len(payload["pr"]["review_comments"]) == 1
    assert payload["pr"]["review_comments"][0]["id"] == "rc1"
    assert payload["pr"]["review_comments"][0]["path"] == "src/mod.py"
    assert payload["pr"]["review_comments"][0]["line"] == 15


def test_github_auth_token_timeout_and_discover_default_branch_on_timeout(tmp_path: Path, monkeypatch) -> None:
    from autocoder._runner import CommandTimeout
    from autocoder.run import _discover_default_branch, _github_auth_token

    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    seen: list[tuple[list[str], float | None]] = []

    class _Runner:
        def run(self, args, *, timeout_s=None, **kwargs):
            seen.append((list(args), timeout_s))
            return CmdResult(args=list(args), returncode=0, stdout="tok123\n", stderr="")

    rt_tok = SimpleNamespace(runner=_Runner())
    assert _github_auth_token(rt=rt_tok) == "tok123"
    assert seen == [(["gh", "auth", "token"], 30.0)]

    rt_branch = SimpleNamespace(
        managed_dir=tmp_path,
        gh=SimpleNamespace(repo_default_branch=lambda: (_ for _ in ()).throw(CommandTimeout(argv=["gh"], timeout_s=60.0))),
        git=SimpleNamespace(origin_head_branch=lambda *, cwd: "main"),
        runner=_Runner(),
    )
    assert _discover_default_branch(rt=rt_branch) == "main"

    # Fallback when test stub omits origin_head_branch on rt.git.
    class _FallbackRunner:
        def run(self, args, *, timeout_s=None, **kwargs):
            return CmdResult(args=list(args), returncode=0, stdout="origin/develop\n", stderr="")

    rt_fallback = SimpleNamespace(
        managed_dir=tmp_path,
        gh=SimpleNamespace(repo_default_branch=lambda: (_ for _ in ()).throw(CommandTimeout(argv=["gh"], timeout_s=60.0))),
        git=SimpleNamespace(),
        runner=_FallbackRunner(),
    )
    assert _discover_default_branch(rt=rt_fallback) == "develop"


def test_sync_attachments_skips_auth_token_when_no_allowed_urls_and_posts_skip_notice_once(
    tmp_path: Path,
    monkeypatch,
) -> None:
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    issue = IssueDetail(
        number=5,
        title="t",
        url="https://example.test/issues/5",
        state="OPEN",
        updated_at="2026-02-13T00:00:00Z",
        author="trusted-user",
        body="",
        labels=("autocoder",),
        comments=(
            IssueComment(
                id="c1",
                author="trusted-user",
                body="see https://external.example/report.pdf",
                created_at="2026-02-13T00:00:00Z",
                updated_at="2026-02-13T00:00:00Z",
                url="https://example.test/issues/5#c1",
            ),
        ),
    )
    comments: list[tuple[int, str]] = []
    rt = SimpleNamespace(
        repo=SimpleNamespace(host="github.com", full_name="owner/repo"),
        cfg=SimpleNamespace(allowed_github_logins=("trusted-user",)),
        gh=SimpleNamespace(issue_comment=lambda *, number, body: comments.append((number, body))),
        runner=SimpleNamespace(),
    )

    def _forbid_auth_token(*, rt):
        raise AssertionError("_github_auth_token should not be called when zero candidate URLs are allowed")

    monkeypatch.setattr("autocoder.run._github_auth_token", _forbid_auth_token)

    _sync_issue_author_attachments(rt=rt, issue=issue, pr=None, worktree_dir=worktree)
    _sync_issue_author_attachments(rt=rt, issue=issue, pr=None, worktree_dir=worktree)

    assert len(comments) == 1
    assert comments[0][0] == 5
    assert comments[0][1].startswith("[autocoder]\n\n")
    assert "https://external.example/report.pdf" in comments[0][1]
    assert "not-attachment" in comments[0][1]
