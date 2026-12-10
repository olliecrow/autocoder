from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Iterable
from pathlib import Path


def normalize_allowed_logins(logins: Iterable[str]) -> frozenset[str]:
    return frozenset(normalize_login(login) for login in logins if normalize_login(login))


def normalize_login(login: str) -> str:
    return (login or "").strip().lstrip("@").lower()


def is_allowed_login(login: str, *, allowed_logins: Iterable[str]) -> bool:
    return normalize_login(login) in normalize_allowed_logins(allowed_logins)


def filter_allowed_logins(logins: Iterable[str], *, allowed_logins: Iterable[str]) -> tuple[str, ...]:
    allowed = normalize_allowed_logins(allowed_logins)
    out: list[str] = []
    seen: set[str] = set()
    for raw in logins:
        n = normalize_login(raw)
        if not n or n in seen:
            continue
        if n in allowed:
            seen.add(n)
            out.append(n)
    return tuple(out)


# Because autocoder posts GitHub comments as the locally-authenticated user (same as the human),
# we treat comments prefixed with this marker as bot-authored, and ignore them as *triggers*.
_AUTOCODER_COMMENT_PREFIX_LINE = "[autocoder]"


def is_autocoder_comment(body: str) -> bool:
    return (body or "").lstrip().lower().startswith(_AUTOCODER_COMMENT_PREFIX_LINE)


def is_allowed_human_comment(*, author: str, body: str, allowed_logins: Iterable[str]) -> bool:
    return is_allowed_login(author, allowed_logins=allowed_logins) and not is_autocoder_comment(body)


