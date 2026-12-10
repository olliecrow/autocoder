from __future__ import annotations

import errno
import hashlib
import os
import re
import secrets
import stat
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

_URL_RE = re.compile(r"https?://[^\s<>\"]+")
_DOWNLOAD_RETRY_DELAYS_S = (0.5, 1.5)

_DEFAULT_ALLOWED_HOSTS_GITHUB_DOT_COM: set[str] = {
    # canonical
    "github.com",
    "private-user-images.githubusercontent.com",
    "github-production-user-asset-6210df.s3.amazonaws.com",
    # common attachment/image hosts and redirect targets
    "objects.githubusercontent.com",
    "raw.githubusercontent.com",
    "user-images.githubusercontent.com",
    "media.githubusercontent.com",
}


def _parse_url_parts(url: str) -> tuple[urllib.parse.ParseResult, str, int | None] | None:
    try:
        parsed = urllib.parse.urlparse(url or "")
        host = (parsed.hostname or "").lower()
        port = parsed.port
    except ValueError:
        return None
    return parsed, host, port


def allowed_attachment_hosts_for_repo_host(repo_host: str) -> set[str]:
    """
    Return a conservative allowlist of hosts to auto-download from.

    Current policy: only auto-download from the repo host, plus GitHub-known attachment hosts
    when the repo host is `github.com`.
    """
    host = (repo_host or "").strip().lower()
    if not host:
        return set(_DEFAULT_ALLOWED_HOSTS_GITHUB_DOT_COM)
    if host == "github.com":
        return set(_DEFAULT_ALLOWED_HOSTS_GITHUB_DOT_COM)
    return {host}


def is_allowed_attachment_url(url: str, *, allowed_hosts: set[str], repo_full_name: str | None = None) -> bool:
    parts = _parse_url_parts(url)
    if parts is None:
        return False
    parsed, host, port = parts
    if parsed.scheme.lower() != "https":
        return False
    if not host or host not in {h.lower() for h in allowed_hosts} or parsed.username or parsed.password or port not in (None, 443):
        return False
    if host in {"objects.githubusercontent.com", "github-production-user-asset-6210df.s3.amazonaws.com", "media.githubusercontent.com"}:
        return False
    if any(part in {".", ".."} for part in urllib.parse.unquote(parsed.path).split("/")):
        return False
    if host in {"user-images.githubusercontent.com", "private-user-images.githubusercontent.com"}:
        return bool(parsed.path.strip("/"))
    if host == "raw.githubusercontent.com":
        return bool(repo_full_name and parsed.path.lower().startswith("/" + repo_full_name.lower() + "/"))
    return bool(re.match(r"^/(?:user-attachments/(?:assets|files)/[^/]+|[^/]+/[^/]+/assets/[^/]+)", parsed.path))


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, *, allowed_hosts: set[str]):
        super().__init__()
        self._allowed_hosts = {h.lower() for h in allowed_hosts}

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is None:
            return None
        new_parts = _parse_url_parts(new_req.full_url)
        if new_parts is None:
            return None
        new_url, new_host, new_port = new_parts
        if (
            new_url.scheme.lower() != "https"
            or not new_host
            or new_host not in self._allowed_hosts
            or new_url.username
            or new_url.password
            or new_port not in (None, 443)
        ):
            # Block redirects to unexpected hosts, ports, credentials, or schemes.
            return None

        old_parts = _parse_url_parts(req.full_url)
        old_host = old_parts[1] if old_parts is not None else ""
        if old_host and new_host != old_host:
            # Don't forward auth headers cross-host (even within allowed hosts).
            new_req.headers.pop("Authorization", None)
            new_req.unredirected_hdrs.pop("Authorization", None)

        return new_req


@dataclass(frozen=True)
class DownloadedAttachment:
    url: str
    path: Path
    size_bytes: int


@dataclass(frozen=True)
class AttachmentDownloadResult:
    downloaded: tuple[DownloadedAttachment, ...]
    skipped_urls: tuple[str, ...]
    skip_reasons: tuple[tuple[str, str], ...] = ()


def extract_urls(text: str) -> list[str]:
    urls: list[str] = []
    for raw in _URL_RE.findall(text or ""):
        # Trim common trailing punctuation from markdown formatting.
        u = raw.rstrip(").,;:]}>\"'")
        urls.append(u)

    # Stable de-dupe.
    out: list[str] = []
    seen: set[str] = set()
    for u in urls:
        if u in seen:
            continue
        seen.add(u)
        out.append(u)
    return out


def _safe_filename(name: str) -> str:
    # Keep this conservative and portable.
    name = name.strip()
    if not name:
        return "attachment"
    out = []
    for ch in name:
        if ch.isalnum() or ch in ("-", "_", ".", "+"):
            out.append(ch)
        else:
            out.append("_")
    return "".join(out)[:200] or "attachment"


def _open_exclusive_file(path: Path):
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        return os.fdopen(fd, "wb")
    except BaseException:
        os.close(fd)
        raise


def _is_recoverable_orphan(path: Path, *, dest_dir_resolved: Path, downloaded_paths: set[Path]) -> bool:
    if path in downloaded_paths:
        return False
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if not stat.S_ISREG(st.st_mode):
        return False
    try:
        return path.resolve().is_relative_to(dest_dir_resolved)
    except OSError:
        return False


