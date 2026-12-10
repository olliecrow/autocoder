from __future__ import annotations

import json
import os
import sys
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path

from ._runner import CommandError, CommandTimeout
from .security import redact_for_repo

_LOG_LEVELS: dict[str, int] = {
    "debug": 10,
    "info": 20,
    "warn": 30,
    "warning": 30,
    "error": 40,
}


def read_log_level(*, env: Mapping[str, str] | None = None) -> str:
    env_map = os.environ if env is None else env
    raw = env_map.get("AUTOCODER_LOG_LEVEL")
    if raw is None or not raw.strip():
        return "info"
    level = raw.strip().lower()
    if level not in _LOG_LEVELS:
        valid = ", ".join(sorted(_LOG_LEVELS))
        raise ValueError(f"invalid AUTOCODER_LOG_LEVEL {raw!r}: expected one of {valid}")
    return level


def _active_log_level_num() -> int:
    raw = (os.environ.get("AUTOCODER_LOG_LEVEL") or "info").strip().lower()
    return _LOG_LEVELS.get(raw, _LOG_LEVELS["info"])


def _now_ts() -> str:
    return datetime.now(UTC).astimezone().isoformat(timespec="seconds")


def _sanitize_log_text(text: str, *, managed_dir: Path | None = None) -> str:
    # Avoid leaking local machine paths or secrets in logs by default.
    cleaned = (text or "").replace(str(Path.home()), "~")
    return redact_for_repo(cleaned, managed_dir=managed_dir)


def _sanitize_log_obj(val: object) -> object:
    if val is None or isinstance(val, (bool, int, float)):
        return val
    if isinstance(val, Path):
        return _sanitize_log_text(str(val))
    if isinstance(val, str):
        return _sanitize_log_text(val)
    if isinstance(val, (list, tuple, set, frozenset)):
        return [_sanitize_log_obj(x) for x in val]
    if isinstance(val, dict):
        return {_sanitize_log_text(str(k)): _sanitize_log_obj(v) for k, v in val.items()}
    return _sanitize_log_text(str(val))


def _format_log_value(val: object) -> str:
    if val is None:
        return "null"
    if isinstance(val, Path):
        return _sanitize_log_text(str(val))
    if isinstance(val, (bool, int, float)):
        return str(val)
    if isinstance(val, (list, tuple, set, frozenset)):
        return json.dumps(_sanitize_log_obj(val), ensure_ascii=True)
    if isinstance(val, dict):
        return json.dumps(_sanitize_log_obj(val), ensure_ascii=True, sort_keys=True)

    s = _sanitize_log_text(str(val))
    if not s:
        return '""'
    if any(c.isspace() for c in s) or any(c in s for c in '\\"='):
        return json.dumps(s, ensure_ascii=True)
    return s


def _log(msg: str, *, level: str = "info", **fields: object) -> None:
    lvl = (level or "info").strip().lower()
    lvl_num = _LOG_LEVELS.get(lvl, _LOG_LEVELS["info"])
    if lvl_num < _active_log_level_num():
        return

    kv = " ".join(f"{k}={_format_log_value(v)}" for k, v in fields.items() if v is not None)
    line = f"{_now_ts()} [autocoder] {lvl.upper():5} {_sanitize_log_text(msg)}"
    if kv:
        line += f" {kv}"
    print(line, file=sys.stderr, flush=True)


def _truncate(text: str | bytes, *, limit: int = 4000) -> str:
    if isinstance(text, bytes):
        t = text.decode("utf-8", errors="replace")
    else:
        t = text or ""
    if len(t) <= limit:
        return t
    return t[:limit] + f"\n... (truncated {len(t) - limit} chars)\n"


def _format_command_for_log(args: list[str]) -> str:
    """
    Render a command safely for logs:
    - redact large free-form bodies (for example `gh ... --body ...`, `gh ... --comment ...`)
    - cap argument length/count to avoid log spam
    """
    redact_next_for = {
        "--body",
        "-b",
        "--comment",
        "-c",
        "--title",
        "-t",
        "--message",
        "-m",
    }

    out: list[str] = []
    max_args = 60
    max_arg_len = 200

    i = 0
    while i < len(args) and len(out) < max_args:
        a = args[i]
        key, has_eq, _rest = a.partition("=")
        if has_eq and key in redact_next_for:
            out.append(_sanitize_log_text(key) + "=<redacted>")
            i += 1
            continue
        if a in redact_next_for:
            out.append(_sanitize_log_text(a))
            if i + 1 < len(args):
                out.append("<redacted>")
                i += 2
            else:
                i += 1
            continue

        s = _sanitize_log_text(a)
        if len(s) > max_arg_len:
            s = s[:max_arg_len] + f"...<{len(s)}>"
        out.append(s)
        i += 1

    remaining = len(args) - i
    if remaining > 0:
        out.append(f"...(+{remaining} args)")

    return " ".join(out)


def _log_exception(msg: str, e: BaseException, *, level: str = "error", **fields: object) -> None:
    if isinstance(e, CommandError):
        res = e.result
        _log(
            msg,
            level=level,
            exc_type=type(e).__name__,
            returncode=res.returncode,
            cmd=_format_command_for_log(res.args),
            **fields,
        )
        if res.stderr.strip():
            _log("command stderr", level="debug", stderr=_truncate(_sanitize_log_text(res.stderr)))
        if res.stdout.strip():
            _log("command stdout", level="debug", stdout=_truncate(_sanitize_log_text(res.stdout)))
        return

    if isinstance(e, CommandTimeout):
        _log(
            msg,
            level=level,
            exc_type=type(e).__name__,
            timeout_s=e.timeout_s,
            cmd=_format_command_for_log(e.argv),
            **fields,
        )
        if (e.stderr or "").strip():
            _log("command stderr", level="debug", stderr=_truncate(_sanitize_log_text(e.stderr)))
        if (e.stdout or "").strip():
            _log("command stdout", level="debug", stdout=_truncate(_sanitize_log_text(e.stdout)))
        return

    err = _sanitize_log_text(str(e).strip() or repr(e))
    _log(msg, level=level, exc_type=type(e).__name__, error=err, **fields)
