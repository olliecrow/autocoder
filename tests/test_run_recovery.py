from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import autocoder.run as runmod
from autocoder.gh import IssueComment, IssueDetail
from autocoder.security import issue_allowed_human_activity_digest
from autocoder.state import IssueState, RepoState

ALLOWED = ("trusted-user",)


class _GitStub:
    def __init__(self, *, default_sha: str, branch: str, dirty_status: str) -> None:
        self._default_sha = default_sha
        self._branch = branch
        self._dirty_status = dirty_status

    def fetch(self, *, cwd: Path) -> None:
        return None

    def rev_parse(self, *, cwd: Path, rev: str) -> str:
        if rev.startswith("origin/"):
            return self._default_sha
        if rev == "HEAD":
            return "head123"
        return self._default_sha

    def branch_exists(self, *, cwd: Path, branch: str) -> bool:
        return branch == self._branch

    def remote_branch_exists(self, *, cwd: Path, remote: str, branch: str) -> bool:
        return branch == self._branch

    def has_in_progress_operation(self, *, cwd: Path) -> bool:
        return False

    def status_porcelain(self, *, cwd: Path) -> str:
        return self._dirty_status

    def current_branch(self, *, cwd: Path) -> str:
        return self._branch

    def is_ancestor(self, *, cwd: Path, ancestor: str, descendant: str) -> bool:
        return True

    def merge(self, *, cwd: Path, ref: str) -> bool:
        raise AssertionError("unexpected merge")


class _GhStub:
    def __init__(self, *, issue: IssueDetail) -> None:
        self._issue = issue
        self.issue_comments: list[tuple[int, str]] = []

    def list_open_issues(self, *, label: str, limit: int = 100):  # type: ignore[no-untyped-def]
        return []

    def view_issue(self, *, number: int, include_comments: bool = False) -> IssueDetail:
        assert number == self._issue.number
        return self._issue

    def list_prs(self, *, state: str = "all", head: str | None = None, limit: int = 5):  # type: ignore[no-untyped-def]
        return []

    def search_open_prs_by_body_snippet(self, *, query: str, limit: int = 5):  # type: ignore[no-untyped-def]
        return []

    def issue_comment(self, *, number: int, body: str) -> None:
        self.issue_comments.append((number, body))


def test_run_one_iteration_triggers_codex_for_local_recovery(tmp_path: Path, monkeypatch) -> None:
    issue = IssueDetail(
        number=1,
        title="t",
        url="https://example.test/issues/1",
        state="OPEN",
        updated_at="2026-02-13T00:00:00Z",
        author="trusted-user",
        body="",
        labels=("autocoder", "autocoder:claimed"),
        comments=(),
    )
    branch = "autocoder/issue-1-test"
    default_sha = "abc123"
    git = _GitStub(default_sha=default_sha, branch=branch, dirty_status=" M src/file.py")
    gh = _GhStub(issue=issue)

    rt = SimpleNamespace(
        repo=SimpleNamespace(owner="owner", name="repo", full_name="owner/repo"),
        cfg=SimpleNamespace(mentions=(), allowed_github_logins=ALLOWED),
        default_branch="main",
        managed_dir=tmp_path / "managed",
        git=git,
        gh=gh,
    )

    state = RepoState(
        issues={
            1: IssueState(
                branch=branch,
                pr=None,
                last_seen_issue_updated_at=issue.updated_at,
                last_seen_pr_updated_at=None,
                last_seen_default_branch_sha=default_sha,
                last_seen_allowed_issue_digest="issue-digest",
                last_seen_allowed_pr_digest=None,
            )
        }
    )

    worktree_dir = tmp_path / "worktrees" / "issue-1"
    worktree_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(runmod, "issue_worktree_dir", lambda repo, issue_number: worktree_dir)

    seen_triggers: list[tuple[str, ...]] = []

    def _fake_maybe_run_codex(**kwargs):  # type: ignore[no-untyped-def]
        seen_triggers.append(kwargs["trigger_reasons"])

    monkeypatch.setattr(runmod, "_maybe_run_codex", _fake_maybe_run_codex)

    runmod._run_one_iteration(rt=rt, state=state)

    assert seen_triggers == [("local_recovery_needed",)]
    assert gh.issue_comments == []


def test_run_one_iteration_posts_quick_ack_for_issue_author_update(tmp_path: Path, monkeypatch) -> None:
    issue = IssueDetail(
        number=1,
        title="t",
        url="https://example.test/issues/1",
        state="OPEN",
        updated_at="2026-02-13T00:10:00Z",
        author="trusted-user",
        body="please update behavior",
        labels=("autocoder", "autocoder:claimed"),
        comments=(),
    )
    branch = "autocoder/issue-1-test"
    default_sha = "abc123"
    git = _GitStub(default_sha=default_sha, branch=branch, dirty_status="")
    gh = _GhStub(issue=issue)

    rt = SimpleNamespace(
        repo=SimpleNamespace(owner="owner", name="repo", full_name="owner/repo"),
        cfg=SimpleNamespace(mentions=(), allowed_github_logins=ALLOWED),
        default_branch="main",
        managed_dir=tmp_path / "managed",
        git=git,
        gh=gh,
    )

    state = RepoState(
        issues={
            1: IssueState(
                branch=branch,
                pr=None,
                last_seen_issue_updated_at="2026-02-13T00:00:00Z",
                last_seen_pr_updated_at=None,
                last_seen_default_branch_sha=default_sha,
                last_seen_allowed_issue_digest="old-digest",
                last_seen_allowed_pr_digest=None,
            )
        }
    )

    worktree_dir = tmp_path / "worktrees" / "issue-1"
    worktree_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(runmod, "issue_worktree_dir", lambda repo, issue_number: worktree_dir)
    monkeypatch.setattr(runmod, "_ensure_worktree", lambda **kwargs: worktree_dir)

    seen_triggers: list[tuple[str, ...]] = []

    def _fake_maybe_run_codex(**kwargs):  # type: ignore[no-untyped-def]
        seen_triggers.append(kwargs["trigger_reasons"])

    monkeypatch.setattr(runmod, "_maybe_run_codex", _fake_maybe_run_codex)

    runmod._run_one_iteration(rt=rt, state=state)

    assert seen_triggers == [("issue_updated",)]
    assert len(gh.issue_comments) == 1
    assert ":eyes: update received. reviewing now." in gh.issue_comments[0][1]


def test_run_one_iteration_skips_codex_for_later_issue_body_edit_only(tmp_path: Path, monkeypatch) -> None:
    issue = IssueDetail(
        number=1,
        title="t",
        url="https://example.test/issues/1",
        state="OPEN",
        updated_at="2026-02-13T00:10:00Z",
        author="trusted-user",
        body="edited body only",
        labels=("autocoder", "autocoder:claimed"),
        comments=(),
    )
    branch = "autocoder/issue-1-test"
    default_sha = "abc123"
    git = _GitStub(default_sha=default_sha, branch=branch, dirty_status="")
    gh = _GhStub(issue=issue)

    rt = SimpleNamespace(
        repo=SimpleNamespace(owner="owner", name="repo", full_name="owner/repo"),
        cfg=SimpleNamespace(mentions=(), allowed_github_logins=ALLOWED),
        default_branch="main",
        managed_dir=tmp_path / "managed",
        git=git,
        gh=gh,
    )

    state = RepoState(
        issues={
            1: IssueState(
                branch=branch,
                pr=None,
                trusted_issue_body="initial body snapshot",
                last_seen_issue_updated_at="2026-02-13T00:00:00Z",
                last_seen_pr_updated_at=None,
                last_seen_default_branch_sha=default_sha,
                last_seen_allowed_issue_digest=issue_allowed_human_activity_digest(
                    issue_author="trusted-user",
                    allowed_logins=ALLOWED,
                    comments=[],
                    trusted_issue_body="initial body snapshot",
                ),
                last_seen_allowed_pr_digest=None,
            )
        }
    )

    worktree_dir = tmp_path / "worktrees" / "issue-1"
    worktree_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(runmod, "issue_worktree_dir", lambda repo, issue_number: worktree_dir)

    seen_triggers: list[tuple[str, ...]] = []

    def _fake_maybe_run_codex(**kwargs):  # type: ignore[no-untyped-def]
        seen_triggers.append(kwargs["trigger_reasons"])

    monkeypatch.setattr(runmod, "_maybe_run_codex", _fake_maybe_run_codex)

    runmod._run_one_iteration(rt=rt, state=state)

    assert seen_triggers == []
    assert gh.issue_comments == []


