from __future__ import annotations

import json
import urllib.request
from pathlib import Path
from types import SimpleNamespace

from autocoder.attachments import (
    _SafeRedirectHandler,
    allowed_attachment_hosts_for_repo_host,
    download_attachments,
    extract_urls,
    is_allowed_attachment_url,
)
from autocoder.gh import IssueComment, IssueDetail
from autocoder.run import _sync_issue_author_attachments


def test_extract_urls_dedup_and_trim() -> None:
    text = "see https://example.com/a.png). and https://example.com/a.png plus https://example.com/b."
    assert extract_urls(text) == ["https://example.com/a.png", "https://example.com/b"]


def test_extract_urls_empty() -> None:
    assert extract_urls("") == []
    assert extract_urls("no urls here") == []


def test_allowed_attachment_hosts_for_repo_host() -> None:
    hosts = allowed_attachment_hosts_for_repo_host("github.com")
    assert "github.com" in hosts
    assert "objects.githubusercontent.com" in hosts

    hosts2 = allowed_attachment_hosts_for_repo_host("ghe.example.com")
    assert hosts2 == {"ghe.example.com"}


def test_is_allowed_attachment_url() -> None:
    allowed = {"github.com"}
    assert is_allowed_attachment_url("https://github.com/user-attachments/files/123/a.txt", allowed_hosts=allowed)
    assert not is_allowed_attachment_url("http://github.com/user-attachments/files/123/a.txt", allowed_hosts=allowed)
    assert not is_allowed_attachment_url("https://example.com/a.txt", allowed_hosts=allowed)


def test_download_attachments_skips_disallowed_without_network(tmp_path: Path) -> None:
    res = download_attachments(
        urls=["http://example.com/a.txt", "https://example.com/b.txt"],
        dest_dir=tmp_path,
        auth_token="token",
        auth_host="github.com",
        total_cap_bytes=1024,
        allowed_hosts={"github.com"},
    )
    assert res.downloaded == ()
    assert res.skipped_urls == ("http://example.com/a.txt", "https://example.com/b.txt")


class _Response:
    def __init__(self, body: bytes) -> None:
        self._body = body
        self._read = False
        self.headers: dict[str, str] = {}

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        return None

    def read(self, size: int = -1) -> bytes:
        if self._read:
            return b""
        self._read = True
        return self._body


class _Opener:
    def __init__(self, responses: dict[str, bytes]) -> None:
        self._responses = responses

    def open(self, request: urllib.request.Request, *, timeout: float) -> _Response:
        return _Response(self._responses[request.full_url])


def test_redirect_handler_requires_https_and_strips_cross_host_auth() -> None:
    handler = _SafeRedirectHandler(allowed_hosts={"github.com", "objects.githubusercontent.com"})
    request = urllib.request.Request(
        "https://github.com/source",
        headers={"Authorization": "token example"},
    )

    assert (
        handler.redirect_request(
            request,
            None,
            302,
            "Found",
            {},
            "http://github.com/insecure",
        )
        is None
    )

    cross_host = handler.redirect_request(
        request,
        None,
        302,
        "Found",
        {},
        "https://objects.githubusercontent.com/file",
    )
    assert cross_host is not None
    assert cross_host.get_header("Authorization") is None

    same_host = handler.redirect_request(
        request,
        None,
        302,
        "Found",
        {},
        "https://github.com/destination",
    )
    assert same_host is not None
    assert same_host.get_header("Authorization") == "token example"


def test_download_attachments_uses_distinct_names_and_removes_empty_files(
    tmp_path: Path,
    monkeypatch,
) -> None:
    first_url = "https://github.com/user-attachments/files/one/shared.txt"
    second_url = "https://github.com/user-attachments/files/two/shared.txt"
    empty_url = "https://github.com/user-attachments/files/empty.txt"
    opener = _Opener(
        {
            first_url: b"first",
            second_url: b"second",
            empty_url: b"",
        }
    )
    monkeypatch.setattr("autocoder.attachments.urllib.request.build_opener", lambda handler: opener)

    result = download_attachments(
        urls=[first_url, second_url, empty_url],
        dest_dir=tmp_path,
        auth_token=None,
        total_cap_bytes=1024,
        allowed_hosts={"github.com"},
    )

    assert len(result.downloaded) == 2
    assert result.downloaded[0].path != result.downloaded[1].path
    assert {item.path.read_bytes() for item in result.downloaded} == {b"first", b"second"}
    assert result.skipped_urls == (empty_url,)
    assert len(list(tmp_path.iterdir())) == 2


