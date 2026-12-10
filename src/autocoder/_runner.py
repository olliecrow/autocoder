from __future__ import annotations

import os
import signal
import subprocess
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from .security import redact_for_repo


def _sanitize_exception_text(text: str) -> str:
    return redact_for_repo((text or "").replace(str(Path.home()), "~"))


def _format_redacted_args(args: Sequence[str]) -> list[str]:
    return [_sanitize_exception_text(str(a)) for a in args]


@dataclass(frozen=True)
class CmdResult:
    args: list[str]
    returncode: int
    stdout: str
    stderr: str


class CommandError(RuntimeError):
    def __init__(self, *, result: CmdResult):
        self.result = result
        super().__init__(self._format_message())

    def _format_message(self) -> str:
        return (
            f"command failed (exit {self.result.returncode}): {_format_redacted_args(self.result.args)}\n"
            f"stdout:\n{_sanitize_exception_text(self.result.stdout)}\n"
            f"stderr:\n{_sanitize_exception_text(self.result.stderr)}\n"
        )

    def __str__(self) -> str:
        return self._format_message()


class CommandTimeout(RuntimeError):
    def __init__(
        self,
        *,
        argv: list[str],
        timeout_s: float,
        stdout: str = "",
        stderr: str = "",
    ):
        # Do not assign to BaseException.args (which is used for the error message).
        self.argv = argv
        self.timeout_s = timeout_s
        self.stdout = stdout
        self.stderr = stderr
        super().__init__(self._format_message())

    def _format_message(self) -> str:
        return (
            f"command timed out after {self.timeout_s}s: {_format_redacted_args(self.argv)}\n"
            f"stdout:\n{_sanitize_exception_text(self.stdout)}\n"
            f"stderr:\n{_sanitize_exception_text(self.stderr)}\n"
        )

    def __str__(self) -> str:
        return self._format_message()


class Runner:
    def run(
        self,
        args: Sequence[str],
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        input_text: str | None = None,
        timeout_s: float | None = None,
        check: bool = True,
        log_path: Path | None = None,
        encoding: str | None = None,
    ) -> CmdResult:
        raise NotImplementedError


class SubprocessRunner(Runner):
    def run(
        self,
        args: Sequence[str],
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        input_text: str | None = None,
        timeout_s: float | None = None,
        check: bool = True,
        log_path: Path | None = None,
        encoding: str | None = None,
    ) -> CmdResult:
        argv = list(args)
        effective_encoding = encoding or "utf-8"
        if log_path is not None:
            return self._run_logged(
                argv=argv,
                cwd=cwd,
                env=env,
                input_text=input_text,
                timeout_s=timeout_s,
                check=check,
                log_path=log_path,
                encoding=effective_encoding,
            )
        # A new session puts the command and its children in their own process group.
        errors = "replace" if encoding is None else "strict"
        with subprocess.Popen(
            argv,
            cwd=str(cwd) if cwd else None,
            env={**os.environ, **env} if env else None,
            stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding=effective_encoding,
            errors=errors,
            start_new_session=True,
        ) as proc:
            try:
                stdout, stderr = proc.communicate(input_text, timeout=timeout_s)
            except BaseException as exc:
                _stop_process_group(proc)
                if isinstance(exc, subprocess.TimeoutExpired):
                    stdout, stderr = proc.communicate()
                    raise CommandTimeout(argv=argv, timeout_s=float(timeout_s or 0),
                                         stdout=stdout or "", stderr=stderr or "") from exc
                raise
        res = CmdResult(args=argv, returncode=proc.returncode, stdout=stdout, stderr=stderr)
        if check and res.returncode != 0:
            raise CommandError(result=res)
        return res

    def _run_logged(self, *, argv, cwd, env, input_text, timeout_s, check, log_path, encoding: str = "utf-8"):
        log_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        try:
            os.fchmod(fd, 0o600)
            log_file = os.fdopen(fd, "w", encoding=encoding, errors="replace")
        except BaseException:
            os.close(fd)
            raise
        with log_file as log, tempfile.TemporaryFile(mode="w+", encoding=encoding, errors="replace") as prompt:
            prompt.write(input_text or "")
            prompt.seek(0)
            proc = subprocess.Popen(argv, cwd=cwd, env={**os.environ, **env} if env else None,
                                    stdin=prompt, stdout=log, stderr=subprocess.STDOUT,
                                    start_new_session=True)
            try:
                returncode = proc.wait(timeout=timeout_s)
            except BaseException as exc:
                _stop_process_group(proc, grace_s=10)
                if isinstance(exc, subprocess.TimeoutExpired):
                    raise CommandTimeout(argv=argv, timeout_s=float(timeout_s or 0)) from exc
                raise
        result = CmdResult(args=argv, returncode=returncode, stdout="", stderr="")
        if check and returncode:
            raise CommandError(result=result)
        return result


def _stop_process_group(proc: subprocess.Popen, *, grace_s: float = 5) -> None:
    """
    Stop a command started in its own session, including its children.

    SIGTERM first, so git can remove its lock files; SIGKILL whatever remains after the grace period.
    """
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        proc.wait(timeout=grace_s)
    except subprocess.TimeoutExpired:
        pass
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait()
