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


def test_run_doctor_passes_with_healthy_checks(monkeypatch) -> None:
    monkeypatch.setattr(preflight.shutil, "which", lambda tool: f"/usr/bin/{tool}")
    monkeypatch.setattr(preflight, "load_config", lambda **kwargs: Config(allowed_github_logins=("trusted-user",)))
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


def test_run_dry_run_prints_plan() -> None:
    out = StringIO()
    rc = preflight.run_dry_run(repo_ssh_url="git@github.com:owner/repo.git", out=out)
    text = out.getvalue()
    assert rc == 0
    assert "autocoder dry-run" in text
    assert "planned order:" in text
    assert "dry-run only:" in text


def test_doctor_broad_scope_warning_and_setup_failures(monkeypatch):
    import json
    monkeypatch.setattr(preflight.shutil, 'which', lambda tool: '/usr/bin/' + tool)
    monkeypatch.setattr(preflight, 'load_config', lambda **kwargs: Config(allowed_github_logins=('trusted-user',)))
    auth_args = ('gh', 'auth', 'status')
    settings_args = ('gh', 'repo', 'view', 'owner/repo', '--json', 'hasIssuesEnabled,viewerPermission')
    mapping = {auth_args: CmdResult(list(auth_args), 0, '', "Token scopes: 'repo', 'workflow'\n")}
    out = StringIO()
    assert preflight.run_doctor(repo_ssh_url='git@github.com:owner/repo.git', runner=_FakeRunner(mapping), out=out) == 0
    assert '[warn] token scopes' in out.getvalue()
    for settings in ({'hasIssuesEnabled': False, 'viewerPermission': 'WRITE'},
                     {'hasIssuesEnabled': True, 'viewerPermission': 'READ'}):
        mapping[settings_args] = CmdResult(list(settings_args), 0, json.dumps(settings), '')
        out = StringIO()
        assert preflight.run_doctor(repo_ssh_url='git@github.com:owner/repo.git', runner=_FakeRunner(mapping), out=out) == 1
        assert '[fail] repository settings' in out.getvalue()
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
