"""Logical WB account groups in the default runtime; credentials stay in AUTH_DIR."""
from __future__ import annotations

import base64
import contextlib
import functools
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import tempfile
import time
import unicodedata

from .. import config, db, upstreamsvc
from . import accountcache

SCOPE_HEADER = 'X-WB-Account-Scope'
SCOPE_PATH = '/v1/wb-account-scope'
MAX_ACCOUNTS = 200
UNSET = object()
_FILE_UID = re.compile(r'[0-9A-Za-z_-]{1,80}\Z')
_pending: dict[str, tuple[int | None, float]] = {}


class WBGroupError(ValueError):
    def __init__(self, message: str, status: int = 503):
        super().__init__(message)
        self.status = status


def locked(function):
    @functools.wraps(function)
    def wrapped(*args, **kwargs):
        with db._lock:
            return function(*args, **kwargs)
    return wrapped


def primary_directory(directory: Path | None) -> bool:
    return Path(directory or config.AUTH_DIR).resolve() == Path(config.AUTH_DIR).resolve()


def require_group(group_id: object) -> int:
    if isinstance(group_id, bool) or not isinstance(group_id, int) or group_id <= 0:
        raise ValueError('请选择有效的 WB 账号分组')
    if not db.query_one('SELECT id FROM wb_groups WHERE id = ?', (group_id,)):
        raise ValueError('WB 账号分组不存在，请刷新后重试')
    return group_id


def validate_upstream(upstream: dict) -> None:
    from . import platforms
    default = upstreamsvc.default_upstream()
    if (platforms.upstream_platform(upstream) != 'wb' or not upstream.get('enabled')
            or not upstreamsvc._same_base(upstream.get('base_url'), default.get('base_url'))):
        raise ValueError('WB 逻辑分组只能使用默认账号池的上游实例')


def validate_key(platform: str, group_id: object, upstream_id: object) -> int | None:
    if group_id is None:
        return None
    if platform != 'wb':
        raise ValueError('WB 账号分组只能绑定 WB 密钥')
    group_id = require_group(group_id)
    try:
        validate_upstream(upstreamsvc.resolve_for_key({'platform': 'wb', 'upstream_id': upstream_id}))
    except upstreamsvc.UpstreamUnavailable as exc:
        raise ValueError(str(exc)) from exc
    return group_id


def valid_uid(uid: object) -> bool:
    """Match runtime identities without treating an account UID as a filename."""
    if (not isinstance(uid, str) or not uid or len(uid) > 256
            or any(unicodedata.category(char) == 'Cc' for char in uid)):
        return False
    try:
        uid.encode('utf-8')
    except UnicodeEncodeError:
        return False
    return True


def actual_uids() -> set[str]:
    """Read actual default-pool UIDs without inferring health from UI snapshots."""
    try:
        base = Path(config.AUTH_DIR)
        files = list(base.iterdir())
        result = set()
        for path in files:
            if not path.name.startswith('workbuddy') or not path.name.endswith(('.json', '.json.disabled')):
                continue
            if path.is_symlink() or not path.is_file():
                raise ValueError('invalid account file')
            raw = json.loads(path.read_text(encoding='utf-8'))
            account = raw.get('account') if isinstance(raw, dict) else None
            uid = account.get('uid') if isinstance(account, dict) else None
            if not isinstance(uid, str) or not uid:
                uid = raw.get('uid') if isinstance(raw, dict) else None
            if not valid_uid(uid):
                raise ValueError('invalid account identity')
            result.add(uid)
        return result
    except FileNotFoundError:
        # A file disappearing during a scan is also a failed snapshot. Only an
        # absent directory represents an empty pool.
        if not Path(config.AUTH_DIR).exists():
            return set()
        raise WBGroupError('WB 账号目录正在变化，请刷新后重试') from None
    except (OSError, ValueError, TypeError) as exc:
        raise WBGroupError('无法完整读取 WB 默认账号池，已停止分组调用') from exc