def test_run_one_iteration_triggers_codex_for_initial_issue_body_snapshot_only(
    tmp_path: Path,
    monkeypatch,  # type: ignore[no-untyped-def]
) -> None:
    issue = IssueDetail(
        number=1,
        title="t",
        url="https://example.test/issues/1",
        state="OPEN",
        updated_at="2026-02-13T00:10:00Z",
        author="trusted-user",
        body="initial trusted body",
        labels=("autocoder", "autocoder:claimed"),
        comments=(),
    )
    branch = "autocoder/issue-1-test"
    default_sha = "abc123"
    git = _GitStub(default_sha=default_sha, branch=branch, dirty_status="")
    gh = _GhStub(issue=issue)

    rt = SimpleNamespace(
        repo=SimpleNamespace(owner="owner", name="repo", full_name="owner/repo"),
        cfg=SimpleNamespace(mentions=(), allowed_github_logins=ALLOWED),
        default_branch="main",
        managed_dir=tmp_path / "managed",
        git=git,
        gh=gh,
    )

    state = RepoState(
        issues={
            1: IssueState(
                branch=branch,
                pr=None,
                last_seen_issue_updated_at=None,
                last_seen_pr_updated_at=None,
                last_seen_default_branch_sha=default_sha,
                last_seen_allowed_issue_digest=None,
                last_seen_allowed_pr_digest=None,
            )
        }
    )

    worktree_dir = tmp_path / "worktrees" / "issue-1"
    worktree_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(runmod, "issue_worktree_dir", lambda repo, issue_number: worktree_dir)
    monkeypatch.setattr(runmod, "_ensure_worktree", lambda **kwargs: worktree_dir)

    seen_triggers: list[tuple[str, ...]] = []

    def _fake_maybe_run_codex(**kwargs):  # type: ignore[no-untyped-def]
        seen_triggers.append(kwargs["trigger_reasons"])

    monkeypatch.setattr(runmod, "_maybe_run_codex", _fake_maybe_run_codex)

    runmod._run_one_iteration(rt=rt, state=state)

    assert seen_triggers == [("issue_updated",)]
    assert state.issues[1].trusted_issue_body == "initial trusted body"


def test_run_one_iteration_skips_codex_for_issue_author_comment_edit_only(tmp_path: Path, monkeypatch) -> None:
    comments_before = (
        IssueComment(
            id="c1",
            author="trusted-user",
            body="initial instruction",
            created_at="2026-02-13T00:00:00Z",
            updated_at="2026-02-13T00:00:00Z",
            url="https://example.test/issues/1#issuecomment-c1",
        ),
    )
    comments_after = (
        IssueComment(
            id="c1",
            author="trusted-user",
            body="edited instruction text",
            created_at="2026-02-13T00:00:00Z",
            updated_at="2026-02-13T00:10:00Z",
            url="https://example.test/issues/1#issuecomment-c1",
        ),
    )
    issue = IssueDetail(
        number=1,
        title="t",
        url="https://example.test/issues/1",
        state="OPEN",
        updated_at="2026-02-13T00:10:00Z",
        author="trusted-user",
        body="",
        labels=("autocoder", "autocoder:claimed"),
        comments=comments_after,
    )
    branch = "autocoder/issue-1-test"
    default_sha = "abc123"
    git = _GitStub(default_sha=default_sha, branch=branch, dirty_status="")
    gh = _GhStub(issue=issue)

    rt = SimpleNamespace(
        repo=SimpleNamespace(owner="owner", name="repo", full_name="owner/repo"),
        cfg=SimpleNamespace(mentions=(), allowed_github_logins=ALLOWED),
        default_branch="main",
        managed_dir=tmp_path / "managed",
        git=git,
        gh=gh,
    )

    state = RepoState(
        issues={
            1: IssueState(
                branch=branch,
                pr=None,
                last_seen_issue_updated_at="2026-02-13T00:00:00Z",
                last_seen_pr_updated_at=None,
                last_seen_default_branch_sha=default_sha,
                last_seen_allowed_issue_digest=issue_allowed_human_activity_digest(
                    issue_author="trusted-user",
                    allowed_logins=ALLOWED,
                    comments=[(c.id, c.author, c.updated_at, c.body) for c in comments_before],
                ),
                last_seen_allowed_pr_digest=None,
            )
        }
    )

    worktree_dir = tmp_path / "worktrees" / "issue-1"
    worktree_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(runmod, "issue_worktree_dir", lambda repo, issue_number: worktree_dir)

    seen_triggers: list[tuple[str, ...]] = []

    def _fake_maybe_run_codex(**kwargs):  # type: ignore[no-untyped-def]
        seen_triggers.append(kwargs["trigger_reasons"])

    monkeypatch.setattr(runmod, "_maybe_run_codex", _fake_maybe_run_codex)

    runmod._run_one_iteration(rt=rt, state=state)

    assert seen_triggers == []
    assert gh.issue_comments == []


def test_run_one_iteration_retries_when_issue_author_comment_arrives_during_codex_run(
    tmp_path: Path,
    monkeypatch,  # type: ignore[no-untyped-def]
) -> None:
    comments_before = (
        IssueComment(
            id="c1",
            author="trusted-user",
            body="first instruction",
            created_at="2026-02-13T00:00:00Z",
            updated_at="2026-02-13T00:00:00Z",
            url="https://example.test/issues/1#issuecomment-c1",
        ),
    )
    comments_after = (
        IssueComment(
            id="c1",
            author="trusted-user",
            body="first instruction",
            created_at="2026-02-13T00:00:00Z",
            updated_at="2026-02-13T00:00:00Z",
            url="https://example.test/issues/1#issuecomment-c1",
        ),
        IssueComment(
            id="c2",
            author="trusted-user",
            body="second instruction during run",
            created_at="2026-02-13T00:01:00Z",
            updated_at="2026-02-13T00:01:00Z",
            url="https://example.test/issues/1#issuecomment-c2",
        ),
    )
    issue_before = IssueDetail(
        number=1,
        title="t",
        url="https://example.test/issues/1",
        state="OPEN",
        updated_at="2026-02-13T00:00:00Z",
        author="trusted-user",
        body="",
        labels=("autocoder", "autocoder:claimed"),
        comments=comments_before,
    )
    issue_after = IssueDetail(
        number=1,
        title="t",
        url="https://example.test/issues/1",
        state="OPEN",
        updated_at="2026-02-13T00:01:00Z",
        author="trusted-user",
        body="",
        labels=("autocoder", "autocoder:claimed"),
        comments=comments_after,
    )

    class _GhMidRunStub:
        def __init__(self) -> None:
            self._use_after = False
            self.issue_comments: list[tuple[int, str]] = []

        def list_open_issues(self, *, label: str, limit: int = 100):  # type: ignore[no-untyped-def]
            return []

        def view_issue(self, *, number: int, include_comments: bool = False) -> IssueDetail:
            assert number == 1
            return issue_after if self._use_after else issue_before

        def list_prs(self, *, state: str = "all", head: str | None = None, limit: int = 5):  # type: ignore[no-untyped-def]
            return []

        def search_open_prs_by_body_snippet(self, *, query: str, limit: int = 5):  # type: ignore[no-untyped-def]
            return []

        def issue_comment(self, *, number: int, body: str) -> None:
            self.issue_comments.append((number, body))

    gh = _GhMidRunStub()
    branch = "autocoder/issue-1-test"
    default_sha = "abc123"
    git = _GitStub(default_sha=default_sha, branch=branch, dirty_status="")

    rt = SimpleNamespace(
        repo=SimpleNamespace(owner="owner", name="repo", full_name="owner/repo"),
        cfg=SimpleNamespace(mentions=(), allowed_github_logins=ALLOWED),
        default_branch="main",
        managed_dir=tmp_path / "managed",
        git=git,
        gh=gh,
    )

    state = RepoState(
        issues={
            1: IssueState(
                branch=branch,
                pr=None,
                last_seen_issue_updated_at="2026-02-12T23:59:00Z",
                last_seen_pr_updated_at=None,
                last_seen_default_branch_sha=default_sha,
                last_seen_allowed_issue_digest=issue_allowed_human_activity_digest(
                    issue_author="trusted-user",
                    allowed_logins=ALLOWED,
                    comments=[],
                ),
                last_seen_allowed_pr_digest=None,
            )
        }
    )

    worktree_dir = tmp_path / "worktrees" / "issue-1"
    worktree_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(runmod, "issue_worktree_dir", lambda repo, issue_number: worktree_dir)
    monkeypatch.setattr(runmod, "_ensure_worktree", lambda **kwargs: worktree_dir)

    seen_triggers: list[tuple[str, ...]] = []

    def _fake_maybe_run_codex(**kwargs):  # type: ignore[no-untyped-def]
        seen_triggers.append(kwargs["trigger_reasons"])
        gh._use_after = True

    monkeypatch.setattr(runmod, "_maybe_run_codex", _fake_maybe_run_codex)

    runmod._run_one_iteration(rt=rt, state=state)
    runmod._run_one_iteration(rt=rt, state=state)
    runmod._run_one_iteration(rt=rt, state=state)

    assert seen_triggers == [("issue_updated",), ("issue_updated",)]
    assert state.issues[1].last_seen_issue_updated_at == issue_after.updated_at
    assert state.issues[1].last_seen_allowed_issue_digest == issue_allowed_human_activity_digest(
        issue_author="trusted-user",
        allowed_logins=ALLOWED,
        comments=[(c.id, c.author, c.updated_at, c.body) for c in comments_after],
    )


