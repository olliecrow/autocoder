from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from autocoder import run


def test_run_session_releases_lock_when_initialization_fails(
    tmp_path: Path,
    monkeypatch,
) -> None:
    released = False

    class _Lock:
        def release(self) -> None:
            nonlocal released
            released = True

    def fail_initialization(**kwargs) -> None:
        raise RuntimeError("initialization failed")

    monkeypatch.setattr(run.signal, "signal", lambda *args: None)
    monkeypatch.setattr(run, "ensure_instance_id", lambda path: "instance-id")
    monkeypatch.setattr(
        run,
        "load_config",
        lambda **kwargs: SimpleNamespace(allowed_github_logins=("trusted-user",), mentions=(), codex_sandbox="workspace-write"),
    )
    monkeypatch.setattr(run, "managed_clone_dir", lambda repo: tmp_path / "repo")
    monkeypatch.setattr(run, "repo_state_dir", lambda repo: tmp_path / "state")
    monkeypatch.setattr(run, "acquire_session_lock", lambda **kwargs: _Lock())
    monkeypatch.setattr(run, "_ensure_managed_clone", fail_initialization)

    with pytest.raises(RuntimeError, match="initialization failed"):
        run.run_session(repo_ssh_url="git@github.com:owner/repo.git")

    assert released


@pytest.mark.parametrize('case', ['url', 'empty', 'toml', 'timeout', 'log_level', 'state'])
def test_setup_errors_are_clear_before_external_actions(tmp_path, monkeypatch, capsys, case):
    from autocoder.config import Config
    monkeypatch.setattr(run, 'instance_id_path', lambda: tmp_path / 'home' / 'instance_id')
    monkeypatch.setattr(run, 'repo_state_dir', lambda repo: tmp_path / 'state')
    monkeypatch.setattr(run, 'load_config', lambda **kwargs: Config(allowed_github_logins=('trusted-user',)))
    if case == 'empty':
        monkeypatch.setattr(run, 'load_config', lambda **kwargs: Config())
    if case == 'toml':
        def bad_config(**kwargs):
            raise ValueError('invalid TOML')
        monkeypatch.setattr(run, 'load_config', bad_config)
    if case == 'timeout':
        monkeypatch.setenv('AUTOCODER_CODEX_TIMEOUT_S', 'bad')
    if case == 'log_level':
        monkeypatch.setenv('AUTOCODER_LOG_LEVEL', 'noisy')
    if case == 'state':
        (tmp_path / 'state').mkdir()
        (tmp_path / 'state' / 'state.json').write_text('{')
    monkeypatch.setattr(run, 'acquire_session_lock', lambda **kwargs: pytest.fail('must fail before lock'))
    url = 'bad' if case == 'url' else 'git@github.com:owner/repo.git'
    assert run.run_session(repo_ssh_url=url) == 2
    err = capsys.readouterr().err
    assert err.startswith('autocoder: error: ')
    assert 'Traceback' not in err


def test_instance_directory_is_private(tmp_path):
    from autocoder.instance import ensure_instance_id
    path = tmp_path / 'home' / 'instance_id'
    path.parent.mkdir(mode=0o755)
    ensure_instance_id(path)
    assert path.parent.stat().st_mode & 0o777 == 0o700
    assert path.stat().st_mode & 0o777 == 0o600


def test_run_session_handles_startup_interrupt_and_restores_sigterm_handler(
    tmp_path: Path,
    monkeypatch,
) -> None:
    import signal

    released = False

    class _Lock:
        def release(self) -> None:
            nonlocal released
            released = True

    sentinel_prev = object()
    signal_calls: list[tuple[int, object]] = []

    def _fake_signal(sig: int, handler: object) -> object:
        signal_calls.append((sig, handler))
        return sentinel_prev

    monkeypatch.setattr(run.signal, "signal", _fake_signal)
    monkeypatch.setattr(run, "ensure_instance_id", lambda path: "instance-id")
    monkeypatch.setattr(
        run,
        "load_config",
        lambda **kwargs: SimpleNamespace(allowed_github_logins=("trusted-user",), mentions=(), codex_sandbox="workspace-write"),
    )
    monkeypatch.setattr(run, "managed_clone_dir", lambda repo: tmp_path / "repo")
    monkeypatch.setattr(run, "repo_state_dir", lambda repo: tmp_path / "state")
    monkeypatch.setattr(run, "acquire_session_lock", lambda **kwargs: _Lock())
    monkeypatch.setattr(run, "_ensure_managed_clone", lambda **kwargs: (_ for _ in ()).throw(KeyboardInterrupt))

    rc = run.run_session(repo_ssh_url="git@github.com:owner/repo.git")

    assert rc == 130
    assert released is True
    assert len(signal_calls) == 2
    assert signal_calls[0][0] == signal.SIGTERM
    assert signal_calls[1] == (signal.SIGTERM, sentinel_prev)


