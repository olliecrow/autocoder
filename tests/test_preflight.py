from __future__ import annotations

from io import StringIO
from pathlib import Path

from autocoder import preflight
from autocoder._runner import CmdResult, Runner
from autocoder.config import Config


class _FakeRunner(Runner):
    def __init__(self, mapping: dict[tuple[str, ...], CmdResult]) -> None:
        self.mapping = mapping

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
        key = tuple(args)
        if key in self.mapping:
            return self.mapping[key]
        text = '{"hasIssuesEnabled":true,"viewerPermission":"WRITE"}' if key[:3] == ("gh", "repo", "view") else "configured"
        return CmdResult(args=list(args), returncode=0, stdout=text, stderr="")


def test_run_doctor_passes_with_healthy_checks(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(preflight.shutil, "which", lambda tool: f"/usr/bin/{tool}")
    monkeypatch.setattr(preflight, "load_config", lambda **kwargs: Config(allowed_github_logins=("trusted-user",)))
    monkeypatch.setattr(preflight, "managed_clone_dir", lambda repo: tmp_path / "managed")
    monkeypatch.setattr(preflight, "repo_state_dir", lambda repo: tmp_path / "state")
    monkeypatch.setattr(preflight, "instance_id_path", lambda: tmp_path / "instance_id")
    repo_url = "git@github.com:owner/repo.git"
    runner = _FakeRunner(
        mapping={
            ("gh", "auth", "status"): CmdResult(
                args=["gh", "auth", "status"], returncode=0, stdout="ok\n", stderr=""
            ),
            ("codex", "login", "status"): CmdResult(
                args=["codex", "login", "status"], returncode=0, stdout="ok\n", stderr=""
            ),
            ("git", "ls-remote", "--heads", "--", repo_url): CmdResult(
                args=["git", "ls-remote", "--heads", "--", repo_url],
                returncode=0,
                stdout="abc123\trefs/heads/main\n",
                stderr="",
            ),
        }
    )
    out = StringIO()
    rc = preflight.run_doctor(repo_ssh_url=repo_url, runner=runner, out=out)
    text = out.getvalue()
    assert rc == 0
    assert "autocoder doctor" in text
    assert "doctor result: PASS" in text
    assert not (tmp_path / "instance_id").exists()


def test_run_dry_run_prints_plan(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(preflight, "load_config", lambda **kwargs: Config(allowed_github_logins=("trusted-user",)))
    monkeypatch.setattr(preflight, "managed_clone_dir", lambda repo: tmp_path / "managed")
    monkeypatch.setattr(preflight, "repo_state_dir", lambda repo: tmp_path / "state")
    out = StringIO()
    rc = preflight.run_dry_run(repo_ssh_url="git@github.com:owner/repo.git", out=out)
    text = out.getvalue()
    assert rc == 0
    assert "autocoder dry-run" in text
    assert "effective config:" in text
    assert "planned order:" in text
    assert "dry-run only:" in text


def test_doctor_broad_scope_warning_and_setup_failures(tmp_path: Path, monkeypatch):
    import json
    monkeypatch.setattr(preflight.shutil, 'which', lambda tool: '/usr/bin/' + tool)
    monkeypatch.setattr(preflight, 'load_config', lambda **kwargs: Config(allowed_github_logins=('trusted-user',)))
    monkeypatch.setattr(preflight, 'managed_clone_dir', lambda repo: tmp_path / 'managed')
    monkeypatch.setattr(preflight, 'repo_state_dir', lambda repo: tmp_path / 'state')
    monkeypatch.setattr(preflight, 'instance_id_path', lambda: tmp_path / 'instance_id')
    auth_args = ('gh', 'auth', 'status')
    settings_args = ('gh', 'repo', 'view', 'owner/repo', '--json', 'hasIssuesEnabled,viewerPermission')
    mapping = {auth_args: CmdResult(list(auth_args), 0, '', "Token scopes: 'repo', 'workflow'\n")}
    out = StringIO()
    assert preflight.run_doctor(repo_ssh_url='git@github.com:owner/repo.git', runner=_FakeRunner(mapping), out=out) == 0
    assert '[warn] token scopes' in out.getvalue()
    for settings, expected_text in (
        ({'hasIssuesEnabled': False, 'viewerPermission': 'WRITE'}, 'hasIssuesEnabled=False'),
        ({'hasIssuesEnabled': True, 'viewerPermission': 'READ'}, "viewerPermission='READ'"),
    ):
        mapping[settings_args] = CmdResult(list(settings_args), 0, json.dumps(settings), '')
        out = StringIO()
        assert preflight.run_doctor(repo_ssh_url='git@github.com:owner/repo.git', runner=_FakeRunner(mapping), out=out) == 1
        rendered = out.getvalue()
        assert '[fail] repository settings' in rendered
        assert expected_text in rendered
    monkeypatch.setattr(preflight, 'load_config', lambda **kwargs: Config())
    out = StringIO()
    assert preflight.run_doctor(repo_ssh_url='git@github.com:owner/repo.git', runner=_FakeRunner({}), out=out) == 1
    assert '[fail] config' in out.getvalue()


def test_doctor_redacts_secrets_and_home_paths_in_errors(tmp_path: Path, monkeypatch) -> None:
    token = "ghp_" + "Q" * 25
    env_secret = "doctor-" + "secret-42"
    home = str(Path.home())
    managed = tmp_path / "managed"
    managed.mkdir()
    (managed / ".env").write_text(f"API_SECRET={env_secret}\n", encoding="utf-8")

    monkeypatch.setattr(preflight.shutil, "which", lambda tool: f"/usr/bin/{tool}")
    monkeypatch.setattr(preflight, "load_config", lambda **kwargs: Config(allowed_github_logins=("trusted-user",)))
    monkeypatch.setattr(preflight, "managed_clone_dir", lambda repo: managed)

    repo_url = "git@github.com:owner/repo.git"
    runner = _FakeRunner(
        mapping={
            ("codex", "login", "status"): CmdResult(
                args=["codex", "login", "status"],
                returncode=1,
                stdout="",
                stderr=f"failed reading {home}/.codex with {token} and {env_secret}\n",
            ),
            ("git", "ls-remote", "--heads", "--", repo_url): CmdResult(
                args=["git", "ls-remote", "--heads", "--", repo_url],
                returncode=0,
                stdout="abc123\trefs/heads/main\n",
                stderr="",
            ),
        }
    )
    out = StringIO()
    rc = preflight.run_doctor(repo_ssh_url=repo_url, runner=runner, out=out)
    text = out.getvalue()
    assert rc == 1
    assert token not in text
    assert env_secret not in text
    assert home not in text
    assert "[redacted]" in text
    assert "~/.codex" in text

    bad_out = StringIO()
    bad_rc = preflight.run_doctor(repo_ssh_url=f"invalid:{token} {home}", runner=runner, out=bad_out)
    bad_text = bad_out.getvalue()
    assert bad_rc == 2
    assert token not in bad_text
    assert home not in bad_text
    assert "[redacted]" in bad_text


def test_doctor_expanded_checks_and_json_output(tmp_path: Path, monkeypatch) -> None:
    import json

    monkeypatch.setattr(preflight.shutil, "which", lambda tool: f"/usr/bin/{tool}")
    managed = tmp_path / "managed"
    (managed / ".git").mkdir(parents=True)
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "state.json").write_text('{"issues": {"7": {"branch": "autocoder/issue-7-x", "pr": 3}}}\n', encoding="utf-8")
    inst_path = tmp_path / "instance_id"
    inst_path.write_text("12345678-1234-1234-1234-123456789abc\n", encoding="utf-8")

    monkeypatch.setattr(
        preflight,
        "load_config",
        lambda **kwargs: Config(allowed_github_logins=("trusted-user",), codex_sandbox="danger-full-access"),
    )
    monkeypatch.setattr(preflight, "managed_clone_dir", lambda repo: managed)
    monkeypatch.setattr(preflight, "repo_state_dir", lambda repo: state_dir)
    monkeypatch.setattr(preflight, "instance_id_path", lambda: inst_path)

    repo_url = "git@github.com:owner/repo.git"
    runner = _FakeRunner(
        mapping={
            ("git", "remote", "get-url", "--", "origin"): CmdResult(
                args=["git", "remote", "get-url", "--", "origin"],
                returncode=0,
                stdout=repo_url + "\n",
                stderr="",
            ),
        }
    )

    out = StringIO()
    rc = preflight.run_doctor(repo_ssh_url=repo_url, runner=runner, json_output=True, out=out)
    assert rc == 0
    payload = json.loads(out.getvalue())
    assert payload["ok"] is True
    assert payload["result"] == "PASS"
    by_name = {c["name"]: c for c in payload["checks"]}
    assert by_name["codex sandbox"]["warning"] is True
    assert by_name["codex sandbox"]["ok"] is True
    assert by_name["codex timeout"]["ok"] is True
    assert by_name["log level"]["ok"] is True
    assert by_name["state file"]["detail"] == "valid (1 owned issue(s))"
    assert by_name["instance id"]["detail"] == "present"
    assert by_name["managed clone"]["ok"] is True


def test_doctor_reports_exact_config_timeout_log_state_clone_and_repo_stderr_errors(
    tmp_path: Path,
    monkeypatch,
) -> None:
    import json

    token = "ghp_" + "Z" * 25
    monkeypatch.setattr(preflight.shutil, "which", lambda tool: f"/usr/bin/{tool}")
    managed = tmp_path / "managed"
    (managed / ".git").mkdir(parents=True)
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "state.json").write_text("{bad-json", encoding="utf-8")
    inst_path = tmp_path / "instance_id"
    inst_path.write_text("\n", encoding="utf-8")

    global_cfg = tmp_path / "global.toml"
    global_cfg.write_text('bogus_key = "x"\n', encoding="utf-8")
    monkeypatch.setattr(preflight, "global_config_path", lambda: global_cfg)
    monkeypatch.setattr(preflight, "repo_config_path", lambda repo: tmp_path / "repo.toml")
    monkeypatch.setattr(preflight, "managed_clone_dir", lambda repo: managed)
    monkeypatch.setattr(preflight, "repo_state_dir", lambda repo: state_dir)
    monkeypatch.setattr(preflight, "instance_id_path", lambda: inst_path)
    monkeypatch.setenv("AUTOCODER_CODEX_TIMEOUT_S", "0")
    monkeypatch.setenv("AUTOCODER_LOG_LEVEL", "badlevel")

    runner = _FakeRunner(
        mapping={
            ("git", "remote", "get-url", "--", "origin"): CmdResult(
                args=["git", "remote", "get-url", "--", "origin"],
                returncode=0,
                stdout="git@github.com:other/repo.git\n",
                stderr="",
            ),
            ("gh", "repo", "view", "owner/repo", "--json", "hasIssuesEnabled,viewerPermission"): CmdResult(
                args=["gh", "repo", "view", "owner/repo", "--json", "hasIssuesEnabled,viewerPermission"],
                returncode=1,
                stdout="",
                stderr=f"HTTP 403 using {token}\n",
            ),
        }
    )

    out = StringIO()
    rc = preflight.run_doctor(repo_ssh_url="git@github.com:owner/repo.git", runner=runner, json_output=True, out=out)
    assert rc == 1
    raw = out.getvalue()
    assert token not in raw
    by_name = {c["name"]: c for c in json.loads(raw)["checks"]}
    assert by_name["config"]["ok"] is False
    assert "bogus_key" in by_name["config"]["detail"]
    assert by_name["codex timeout"]["ok"] is False
    assert by_name["log level"]["ok"] is False
    assert by_name["state file"]["ok"] is False
    assert by_name["instance id"]["ok"] is False
    assert by_name["managed clone"]["ok"] is False
    assert by_name["repository settings"]["ok"] is False
    assert "[redacted]" in by_name["repository settings"]["detail"]