def list_groups() -> list[dict]:
    return [dict(row) for row in db.query('''
        SELECT g.*,
          (SELECT COUNT(*) FROM wb_account_groups a WHERE a.group_id = g.id) AS account_count,
          (SELECT COUNT(*) FROM api_keys k WHERE k.wb_group_id = g.id) AS key_count
        FROM wb_groups g ORDER BY g.id
    ''')]


@locked
def save_group(name: str, group_id: int | None = None) -> dict:
    name = name.strip()
    if not name or len(name) > 64:
        raise ValueError('分组名称须为 1–64 个字符')
    try:
        if group_id is None:
            group_id = db.execute('INSERT INTO wb_groups(name, created_at) VALUES(?, ?)', (name, int(time.time())))
        else:
            require_group(group_id)
            db.execute('UPDATE wb_groups SET name = ? WHERE id = ?', (name, group_id))
    except sqlite3.IntegrityError as exc:
        raise ValueError('已存在同名 WB 分组') from exc
    accountcache.clear()
    return next(group for group in list_groups() if group['id'] == group_id)


@locked
def delete_group(group_id: int) -> None:
    require_group(group_id)
    if db.query_one('SELECT 1 FROM api_keys WHERE wb_group_id = ? LIMIT 1', (group_id,)):
        raise ValueError('该分组仍绑定密钥，请先修改或删除这些密钥')
    if db.query_one('SELECT 1 FROM wb_account_groups WHERE group_id = ? LIMIT 1', (group_id,)):
        raise ValueError('该分组仍有账号，请先移动账号')
    if any(gid == group_id and until > time.time() for gid, until in _pending.values()):
        raise ValueError('该分组有正在添加的账号，请等待登录完成或二维码过期')
    db.execute('DELETE FROM wb_groups WHERE id = ?', (group_id,))
    accountcache.clear()


def memberships() -> dict[str, int]:
    return {row['account_uid']: row['group_id'] for row in db.query('SELECT * FROM wb_account_groups')}


def annotate(accounts: list[dict]) -> None:
    groups = {row['account_uid']: (row['group_id'], row['name']) for row in db.query('''
        SELECT a.account_uid, a.group_id, g.name FROM wb_account_groups a
        JOIN wb_groups g ON g.id = a.group_id
    ''')}
    for account in accounts:
        account['wb_group_id'], account['wb_group_name'] = groups.get(account.get('uid'), (None, None))


def _set_membership(conn, uids: list[str], group_id: int | None) -> None:
    for uid in uids:
        if group_id is None:
            conn.execute('DELETE FROM wb_account_groups WHERE account_uid = ?', (uid,))
        else:
            conn.execute('INSERT INTO wb_account_groups(account_uid,group_id) VALUES(?,?) '
                         'ON CONFLICT(account_uid) DO UPDATE SET group_id=excluded.group_id', (uid, group_id))


@locked
def assign(account_uids: list[str], group_id: int | None) -> None:
    if group_id is not None:
        require_group(group_id)
    if (not isinstance(account_uids, list) or not account_uids or len(account_uids) > MAX_ACCOUNTS
            or any(not valid_uid(uid) for uid in account_uids)):
        raise ValueError('请选择 1–200 个有效的 WB 账号')
    uids = list(dict.fromkeys(account_uids))
    if not set(uids).issubset(actual_uids()):
        raise WBGroupError('存在不属于 WB 默认账号池的账号，请刷新后重试', 404)
    conn = db.connect()
    with conn:
        _set_membership(conn, uids, group_id)
    accountcache.clear()


@locked
def forget(uid: str) -> None:
    db.execute('DELETE FROM wb_account_groups WHERE account_uid = ?', (uid,))
    accountcache.clear()