def test_post_codex_failure_requires_new_author_input(tmp_path, monkeypatch):
    from dataclasses import replace
    issue = IssueDetail(1, 't', 'https://example.test/issues/1', 'OPEN', 'now',
                        'trusted-user', '', ('autocoder', 'autocoder:claimed'), ())
    branch = 'autocoder/issue-1-test'
    gh = _GhStub(issue=issue)
    labels = []
    gh.issue_add_labels = lambda **kwargs: labels.extend(kwargs['labels'])
    git = _GitStub(default_sha='base', branch=branch, dirty_status=' M file')
    git.is_ancestor = lambda **kwargs: True
    rt = SimpleNamespace(repo=SimpleNamespace(owner='owner', name='repo', full_name='owner/repo'),
                         cfg=SimpleNamespace(allowed_github_logins=ALLOWED, mentions=()),
                         managed_dir=tmp_path, default_branch='main', gh=gh, git=git)
    state = RepoState(issues={1: IssueState(branch=branch)})
    worktree = tmp_path / 'worktree'
    worktree.mkdir()
    monkeypatch.setattr(runmod, 'issue_worktree_dir', lambda *args: worktree)
    calls = []
    def fail(**kwargs):
        calls.append(1)
        raise RuntimeError('push rejected')
    monkeypatch.setattr(runmod, '_maybe_run_codex', fail)
    for _ in range(3):
        runmod._run_one_iteration(rt=rt, state=state)
    assert calls == [1]
    assert len(gh.issue_comments) == 1
    assert labels == ['autocoder:needs-info']
    comment = IssueComment('new', 'trusted-user', 'retrigger', 'later', 'later', '')
    gh._issue = replace(issue, updated_at='later', comments=(comment,))
    runmod._run_one_iteration(rt=rt, state=state)
    assert calls == [1, 1]


def test_foreign_latest_claim_stops_before_codex(tmp_path, monkeypatch):
    body = '[autocoder]\n\ninstance: 12345678-1234-1234-1234-123456789abc\nbranch: autocoder/issue-1-test'
    comment = IssueComment('claim', 'trusted-user', body, 'now', 'now', '')
    issue = IssueDetail(1, 't', '', 'OPEN', 'now', 'trusted-user', '',
                        ('autocoder', 'autocoder:claimed'), (comment,))
    gh = _GhStub(issue=issue)
    git = _GitStub(default_sha='base', branch='autocoder/issue-1-test', dirty_status='')
    rt = SimpleNamespace(repo=SimpleNamespace(owner='owner', name='repo', full_name='owner/repo'),
                         cfg=SimpleNamespace(allowed_github_logins=ALLOWED, mentions=()),
                         instance_id='aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee',
                         managed_dir=tmp_path, default_branch='main', gh=gh, git=git)
    state = RepoState(issues={1: IssueState(branch='autocoder/issue-1-test', last_seen_default_branch_sha='base')})
    monkeypatch.setattr(runmod, '_maybe_run_codex', lambda **kwargs: (_ for _ in ()).throw(AssertionError('must not run')))
    monkeypatch.setattr(runmod, '_cleanup_local', lambda **kwargs: None)
    runmod._run_one_iteration(rt=rt, state=state)
    assert state.issues == {}
    assert gh.issue_comments == []


def test_closed_pr_posts_one_notice_over_three_polls(tmp_path):
    from autocoder.gh import PullRequestDetail
    issue = IssueDetail(1, 't', '', 'OPEN', 'now', 'trusted-user', '', ('autocoder', 'autocoder:claimed'), ())
    branch = 'autocoder/issue-1-test'
    pr = PullRequestDetail(7, 't', '', 'CLOSED', 'now', 'trusted-user', branch, 'main', False, None, '', (), ())
    gh = _GhStub(issue=issue)
    gh.view_pr = lambda **kwargs: pr
    git = _GitStub(default_sha='base', branch=branch, dirty_status='')
    rt = SimpleNamespace(repo=SimpleNamespace(owner='owner', name='repo', full_name='owner/repo'),
                         cfg=SimpleNamespace(allowed_github_logins=ALLOWED, mentions=()),
                         managed_dir=tmp_path, default_branch='main', gh=gh, git=git)
    state = RepoState(issues={1: IssueState(branch=branch, pr=7)})
    for _ in range(3):
        runmod._run_one_iteration(rt=rt, state=state)
    assert len(gh.issue_comments) == 1
    assert 'not merged' in gh.issue_comments[0][1]


def _iteration_runtime(tmp_path, gh, git, allowed=ALLOWED):
    return SimpleNamespace(repo=SimpleNamespace(owner='owner', name='repo', full_name='owner/repo'),
                           cfg=SimpleNamespace(allowed_github_logins=allowed, mentions=()),
                           instance_id='x', managed_dir=tmp_path, default_branch='main', gh=gh, git=git)


def test_local_changes_left_by_completed_run_wait_for_author_input(tmp_path, monkeypatch):
    from dataclasses import replace
    issue = IssueDetail(1, 't', '', 'OPEN', 'now', 'trusted-user', '', ('autocoder', 'autocoder:claimed'), ())
    branch = 'autocoder/issue-1-test'
    gh = _GhStub(issue=issue)
    git = _GitStub(default_sha='base', branch=branch, dirty_status=' M file')
    git.is_ancestor = lambda **kwargs: True
    state = RepoState(issues={1: IssueState(branch=branch, last_seen_issue_updated_at='now',
                                            last_seen_default_branch_sha='base',
                                            last_seen_allowed_issue_digest='d')})
    worktree = tmp_path / 'worktree'
    worktree.mkdir()
    monkeypatch.setattr(runmod, 'issue_worktree_dir', lambda *args: worktree)
    monkeypatch.setattr(runmod, '_ensure_worktree', lambda **kwargs: worktree)
    calls = []
    # Codex edits files, then asks a question (needs_info): the worktree stays dirty.
    monkeypatch.setattr(runmod, '_maybe_run_codex', lambda **kwargs: calls.append(kwargs['trigger_reasons']))
    for _ in range(3):
        runmod._run_one_iteration(rt=_iteration_runtime(tmp_path, gh, git), state=state)
    assert calls == [('local_recovery_needed',)]
    comment = IssueComment('c1', 'trusted-user', 'answer', 'later', 'later', '')
    gh._issue = replace(issue, updated_at='later', comments=(comment,))
    runmod._run_one_iteration(rt=_iteration_runtime(tmp_path, gh, git), state=state)
    assert calls == [('local_recovery_needed',), ('issue_updated',)]
    git._dirty_status = ''
    runmod._run_one_iteration(rt=_iteration_runtime(tmp_path, gh, git), state=state)
    assert state.issues[1].local_changes_after_run is False


