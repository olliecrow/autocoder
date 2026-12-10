from __future__ import annotations

import json
from pathlib import Path

import pytest

from autocoder._runner import CmdResult, Runner
from autocoder.gh import GhClient


class _RecordingRunner(Runner):
    def __init__(self) -> None:
        self.calls: list[tuple[list[str], str | None]] = []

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
        self.calls.append((argv, input_text))

        if argv[:3] == ["gh", "pr", "create"]:
            return CmdResult(args=argv, returncode=0, stdout="https://example.test/pr/123\n", stderr="")
        if argv[:3] == ["gh", "repo", "view"]:
            return CmdResult(args=argv, returncode=0, stdout="main\n", stderr="")
        if argv[:3] == ["gh", "pr", "view"]:
            payload = {
                "number": 123,
                "title": "t",
                "url": "https://example.test/pr/123",
                "state": "OPEN",
                "updatedAt": "2026-02-13T00:00:00Z",
                "author": {"login": "trusted-user"},
                "headRefName": "branch",
                "baseRefName": "main",
                "isCrossRepository": False,
                "mergedAt": None,
                "body": "b",
            }
            return CmdResult(args=argv, returncode=0, stdout=json.dumps(payload), stderr="")

        return CmdResult(args=argv, returncode=0, stdout="", stderr="")


def test_issue_comment_uses_body_file_stdin() -> None:
    runner = _RecordingRunner()
    gh = GhClient(runner=runner, repo="owner/repo")

    body = "line1\nline2\n"
    gh.issue_comment(number=1, body=body)

    assert len(runner.calls) == 1
    argv, input_text = runner.calls[0]
    assert argv == ["gh", "issue", "comment", "1", "--body-file", "-", "-R", "owner/repo"]
    assert input_text == body


def test_repo_default_branch_uses_positional_repo_arg() -> None:
    runner = _RecordingRunner()
    gh = GhClient(runner=runner, repo="owner/repo")

    b = gh.repo_default_branch()

    assert b == "main"
    assert len(runner.calls) == 1
    argv, input_text = runner.calls[0]
    assert argv[:4] == ["gh", "repo", "view", "owner/repo"]
    assert "-R" not in argv
    assert input_text is None


def test_pr_comment_uses_body_file_stdin() -> None:
    runner = _RecordingRunner()
    gh = GhClient(runner=runner, repo="owner/repo")

    body = "hello\n"
    gh.pr_comment(number=2, body=body)

    assert len(runner.calls) == 1
    argv, input_text = runner.calls[0]
    assert argv == ["gh", "pr", "comment", "2", "--body-file", "-", "-R", "owner/repo"]
    assert input_text == body


def test_create_pr_uses_body_file_stdin() -> None:
    runner = _RecordingRunner()
    gh = GhClient(runner=runner, repo="owner/repo")

    body = "body\n"
    pr = gh.create_pr(title="t", body=body, base="main", head="branch")

    assert pr.number == 123
    assert len(runner.calls) == 2

    argv0, input_text0 = runner.calls[0]
    assert argv0[:3] == ["gh", "pr", "create"]
    assert "--body-file" in argv0
    assert "-" in argv0
    assert input_text0 == body

    argv1, input_text1 = runner.calls[1]
    assert argv1[:3] == ["gh", "pr", "view"]
    assert input_text1 is None


def test_edit_pr_uses_body_file_stdin_when_body_is_set() -> None:
    runner = _RecordingRunner()
    gh = GhClient(runner=runner, repo="owner/repo")

    body = "new body\n"
    gh.edit_pr(number=3, title="new title", body=body)

    assert len(runner.calls) == 1
    argv, input_text = runner.calls[0]
    assert argv[:4] == ["gh", "pr", "edit", "3"]
    assert "--title" in argv
    assert "--body-file" in argv
    assert input_text == body


def test_all_github_text_is_redacted(monkeypatch):
    value = 'ghp_' + 'x' * 25
    runner = _RecordingRunner()
    gh = GhClient(runner=runner, repo='owner/repo')
    gh.issue_comment(number=1, body=value)
    gh.pr_comment(number=2, body=value)
    gh.edit_pr(number=2, title=value, body=value)
    gh.close_issue(number=1, comment=value)
    gh.close_pr(number=2, comment=value)
    gh.create_pr(title=value, body=value, base='main', head='branch')
    for args, text in runner.calls:
        assert value not in args
        assert text is None or value not in text


def test_label_bootstrap_preserves_existing_labels():
    from autocoder.gh import LabelDef

    class _LabelRunner(_RecordingRunner):
        def run(self, args, **kwargs):
            argv = list(args)
            self.calls.append((argv, kwargs.get("input_text")))
            if argv[:2] == ["gh", "api"] and "/labels?" in argv[-1]:
                return CmdResult(args=argv, returncode=0, stdout=json.dumps([[{"name": "existing"}]]), stderr="")
            return CmdResult(args=argv, returncode=0, stdout="", stderr="")

    runner = _LabelRunner()
    gh = GhClient(runner=runner, repo="owner/repo")
    gh.ensure_labels([LabelDef("existing", "aaaaaa", "keep"), LabelDef("missing", "bbbbbb", "new")])
    create_calls = [argv for argv, _ in runner.calls if argv[:3] == ["gh", "label", "create"]]
    assert len(create_calls) == 1
    assert create_calls[0][3] == "missing"
    assert "--force" not in create_calls[0]