def test_dry_run_validates_setup_and_emits_json(tmp_path: Path, monkeypatch) -> None:
    import json

    managed = tmp_path / "managed"
    (managed / ".git").mkdir(parents=True)
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "state.json").write_text(
        '{"issues": {"4": {"branch": "autocoder/issue-4-demo", "pr": 9, "run_failed": true}}}\n',
        encoding="utf-8",
    )

    monkeypatch.setattr(
        preflight,
        "load_config",
        lambda **kwargs: Config(allowed_github_logins=("alice",), mentions=("bob",), codex_sandbox="workspace-write"),
    )
    monkeypatch.setattr(preflight, "managed_clone_dir", lambda repo: managed)
    monkeypatch.setattr(preflight, "repo_state_dir", lambda repo: state_dir)
    monkeypatch.setenv("AUTOCODER_LOG_LEVEL", "debug")

    out = StringIO()
    rc = preflight.run_dry_run(repo_ssh_url="git@github.com:owner/repo.git", json_output=True, out=out)
    assert rc == 0
    payload = json.loads(out.getvalue())
    assert payload["ok"] is True
    assert payload["managed_clone_exists"] is True
    assert payload["state_exists"] is True
    assert payload["config"]["allowed_github_logins"] == ["alice"]
    assert payload["config"]["log_level"] == "debug"
    assert payload["owned_issues"] == [{"issue": 4, "branch": "autocoder/issue-4-demo", "pr": 9, "run_failed": True}]

    # Invalid setup returns exit code 2 without mutating.
    monkeypatch.setattr(preflight, "load_config", lambda **kwargs: Config())
    err_out = StringIO()
    assert preflight.run_dry_run(repo_ssh_url="git@github.com:owner/repo.git", json_output=True, out=err_out) == 2
    assert json.loads(err_out.getvalue())["ok"] is False


