"""Prepare the pinned WB source plus this Fork's reviewed patches for a fresh build."""
from __future__ import annotations

import argparse
import fnmatch
import hashlib
import os
from pathlib import Path, PurePosixPath
import shutil
import sys
import tarfile
import tempfile
import urllib.request

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from dev.apply_upstream_patches import apply_patches  # noqa: E402

SOURCE_URL = ('https://github.com/ithtelab/workbuddy-manager/releases/download/'
              'v2.12.1/workbuddy-manager-v2.12.1.tar.gz')
SOURCE_SHA256 = 'bf4228c66331cc5e83992812eb143ba907bd2f8d37d129f7a528fabdb1b71f6a'
BASELINE_ID = '46e51d76531f3e17857e1e5723a04da28446f2d6b44fd62a72d2ded40564032b'
SOURCE_PREFIX = 'workbuddy-manager-v2.12.1/upstream/'


def digest(path: Path) -> str:
    with path.open('rb') as source:
        return hashlib.file_digest(source, 'sha256').hexdigest()


def source_id(source: Path) -> str:
    """Identify build sources without reading credentials in an existing working directory."""
    result = hashlib.sha256()
    paths = []
    excluded_dirs = {'.git', '__pycache__', 'auths', 'data', 'logs', 'log', 'tmp'}
    excluded_files = {'.upstream-id', 'config.json', 'users.json', 'wb2api', 'wb2api.exe'}
    for parent, directories, filenames in os.walk(source, followlinks=False):
        directories[:] = [name for name in directories if name not in excluded_dirs
                          and not name.startswith('auths-')]
        for name in directories:
            if (Path(parent) / name).is_symlink():
                raise ValueError('Source identifier requires ordinary source directories')
        for name in filenames:
            if (name in excluded_files or name == '.env' or name.startswith('.env.')
                    or any(fnmatch.fnmatch(name, pattern) for pattern in
                           ('*.db', '*.db-wal', '*.db-shm', '*.log'))):
                continue
            path = Path(parent) / name
            if path.is_symlink() or not path.is_file():
                raise ValueError('Source identifier requires ordinary source files')
            paths.append(path)
    for path in sorted(paths, key=lambda item: item.relative_to(source).as_posix()):
        result.update(path.relative_to(source).as_posix().encode() + b'\0')
        result.update(bytes.fromhex(digest(path)))
    return result.hexdigest()


def prepare(destination: Path, archive: Path | None = None) -> str:
    destination = destination.resolve()
    if destination.exists():
        raise ValueError('Destination must be a new directory; existing deployments are never overwritten')
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='wb-source-', dir=destination.parent) as temporary:
        work = Path(temporary)
        if archive is None:
            archive = work / 'release.tar.gz'
            request = urllib.request.Request(SOURCE_URL, headers={'User-Agent': 'workbuddy-manager-build'})
            with urllib.request.urlopen(request, timeout=120) as response, archive.open('wb') as output:
                shutil.copyfileobj(response, output)
        if digest(archive) != SOURCE_SHA256:
            raise ValueError('Pinned upstream release SHA256 mismatch')
        source = work / 'source'
        source.mkdir()
        seen = set()
        with tarfile.open(archive, 'r:gz') as package:
            for entry in package:
                if not entry.name.startswith(SOURCE_PREFIX):
                    continue
                relative = PurePosixPath(entry.name[len(SOURCE_PREFIX):])
                if not relative.parts:
                    continue
                if relative.is_absolute() or '..' in relative.parts or '\\' in str(relative):
                    raise ValueError('Unsafe upstream source archive path')
                if entry.isdir():
                    continue
                if not entry.isfile() or str(relative) in seen:
                    raise ValueError('Source archive contains a special or duplicate file')
                if relative.parts[0] in ('auths', 'data', '.env', 'config.json'):
                    raise ValueError('Runtime data must not be part of the source archive')
                seen.add(str(relative))
                target = source.joinpath(*relative.parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                with package.extractfile(entry) as original, target.open('wb') as output:
                    shutil.copyfileobj(original, output)
                target.chmod(0o755 if entry.mode & 0o111 else 0o644)
        if (source / '.upstream-id').read_text().strip() != BASELINE_ID:
            raise ValueError('Unexpected upstream source baseline')
        for message in apply_patches(source, ROOT / 'dev/upstream-patches'):
            print(message, flush=True)
        identifier = source_id(source)
        (source / '.upstream-id').write_text(identifier + '\n', encoding='utf-8', newline='\n')
        os.replace(source, destination)
    return identifier


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('destination', type=Path)
    parser.add_argument('--archive', type=Path, help='Use an already downloaded, digest-verified Release')
    args = parser.parse_args()
    print('WB source ID: ' + prepare(args.destination, args.archive), flush=True)


if __name__ == '__main__':
    main()