def test_authenticated_login_reads_gh_user() -> None:
    class _Runner(Runner):
        def run(self, args, **kwargs) -> CmdResult:  # type: ignore[no-untyped-def]
            assert list(args) == ["gh", "api", "user", "--jq", ".login"]
            return CmdResult(args=list(args), returncode=0, stdout="operator\n", stderr="")

    assert GhClient(runner=_Runner(), repo="owner/repo").authenticated_login() == "operator"


def test_unresolved_gh_login_disables_own_pr_exception() -> None:
    from autocoder._runner import CommandError
    from autocoder.run import _resolve_gh_login

    class _Runner(Runner):
        def run(self, args, **kwargs) -> CmdResult:  # type: ignore[no-untyped-def]
            raise CommandError(result=CmdResult(args=list(args), returncode=1, stdout="", stderr="forbidden"))

    assert _resolve_gh_login(GhClient(runner=_Runner(), repo="owner/repo")) == ""


@pytest.mark.parametrize("flag", ["missing", None, False, True])
@pytest.mark.parametrize("operation", ["view", "create", "summary"])
def test_unknown_cross_repository_flag_fails_closed(flag, operation):
    class Runner(_RecordingRunner):
        def run(self, args, **kwargs):
            result = super().run(args, **kwargs)
            if list(args)[:3] == ["gh", "pr", "view"]:
                payload = json.loads(result.stdout)
                payload.pop("isCrossRepository")
                if flag != "missing":
                    payload["isCrossRepository"] = flag
                return CmdResult(args=result.args, returncode=0, stdout=json.dumps(payload), stderr="")
            return result

    gh = GhClient(runner=Runner(), repo="owner/repo")
    if operation == "view":
        pr = gh.view_pr(number=123)
    elif operation == "create":
        pr = gh.create_pr(title="t", body="b", base="main", head="branch")
    else:
        # Summaries use the same flag contract.
        from autocoder.gh import _pr_summary_from_json
        payload = {"number": 123, "title": "t", "url": "", "headRefName": "branch", "baseRefName": "main",
                   "author": {"login": "trusted-user"}, "state": "OPEN", "updatedAt": "now"}
        if flag != "missing":
            payload["isCrossRepository"] = flag
        pr = _pr_summary_from_json(payload)
    assert pr.is_cross_repository is (flag is not False)


def test_gh_read_retries_transient_errors_and_timeouts_but_not_mutations() -> None:
    from autocoder._runner import CommandError, CommandTimeout

    sleeps: list[float] = []
    attempts = {"read": 0, "mutate": 0}

    class _FlakyRunner(Runner):
        def run(self, args, *, timeout_s=None, **kwargs) -> CmdResult:  # type: ignore[no-untyped-def]
            argv = list(args)
            assert timeout_s == 60.0
            if argv[:3] == ["gh", "issue", "comment"]:
                attempts["mutate"] += 1
                raise CommandError(result=CmdResult(args=argv, returncode=1, stdout="", stderr="502 Bad Gateway"))
            attempts["read"] += 1
            if attempts["read"] == 1:
                raise CommandTimeout(argv=argv, timeout_s=60.0)
            if attempts["read"] == 2:
                raise CommandError(result=CmdResult(args=argv, returncode=1, stdout="", stderr="502 Bad Gateway"))
            return CmdResult(args=argv, returncode=0, stdout="main\n", stderr="")

    gh = GhClient(runner=_FlakyRunner(), repo="owner/repo", sleep=sleeps.append)
    assert gh.repo_default_branch() == "main"
    assert attempts["read"] == 3
    assert sleeps == [0.5, 1.5]

    sleeps.clear()
    with pytest.raises(CommandError):
        gh.issue_comment(number=1, body="hello")
    assert attempts["mutate"] == 1
    assert sleeps == []