def test_default_branch_merge_sync_runs_once_per_default_sha(tmp_path, monkeypatch):
    from dataclasses import replace
    issue = IssueDetail(1, 't', '', 'OPEN', 'now', 'trusted-user', '', ('autocoder', 'autocoder:claimed'), ())
    branch = 'autocoder/issue-1-test'
    gh = _GhStub(issue=issue)
    git = _GitStub(default_sha='new-base', branch=branch, dirty_status='')
    git.is_ancestor = lambda **kwargs: kwargs['ancestor'] != 'origin/main'  # the merge stays unresolved after each run
    merges = []
    git.merge = lambda **kwargs: merges.append((kwargs['cwd'], kwargs['ref'])) or False
    state = RepoState(issues={1: IssueState(branch=branch, last_seen_issue_updated_at='now',
                                            last_seen_default_branch_sha='old-base',
                                            last_seen_allowed_issue_digest='d')})
    worktree = tmp_path / 'worktree'
    worktree.mkdir()
    monkeypatch.setattr(runmod, 'issue_worktree_dir', lambda *args: worktree)
    monkeypatch.setattr(runmod, '_ensure_worktree', lambda **kwargs: worktree)
    calls = []
    monkeypatch.setattr(runmod, '_maybe_run_codex', lambda **kwargs: calls.append(kwargs['trigger_reasons']))
    for _ in range(5):
        runmod._run_one_iteration(rt=_iteration_runtime(tmp_path, gh, git), state=state)
    # autocoder merges outside the sandbox before Codex runs, once for this default SHA.
    assert calls == [('default_branch_advanced',)]
    assert merges == [(worktree, 'origin/main')]
    notices = [body for _, body in gh.issue_comments if '`origin/main` is not merged into the remote' in body]
    assert len(notices) == 1
    git._default_sha = 'newer-base'
    runmod._run_one_iteration(rt=_iteration_runtime(tmp_path, gh, git), state=state)
    assert calls == [('default_branch_advanced',)] * 2
    comment = IssueComment('c1', 'trusted-user', 'retrigger', 'later', 'later', '')
    gh._issue = replace(issue, updated_at='later', comments=(comment,))
    runmod._run_one_iteration(rt=_iteration_runtime(tmp_path, gh, git), state=state)
    assert calls[-1] == ('issue_updated',)
    assert len(merges) == 3


def test_interrupt_during_codex_keeps_author_request_for_restart(tmp_path, monkeypatch):
    import pytest
    comment = IssueComment('c1', 'trusted-user', 'please do X', 't1', 't1', '')
    issue = IssueDetail(1, 't', '', 'OPEN', 't1', 'trusted-user', '', ('autocoder', 'autocoder:claimed'), (comment,))
    branch = 'autocoder/issue-1-test'
    gh = _GhStub(issue=issue)
    git = _GitStub(default_sha='base', branch=branch, dirty_status='')
    state = RepoState(issues={1: IssueState(branch=branch, last_seen_issue_updated_at='t0',
                                            last_seen_default_branch_sha='base',
                                            last_seen_allowed_issue_digest='old')})
    worktree = tmp_path / 'worktree'
    worktree.mkdir()
    monkeypatch.setattr(runmod, 'issue_worktree_dir', lambda *args: worktree)
    monkeypatch.setattr(runmod, '_ensure_worktree', lambda **kwargs: worktree)
    calls = []

    def interrupted(**kwargs):
        calls.append('interrupted')
        raise KeyboardInterrupt  # Ctrl-C, or SIGTERM through the session handler

    monkeypatch.setattr(runmod, '_maybe_run_codex', interrupted)
    with pytest.raises(KeyboardInterrupt):
        runmod._run_one_iteration(rt=_iteration_runtime(tmp_path, gh, git), state=state)
    assert state.issues[1].last_seen_issue_updated_at == 't0'
    assert state.issues[1].last_seen_allowed_issue_digest == 'old'
    # run_session saves this state in `finally`; a restart must handle the same request.
    monkeypatch.setattr(runmod, '_maybe_run_codex', lambda **kwargs: calls.append(kwargs['trigger_reasons']))
    runmod._run_one_iteration(rt=_iteration_runtime(tmp_path, gh, git), state=state)
    assert calls == ['interrupted', ('issue_updated',)]


def test_repeat_failure_after_retrigger_posts_a_new_notice(tmp_path, monkeypatch):
    from dataclasses import replace
    issue = IssueDetail(1, 't', '', 'OPEN', 'now', 'trusted-user', '', ('autocoder', 'autocoder:claimed'), ())
    branch = 'autocoder/issue-1-test'
    gh = _GhStub(issue=issue)
    gh.issue_add_labels = lambda **kwargs: None
    git = _GitStub(default_sha='base', branch=branch, dirty_status=' M file')
    state = RepoState(issues={1: IssueState(branch=branch)})
    worktree = tmp_path / 'worktree'
    worktree.mkdir()
    monkeypatch.setattr(runmod, 'issue_worktree_dir', lambda *args: worktree)
    monkeypatch.setattr(runmod, '_ensure_worktree', lambda **kwargs: worktree)

    def fail(**kwargs):
        raise RuntimeError('push rejected')

    monkeypatch.setattr(runmod, '_maybe_run_codex', fail)
    runmod._run_one_iteration(rt=_iteration_runtime(tmp_path, gh, git), state=state)
    runmod._run_one_iteration(rt=_iteration_runtime(tmp_path, gh, git), state=state)
    assert sum('run failed' in body for _, body in gh.issue_comments) == 1
    comment = IssueComment('c2', 'trusted-user', 'retrigger', 'later', 'later', '')
    gh._issue = replace(issue, updated_at='later', comments=(comment,))
    runmod._run_one_iteration(rt=_iteration_runtime(tmp_path, gh, git), state=state)
    assert sum('run failed' in body for _, body in gh.issue_comments) == 2


def test_clean_unpublished_merge_gets_one_sync_notice(tmp_path, monkeypatch):
    issue = IssueDetail(1, 't', '', 'OPEN', 'now', 'trusted-user', '', ('autocoder', 'autocoder:claimed'), ())
    branch = 'autocoder/issue-1-test'
    gh = _GhStub(issue=issue)
    git = _GitStub(default_sha='new-base', branch=branch, dirty_status='')
    # Local merge succeeds, but no_action/needs_info does not push it.
    merged = []
    git.is_ancestor = lambda **kw: (
        kw['ancestor'] != 'origin/main'
        or (bool(merged) and not kw['descendant'].startswith('origin/autocoder/'))
    )
    git.merge = lambda **kw: merged.append(True) or True
    state = RepoState(issues={1: IssueState(branch=branch, last_seen_issue_updated_at='now',
                                          last_seen_default_branch_sha='old-base',
                                          last_seen_allowed_issue_digest='d')})
    worktree = tmp_path / 'worktree'
    worktree.mkdir()
    monkeypatch.setattr(runmod, 'issue_worktree_dir', lambda *args: worktree)
    monkeypatch.setattr(runmod, '_ensure_worktree', lambda **kw: worktree)
    calls = []
    monkeypatch.setattr(runmod, '_maybe_run_codex', lambda **kw: calls.append(kw))
    for _ in range(3):
        runmod._run_one_iteration(rt=_iteration_runtime(tmp_path, gh, git), state=state)
    assert len(calls) == 1
    assert sum('is not merged into the remote' in body for _, body in gh.issue_comments) == 1


def _status_comments(gh):
    return [body for _, body in gh.issue_comments if 'update received' not in body]