def test_run_status_is_readonly_safe_while_locked_and_reports_worktrees_and_orphans(
    tmp_path: Path,
    monkeypatch,
) -> None:
    import json

    from autocoder.lock import acquire_session_lock

    managed = tmp_path / "managed"
    (managed / ".git").mkdir(parents=True)
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    wt_root = tmp_path / "worktrees"
    wt_owned = wt_root / "issue-3"
    (wt_owned / ".autocoder" / "plan").mkdir(parents=True)
    (wt_owned / ".autocoder" / "plan" / "codex-run.log").write_text("log line\n", encoding="utf-8")
    (wt_root / "issue-99").mkdir(parents=True)
    (wt_root / "notes").mkdir(parents=True)

    (state_dir / "state.json").write_text(
        json.dumps(
            {
                "issues": {
                    "3": {
                        "branch": "autocoder/issue-3-fix",
                        "pr": 15,
                        "run_failed": True,
                        "local_changes_after_run": True,
                        "last_notice": "run-failed",
                        "merge_conflict_paths": ["a.py", "b.py"],
                    },
                    "8": {
                        "branch": "autocoder/issue-8-missing-wt",
                        "pr": None,
                    },
                }
            }
        )
        + "\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(preflight, "managed_clone_dir", lambda repo: managed)
    monkeypatch.setattr(preflight, "repo_state_dir", lambda repo: state_dir)
    monkeypatch.setattr(preflight, "worktrees_dir", lambda repo: wt_root)
    monkeypatch.setattr(preflight, "issue_worktree_dir", lambda repo, num: wt_root / f"issue-{num}")

    class _GitOnlyRunner(Runner):
        def __init__(self) -> None:
            self.calls: list[list[str]] = []

        def run(self, args, *, cwd=None, check=True, timeout_s=None, **kwargs) -> CmdResult:
            argv = list(args)
            self.calls.append(argv)
            assert argv[0] == "git", f"status must never call non-git commands: {argv}"
            if argv[:3] == ["git", "--no-optional-locks", "status"]:
                return CmdResult(args=argv, returncode=0, stdout=" M a.py\n", stderr="")
            if argv[:2] == ["git", "rev-parse"] and "--git-dir" in argv:
                return CmdResult(args=argv, returncode=0, stdout=".git\n", stderr="")
            if argv[:2] == ["git", "rev-parse"] and "MERGE_HEAD" in argv:
                return CmdResult(args=argv, returncode=0, stdout="abc\n", stderr="")
            return CmdResult(args=argv, returncode=1, stdout="", stderr="")

    lock = acquire_session_lock(path=state_dir / "session.lock", metadata={"repo": "owner/repo", "instance_id": "inst-1"})
    try:
        json_runner = _GitOnlyRunner()
        out_json = StringIO()
        rc = preflight.run_status(
            repo_ssh_url="git@github.com:owner/repo.git",
            runner=json_runner,
            json_output=True,
            out=out_json,
        )
        assert rc == 0
        assert ["git", "--no-optional-locks", "status", "--porcelain"] in json_runner.calls
        assert ["git", "status", "--porcelain"] not in json_runner.calls
        data = json.loads(out_json.getvalue())
        assert data["ok"] is True
        assert data["session_lock"]["active"] is True
        assert data["session_lock"]["instance_id"] == "inst-1"
        assert data["managed_clone_exists"] is True
        assert data["orphaned_worktrees"] == ["issue-99"]
        assert len(data["owned_issues"]) == 2

        issue3 = data["owned_issues"][0]
        assert issue3["issue"] == 3
        assert issue3["branch"] == "autocoder/issue-3-fix"
        assert issue3["pr"] == 15
        assert issue3["run_failed"] is True
        assert issue3["local_changes_after_run"] is True
        assert issue3["last_notice"] == "run-failed"
        assert issue3["merge_conflict_count"] == 2
        assert issue3["worktree_exists"] is True
        assert issue3["dirty"] is True
        assert issue3["in_progress_git_op"] is True
        assert issue3["codex_log"]["exists"] is True
        assert issue3["codex_log"]["size_bytes"] == len("log line\n")
        assert isinstance(issue3["codex_log"]["mtime_epoch"], int)

        issue8 = data["owned_issues"][1]
        assert issue8["issue"] == 8
        assert issue8["worktree_exists"] is False
        assert issue8["dirty"] is None
        assert issue8["codex_log"]["exists"] is False

        out_text = StringIO()
        rc_text = preflight.run_status(
            repo_ssh_url="git@github.com:owner/repo.git",
            runner=_GitOnlyRunner(),
            json_output=False,
            out=out_text,
        )
        assert rc_text == 0
        rendered = out_text.getvalue()
        assert "autocoder status" in rendered
        assert "session lock: active" in rendered
        assert "- issue-99" in rendered
    finally:
        lock.release()

    # Invalid URL returns exit 2.
    bad_out = StringIO()
    assert preflight.run_status(repo_ssh_url="not-an-ssh-url", json_output=True, out=bad_out) == 2
    assert json.loads(bad_out.getvalue())["ok"] is False
