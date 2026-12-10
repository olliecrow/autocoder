from __future__ import annotations

import json
import os

import pytest

from autocoder.lock import acquire_session_lock


def test_lock_excludes_second_holder_and_releases(tmp_path):
    path = tmp_path / 'session.lock'
    lock = acquire_session_lock(path=path, metadata={'repo': 'owner/repo'})
    try:
        assert json.loads(path.read_text())['pid'] == os.getpid()
        assert path.stat().st_mode & 0o777 == 0o600
        with pytest.raises(RuntimeError, match='already running'):
            acquire_session_lock(path=path)
    finally:
        lock.release()
    lock.release()
    second = acquire_session_lock(path=path)
    second.release()


@pytest.mark.parametrize('content', ['', 'malformed', '{"pid": 1}'])
def test_stale_file_does_not_block_acquisition(tmp_path, content):
    path = tmp_path / 'session.lock'
    path.write_text(content)
    lock = acquire_session_lock(path=path)
    lock.release()


def test_inspect_session_lock_is_readonly_and_detects_active_or_stale(tmp_path):
    from autocoder.lock import inspect_session_lock

    path = tmp_path / 'session.lock'
    missing = inspect_session_lock(path=path)
    assert missing.exists is False
    assert missing.active is False
    assert not path.exists()

    lock = acquire_session_lock(
        path=path,
        metadata={'repo': 'owner/repo', 'instance_id': 'inst-123'},
    )
    try:
        active = inspect_session_lock(path=path)
        assert active.exists is True
        assert active.active is True
        assert active.pid == os.getpid()
        assert active.instance_id == 'inst-123'
        assert active.repo == 'owner/repo'
        assert isinstance(active.created_at_epoch, int)
    finally:
        lock.release()

    inactive = inspect_session_lock(path=path)
    assert inactive.exists is True
    assert inactive.active is False
    assert inactive.pid == os.getpid()

    path.write_text('not-json', encoding='utf-8')
    malformed = inspect_session_lock(path=path)
    assert malformed.exists is True
    assert malformed.active is False
    assert malformed.pid is None
    assert malformed.instance_id is None