def test_download_attachments_removes_partial_file_when_cap_is_exceeded(
    tmp_path: Path,
    monkeypatch,
) -> None:
    url = "https://github.com/user-attachments/files/large.txt"
    opener = _Opener({url: b"larger than cap"})
    monkeypatch.setattr("autocoder.attachments.urllib.request.build_opener", lambda handler: opener)

    result = download_attachments(
        urls=[url],
        dest_dir=tmp_path,
        auth_token=None,
        total_cap_bytes=4,
        allowed_hosts={"github.com"},
    )

    assert result.downloaded == ()
    assert result.skipped_urls == (url,)
    assert list(tmp_path.iterdir()) == []


def test_attachment_sync_applies_cap_to_existing_files(tmp_path: Path, monkeypatch) -> None:
    old_url = "https://github.com/old.txt"
    new_url = "https://github.com/new.txt"
    worktree = tmp_path / "worktree"
    artifacts = worktree / ".autocoder" / "artifacts"
    artifacts.mkdir(parents=True)
    existing = artifacts / "existing.txt"
    existing.write_bytes(b"1234")
    manifest_path = artifacts / "attachments-manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "downloaded": [
                    {
                        "url": old_url,
                        "path": ".autocoder/artifacts/existing.txt",
                        "size_bytes": 4,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    issue = IssueDetail(
        number=1,
        title="attachments",
        url="https://github.com/owner/repo/issues/1",
        state="OPEN",
        updated_at="2026-01-01T00:00:00Z",
        author="trusted-user",
        body="",
        labels=("autocoder",),
        comments=(
            IssueComment(
                id="1",
                author="trusted-user",
                body=f"{old_url}\n{new_url}",
                created_at="2026-01-01T00:00:00Z",
                updated_at="2026-01-01T00:00:00Z",
                url="",
            ),
        ),
    )
    runtime = SimpleNamespace(
        cfg=SimpleNamespace(allowed_github_logins=("trusted-user",)),
        repo=SimpleNamespace(host="github.com"),
    )
    monkeypatch.setattr("autocoder.run._ATTACHMENT_TOTAL_CAP_BYTES", 4)

    def unexpected_download(**kwargs):
        raise AssertionError("download should not run when existing files consume the cap")

    monkeypatch.setattr("autocoder.run.download_attachments", unexpected_download)

    _sync_issue_author_attachments(
        rt=runtime,
        issue=issue,
        pr=None,
        worktree_dir=worktree,
    )

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["downloaded"][0]["size_bytes"] == 4
    assert manifest["skipped_urls"] == [new_url]


def test_html_links_are_never_fetched(tmp_path, monkeypatch):
    def no_network(*args, **kwargs):
        raise AssertionError('not an attachment')
    monkeypatch.setattr(urllib.request, 'build_opener', no_network)
    result = download_attachments(urls=['https://github.com/o/r/issues/1'], dest_dir=tmp_path,
                                  auth_token='example', auth_host='github.com', total_cap_bytes=1024)
    assert not result.downloaded
    assert result.skipped_urls == ('https://github.com/o/r/issues/1',)


def test_modern_attachment_redirect_allowed_without_token():
    handler = _SafeRedirectHandler(allowed_hosts=allowed_attachment_hosts_for_repo_host('github.com'))
    req = urllib.request.Request('https://github.com/user-attachments/assets/example',
                                  headers={'Authorization': 'token example'})
    redirected = handler.redirect_request(req, None, 302, 'Found', {},
        'https://github-production-user-asset-6210df.s3.amazonaws.com/example')
    assert redirected is not None
    assert redirected.get_header('Authorization') is None


def test_redirect_only_hosts_and_cross_repo_raw_are_not_initial_urls():
    allowed = allowed_attachment_hosts_for_repo_host('github.com')
    for url in ('https://objects.githubusercontent.com/user-attachments/assets/example',
                'https://github-production-user-asset-6210df.s3.amazonaws.com/user-attachments/assets/example',
                'https://raw.githubusercontent.com/other/repo/main/file',
                'https://raw.githubusercontent.com/owner/repo/../../other/file',
                'https://github.com:bad/user-attachments/assets/example'):
        assert not is_allowed_attachment_url(url, allowed_hosts=allowed, repo_full_name='owner/repo')
    assert is_allowed_attachment_url('https://raw.githubusercontent.com/owner/repo/main/file',
                                     allowed_hosts=allowed, repo_full_name='owner/repo')


def test_malformed_ipv6_redirect_port_creds_and_empty_allowed_hosts(tmp_path: Path) -> None:
    allowed = {"github.com"}
    assert not is_allowed_attachment_url("https://[invalid/a.png", allowed_hosts=allowed)

    handler = _SafeRedirectHandler(allowed_hosts=allowed)
    req = urllib.request.Request("https://github.com/user-attachments/files/1/a.txt")
    for bad_target in (
        "https://[invalid/a.png",
        "https://github.com:8443/user-attachments/files/1/a.txt",
        "https://user:pass@github.com/user-attachments/files/1/a.txt",
        "https://user@github.com/user-attachments/files/1/a.txt",
    ):
        assert handler.redirect_request(req, None, 302, "Found", {}, bad_target) is None

    # Explicit empty allowed_hosts set must deny all URLs instead of falling back to defaults.
    res = download_attachments(
        urls=[
            "https://github.com/user-attachments/files/1/a.txt",
            "https://[invalid/a.png",
        ],
        dest_dir=tmp_path,
        auth_token=None,
        total_cap_bytes=1024,
        allowed_hosts=set(),
    )
    assert res.downloaded == ()
    assert dict(res.skip_reasons) == {
        "https://github.com/user-attachments/files/1/a.txt": "not-attachment",
        "https://[invalid/a.png": "not-attachment",
    }


def test_download_attachments_orphan_recovery_symlink_exists_and_distinct_skip_reasons(
    tmp_path: Path,
    monkeypatch,
) -> None:
    import hashlib

    orphan_url = "https://github.com/user-attachments/files/1/orphan.txt"
    symlink_url = "https://github.com/user-attachments/files/2/link.txt"
    empty_url = "https://github.com/user-attachments/files/3/empty.txt"
    cap_url = "https://github.com/user-attachments/files/4/big.txt"
    bad_url = "https://example.com/nope.txt"

    orphan_name = f"{hashlib.sha256(orphan_url.encode('utf-8')).hexdigest()[:16]}-orphan.txt"
    orphan_path = tmp_path / orphan_name
    orphan_path.write_bytes(b"stale-partial")

    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"keep-me")
    symlink_name = f"{hashlib.sha256(symlink_url.encode('utf-8')).hexdigest()[:16]}-link.txt"
    symlink_path = tmp_path / symlink_name
    symlink_path.symlink_to(outside)

    opener = _Opener(
        {
            orphan_url: b"fresh",
            symlink_url: b"ignored",
            empty_url: b"",
            cap_url: b"0123456789abcdef",
        }
    )
    monkeypatch.setattr("autocoder.attachments.urllib.request.build_opener", lambda handler: opener)

    res = download_attachments(
        urls=[orphan_url, symlink_url, empty_url, cap_url, bad_url],
        dest_dir=tmp_path,
        auth_token=None,
        total_cap_bytes=10,
        allowed_hosts={"github.com"},
    )

    assert len(res.downloaded) == 1
    assert res.downloaded[0].path == orphan_path
    assert orphan_path.read_bytes() == b"fresh"
    assert orphan_path.stat().st_mode & 0o777 == 0o600
    assert symlink_path.is_symlink()
    assert outside.read_bytes() == b"keep-me"
    assert dict(res.skip_reasons) == {
        symlink_url: "exists",
        empty_url: "empty",
        cap_url: "cap",
        bad_url: "not-attachment",
    }