def test_run_session_returns_2_when_lock_is_already_held(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(run.signal, "signal", lambda *args: None)
    monkeypatch.setattr(run, "ensure_instance_id", lambda path: "instance-id")
    monkeypatch.setattr(
        run,
        "load_config",
        lambda **kwargs: SimpleNamespace(allowed_github_logins=("trusted-user",), mentions=(), codex_sandbox="workspace-write"),
    )
    monkeypatch.setattr(run, "managed_clone_dir", lambda repo: tmp_path / "repo")
    monkeypatch.setattr(run, "repo_state_dir", lambda repo: tmp_path / "state")

    def _busy_lock(**kwargs):
        raise RuntimeError("autocoder session already running for this repo")

    monkeypatch.setattr(run, "acquire_session_lock", _busy_lock)

    assert run.run_session(repo_ssh_url="git@github.com:owner/repo.git") == 2


def test_run_session_runs_iteration_persists_state_and_exits_130_on_sleep_interrupt(
    tmp_path: Path,
    monkeypatch,
) -> None:
    released = False
    iterations = 0

    class _Lock:
        def release(self) -> None:
            nonlocal released
            released = True

    monkeypatch.setattr(run.signal, "signal", lambda *args: None)
    monkeypatch.setattr(run, "ensure_instance_id", lambda path: "instance-id")
    monkeypatch.setattr(
        run,
        "load_config",
        lambda **kwargs: SimpleNamespace(allowed_github_logins=("trusted-user",), mentions=(), codex_sandbox="workspace-write"),
    )
    monkeypatch.setattr(run, "managed_clone_dir", lambda repo: tmp_path / "repo")
    monkeypatch.setattr(run, "repo_state_dir", lambda repo: tmp_path / "state")
    monkeypatch.setattr(run, "acquire_session_lock", lambda **kwargs: _Lock())
    monkeypatch.setattr(run, "_ensure_managed_clone", lambda **kwargs: None)
    monkeypatch.setattr(run, "_discover_default_branch", lambda **kwargs: "main")
    monkeypatch.setattr(run, "_resolve_gh_login", lambda gh: "operator")
    monkeypatch.setattr(run, "_ensure_labels", lambda **kwargs: None)

    def _one_iter(*, rt, state) -> None:
        nonlocal iterations
        iterations += 1

    monkeypatch.setattr(run, "_run_one_iteration", _one_iter)
    monkeypatch.setattr(run.time, "sleep", lambda _s: (_ for _ in ()).throw(KeyboardInterrupt))

    rc = run.run_session(repo_ssh_url="git@github.com:owner/repo.git")

    assert rc == 130
    assert iterations == 1
    assert released is True
    assert (tmp_path / "state" / "state.json").exists()


def test_run_session_releases_lock_on_interrupt_immediately_after_lock_acquire(
    tmp_path: Path,
    monkeypatch,
) -> None:
    import signal

    released = False

    class _Lock:
        def release(self) -> None:
            nonlocal released
            released = True

    sentinel_prev = object()
    signal_calls: list[tuple[int, object]] = []

    def _fake_signal(sig: int, handler: object) -> object:
        signal_calls.append((sig, handler))
        return sentinel_prev

    monkeypatch.setattr(run.signal, "signal", _fake_signal)
    monkeypatch.setattr(run, "ensure_instance_id", lambda path: "instance-id")
    monkeypatch.setattr(
        run,
        "load_config",
        lambda **kwargs: SimpleNamespace(allowed_github_logins=("trusted-user",), mentions=(), codex_sandbox="workspace-write"),
    )
    monkeypatch.setattr(run, "managed_clone_dir", lambda repo: tmp_path / "repo")
    monkeypatch.setattr(run, "repo_state_dir", lambda repo: tmp_path / "state")
    monkeypatch.setattr(run, "acquire_session_lock", lambda **kwargs: _Lock())
    monkeypatch.setattr(run, "GitClient", lambda **kwargs: (_ for _ in ()).throw(KeyboardInterrupt))

    rc = run.run_session(repo_ssh_url="git@github.com:owner/repo.git")

    assert rc == 130
    assert released is True
    assert signal_calls[1] == (signal.SIGTERM, sentinel_prev)