def test_gh_pagination_issues_prs_and_labels_with_already_exists() -> None:
    from autocoder._runner import CommandError
    from autocoder.gh import LabelDef

    class _PaginatedRunner(Runner):
        def __init__(self) -> None:
            self.calls: list[list[str]] = []

        def run(self, args, **kwargs) -> CmdResult:  # type: ignore[no-untyped-def]
            argv = list(args)
            self.calls.append(argv)
            if argv[:4] == ["gh", "api", "--paginate", "--slurp"]:
                endpoint = argv[4]
                if "/labels?" in endpoint:
                    page1 = [{"name": f"lbl-{i}"} for i in range(150)]
                    page2 = [{"name": f"lbl-{i}"} for i in range(150, 220)] + [{"name": "autocoder"}]
                    return CmdResult(args=argv, returncode=0, stdout=json.dumps([page1, page2]), stderr="")
                if "/issues?" in endpoint:
                    page1 = [
                        {
                            "number": i,
                            "title": f"issue {i}",
                            "html_url": f"https://github.com/owner/repo/issues/{i}",
                            "state": "open",
                            "updated_at": "2026-02-13T00:00:00Z",
                            "labels": [{"name": "autocoder"}],
                            "user": {"login": "alice"},
                        }
                        for i in range(1, 101)
                    ]
                    page2 = [
                        {
                            "number": 101,
                            "title": "issue 101",
                            "html_url": "https://github.com/owner/repo/issues/101",
                            "state": "open",
                            "updated_at": "2026-02-13T00:00:00Z",
                            "labels": [{"name": "autocoder"}],
                            "user": {"login": "alice"},
                        },
                        {
                            "number": 102,
                            "title": "pr disguised as issue",
                            "html_url": "https://github.com/owner/repo/pull/102",
                            "state": "open",
                            "updated_at": "2026-02-13T00:00:00Z",
                            "labels": [{"name": "autocoder"}],
                            "user": {"login": "alice"},
                            "pull_request": {"url": "https://api.github.com/repos/owner/repo/pulls/102"},
                        },
                    ]
                    return CmdResult(args=argv, returncode=0, stdout=json.dumps([page1, page2]), stderr="")
                if "/pulls?" in endpoint:
                    page1 = [
                        {
                            "number": 10,
                            "title": "pr 10",
                            "html_url": "https://github.com/owner/repo/pull/10",
                            "state": "closed",
                            "merged_at": "2026-02-13T01:00:00Z",
                            "updated_at": "2026-02-13T01:00:00Z",
                            "head": {"ref": "feat", "repo": {"full_name": "owner/repo"}},
                            "base": {"ref": "main", "repo": {"full_name": "owner/repo"}},
                            "user": {"login": "alice"},
                            "body": "Fixes #1",
                        }
                    ]
                    page2 = [
                        {
                            "number": 11,
                            "title": "fork pr",
                            "html_url": "https://github.com/owner/repo/pull/11",
                            "state": "open",
                            "merged_at": None,
                            "updated_at": "2026-02-13T02:00:00Z",
                            "head": {"ref": "feat", "repo": {"full_name": "other/repo"}},
                            "base": {"ref": "main", "repo": {"full_name": "owner/repo"}},
                            "user": {"login": "bob"},
                            "body": "",
                        }
                    ]
                    return CmdResult(args=argv, returncode=0, stdout=json.dumps([page1, page2]), stderr="")
            if argv[:4] == ["gh", "label", "create", "autocoder:claimed"]:
                raise CommandError(
                    result=CmdResult(args=argv, returncode=1, stdout="", stderr="Validation Failed: already_exists")
                )
            return CmdResult(args=argv, returncode=0, stdout="", stderr="")

    runner = _PaginatedRunner()
    gh = GhClient(runner=runner, repo="owner/repo", sleep=lambda _: None)

    gh.ensure_labels(
        [
            LabelDef("autocoder", "0E8A16", "opt-in"),
            LabelDef("autocoder:claimed", "1D76DB", "claimed"),
        ]
    )
    issues = gh.list_open_issues(label="autocoder")
    assert len(issues) == 101
    assert issues[-1].number == 101
    assert issues[-1].state == "OPEN"

    prs = gh.list_prs(state="all", head="feat")
    assert [p.number for p in prs] == [10, 11]
    assert prs[0].state == "MERGED"
    assert prs[0].is_cross_repository is False
    assert prs[1].state == "OPEN"
    assert prs[1].is_cross_repository is True


def test_view_pr_loads_inline_review_comments_and_create_pr_guards_empty_stdout() -> None:
    class _PrRunner(_RecordingRunner):
        def run(self, args, **kwargs) -> CmdResult:  # type: ignore[no-untyped-def]
            argv = list(args)
            if argv[:4] == ["gh", "api", "--paginate", "--slurp"] and "/pulls/123/comments" in argv[4]:
                payload = [
                    [
                        {
                            "node_id": "PRRC_1",
                            "user": {"login": "trusted-user"},
                            "body": "Please rename this variable.",
                            "created_at": "2026-02-13T00:01:00Z",
                            "updated_at": "2026-02-13T00:02:00Z",
                            "html_url": "https://github.com/owner/repo/pull/123#discussion_r1",
                            "path": "src/app.py",
                            "line": 42,
                            "in_reply_to_id": None,
                        }
                    ]
                ]
                return CmdResult(args=argv, returncode=0, stdout=json.dumps(payload), stderr="")
            if argv[:3] == ["gh", "pr", "create"]:
                return CmdResult(args=argv, returncode=0, stdout="   \n", stderr="")
            return super().run(args, **kwargs)

    gh = GhClient(runner=_PrRunner(), repo="owner/repo")
    pr = gh.view_pr(number=123, include_comments=True)
    assert len(pr.review_comments) == 1
    rc = pr.review_comments[0]
    assert rc.id == "PRRC_1"
    assert rc.author == "trusted-user"
    assert rc.path == "src/app.py"
    assert rc.line == 42
    assert rc.body == "Please rename this variable."

    with pytest.raises(RuntimeError, match="no PR URL"):
        gh.create_pr(title="t", body="b", base="main", head="branch")