def test_download_attachments_retries_5xx_and_network_errors_never_4xx_and_preserves_existing_on_error(
    tmp_path: Path,
    monkeypatch,
) -> None:
    import hashlib
    import urllib.error

    flaky_url = "https://github.com/user-attachments/files/1/flaky.txt"
    missing_url = "https://github.com/user-attachments/files/2/missing.txt"
    existing_name = f"{hashlib.sha256(missing_url.encode('utf-8')).hexdigest()[:16]}-missing.txt"
    existing_file = tmp_path / existing_name
    existing_file.write_bytes(b"pre-existing")

    attempts = {flaky_url: 0, missing_url: 0}
    sleeps: list[float] = []

    class _FlakyOpener:
        def open(self, request: urllib.request.Request, *, timeout: float):
            url = request.full_url
            attempts[url] += 1
            if url == flaky_url:
                if attempts[url] == 1:
                    raise urllib.error.HTTPError(url, 503, "Service Unavailable", {}, None)
                if attempts[url] == 2:
                    raise urllib.error.URLError("connection reset")
                return _Response(b"recovered")
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)

    monkeypatch.setattr("autocoder.attachments.urllib.request.build_opener", lambda handler: _FlakyOpener())

    res = download_attachments(
        urls=[flaky_url, missing_url],
        dest_dir=tmp_path,
        auth_token=None,
        total_cap_bytes=1024,
        allowed_hosts={"github.com"},
        sleep=sleeps.append,
    )

    assert len(res.downloaded) == 1
    assert res.downloaded[0].url == flaky_url
    assert attempts[flaky_url] == 3
    assert attempts[missing_url] == 1
    assert sleeps == [0.5, 1.5]
    assert dict(res.skip_reasons) == {missing_url: "http-error"}
    # Pre-existing file was never created by this call, so HTTP error must not unlink it.
    assert existing_file.read_bytes() == b"pre-existing"