def _sha256_hexdigest(obj: object) -> str:
    data = json.dumps(obj, sort_keys=True, ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def issue_allowed_human_activity_digest(
    *,
    comments: Iterable[tuple[str, str, str, str]],
    issue_author: str | None = None,
    allowed_logins: Iterable[str],
    trusted_issue_body: str | None = None,
) -> str:
    """
    Digest of allowlisted *human* issue activity.

    Inputs:
    - comments: iterable of (comment_id, author_login, updated_at, body)
    - issue_author: issue author login (optional)

    Excludes:
    - comments by non-allowlisted logins
    - bot-authored comments (identified by `[autocoder]` prefix)

    Notes:
    - Ignores edits to comments: digest is based on stable comment IDs only.
    - When `issue_author` is provided, only comment IDs from that same login are included.
    """
    issue_actor = normalize_login(issue_author or "")
    kept_ids: list[str] = []
    for cid, author, _updated_at, body in comments:
        if not is_allowed_human_comment(author=author, body=body, allowed_logins=allowed_logins):
            continue
        if issue_actor and normalize_login(author) != issue_actor:
            continue
        kept_ids.append(cid or "")

    kept_ids.sort()

    payload = {
        "issue_body": trusted_issue_body or "",
        "comments": kept_ids,
    }
    return _sha256_hexdigest(payload)


def pr_allowed_human_activity_digest(
    *,
    comments: Iterable[tuple[str, str, str, str]],
    reviews: Iterable[tuple[str, str, str, str, str]] | None = None,
    review_comments: Iterable[tuple[str, str, str, str]] | None = None,
    issue_author: str | None = None,
    allowed_logins: Iterable[str],
) -> str:
    """
    Digest of allowlisted *human* PR activity (excludes bot comments).

    Inputs:
    - comments: iterable of (comment_id, author_login, updated_at, body)
    - reviews: iterable of (review_id, author_login, submitted_at, state, body)
    - review_comments: iterable of (comment_id, author_login, updated_at, body)
    - issue_author: when provided, include only activity authored by this login

    Notes:
    - Ignores edits: digest is based on stable PR comment/review IDs only.
    """
    issue_actor = normalize_login(issue_author or "")
    kept_comment_ids: list[str] = []
    for cid, author, _updated_at, body in comments:
        if not is_allowed_human_comment(author=author, body=body, allowed_logins=allowed_logins):
            continue
        if issue_actor and normalize_login(author) != issue_actor:
            continue
        kept_comment_ids.append(cid or "")

    kept_review_ids: list[str] = []
    if reviews is not None:
        for rid, author, _submitted_at, _state, body in reviews:
            if not is_allowed_human_comment(author=author, body=body, allowed_logins=allowed_logins):
                continue
            if issue_actor and normalize_login(author) != issue_actor:
                continue
            kept_review_ids.append(rid or "")

    kept_review_comment_ids: list[str] = []
    if review_comments is not None:
        for rcid, author, _updated_at, body in review_comments:
            if not is_allowed_human_comment(author=author, body=body, allowed_logins=allowed_logins):
                continue
            if issue_actor and normalize_login(author) != issue_actor:
                continue
            kept_review_comment_ids.append(rcid or "")

    kept_comment_ids.sort()
    kept_review_ids.sort()
    kept_review_comment_ids.sort()
    payload: dict[str, list[str]] = {"comments": kept_comment_ids, "reviews": kept_review_ids}
    if kept_review_comment_ids:
        payload["review_comments"] = kept_review_comment_ids
    return _sha256_hexdigest(payload)


# Fixed-prefix token formats. The left boundary matches the shell scanner, so a
# token cannot continue a word. A private-key header matches without its END line;
# redaction then removes the rest of the text, so a truncated key body never leaks.
# The boundary is a lookbehind so replacement keeps the preceding character.
_SECRET_PATTERN = re.compile(
    r"(?<![A-Za-z0-9_-])(?:"
    r"(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"
    r"|(?:AKIA|ASIA)[0-9A-Z]{16}|(?<![A-Za-z0-9])sk-(?![a-z]+(?:-[a-z]+)+(?![A-Za-z0-9_-]))[A-Za-z0-9_-]{20,}"
    r"|xox[abprs]-[A-Za-z0-9-]{10,}"
    r"|eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"  # JWT
    r"|AIza[0-9A-Za-z_-]{35}|glpat-[0-9A-Za-z_-]{20,}|(?:sk|rk)_live_[0-9A-Za-z]{20,}"
    r"|(?<![A-Za-z0-9_])npm_[A-Za-z0-9]{36}|pypi-AgEIcHlwaS5vcmc[0-9A-Za-z_-]{50,}"
    r"|(?<![A-Za-z0-9_])hf_[A-Za-z0-9]{30,}"
    r"|https://hooks\.slack\.com/services/T[A-Za-z0-9_]+/B[A-Za-z0-9_]+/[A-Za-z0-9_]+"
    r"|-----\s*BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?\s*-----"
    r"(?:[\s\S]*?-----\s*END [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?\s*-----|[\s\S]*)"
    r"|----\s*BEGIN SSH2 ENCRYPTED PRIVATE KEY\s*----"
    r"(?:[\s\S]*?----\s*END SSH2 ENCRYPTED PRIVATE KEY\s*----|[\s\S]*)"
    r")"
)


def _all_letters(value: str) -> bool:
    return re.fullmatch(r"[A-Za-z]+", value) is not None


def redact_secrets(text: str, *, extra_values: Iterable[str] = ()) -> str:
    # An all-letter value is an ordinary word. Hyphenated and mixed values still redact.
    values = sorted({v for v in extra_values if len(v) >= 8 and not _all_letters(v)}, key=len, reverse=True)
    for value in values:
        text = text.replace(value, "[redacted]")
    return _SECRET_PATTERN.sub("[redacted]", text)


def _secret_named(name: str) -> bool:
    # Match whole name parts, so OPENAI_API_KEY and PGPASSWORD count but KEYBOARD and BYPASS do not.
    # CACHE_KEY is a cache identifier. CACHE_TOKEN and SIGNING_KEY stay secret.
    parts = [part for part in re.split(r"[^A-Z0-9]+", name.upper()) if part]
    secret_parts = [part for part in parts
                    if part in ("KEY", "APIKEY", "PASS") or part.endswith(("TOKEN", "SECRET", "PASSWORD", "PASSWD"))]
    if not secret_parts:
        return False
    if "CACHE" in parts and all(part == "KEY" for part in secret_parts):
        return False
    return True


def _parse_env_value(raw: str) -> str:
    val = raw.strip()
    if not val:
        return ""
    if val[0] in ("'", '"'):
        quote = val[0]
        out: list[str] = []
        escaped = False
        for ch in val[1:]:
            if escaped:
                out.append(ch)
                escaped = False
                continue
            if quote == '"' and ch == "\\":
                escaped = True
                continue
            if ch == quote:
                return "".join(out)
            out.append(ch)
        val = val[1:]
    if val.startswith("#"):
        return ""
    return re.split(r"\s+#", val, maxsplit=1)[0].strip()


def _env_file_assignments(managed_dir: Path | None) -> list[tuple[str, str]]:
    path = managed_dir / ".env" if managed_dir is not None else None
    if path is None or not path.exists():
        return []
    assignments: list[tuple[str, str]] = []
    text = path.read_bytes().decode("utf-8", errors="replace")
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        name, sep, value = stripped.partition("=")
        if not sep:
            continue
        key = name.strip()
        if key.startswith("export "):
            key = key[len("export "):].strip()
        if not key:
            continue
        parsed = _parse_env_value(value)
        if parsed:
            assignments.append((key, parsed))
    return assignments


def load_secret_values(*, managed_dir: Path | None = None) -> tuple[str, ...]:
    seen: set[str] = set()
    values: list[str] = []
    for name, value in [*os.environ.items(), *_env_file_assignments(managed_dir)]:
        if _secret_named(name) and len(value) >= 8 and not _all_letters(value) and value not in seen:
            seen.add(value)
            values.append(value)
    return tuple(values)


def redact_for_repo(text: str, *, managed_dir: Path | None = None) -> str:
    values = [value for name, value in os.environ.items() if _secret_named(name)]
    values += [value for _name, value in _env_file_assignments(managed_dir)]
    return redact_secrets(text, extra_values=values)


def contains_likely_secret(
    text: str,
    *,
    managed_dir: Path | None = None,
    secret_values: Iterable[str] | None = None,
) -> bool:
    """
    Detect known token formats and values of secret-named variables (environment and `.env`).

    Encoded or transformed values are not detected.
    """
    values = load_secret_values(managed_dir=managed_dir) if secret_values is None else secret_values
    return bool(_SECRET_PATTERN.search(text)) or any(value in text for value in values)