def download_attachments(
    *,
    urls: Iterable[str],
    dest_dir: Path,
    auth_token: str | None,
    auth_host: str | None = None,
    total_cap_bytes: int,
    allowed_hosts: set[str] | None = None,
    timeout_seconds: float = 60.0,
    repo_full_name: str | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> AttachmentDownloadResult:
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_dir_resolved = dest_dir.resolve()
    effective_allowed_hosts = (
        set(_DEFAULT_ALLOWED_HOSTS_GITHUB_DOT_COM)
        if allowed_hosts is None
        else set(allowed_hosts)
    )
    opener = None
    auth_host = (auth_host or "").strip().lower()

    downloaded: list[DownloadedAttachment] = []
    downloaded_paths: set[Path] = set()
    skipped: list[str] = []
    reasons: list[tuple[str, str]] = []
    used = 0

    for url in urls:
        if not is_allowed_attachment_url(url, allowed_hosts=effective_allowed_hosts, repo_full_name=repo_full_name):
            reasons.append((url, "not-attachment"))
            skipped.append(url)
            continue

        if used >= total_cap_bytes:
            skipped.append(url)
            reasons.append((url, "cap"))
            continue

        parts = _parse_url_parts(url)
        if parts is None:
            reasons.append((url, "not-attachment"))
            skipped.append(url)
            continue
        parsed, host, _port = parts

        leaf = urllib.parse.unquote(Path(parsed.path).name)
        if not leaf:
            leaf = "attachment"
        url_digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
        filename = f"{url_digest}-{_safe_filename(leaf)}"
        out_path = dest_dir / filename

        headers = {}
        # Only send auth to the repo host, plus GitHub-controlled attachment hosts on github.com.
        auth_ok = bool(auth_token and auth_host and host == auth_host)
        if auth_token and auth_host == "github.com" and host == "raw.githubusercontent.com":
            auth_ok = True
        if auth_ok:
            headers["Authorization"] = f"token {auth_token}"

        req = urllib.request.Request(url, headers=headers)
        for attempt in range(len(_DOWNLOAD_RETRY_DELAYS_S) + 1):
            created = False
            write_path: Path | None = None
            replace_target = False
            try:
                if opener is None:
                    opener = urllib.request.build_opener(_SafeRedirectHandler(allowed_hosts=effective_allowed_hosts))
                with opener.open(req, timeout=timeout_seconds) as resp:
                    clen = resp.headers.get("Content-Length")
                    if clen is not None:
                        try:
                            remaining = int(clen)
                        except ValueError:
                            remaining = None
                        else:
                            if used + remaining > total_cap_bytes:
                                skipped.append(url)
                                reasons.append((url, "cap"))
                                break

                    size = 0
                    cap_exceeded = False
                    try:
                        output_file = _open_exclusive_file(out_path)
                        write_path = out_path
                        created = True
                    except OSError as exc:
                        if exc.errno not in (errno.EEXIST, getattr(errno, "ELOOP", -1)):
                            raise
                        if _is_recoverable_orphan(
                            out_path,
                            dest_dir_resolved=dest_dir_resolved,
                            downloaded_paths=downloaded_paths,
                        ):
                            tmp_path = dest_dir / f".{filename}.{secrets.token_hex(8)}.tmp"
                            output_file = _open_exclusive_file(tmp_path)
                            write_path = tmp_path
                            created = True
                            replace_target = True
                        else:
                            skipped.append(url)
                            reasons.append((url, "exists"))
                            break

                    with output_file as f:
                        while True:
                            chunk = resp.read(1024 * 1024)
                            if not chunk:
                                break
                            size += len(chunk)
                            if used + size > total_cap_bytes:
                                cap_exceeded = True
                                break
                            f.write(chunk)

                    if cap_exceeded:
                        if created and write_path is not None:
                            write_path.unlink(missing_ok=True)
                        skipped.append(url)
                        reasons.append((url, "cap"))
                        break

                    if size == 0:
                        if created and write_path is not None:
                            write_path.unlink(missing_ok=True)
                        skipped.append(url)
                        reasons.append((url, "empty"))
                        break

                    if replace_target and write_path is not None:
                        os.replace(write_path, out_path)
                        write_path = out_path

                    used += size
                    downloaded_paths.add(out_path)
                    downloaded.append(DownloadedAttachment(url=url, path=out_path, size_bytes=size))
                    break
            except urllib.error.HTTPError as exc:
                if created and write_path is not None:
                    write_path.unlink(missing_ok=True)
                if 500 <= exc.code < 600 and attempt < len(_DOWNLOAD_RETRY_DELAYS_S):
                    sleep(_DOWNLOAD_RETRY_DELAYS_S[attempt])
                    continue
                skipped.append(url)
                reasons.append((url, "http-error"))
                break
            except (urllib.error.URLError, TimeoutError, OSError):
                if created and write_path is not None:
                    write_path.unlink(missing_ok=True)
                if attempt < len(_DOWNLOAD_RETRY_DELAYS_S):
                    sleep(_DOWNLOAD_RETRY_DELAYS_S[attempt])
                    continue
                skipped.append(url)
                reasons.append((url, "http-error"))
                break
            except Exception:
                # Treat attachment downloads as best-effort inputs; failures should not crash the session.
                # The calling layer can decide whether to ask the human for an alternative.
                if created and write_path is not None:
                    write_path.unlink(missing_ok=True)
                skipped.append(url)
                reasons.append((url, "http-error"))
                break

    return AttachmentDownloadResult(downloaded=tuple(downloaded), skipped_urls=tuple(skipped), skip_reasons=tuple(reasons))