@locked
def reserve_login(group_id: int | None, ttl: float) -> str:
    if group_id is not None:
        require_group(group_id)
    for state, (_, until) in list(_pending.items()):
        if until + ttl <= time.time():
            _pending.pop(state, None)
    ticket = 'pending:' + secrets.token_hex(16)
    _pending[ticket] = (group_id, time.time() + ttl)
    return ticket


@locked
def bind_login(ticket: str, state: str) -> None:
    _pending[state] = _pending.pop(ticket)


@locked
def release_login(state: str) -> None:
    _pending.pop(state, None)


@locked
def login_assignment(state: str):
    pending = _pending.get(state)
    return pending[0] if pending is not None else UNSET


def _restore_file(path: Path, original: bytes | None, stat) -> None:
    if original is None:
        path.unlink(missing_ok=True)
        return
    descriptor, temporary = tempfile.mkstemp(prefix='.wb-rollback-', dir=path.parent)
    try:
        with os.fdopen(descriptor, 'wb') as stream:
            stream.write(original)
            stream.flush()
            os.fsync(stream.fileno())
        if hasattr(os, 'chown'):
            os.chown(temporary, stat.st_uid, stat.st_gid)
        os.chmod(temporary, stat.st_mode & 0o777)
        os.utime(temporary, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _file_version(path: Path):
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size


@contextlib.contextmanager
def account_write(uid: str, directory: Path | None, group_id=UNSET):
    """Commit group membership with account publication, restoring files on failure.

    The shared DB lock excludes concurrent Manager group reads and deletion.
    The Go watcher is a separate process and can observe a newly published file;
    signed group requests only receive a committed membership snapshot.
    """
    if group_id is UNSET:
        yield directory
        return
    if not primary_directory(directory):
        raise ValueError('WB 逻辑分组仅用于默认账号池')
    from . import tencent
    from .filelock import file_lock
    if not isinstance(uid, str) or not _FILE_UID.fullmatch(uid):
        raise ValueError('账号 uid 形态异常')
    with db._lock:
        if group_id is not UNSET and group_id is not None:
            try:
                require_group(group_id)
            except ValueError as exc:
                raise WBGroupError(str(exc)) from exc
        base = Path(directory or config.AUTH_DIR)
        base.mkdir(parents=True, exist_ok=True)
        target = tencent.find_auth_file_for_uid(uid, base) or base / f'workbuddy-{uid}.json'
        with file_lock(target):
            if target.is_symlink():
                raise WBGroupError('WB 账号文件异常，请检查后重试')
            version = _file_version(target)
            original = target.read_bytes() if target.exists() else None
            stat = target.stat() if original is not None else None
            if _file_version(target) != version:
                raise WBGroupError('WB 账号文件正在更新，请稍后重试')
            # Writers work in a private directory so a partial import or failed
            # metadata update never publishes credentials or overwrites a refresh.
            with tempfile.TemporaryDirectory(prefix='.wb-account-', dir=base) as temporary:
                staged_dir = Path(temporary)
                staged = staged_dir / target.name
                if original is not None:
                    staged.write_bytes(original)
                    shutil.copystat(target, staged)
                    if hasattr(os, 'chown'):
                        os.chown(staged, stat.st_uid, -1)
                        try:
                            os.chown(staged, -1, stat.st_gid)
                        except PermissionError:
                            pass
                conn = db.connect()
                conn.execute('SAVEPOINT wb_account_write')
                published = None
                try:
                    _set_membership(conn, [uid], group_id)
                    yield staged_dir
                    if (_file_version(target) != version
                            or (target.read_bytes() if target.exists() else None) != original):
                        raise WBGroupError('WB 账号凭据刚被更新，已保留最新文件，请重试')
                    staged_bytes = staged.read_bytes()
                    os.replace(staged, target)
                    published = _file_version(target), staged_bytes
                    conn.execute('RELEASE SAVEPOINT wb_account_write')
                except BaseException:
                    conn.execute('ROLLBACK TO SAVEPOINT wb_account_write')
                    conn.execute('RELEASE SAVEPOINT wb_account_write')
                    if (published is not None and _file_version(target) == published[0]
                            and target.read_bytes() == published[1]):
                        _restore_file(target, original, stat)
                    raise
    accountcache.clear()


def scope_token(account_uids: list[str], secret: str, path: str, *, namespace: str,
                method: str = 'POST', now: int | None = None) -> str:
    if not account_uids or len(set(account_uids)) > MAX_ACCOUNTS or any(not valid_uid(uid) for uid in account_uids):
        raise WBGroupError('WB 分组包含无效的账号标识')
    payload = {'v': 1, 'at': int(time.time()) if now is None else now, 'method': method,
               'path': path, 'accounts': sorted(set(account_uids)), 'namespace': namespace}
    encoded = base64.urlsafe_b64encode(json.dumps(payload, ensure_ascii=False,
                                                 separators=(',', ':')).encode('utf-8')).rstrip(b'=')
    signature = hmac.new(secret.encode('utf-8'), b'wb-account-scope-v1.' + encoded, hashlib.sha256).digest()
    return (encoded + b'.' + base64.urlsafe_b64encode(signature).rstrip(b'=')).decode('ascii')


async def routing_headers(key: dict, upstream: dict, path: str, *, method: str = 'POST') -> dict:
    if key.get('wb_group_id') is None:
        return {}
    try:
        with db._lock:
            validate_key(str(key.get('platform') or 'wb'), key['wb_group_id'], upstream.get('id'))
            validate_upstream(upstream)
            members = {row['account_uid'] for row in db.query(
                'SELECT account_uid FROM wb_account_groups WHERE group_id = ?', (key['wb_group_id'],))}
            allowed = sorted(members & actual_uids())
        if not allowed:
            raise WBGroupError('该 WB 分组没有可用账号文件，请检查分组成员与默认账号池')
        if len(allowed) > MAX_ACCOUNTS:
            raise WBGroupError('单个 WB 分组最多支持 200 个账号，请拆分分组')
        secret = upstreamsvc.forward_api_key(upstream)
        if not secret:
            raise WBGroupError('WB 分组调用要求默认上游已配置 API 密钥')
    except WBGroupError:
        raise
    except (ValueError, sqlite3.Error) as exc:
        raise WBGroupError(str(exc) if isinstance(exc, ValueError) else '无法读取 WB 分组成员') from exc
    allow_digest = hashlib.sha256(json.dumps(allowed, separators=(',', ':')).encode()).hexdigest()
    identity = json.dumps([key.get('id'), key.get('created_at'), key['wb_group_id'], allow_digest],
                          separators=(',', ':')).encode()
    namespace = hmac.new(secret.encode(), b'wb-account-namespace-v1.' + identity, hashlib.sha256).hexdigest()
    from urllib.parse import urlsplit
    base = str(upstream['base_url']).rstrip('/')
    capability_path = urlsplit(base + SCOPE_PATH).path
    headers = {'Authorization': 'Bearer ' + secret, SCOPE_HEADER: scope_token(
        allowed, secret, capability_path, namespace=namespace, method='GET')}
    try:
        async with config.http_client(10, connect=3, proxy='', lane='wb-scope') as client:
            response = await client.get(base + SCOPE_PATH, headers=headers)
        capability = response.json()
        if (response.status_code != 200 or response.headers.get(SCOPE_HEADER) != 'v1'
                or not isinstance(capability, dict) or type(capability.get('version')) is not int
                or capability.get('version') != 1):
            raise ValueError('scope unavailable')
    except Exception as exc:
        raise WBGroupError('WB 分组组件未就绪，请更新默认 WB 上游的账号分组补丁') from exc
    actual_path = urlsplit(base + path).path
    return {SCOPE_HEADER: scope_token(allowed, secret, actual_path, namespace=namespace, method=method)}
