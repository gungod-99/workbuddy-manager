"""Fresh WB builds must contain signed account-scope enforcement, with pinned provenance."""
import hashlib
import io
from pathlib import Path
import tarfile

import pytest

from deploy.wb import prepare_source as builder


def archive(tmp_path, files):
    path = tmp_path / 'release.tar.gz'
    with tarfile.open(path, 'w:gz') as package:
        for name, data in files.items():
            info = tarfile.TarInfo(builder.SOURCE_PREFIX + name)
            info.size = len(data)
            info.mode = 0o644
            package.addfile(info, io.BytesIO(data))
    return path


def test_prepare_applies_patches_and_updates_content_identifier(tmp_path, monkeypatch):
    package = archive(tmp_path, {'.upstream-id': builder.BASELINE_ID.encode(),
                                'go.mod': b'module test\n', 'docker-compose.yml': b'services: {}\n',
                                'feature.txt': b'before\n'})
    patchdir = tmp_path / 'dev/upstream-patches'
    patchdir.mkdir(parents=True)
    (patchdir / '0072.patch').write_text('diff --git a/feature.txt b/feature.txt\n'
                                       '--- a/feature.txt\n+++ b/feature.txt\n'
                                       '@@ -1 +1 @@\n-before\n+signed scopes\n', newline='\n')
    monkeypatch.setattr(builder, 'ROOT', tmp_path)
    monkeypatch.setattr(builder, 'SOURCE_SHA256', hashlib.sha256(package.read_bytes()).hexdigest())
    destination = tmp_path / 'prepared'
    identifier = builder.prepare(destination, package)
    assert (destination / 'feature.txt').read_text() == 'signed scopes\n'
    assert identifier != builder.BASELINE_ID
    assert builder.source_id(destination) == identifier
    assert (destination / '.upstream-id').read_text().strip() == identifier
    with pytest.raises(ValueError, match='new directory'):
        builder.prepare(destination, package)


def test_prepare_rejects_unverified_release_before_install(tmp_path):
    package = archive(tmp_path, {'.upstream-id': builder.BASELINE_ID.encode()})
    with pytest.raises(ValueError, match='SHA256'):
        builder.prepare(tmp_path / 'prepared', package)
    assert not (tmp_path / 'prepared').exists()


def test_source_identifier_never_reads_existing_runtime_or_binary(tmp_path, monkeypatch):
    (tmp_path / 'go.mod').write_text('module test\n')
    identifier = builder.source_id(tmp_path)
    private_names = ['auths/workbuddy-account.json', 'auths-77/workbuddy-account.json',
                     'data/state.json', '.git/config', '__pycache__/private.pyc',
                     'config.json', '.env', '.env.local', 'users.json', 'manager.db',
                     'manager.db-wal', 'server.log', 'wb2api.exe', 'wb2api']
    for name in private_names:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('private runtime value')
    actual_digest = builder.digest

    def read_source_only(path):
        assert path.relative_to(tmp_path).as_posix() == 'go.mod'
        return actual_digest(path)

    monkeypatch.setattr(builder, 'digest', read_source_only)
    assert builder.source_id(tmp_path) == identifier


def test_source_identifier_orders_posix_names_identically_on_all_platforms(tmp_path):
    entries = [('a/z.go', b'lower'), ('Z.go', b'upper'), ('a/A.go', b'upper nested')]
    for name, data in entries:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    expected = hashlib.sha256()
    for name, data in sorted(entries):
        expected.update(name.encode() + b'\0')
        expected.update(hashlib.sha256(data).digest())
    assert builder.source_id(tmp_path) == expected.hexdigest()


@pytest.mark.parametrize('name', ['../outside', 'data/state.json', 'config.json'])
def test_prepare_rejects_unsafe_and_runtime_entries(tmp_path, monkeypatch, name):
    package = archive(tmp_path, {'.upstream-id': builder.BASELINE_ID.encode(), name: b'private'})
    monkeypatch.setattr(builder, 'SOURCE_SHA256', hashlib.sha256(package.read_bytes()).hexdigest())
    with pytest.raises(ValueError, match='Unsafe|Runtime'):
        builder.prepare(tmp_path / 'prepared', package)
    assert not (tmp_path / 'prepared').exists()
    assert not (tmp_path / 'outside').exists()
