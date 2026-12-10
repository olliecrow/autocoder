from __future__ import annotations

import pytest

from autocoder import log, run


def test_read_log_level_defaults_and_validates(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AUTOCODER_LOG_LEVEL", raising=False)
    assert log.read_log_level() == "info"

    monkeypatch.setenv("AUTOCODER_LOG_LEVEL", "  WARNING ")
    assert log.read_log_level() == "warning"

    assert log.read_log_level(env={"AUTOCODER_LOG_LEVEL": "debug"}) == "debug"
    assert log.read_log_level(env={"AUTOCODER_LOG_LEVEL": ""}) == "info"

    with pytest.raises(ValueError, match="invalid AUTOCODER_LOG_LEVEL"):
        log.read_log_level(env={"AUTOCODER_LOG_LEVEL": "verbose"})


def test_log_evaluates_env_var_at_runtime(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("AUTOCODER_LOG_LEVEL", "error")
    log._log("hidden info", level="info")
    assert capsys.readouterr().err == ""

    monkeypatch.setenv("AUTOCODER_LOG_LEVEL", "debug")
    log._log("visible debug", level="debug", key="value")
    out = capsys.readouterr().err
    assert "DEBUG visible debug key=value" in out


def test_run_reexports_private_log_helpers() -> None:
    for name in (
        "_LOG_LEVELS",
        "_now_ts",
        "_sanitize_log_text",
        "_format_log_value",
        "_log",
        "_truncate",
        "_format_command_for_log",
        "_log_exception",
    ):
        assert getattr(run, name) is getattr(log, name)
