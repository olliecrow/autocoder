from __future__ import annotations

import pytest

from autocoder import cli


def test_cli_run_routes_to_run_session(monkeypatch) -> None:
    called: dict[str, str] = {}

    def _fake_run_session(*, repo_ssh_url: str) -> int:
        called["repo"] = repo_ssh_url
        return 17

    monkeypatch.setattr(cli, "run_session", _fake_run_session)

    rc = cli.main(["run", "git@github.com:owner/repo.git"])
    assert rc == 17
    assert called["repo"] == "git@github.com:owner/repo.git"


def test_cli_doctor_routes_to_run_doctor(monkeypatch) -> None:
    called: dict[str, object] = {}

    def _fake_doctor(*, repo_ssh_url: str, json_output: bool = False) -> int:
        called["repo"] = repo_ssh_url
        called["json_output"] = json_output
        return 23

    monkeypatch.setattr(cli, "run_doctor", _fake_doctor)

    rc = cli.main(["doctor", "git@github.com:owner/repo.git"])
    assert rc == 23
    assert called == {"repo": "git@github.com:owner/repo.git", "json_output": False}

    rc_json = cli.main(["doctor", "git@github.com:owner/repo.git", "--json"])
    assert rc_json == 23
    assert called == {"repo": "git@github.com:owner/repo.git", "json_output": True}


def test_cli_dry_run_routes_to_run_dry_run(monkeypatch) -> None:
    called: dict[str, object] = {}

    def _fake_dry_run(*, repo_ssh_url: str, json_output: bool = False) -> int:
        called["repo"] = repo_ssh_url
        called["json_output"] = json_output
        return 29

    monkeypatch.setattr(cli, "run_dry_run", _fake_dry_run)

    rc = cli.main(["dry-run", "git@github.com:owner/repo.git"])
    assert rc == 29
    assert called == {"repo": "git@github.com:owner/repo.git", "json_output": False}

    rc_json = cli.main(["dry-run", "git@github.com:owner/repo.git", "--json"])
    assert rc_json == 29
    assert called == {"repo": "git@github.com:owner/repo.git", "json_output": True}


def test_cli_status_routes_to_run_status(monkeypatch) -> None:
    called: dict[str, object] = {}

    def _fake_status(*, repo_ssh_url: str, json_output: bool = False) -> int:
        called["repo"] = repo_ssh_url
        called["json_output"] = json_output
        return 31

    monkeypatch.setattr(cli, "run_status", _fake_status)

    rc = cli.main(["status", "git@github.com:owner/repo.git"])
    assert rc == 31
    assert called == {"repo": "git@github.com:owner/repo.git", "json_output": False}

    rc_json = cli.main(["status", "git@github.com:owner/repo.git", "--json"])
    assert rc_json == 31
    assert called == {"repo": "git@github.com:owner/repo.git", "json_output": True}


@pytest.mark.parametrize("shell", ["bash", "zsh"])
def test_cli_completion_prints_script(shell: str, capsys: pytest.CaptureFixture[str]) -> None:
    rc = cli.main(["completion", shell])
    out = capsys.readouterr().out
    assert rc == 0
    assert "autocoder" in out
    assert "status" in out
    assert "--json" in out
    assert "help:show help text" not in out
    assert 'commands="run doctor dry-run completion help"' not in out
    assert " help" not in out
    if shell == "zsh":
        assert "shift words" in out
        assert "(( CURRENT-- ))" in out
        assert "run)\n      _arguments '1:repository SSH URL:'" in out
        assert "doctor|dry-run|status)\n      _arguments '--json[emit machine-readable JSON output]' '1:repository SSH URL:'" in out


def test_parser_help_mentions_completion_install() -> None:
    help_text = cli._build_parser().format_help()
    assert "completion" in help_text
    assert "status" in help_text
    assert "autocoder completion zsh" in help_text


def test_cli_version_and_invalid_subcommand(capsys: pytest.CaptureFixture[str]) -> None:
    from autocoder import __version__

    with pytest.raises(SystemExit) as exc_ver:
        cli.main(["--version"])
    assert exc_ver.value.code == 0
    assert __version__ in capsys.readouterr().out

    with pytest.raises(SystemExit) as exc_bad:
        cli.main(["nonexistent-cmd"])
    assert exc_bad.value.code == 2
    assert "invalid choice" in capsys.readouterr().err