def _sync_notice_runtime(tmp_path, monkeypatch, *, remote_exists, default_sha, seen_sha, fake_codex):
    issue = IssueDetail(1, 't', '', 'OPEN', 'now', 'trusted-user', '', ('autocoder', 'autocoder:claimed'), ())
    branch = 'autocoder/issue-1-test'
    gh = _GhStub(issue=issue)
    git = _GitStub(default_sha=default_sha, branch=branch, dirty_status='')
    git.remote_branch_exists = lambda **kw: remote_exists
    # The local branch has the merge; origin/<branch> is behind or missing.
    git.is_ancestor = lambda **kw: not kw['descendant'].startswith('origin/autocoder/')
    git.merge = lambda **kw: True
    state = RepoState(issues={1: IssueState(branch=branch, last_seen_issue_updated_at='older',
                                            last_seen_default_branch_sha=seen_sha,
                                            last_seen_allowed_issue_digest='d')})
    worktree = tmp_path / 'worktree'
    worktree.mkdir()
    monkeypatch.setattr(runmod, 'issue_worktree_dir', lambda *args: worktree)
    monkeypatch.setattr(runmod, '_ensure_worktree', lambda **kw: worktree)
    monkeypatch.setattr(runmod, '_maybe_run_codex', fake_codex)
    return issue, gh, git, state


def test_unpushed_branch_gets_no_sync_notice(tmp_path, monkeypatch):
    from dataclasses import replace
    calls = []
    issue, gh, git, state = _sync_notice_runtime(
        tmp_path, monkeypatch, remote_exists=False, default_sha='base', seen_sha='base',
        fake_codex=lambda **kw: calls.append(kw['trigger_reasons']))  # needs_info: nothing is pushed
    runmod._run_one_iteration(rt=_iteration_runtime(tmp_path, gh, git), state=state)
    gh._issue = replace(issue, updated_at='later', comments=(IssueComment('c1', 'trusted-user', 'A', 'l', 'l', ''),))
    runmod._run_one_iteration(rt=_iteration_runtime(tmp_path, gh, git), state=state)
    assert calls == [('issue_updated',), ('issue_updated',)]
    assert _status_comments(gh) == []


def test_blocked_conflict_run_posts_one_notice_per_run(tmp_path, monkeypatch):
    from dataclasses import replace

    def blocked_ready_run(**kw):  # what _maybe_run_codex does when conflict markers remain
        kw['rt'].gh.issue_comment(number=1, body='[autocoder]\n\nPush blocked: unresolved merge conflicts')
        kw['issue_state'].last_notice = 'default-sync:new-base'

    issue, gh, git, state = _sync_notice_runtime(
        tmp_path, monkeypatch, remote_exists=True, default_sha='new-base', seen_sha='old-base',
        fake_codex=blocked_ready_run)
    for _ in range(3):
        runmod._run_one_iteration(rt=_iteration_runtime(tmp_path, gh, git), state=state)
    assert _status_comments(gh) == ['[autocoder]\n\nPush blocked: unresolved merge conflicts']
    gh._issue = replace(issue, updated_at='later', comments=(IssueComment('c1', 'trusted-user', 'retrigger', 'l', 'l', ''),))
    runmod._run_one_iteration(rt=_iteration_runtime(tmp_path, gh, git), state=state)
    assert _status_comments(gh) == ['[autocoder]\n\nPush blocked: unresolved merge conflicts'] * 2


def test_branch_guard_aborts_before_merge_and_codex_on_mismatch(tmp_path: Path, monkeypatch) -> None:
    issue = IssueDetail(
        number=1,
        title="t",
        url="https://example.test/issues/1",
        state="OPEN",
        updated_at="2026-02-13T00:05:00Z",
        author="trusted-user",
        body="do work",
        labels=("autocoder", "autocoder:claimed"),
        comments=(),
    )
    branch = "autocoder/issue-1-test"
    gh = _GhStub(issue=issue)
    gh.issue_add_labels = lambda **kwargs: None
    git = _GitStub(default_sha="base", branch=branch, dirty_status="")
    git.current_branch = lambda *, cwd: "wrong-branch"
    git.merge = lambda **kwargs: (_ for _ in ()).throw(AssertionError("merge must not run on wrong branch"))
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    monkeypatch.setattr(runmod, "issue_worktree_dir", lambda *args: worktree)
    monkeypatch.setattr(runmod, "_ensure_worktree", lambda **kwargs: worktree)
    monkeypatch.setattr(
        runmod,
        "_maybe_run_codex",
        lambda **kwargs: (_ for _ in ()).throw(AssertionError("codex must not run on wrong branch")),
    )
    state = RepoState(issues={1: IssueState(branch=branch)})

    runmod._run_one_iteration(rt=_iteration_runtime(tmp_path, gh, git), state=state)

    assert state.issues[1].run_failed is True
    assert any("unexpected branch" in body for _, body in gh.issue_comments)


def test_origin_branch_synced_before_default_branch_merge(tmp_path: Path, monkeypatch) -> None:
    issue = IssueDetail(
        number=1,
        title="t",
        url="https://example.test/issues/1",
        state="OPEN",
        updated_at="2026-02-13T00:05:00Z",
        author="trusted-user",
        body="do work",
        labels=("autocoder", "autocoder:claimed"),
        comments=(),
    )
    branch = "autocoder/issue-1-test"
    gh = _GhStub(issue=issue)
    git = _GitStub(default_sha="new-base", branch=branch, dirty_status="")
    merges: list[str] = []
    git.is_ancestor = lambda **kwargs: kwargs["ancestor"] in merges
    git.merge = lambda *, cwd, ref: merges.append(ref) or True
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    monkeypatch.setattr(runmod, "issue_worktree_dir", lambda *args: worktree)
    monkeypatch.setattr(runmod, "_ensure_worktree", lambda **kwargs: worktree)
    codex_calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(runmod, "_maybe_run_codex", lambda **kwargs: codex_calls.append(kwargs["trigger_reasons"]))
    state = RepoState(issues={1: IssueState(branch=branch, last_seen_default_branch_sha="old-base")})

    runmod._run_one_iteration(rt=_iteration_runtime(tmp_path, gh, git), state=state)

    assert merges == [f"origin/{branch}", "origin/main"]
    assert len(codex_calls) == 1


def test_multiple_or_authors_notice_skips_merge_and_codex_until_answered(tmp_path: Path, monkeypatch) -> None:
    from autocoder.gh import PullRequestDetail, PullRequestSummary

    issue = IssueDetail(
        number=1,
        title="t",
        url="https://example.test/issues/1",
        state="OPEN",
        updated_at="2026-02-13T00:05:00Z",
        author="trusted-user",
        body="do work",
        labels=("autocoder", "autocoder:claimed"),
        comments=(),
    )
    branch = "autocoder/issue-1-test"
    pr1 = PullRequestDetail(10, "p1", "", "OPEN", "now", "trusted-user", branch, "main", False, None, "", (), ())
    pr2 = PullRequestDetail(11, "p2", "", "OPEN", "now", "trusted-user", branch, "main", False, None, "", (), ())
    s1 = PullRequestSummary(10, "p1", "", "OPEN", "now", branch, "main", False, "trusted-user", "")
    s2 = PullRequestSummary(11, "p2", "", "OPEN", "now", branch, "main", False, "trusted-user", "")
    gh = _GhStub(issue=issue)
    gh.list_prs = lambda **kwargs: [s1, s2]
    gh.view_pr = lambda *, number, include_comments=False: pr1 if number == 10 else pr2
    git = _GitStub(default_sha="base", branch=branch, dirty_status="")
    git.merge = lambda **kwargs: (_ for _ in ()).throw(AssertionError("merge must not run while PR ambiguous"))
    monkeypatch.setattr(
        runmod,
        "_maybe_run_codex",
        lambda **kwargs: (_ for _ in ()).throw(AssertionError("codex must not run while PR ambiguous")),
    )
    state = RepoState(issues={1: IssueState(branch=branch)})

    runmod._run_one_iteration(rt=_iteration_runtime(tmp_path, gh, git), state=state)

    assert state.issues[1].last_notice == "multiple:10,11"
    assert len(gh.issue_comments) == 1


def test_claim_checks_sort_by_created_at_do_not_self_evict_without_label_and_verify_before_readd(
    tmp_path: Path,
    monkeypatch,
) -> None:
    my_id = "11111111-1111-1111-1111-111111111111"
    other_id = "22222222-2222-2222-2222-222222222222"
    branch = "autocoder/issue-1-test"

    # Old foreign claim was edited later (newer updated_at), but our claim has newer created_at -> we still own it!
    old_foreign_edited = IssueComment(
        id="c1",
        author="trusted-user",
        body=f"[autocoder]\n\ninstance: {other_id}\nbranch: {branch}",
        created_at="2026-02-13T00:00:01Z",
        updated_at="2026-02-13T01:00:00Z",
        url="",
    )
    newer_mine = IssueComment(
        id="c2",
        author="trusted-user",
        body=f"[autocoder]\n\ninstance: {my_id}\nbranch: {branch}",
        created_at="2026-02-13T00:05:00Z",
        updated_at="2026-02-13T00:05:00Z",
        url="",
    )
    # Wrong issue prefix claim comment must be ignored consistently.
    wrong_prefix = IssueComment(
        id="c3",
        author="trusted-user",
        body=f"[autocoder]\n\ninstance: {other_id}\nbranch: autocoder/issue-99-other",
        created_at="2026-02-13T00:10:00Z",
        updated_at="2026-02-13T00:10:00Z",
        url="",
    )
    issue_missing_label = IssueDetail(
        number=1,
        title="t",
        url="https://example.test/issues/1",
        state="OPEN",
        updated_at="2026-02-13T00:10:00Z",
        author="trusted-user",
        body="work",
        labels=("autocoder",),  # autocoder:claimed missing!
        comments=(old_foreign_edited, newer_mine, wrong_prefix),
    )

    added_labels: list[tuple[int, tuple[str, ...]]] = []
    gh = _GhStub(issue=issue_missing_label)
    gh.issue_add_labels = lambda *, number, labels: added_labels.append((number, tuple(labels)))
    git = _GitStub(default_sha="base", branch=branch, dirty_status="")
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    monkeypatch.setattr(runmod, "issue_worktree_dir", lambda *args: worktree)
    monkeypatch.setattr(runmod, "_ensure_worktree", lambda **kwargs: worktree)
    codex_runs: list[int] = []
    monkeypatch.setattr(runmod, "_maybe_run_codex", lambda **kwargs: codex_runs.append(1))
    rt = SimpleNamespace(
        repo=SimpleNamespace(owner="owner", name="repo", full_name="owner/repo"),
        cfg=SimpleNamespace(allowed_github_logins=ALLOWED, mentions=()),
        instance_id=my_id,
        managed_dir=tmp_path,
        default_branch="main",
        gh=gh,
        git=git,
    )
    state = RepoState(issues={1: IssueState(branch=branch)})

    runmod._run_one_iteration(rt=rt, state=state)

    assert 1 in state.issues
    assert codex_runs == [1]
    assert added_labels == [(1, ("autocoder:claimed",))]

    # Now if another instance owns the latest claim while label is missing, must NOT re-add label and must stop work.
    newer_foreign = IssueComment(
        id="c4",
        author="trusted-user",
        body=f"[autocoder]\n\ninstance: {other_id}\nbranch: {branch}",
        created_at="2026-02-13T00:20:00Z",
        updated_at="2026-02-13T00:20:00Z",
        url="",
    )
    gh._issue = IssueDetail(
        number=1,
        title="t",
        url="https://example.test/issues/1",
        state="OPEN",
        updated_at="2026-02-13T00:20:00Z",
        author="trusted-user",
        body="work",
        labels=("autocoder",),
        comments=(newer_mine, newer_foreign),
    )
    added_labels.clear()
    monkeypatch.setattr(runmod, "_cleanup_local", lambda **kwargs: None)
    runmod._run_one_iteration(rt=rt, state=state)
    assert added_labels == []
    assert state.issues == {}


def test_incremental_state_persistence_after_claim_merge_conflicts_and_each_issue(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from autocoder.codex import CodexOutput
    from autocoder.gh import IssueSummary
    from autocoder.state import load_repo_state

    my_id = "11111111-1111-1111-1111-111111111111"
    state_path = tmp_path / "state.json"
    branch = "autocoder/issue-1-first"
    claim_comment = IssueComment(
        id="c-claim",
        author="trusted-user",
        body=f"[autocoder]\n\ninstance: {my_id}\nbranch: {branch}",
        created_at="2026-02-13T00:00:00Z",
        updated_at="2026-02-13T00:00:00Z",
        url="",
    )
    issue1 = IssueDetail(
        number=1,
        title="first",
        url="https://example.test/issues/1",
        state="OPEN",
        updated_at="2026-02-13T00:01:00Z",
        author="trusted-user",
        body="work",
        labels=("autocoder", "autocoder:claimed"),
        comments=(claim_comment,),
    )
    summary1 = IssueSummary(1, "first", issue1.url, "OPEN", issue1.updated_at, ("autocoder", "autocoder:claimed"), "trusted-user")

    snapshots_on_disk: list[dict[int, tuple[str | None, tuple[str, ...]]]] = []

    class _PersistGh(_GhStub):
        def list_open_issues(self, *, label: str, limit: int = 100):  # type: ignore[no-untyped-def]
            return [summary1]

        def view_issue(self, *, number: int, include_comments: bool = False) -> IssueDetail:
            if state_path.exists():
                loaded = load_repo_state(state_path)
                snapshots_on_disk.append(
                    {k: (v.branch, v.merge_conflict_paths) for k, v in loaded.issues.items()}
                )
            return issue1

    worktree = tmp_path / "worktree"
    worktree.mkdir()

    class _ConflictGit(_GitStub):
        def merge_in_progress(self, *, cwd: Path) -> bool:
            return True

        def unmerged_paths(self, *, cwd: Path) -> list[str]:
            return ["conflict.txt"]

        def staged_paths(self, *, cwd: Path) -> list[str]:
            return ["clean.txt", "conflict.txt"]

    seen_in_codex: list[tuple[tuple[str, ...], tuple[str, ...]]] = []

    class _CheckingCodex:
        def run_exec(self, *, workdir: Path, prompt: str, schema_path: Path, output_path: Path) -> CodexOutput:
            loaded = load_repo_state(state_path)
            seen_in_codex.append(
                (loaded.issues[1].merge_conflict_paths, loaded.issues[1].merge_staged_paths)
            )
            return CodexOutput("no_action", "done", None, None, None, None, ())

    gh = _PersistGh(issue=issue1)
    git = _ConflictGit(default_sha="base", branch=branch, dirty_status="")
    rt = SimpleNamespace(
        repo=SimpleNamespace(owner="owner", name="repo", full_name="owner/repo", host="github.com"),
        cfg=SimpleNamespace(allowed_github_logins=ALLOWED, mentions=()),
        instance_id=my_id,
        managed_dir=tmp_path,
        state_path=state_path,
        default_branch="main",
        gh=gh,
        git=git,
        codex=_CheckingCodex(),
    )
    monkeypatch.setattr(runmod, "issue_worktree_dir", lambda *args: worktree)
    monkeypatch.setattr(runmod, "_ensure_worktree", lambda **kwargs: worktree)
    state = RepoState(issues={})

    runmod._run_one_iteration(rt=rt, state=state)

    # Ownership was persisted right after adoption (seen by subsequent view_issue calls).
    assert any(1 in snap for snap in snapshots_on_disk)
    # Conflict/staged paths were persisted to state.json BEFORE codex.run_exec ran.
    assert seen_in_codex == [(("conflict.txt",), ("clean.txt",))]
    # Final post-issue state is persisted on disk.
    final = load_repo_state(state_path)
    assert final.issues[1].last_seen_default_branch_sha == "base"


def test_post_run_cursor_fixes_default_sha_new_pr_midrun_comment_and_run_failed_non_author(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from dataclasses import replace

    from autocoder._runner import CmdResult, CommandError
    from autocoder.gh import PullRequestComment, PullRequestDetail

    branch = "autocoder/issue-1-test"
    issue = IssueDetail(
        number=1,
        title="t",
        url="https://example.test/issues/1",
        state="OPEN",
        updated_at="2026-02-13T00:00:00Z",
        author="trusted-user",
        body="work",
        labels=("autocoder", "autocoder:claimed"),
        comments=(),
    )
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    monkeypatch.setattr(runmod, "issue_worktree_dir", lambda *args: worktree)
    monkeypatch.setattr(runmod, "_ensure_worktree", lambda **kwargs: worktree)

    # 1) Post-run view_issue fails -> last_seen_default_branch_sha is STILL recorded.
    post_run = {"fail_view": False}

    class _PostFailGh(_GhStub):
        def view_issue(self, *, number: int, include_comments: bool = False) -> IssueDetail:
            if post_run["fail_view"]:
                raise CommandError(result=CmdResult(args=["gh", "issue", "view"], returncode=1, stdout="", stderr="502"))
            return self._issue

    gh1 = _PostFailGh(issue=issue)
    git1 = _GitStub(default_sha="sha-new", branch=branch, dirty_status="")
    state1 = RepoState(issues={1: IssueState(branch=branch, last_seen_default_branch_sha="sha-old")})

    def _run_then_fail_view(**kwargs):
        post_run["fail_view"] = True

    monkeypatch.setattr(runmod, "_maybe_run_codex", _run_then_fail_view)
    runmod._run_one_iteration(rt=_iteration_runtime(tmp_path, gh1, git1), state=state1)
    assert state1.issues[1].last_seen_default_branch_sha == "sha-new"

    # 2) Newly created PR receives a mid-run issue-author comment -> triggers follow-up on next poll.
    new_pr = PullRequestDetail(
        number=77,
        title="PR 77",
        url="https://example.test/pr/77",
        state="OPEN",
        updated_at="2026-02-13T00:02:00Z",
        author="trusted-user",
        head_ref_name=branch,
        base_ref_name="main",
        is_cross_repository=False,
        merged_at=None,
        body="Fixes #1",
        comments=(
            PullRequestComment(
                id="prc1",
                author="trusted-user",
                body="please tweak this",
                created_at="2026-02-13T00:02:00Z",
                updated_at="2026-02-13T00:02:00Z",
                url="",
            ),
        ),
        reviews=(),
    )
    gh2 = _GhStub(issue=issue)
    gh2.view_pr = lambda *, number, include_comments=False: new_pr
    git2 = _GitStub(default_sha="sha-new", branch=branch, dirty_status="")
    state2 = RepoState(issues={1: IssueState(branch=branch, pr=None)})
    triggers: list[tuple[str, ...]] = []

    def _create_pr_during_run(**kwargs):
        triggers.append(kwargs["trigger_reasons"])
        kwargs["issue_state"].pr = 77

    monkeypatch.setattr(runmod, "_maybe_run_codex", _create_pr_during_run)
    runmod._run_one_iteration(rt=_iteration_runtime(tmp_path, gh2, git2), state=state2)
    runmod._run_one_iteration(rt=_iteration_runtime(tmp_path, gh2, git2), state=state2)
    assert triggers == [("issue_updated",), ("pr_updated",)]

    # 3) Non-author update while run_failed=True advances last_seen_issue_updated_at (no repeated full fetches).
    other_comment = IssueComment("c-other", "outsider", "chatter", "2026-02-13T00:05:00Z", "2026-02-13T00:05:00Z", "")
    issue_non_author = replace(issue, updated_at="2026-02-13T00:05:00Z", comments=(other_comment,))
    full_fetches = {"count": 0}

    class _CountingGh(_GhStub):
        def view_issue(self, *, number: int, include_comments: bool = False) -> IssueDetail:
            if include_comments:
                full_fetches["count"] += 1
            return self._issue

    gh3 = _CountingGh(issue=issue_non_author)
    git3 = _GitStub(default_sha="sha-new", branch=branch, dirty_status="")
    state3 = RepoState(
        issues={
            1: IssueState(
                branch=branch,
                run_failed=True,
                trusted_issue_body="work",
                last_seen_issue_updated_at="2026-02-13T00:00:00Z",
                last_seen_default_branch_sha="sha-new",
                last_seen_allowed_issue_digest=issue_allowed_human_activity_digest(
                    issue_author="trusted-user",
                    allowed_logins=ALLOWED,
                    trusted_issue_body="work",
                    comments=[],
                ),
            )
        }
    )
    runmod._run_one_iteration(rt=_iteration_runtime(tmp_path, gh3, git3), state=state3)
    runmod._run_one_iteration(rt=_iteration_runtime(tmp_path, gh3, git3), state=state3)
    assert state3.issues[1].last_seen_issue_updated_at == "2026-02-13T00:05:00Z"
    assert state3.issues[1].run_failed is True
    assert full_fetches["count"] == 1


def test_post_codex_failure_comment_is_structured_redacted_and_mentions_allowlisted(
    tmp_path: Path,
    monkeypatch,
) -> None:
    branch = "autocoder/issue-1-test"
    issue = IssueDetail(
        1,
        "t",
        "https://example.test/issues/1",
        "OPEN",
        "2026-02-13T00:00:00Z",
        "trusted-user",
        "work",
        ("autocoder", "autocoder:claimed"),
        (),
    )
    gh = _GhStub(issue=issue)
    gh.issue_add_labels = lambda **kwargs: None
    git = _GitStub(default_sha="base", branch=branch, dirty_status="")
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    managed = tmp_path / "managed"
    managed.mkdir()
    monkeypatch.setattr(runmod, "issue_worktree_dir", lambda *args: worktree)
    monkeypatch.setattr(runmod, "_ensure_worktree", lambda **kwargs: worktree)

    def _boom(**kwargs):
        raise RuntimeError(f"failed inside {worktree} and {managed}")

    monkeypatch.setattr(runmod, "_maybe_run_codex", _boom)

    rt = SimpleNamespace(
        repo=SimpleNamespace(owner="owner", name="repo", full_name="owner/repo"),
        cfg=SimpleNamespace(allowed_github_logins=("trusted-user", "reviewer"), mentions=("reviewer", "outsider")),
        instance_id="inst",
        managed_dir=managed,
        default_branch="main",
        gh=gh,
        git=git,
    )
    state = RepoState(issues={1: IssueState(branch=branch)})

    runmod._run_one_iteration(rt=rt, state=state)

    assert len(gh.issue_comments) == 1
    body = gh.issue_comments[0][1]
    assert "@trusted-user @reviewer" in body
    assert "@outsider" not in body
    after_mentions = body.split("\n\n", 2)[2]
    assert after_mentions.splitlines()[0].startswith("run failed: RuntimeError:")
    assert "context:\n- branch: autocoder/issue-1-test\n- pr: (none)" in body
    assert "what happens next:\n- Reply `retrigger` to retry" in body
    assert str(worktree) not in body
    assert str(managed) not in body


def test_null_issue_digest_default_sync_does_not_swallow_mid_run_author_comment(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from dataclasses import replace

    branch = "autocoder/issue-1-test"
    issue_before = IssueDetail(
        number=1,
        title="t",
        url="https://example.test/issues/1",
        state="OPEN",
        updated_at="2026-02-13T00:00:00Z",
        author="trusted-user",
        body="initial work",
        labels=("autocoder", "autocoder:claimed"),
        comments=(),
    )
    mid_run_comment = IssueComment(
        id="c-mid",
        author="trusted-user",
        body="please also add tests",
        created_at="2026-02-13T00:05:00Z",
        updated_at="2026-02-13T00:05:00Z",
        url="https://example.test/issues/1#issuecomment-c-mid",
    )
    issue_after = replace(
        issue_before,
        updated_at="2026-02-13T00:05:00Z",
        comments=(mid_run_comment,),
    )

    gh = _GhStub(issue=issue_before)

    class _SyncGit(_GitStub):
        def __init__(self) -> None:
            super().__init__(default_sha="sha-new", branch=branch, dirty_status="")
            self.synced = False

        def is_ancestor(self, *, cwd: Path, ancestor: str, descendant: str) -> bool:
            return self.synced

        def merge(self, *, cwd: Path, ref: str) -> bool:
            self.synced = True
            return True

    git = _SyncGit()
    worktree = tmp_path / "worktrees" / "issue-1"
    worktree.mkdir(parents=True)
    monkeypatch.setattr(runmod, "issue_worktree_dir", lambda repo, issue_number: worktree)
    monkeypatch.setattr(runmod, "_ensure_worktree", lambda **kwargs: worktree)

    triggers: list[tuple[str, ...]] = []

    def _fake_maybe_run_codex(**kwargs) -> None:
        triggers.append(kwargs["trigger_reasons"])
        if len(triggers) == 1:
            gh._issue = issue_after

    monkeypatch.setattr(runmod, "_maybe_run_codex", _fake_maybe_run_codex)

    state = RepoState(
        issues={
            1: IssueState(
                branch=branch,
                pr=None,
                trusted_issue_body="initial work",
                last_seen_issue_updated_at=issue_before.updated_at,
                last_seen_pr_updated_at=None,
                last_seen_default_branch_sha="sha-old",
                last_seen_allowed_issue_digest=None,
                last_seen_allowed_pr_digest=None,
            )
        }
    )

    rt = _iteration_runtime(tmp_path, gh, git)
    runmod._run_one_iteration(rt=rt, state=state)

    expected_pre_digest = issue_allowed_human_activity_digest(
        issue_author="trusted-user",
        allowed_logins=ALLOWED,
        trusted_issue_body="initial work",
        comments=[],
    )
    assert triggers == [("default_branch_advanced",)]
    assert state.issues[1].last_seen_issue_updated_at == issue_before.updated_at
    assert state.issues[1].last_seen_allowed_issue_digest == expected_pre_digest

    runmod._run_one_iteration(rt=rt, state=state)

    assert triggers == [("default_branch_advanced",), ("issue_updated",)]
    assert state.issues[1].last_seen_issue_updated_at == issue_after.updated_at


def test_null_pr_digest_default_sync_detects_mid_run_pr_comment_and_avoids_spurious_rerun(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from dataclasses import replace

    from autocoder.gh import PullRequestComment, PullRequestDetail
    from autocoder.security import pr_allowed_human_activity_digest

    branch = "autocoder/issue-1-test"
    issue = IssueDetail(
        number=1,
        title="t",
        url="https://example.test/issues/1",
        state="OPEN",
        updated_at="2026-02-13T00:00:00Z",
        author="trusted-user",
        body="initial work",
        labels=("autocoder", "autocoder:claimed"),
        comments=(),
    )
    old_pr_comment = PullRequestComment(
        id="pc1",
        author="trusted-user",
        body="earlier PR note",
        created_at="2026-02-12T23:00:00Z",
        updated_at="2026-02-12T23:00:00Z",
        url="https://example.test/pull/77#issuecomment-pc1",
    )
    new_pr_comment = PullRequestComment(
        id="pc2",
        author="trusted-user",
        body="mid-run PR feedback",
        created_at="2026-02-13T00:05:00Z",
        updated_at="2026-02-13T00:05:00Z",
        url="https://example.test/pull/77#issuecomment-pc2",
    )
    pr_before = PullRequestDetail(
        number=77,
        title="PR",
        url="https://example.test/pull/77",
        state="OPEN",
        updated_at="2026-02-13T00:00:00Z",
        author="trusted-user",
        head_ref_name=branch,
        base_ref_name="main",
        is_cross_repository=False,
        merged_at=None,
        body="Fixes #1",
        comments=(old_pr_comment,),
        reviews=(),
        review_comments=(),
    )
    pr_with_mid_run_comment = replace(
        pr_before,
        updated_at="2026-02-13T00:05:00Z",
        comments=(old_pr_comment, new_pr_comment),
    )

    class _SyncGit(_GitStub):
        def __init__(self) -> None:
            super().__init__(default_sha="sha-new", branch=branch, dirty_status="")
            self.synced = False

        def is_ancestor(self, *, cwd: Path, ancestor: str, descendant: str) -> bool:
            return self.synced

        def merge(self, *, cwd: Path, ref: str) -> bool:
            self.synced = True
            return True

    worktree = tmp_path / "worktrees" / "issue-1"
    worktree.mkdir(parents=True)
    monkeypatch.setattr(runmod, "issue_worktree_dir", lambda repo, issue_number: worktree)
    monkeypatch.setattr(runmod, "_ensure_worktree", lambda **kwargs: worktree)

    # Case 1: Trusted PR comment arrives during default-branch sync -> next poll triggers pr_updated.
    current_pr = {"pr": pr_before}
    gh1 = _GhStub(issue=issue)
    gh1.view_pr = lambda *, number, include_comments=False: current_pr["pr"]
    git1 = _SyncGit()
    triggers1: list[tuple[str, ...]] = []

    def _run1(**kwargs) -> None:
        triggers1.append(kwargs["trigger_reasons"])
        if len(triggers1) == 1:
            current_pr["pr"] = pr_with_mid_run_comment

    monkeypatch.setattr(runmod, "_maybe_run_codex", _run1)
    state1 = RepoState(
        issues={
            1: IssueState(
                branch=branch,
                pr=77,
                trusted_issue_body="initial work",
                last_seen_issue_updated_at=issue.updated_at,
                last_seen_pr_updated_at=pr_before.updated_at,
                last_seen_default_branch_sha="sha-old",
                last_seen_allowed_issue_digest=None,
                last_seen_allowed_pr_digest=None,
            )
        }
    )
    rt1 = _iteration_runtime(tmp_path, gh1, git1)
    runmod._run_one_iteration(rt=rt1, state=state1)

    expected_pre_pr_digest = pr_allowed_human_activity_digest(
        allowed_logins=ALLOWED,
        comments=[(c.id, c.author, c.updated_at, c.body) for c in pr_before.comments],
        reviews=(),
        review_comments=(),
        issue_author="trusted-user",
    )
    assert triggers1 == [("default_branch_advanced",)]
    assert state1.issues[1].last_seen_pr_updated_at == pr_before.updated_at
    assert state1.issues[1].last_seen_allowed_pr_digest == expected_pre_pr_digest

    runmod._run_one_iteration(rt=rt1, state=state1)
    assert triggers1 == [("default_branch_advanced",), ("pr_updated",)]
    assert state1.issues[1].last_seen_pr_updated_at == pr_with_mid_run_comment.updated_at

    # Case 2: Existing PR comment, no new PR comment during run (only bot timestamp bump) -> next poll is idle.
    pr_bot_touched = replace(pr_before, updated_at="2026-02-13T00:02:00Z")
    current_pr2 = {"pr": pr_before}
    gh2 = _GhStub(issue=issue)
    gh2.view_pr = lambda *, number, include_comments=False: current_pr2["pr"]
    git2 = _SyncGit()
    triggers2: list[tuple[str, ...]] = []

    def _run2(**kwargs) -> None:
        triggers2.append(kwargs["trigger_reasons"])
        if len(triggers2) == 1:
            current_pr2["pr"] = pr_bot_touched

    monkeypatch.setattr(runmod, "_maybe_run_codex", _run2)
    state2 = RepoState(
        issues={
            1: IssueState(
                branch=branch,
                pr=77,
                trusted_issue_body="initial work",
                last_seen_issue_updated_at=issue.updated_at,
                last_seen_pr_updated_at=pr_before.updated_at,
                last_seen_default_branch_sha="sha-old",
                last_seen_allowed_issue_digest=None,
                last_seen_allowed_pr_digest=None,
            )
        }
    )
    rt2 = _iteration_runtime(tmp_path, gh2, git2)
    runmod._run_one_iteration(rt=rt2, state=state2)
    assert triggers2 == [("default_branch_advanced",)]
    assert state2.issues[1].last_seen_pr_updated_at == pr_bot_touched.updated_at
    assert state2.issues[1].last_seen_allowed_pr_digest == expected_pre_pr_digest

    runmod._run_one_iteration(rt=rt2, state=state2)
    assert triggers2 == [("default_branch_advanced",)]
