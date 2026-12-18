"""Private, bounded bridge to the official CodeArts service; never exports credentials."""
from __future__ import annotations

import asyncio
import datetime
import math
import re
import threading
import time
import uuid
import weakref
from urllib.parse import parse_qs, urlsplit

from .. import config, db, upstreamsvc
from . import modelcatalog, platforms

_cache: dict = {}
_cache_lock = threading.Lock()
_pending: dict[str, dict] = {}
# Matches the pinned official OAuth callback timeout; the UI must not promise 15 minutes.
LOGIN_SECONDS = 180
_checkin_lock = threading.Lock()
_schedule_lock = threading.Lock()
_ACCOUNT_CONTACTS_KEY = 'codearts_account_contacts'
_LIVE_SOURCES = ('file', 'env', 'runtime', 'memory')
_dedupe_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = weakref.WeakKeyDictionary()


def _get_dedupe_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _dedupe_locks.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _dedupe_locks[loop] = lock
    return lock


class CodeArtsError(Exception):
    def __init__(self, message: str, status: int = 502):
        super().__init__(message)
        self.status = status


def safe_error(raw: object) -> str:
    text = str(raw or 'CA 服务未给出详细原因')
    text = re.sub(r'https?://[^\s<>"\']+', '[链接已隐藏]', text)
    text = re.sub(r'(?i)(bearer\s+|(?:access|refresh)[_-]?token["\s:=]+|(?:api[_-]?key|secret|password|code|state)["\s:=]+)[^\s,;"\'}]+', r'\1[已隐藏]', text)
    text = re.sub(r'\b[A-Za-z0-9_-]{40,}\b', '[已隐藏]', text)
    return ' '.join(text.split())[:350]


async def rpc(method: str, payload: dict | None = None, *, timeout: int = 20):
    # This is an internal helper, never an arbitrary-RPC public endpoint.
    try:
        base, admin = platforms.codearts_connection()
    except ValueError as exc:
        raise CodeArtsError(str(exc), 503) from exc
    body = {'type': 'client-request', 'rpcId': uuid.uuid4().hex,
            'method': 'jet-hub', 'payload': {'method': method, 'payload': payload or {}}}
    try:
        async with config.http_client(timeout, connect=3, proxy='', lane='codearts-admin') as client:
            response = await client.post(base + '/api/jet-hub', json=body,
                                         headers={'Authorization': 'Bearer ' + admin})
        if response.status_code in (401, 403):
            raise CodeArtsError('CA 内部管理凭据失效，请检查服务配置', 503)
        if response.status_code != 200:
            raise CodeArtsError('CA 管理服务返回 HTTP ' + str(response.status_code))
        result = response.json().get('result')
        if not isinstance(result, dict) or result.get('ok') is not True:
            error = result.get('error') if isinstance(result, dict) else None
            detail = error.get('message') if isinstance(error, dict) else error
            raise CodeArtsError(safe_error(detail), 400 if isinstance(error, dict) and error.get('code') == 'bad-request' else 502)
        # Official mutation RPCs return undefined => value is omitted from JSON.
        return result.get('value')
    except CodeArtsError:
        raise
    except Exception as exc:
        raise CodeArtsError('无法连接 CA 服务，请检查 CodeArts 服务运行状态', 503) from exc


def invalidate_catalog() -> None:
    with _cache_lock:
        _cache.clear()


def cached_ids() -> set[str] | None:
    with _cache_lock:
        value = _cache.get('payload')
        if value is None or value.get('source') == 'none':
            return None
        return {m['id'] for m in value.get('models', [])}


def _seconds(value: object) -> int | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and 0 < value <= 8640000000000000:
        return int(value / 1000)
    return None


def _account(raw: dict) -> dict:
    expiration = _seconds(raw.get('expiresAt'))
    rates = raw.get('modelRateLimits') or {}
    if not isinstance(rates, dict):
        rates = {}
    return {
        'id': str(raw.get('id') or ''), 'platform': 'ca',
        'nickname': str(raw.get('nickname') or raw.get('id') or '')[:128],
        'phone': str(raw.get('phone') or raw.get('mobile') or '')[:32],
        'enabled': raw.get('enabled') is not False,
        'expires_at': expiration, 'is_expired': bool(expiration and expiration <= time.time()),
        'created_at': _seconds(raw.get('createdAt')),
        'last_used_at': _seconds(raw.get('lastUsedAt')),
        'refreshable': raw.get('refreshable') is True,
        'credential_status': ('available' if raw.get('source') in ('file', 'env', 'runtime', 'memory')
                              else 'pending' if str(raw.get('id')) in _pending else 'unknown'),
        'model_rate_limits': {('codearts/' + str(mid).removeprefix('codearts/')): _seconds(at)
                              for mid, at in rates.items() if isinstance(rates, dict)
                              and isinstance(at, (int, float)) and at > time.time() * 1000},
    }


def _account_contacts() -> dict[str, str]:
    value = db.get_setting(_ACCOUNT_CONTACTS_KEY, {}) or {}
    if not isinstance(value, dict):
        return {}
    return {str(account_id): str(phone)[:32]
            for account_id, phone in value.items()
            if phone and str(account_id).startswith('codearts-')}


def mask_phone(phone: str) -> str:
    digits = re.sub(r'\D', '', phone or '')
    if len(digits) <= 4:
        return '*' * len(digits)
    if len(digits) <= 7:
        return '*' * (len(digits) - 2) + digits[-2:]
    return digits[:3] + '****' + digits[-4:]


def _prune_pending() -> None:
    now = time.time()
    for aid, state in list(_pending.items()):
        if state.get('expires_at', 0) + 90 <= now:
            _pending.pop(aid, None)


def _account_sort_key(raw: dict, now: float) -> tuple[bool, bool, bool, int, int]:
    enabled = raw.get('enabled') is not False
    expires_sec = _seconds(raw.get('expiresAt')) or 0
    created_sec = _seconds(raw.get('createdAt')) or 0
    not_expired = expires_sec == 0 or expires_sec > now
    refreshable = raw.get('refreshable') is True
    return (enabled, not_expired, refreshable, expires_sec, created_sec)


def _row_nickname(raw: dict) -> str:
    aid = str(raw.get('id') or '')
    nick = str(raw.get('nickname') or '').strip()
    if not nick or nick == aid:
        return ''
    if raw.get('source') not in _LIVE_SOURCES and raw.get('expiresAt') is None:
        return ''
    return nick


async def _merge_duplicates_into(survivor_id: str, dup_rows: list[dict], *,
                                   explicit_group: bool = False,
                                   preferred_first_id: str | None = None) -> list[str]:
    from . import codearts_groups
    if not dup_rows:
        return []
    ordered = sorted(
        dup_rows,
        key=lambda r: (
            0 if str(r.get('id') or '') == preferred_first_id else 1,
            -(_seconds(r.get('createdAt')) or 0),
        ),
    )
    contacts = _account_contacts()
    notes = db.account_notes()
    groups = codearts_groups.memberships()

    contacts_dirty = False
    current_phone = contacts.get(survivor_id, '')
    current_note = notes.get(survivor_id, '')
    current_group = groups.get(survivor_id)

    deleted_ids: list[str] = []
    for old in ordered:
        old_id = str(old.get('id') or '')
        if not old_id or old_id == survivor_id:
            continue
        if not current_phone:
            candidate_phone = contacts.get(old_id) or str(old.get('phone') or old.get('mobile') or '')[:32]
            if candidate_phone:
                current_phone = candidate_phone
                contacts[survivor_id] = candidate_phone
                contacts_dirty = True
        if not current_note:
            candidate_note = notes.get(old_id, '')
            if candidate_note:
                current_note = candidate_note
                db.set_account_note(survivor_id, candidate_note)
        if not explicit_group and current_group is None:
            candidate_group = groups.get(old_id)
            if candidate_group is not None:
                try:
                    codearts_groups.assign([survivor_id], candidate_group)
                    current_group = candidate_group
                except ValueError:
                    pass
        try:
            await rpc('account.delete', {'accountId': old_id})
        except CodeArtsError:
            continue
        codearts_groups.assign([old_id], None)
        if contacts.pop(old_id, None) is not None:
            contacts_dirty = True
        if old_id in notes:
            db.delete_account_note(old_id)
        _pending.pop(old_id, None)
        deleted_ids.append(old_id)

    if contacts_dirty:
        db.set_setting(_ACCOUNT_CONTACTS_KEY, contacts)
    if deleted_ids:
        invalidate_catalog()
    return deleted_ids


async def _dedupe_existing_rows(rows: list[dict]) -> list[dict]:
    now = time.time()
    by_nickname: dict[str, list[dict]] = {}
    for raw in rows:
        if not isinstance(raw, dict) or raw.get('provider') != 'codearts':
            continue
        aid = str(raw.get('id') or '')
        if not aid or aid in _pending:
            continue
        nick = _row_nickname(raw)
        if nick:
            by_nickname.setdefault(nick, []).append(raw)

    dup_groups = [group for group in by_nickname.values() if len(group) > 1]
    if not dup_groups:
        return rows

    async with _get_dedupe_lock():
        removed: set[str] = set()
        for group in dup_groups:
            ranked = sorted(group, key=lambda r: _account_sort_key(r, now), reverse=True)
            survivor_id = str(ranked[0].get('id') or '')
            removed.update(await _merge_duplicates_into(survivor_id, ranked[1:]))
        if not removed:
            return rows
        return [r for r in rows if not (isinstance(r, dict) and str(r.get('id') or '') in removed)]


async def _dedupe_after_login(account_id: str, *, replace_account_id: str | None = None,
                              explicit_group: bool = False) -> None:
    try:
        rows: list[dict] = []
        target_row: dict | None = None
        for attempt in range(5):
            value = await rpc('account.list', {'provider': 'codearts'})
            candidate_rows = (value or {}).get('accounts')
            if not isinstance(candidate_rows, list):
                return
            rows = [r for r in candidate_rows if isinstance(r, dict) and r.get('provider') == 'codearts']
            target_row = next((r for r in rows if str(r.get('id') or '') == account_id), None)
            if target_row and _row_nickname(target_row):
                break
            if attempt < 4:
                await asyncio.sleep(0.15)
        if not target_row:
            return
        new_nick = _row_nickname(target_row)
        dups: list[dict] = []
        for raw in rows:
            old_id = str(raw.get('id') or '')
            if not old_id or old_id == account_id or old_id in _pending:
                continue
            old_nick = _row_nickname(raw)
            same_user = bool(new_nick and old_nick == new_nick)
            explicit_target = bool(
                replace_account_id
                and old_id == replace_account_id
                and (not new_nick or not old_nick or old_nick == new_nick)
            )
            if same_user or explicit_target:
                dups.append(raw)
        if dups:
            async with _get_dedupe_lock():
                await _merge_duplicates_into(
                    account_id,
                    dups,
                    explicit_group=explicit_group,
                    preferred_first_id=replace_account_id,
                )
    except Exception:
        return


async def accounts() -> list[dict]:
    from . import codearts_groups
    _prune_pending()
    snapshot = codearts_groups.memberships()
    value = await rpc('account.list', {'provider': 'codearts'})
    rows = (value or {}).get('accounts')
    if not isinstance(rows, list):
        raise CodeArtsError('CA 账号列表格式异常，请检查官方服务版本')
    rows = await _dedupe_existing_rows(rows)
    present = {str(a['id']) for a in rows if isinstance(a, dict)
               and a.get('provider') == 'codearts' and a.get('id')}
    codearts_groups.prune_missing(snapshot, present | set(_pending))
    groups = codearts_groups.memberships()
    contacts = _account_contacts()
    notes = db.account_notes()
    live = present | set(_pending)
    stale_contacts = set(contacts) - live
    if stale_contacts:
        for account_id in stale_contacts:
            contacts.pop(account_id, None)
        db.set_setting(_ACCOUNT_CONTACTS_KEY, contacts)
    for account_id in list(notes):
        if account_id.startswith('codearts-') and account_id not in live:
            db.delete_account_note(account_id)
            notes.pop(account_id, None)
    out = []
    for raw in rows:
        if not isinstance(raw, dict) or raw.get('provider') != 'codearts':
            continue
        account_id = str(raw.get('id'))
        if (_pending.get(account_id, {}).get('cancelled')
                and raw.get('source') not in ('file', 'env', 'runtime', 'memory')):
            continue
        account = _account(raw)
        account['phone'] = contacts.get(account_id) or account['phone']
        account['note'] = notes.get(account_id, '')
        account['group_id'] = groups.get(account_id)
        out.append(account)
    return out


async def require_account(account_id: str, *, allow_pending: bool = False) -> None:
    if not account_id.startswith('codearts-'):
        raise CodeArtsError('该账号不属于 CA 平台', 400)
    current = time.time()
    if allow_pending and _pending.get(account_id, {}).get('expires_at', 0) > current:
        return
    if not any(a['id'] == account_id for a in await accounts()):
        raise CodeArtsError('CA 账号不存在或登录已经结束', 404)


async def start_login(group_id: int | None = None, *, replace_account_id: str | None = None) -> dict:
    from . import codearts_groups
    if group_id is not None:
        codearts_groups.require_group(group_id)
    if replace_account_id is not None:
        await require_account(replace_account_id)
    _prune_pending()
    # Supported official preference; headless server never tries to open a browser.
    await rpc('loginPreferences.setEnabled', {'enabled': False})
    started_at = time.time()
    value = await rpc('account.create', {'provider': 'codearts'}, timeout=35)
    aid = str((value or {}).get('accountId') or '')
    login_url = str((value or {}).get('loginUrl') or '')
    parsed = urlsplit(login_url)
    if not aid.startswith('codearts-') or parsed.scheme != 'https' or not (
        parsed.hostname and (parsed.hostname == 'huaweicloud.com' or parsed.hostname.endswith('.huaweicloud.com'))
    ):
        raise CodeArtsError('CA 授权链接格式异常，请检查官方服务版本')
    expires_at = int(started_at + LOGIN_SECONDS)
    _pending[aid] = {
        'expires_at': expires_at,
        'cancelled': False,
        'submitted': False,
        'lock': asyncio.Lock(),
        'replace_account_id': replace_account_id,
        'explicit_group': group_id is not None,
    }
    if group_id is not None:
        try:
            codearts_groups.assign([aid], group_id)
        except ValueError as exc:
            await cancel_login(aid)
            raise CodeArtsError(str(exc), 409) from exc
    invalidate_catalog()
    return {'account_id': aid, 'login_url': login_url, 'expires_at': expires_at}


async def poll_login(account_id: str) -> dict:
    if not account_id.startswith('codearts-'):
        raise CodeArtsError('该账号不属于 CA 平台', 400)
    if account_id not in _pending:
        await require_account(account_id)
    value = await rpc('login.poll', {'accountId': account_id}) or {}
    out = {'done': value.get('done') is True, 'success': value.get('success') is True}
    if value.get('error'):
        out['error'] = safe_error(value['error'])
    if out['done']:
        pending_info = _pending.pop(account_id, None) or {}
        if out['success']:
            await _dedupe_after_login(
                account_id,
                replace_account_id=pending_info.get('replace_account_id'),
                explicit_group=bool(pending_info.get('explicit_group')),
            )
        invalidate_catalog()
    elif account_id not in _pending:
        raise CodeArtsError('本轮授权已结束或面板已重启，请重新添加 CA 账号', 409)
    elif _pending[account_id]['expires_at'] <= time.time() and not _pending[account_id]['submitted']:
        out.update(done=True, success=False, error='本轮授权已超时，请重新生成授权链接')
        _pending.pop(account_id, None)
    return out


async def submit_callback(account_id: str, callback_url: str) -> dict:
    if not account_id.startswith('codearts-'):
        raise CodeArtsError('该账号不属于 CA 平台', 400)
    pending = _pending.get(account_id)
    if pending is None or pending['cancelled'] or pending['expires_at'] <= time.time():
        raise CodeArtsError('本轮授权已结束或面板已重启，请重新添加 CA 账号', 409)
    try:
        parsed = urlsplit(callback_url.strip())
        port = parsed.port
        params = parse_qs(parsed.query)
    except ValueError as exc:
        raise CodeArtsError('回调链接格式不正确，请复制浏览器地址栏的完整地址', 400) from exc
    if (parsed.scheme != 'http' or parsed.hostname not in ('127.0.0.1', 'localhost', '::1')
            or parsed.username or parsed.password or not port or parsed.fragment):
        raise CodeArtsError('请粘贴华为授权后地址栏中的完整 localhost／127.0.0.1 回调链接', 400)
    if not any(value.strip() for key in ('code', 'secret') for value in params.get(key, [])):
        raise CodeArtsError('回调链接缺少授权参数，请复制地址栏中的完整链接', 400)
    # Huawei supports code-only OAuth and secret-based fallback callbacks. The
    # official receiver validates the path and uses the original PKCE/DPoP flow;
    # imposing an extra state parameter here rejects valid Huawei callbacks.
    async with pending['lock']:
        if pending['cancelled'] or _pending.get(account_id) is not pending:
            raise CodeArtsError('本轮授权已结束，请重新添加 CA 账号', 409)
        if pending['submitted']:
            return {'accepted': True}
        value = await rpc('account.submitCallback', {'accountId': account_id, 'callbackUrl': callback_url.strip()})
        pending['submitted'] = (value or {}).get('accepted') is True
        return {'accepted': pending['submitted']}


async def cancel_login(account_id: str) -> dict:
    if not account_id.startswith('codearts-'):
        raise CodeArtsError('该账号不属于 CA 平台', 400)
    pending = _pending.get(account_id)
    if pending is None:
        return {'ok': True, 'preserved': True}
    async with pending['lock']:
        pending['cancelled'] = True
    # The official service has no atomic CA cancel RPC. account.delete can race
    # credential exchange and erase a completed account, so leave timeout cleanup
    # to the official flow. Already accepted authorizations may still finish.
    value = await rpc('login.poll', {'accountId': account_id}) or {}
    if value.get('done') is True:
        _pending.pop(account_id, None)
        invalidate_catalog()
    return {'ok': True, 'preserved': value.get('success') is True}


async def update_account(account_id: str, patch: dict) -> dict:
    await require_account(account_id)
    patch = dict(patch)
    phone_changed = 'phone' in patch
    phone = str(patch.pop('phone', None) or '').strip()
    note_changed = 'note' in patch
    note = ' '.join(str(patch.pop('note', None) or '').split())[:100]
    if patch:
        await rpc('account.update', {'accountId': account_id, 'patch': patch})
        invalidate_catalog()
    if phone_changed:
        contacts = _account_contacts()
        if phone:
            contacts[account_id] = phone[:32]
        else:
            contacts.pop(account_id, None)
        db.set_setting(_ACCOUNT_CONTACTS_KEY, contacts)
    if note_changed:
        if note:
            db.set_account_note(account_id, note)
        else:
            db.delete_account_note(account_id)
    return {'ok': True}


async def delete_account(account_id: str) -> dict:
    await require_account(account_id)
    await rpc('account.delete', {'accountId': account_id})
    from . import codearts_groups
    codearts_groups.assign([account_id], None)
    contacts = _account_contacts()
    if contacts.pop(account_id, None) is not None:
        db.set_setting(_ACCOUNT_CONTACTS_KEY, contacts)
    db.delete_account_note(account_id)
    _pending.pop(account_id, None)
    invalidate_catalog()
    return {'ok': True}


async def refresh_account(account_id: str) -> dict:
    await require_account(account_id)
    value = await rpc('account.refresh', {'accountId': account_id}, timeout=45)
    if not (value or {}).get('success'):
        raise CodeArtsError('CA 账号续期未成功，请重新授权')
    invalidate_catalog()
    return {'ok': True}


def _number(value: object) -> int | float | None:
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else None


def _text(value: object, limit: int = 128) -> str:
    return safe_error(value)[:limit] if value else ''


def _balance(value: object) -> dict | None:
    if not isinstance(value, dict) or _number(value.get('total')) is None:
        return None
    packages = []
    for raw in value.get('packages') or []:
        if not isinstance(raw, dict):
            continue
        packages.append({
            'name': _text(raw.get('name')), 'unit': 'token' if raw.get('unit') == 'token' else 'credit',
            'remaining': _number(raw.get('remaining')), 'total': _number(raw.get('total')),
            'used': _number(raw.get('used')), 'active': raw.get('active') is True,
            'expires_at': _seconds(raw.get('deductionEndTime')),
            'expired_time': _text(raw.get('expiredTime')),
            'expiring_remaining': _number(raw.get('expiringRemaining')),
            'expiry_note': _text(raw.get('expiryNote'), 300),
        })
    return {'total': _number(value.get('total')), 'expired_total': _number(value.get('expiredTotal')),
            'expiring_total': _number(value.get('expiringTotal')), 'packages': packages}


async def credits(force: bool = False) -> dict:
    value = await rpc('credits.balances', {'provider': 'codearts', 'force': force}, timeout=90)
    if not isinstance(value, dict) or not isinstance(value.get('accounts'), list):
        raise CodeArtsError('CA 积分响应格式异常，请刷新重试')
    rows = []
    for raw in value['accounts']:
        if not isinstance(raw, dict) or not str(raw.get('accountId', '')).startswith('codearts-'):
            continue
        balance = _balance(raw.get('balance'))
        rows.append({'account_id': raw['accountId'], 'nickname': _text(raw.get('nickname')),
                     'balance': balance, 'error': _text(raw.get('error'), 350) or ('' if balance is not None else '积分尚未获取，请刷新重试'),
                     'checkin': _latest_account_checkin(raw['accountId'])})
    available = [row['balance']['total'] for row in rows if row['balance'] is not None]
    return {'platform': 'ca', 'accounts': rows, 'total': sum(available) if available else None,
            'known_accounts': len(available), 'unknown_accounts': len(rows) - len(available),
            'from_cache': value.get('fromCache') is True, 'checked_at': int(time.time())}


def _claim_row(raw: object) -> dict | None:
    if not isinstance(raw, dict) or not str(raw.get('accountId', '')).startswith('codearts-'):
        return None
    outcome = raw.get('outcome') or {}
    if not isinstance(outcome, dict):
        outcome = {}
    kind = outcome.get('kind')
    if kind not in ('claimed', 'already-claimed', 'inactive', 'failed'):
        kind = 'failed'
    return {'account_id': raw['accountId'], 'nickname': _text(raw.get('nickname')), 'kind': kind,
            'credit': _number(outcome.get('credit')), 'message': _text(outcome.get('message'), 350),
            'action_required': outcome.get('actionRequired') is True,
            'covers_today': outcome.get('coversToday') is not False}


def _today() -> str:
    return datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).strftime('%Y-%m-%d')


def _latest_account_checkin(account_id: str) -> dict | None:
    value = db.get_setting('codearts_last_checkin', {}) or {}
    if not isinstance(value, dict) or value.get('date') != _today():
        return None
    rows = [r for r in value.get('results', []) if isinstance(r, dict) and r.get('account_id') == account_id]
    if not rows:
        return None
    row = rows[-1]
    return {'kind': row.get('kind'), 'credit': row.get('credit'), 'message': _text(row.get('message'), 350),
            'covers_today': row.get('covers_today') is True, 'at': value.get('checked_at')}


async def checkin() -> dict:
    if not _checkin_lock.acquire(blocking=False):
        raise CodeArtsError('CA 签到正在执行，请稍后查看结果', 409)
    try:
        value = await rpc('credits.claimAll', {'provider': 'codearts'}, timeout=120)
        if not isinstance(value, dict) or not isinstance(value.get('results'), list):
            raise CodeArtsError('CA 签到响应格式异常，请刷新重试')
        rows = [row for raw in value['results'] if (row := _claim_row(raw)) is not None]
        summary = value.get('summary') if isinstance(value.get('summary'), dict) else {}
        result = {'platform': 'ca', 'date': _today(), 'checked_at': int(time.time()), 'results': rows,
                  'summary': {'claimed': _number(summary.get('claimed')),
                              'already_claimed': _number(summary.get('alreadyClaimed')),
                              'inactive': _number(summary.get('inactive')), 'failed': _number(summary.get('failed')),
                              'total_credit': _number(summary.get('totalCredit'))}}
        db.set_setting('codearts_last_checkin', result)
        return result
    finally:
        _checkin_lock.release()


def _auto_checkin(value: object) -> dict:
    raw = value.get('autoCheckin') if isinstance(value, dict) else None
    if not isinstance(raw, dict):
        raise CodeArtsError('CA 自动签到状态响应异常')
    channel = next((row for row in raw.get('channels', []) if isinstance(row, dict)
                    and row.get('provider') == 'codearts'), {})
    return {'platform': 'ca', 'enabled': raw.get('enabled') is True,
            'times': [v for v in raw.get('times', []) if isinstance(v, str) and re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', v)],
            'timezone': 'Asia/Shanghai', 'jitter_minutes': _number(raw.get('jitterMinutes')),
            'next_run_at': _seconds(raw.get('nextRunAt')), 'running': raw.get('running') is True,
            'last_at': _seconds(raw.get('lastAt')) if channel else None,
            'last_result': _text(channel.get('text'), 350),
            'pending': bool(raw.get('pendingSlot')) and bool(channel)}


async def auto_checkin(patch: dict | None = None) -> dict:
    if not patch:
        return _auto_checkin(await rpc('usage.autoCheckin'))
    if not _schedule_lock.acquire(blocking=False):
        raise CodeArtsError('自动签到设置正在保存，请稍后重试', 409)
    try:
        settings = {target: patch[source] for source, target in [('times', 'times'), ('jitter_minutes', 'jitterMinutes')]
                    if source in patch}
        # Upstream explicitly forbids mixing schedule fields and enabled in one RPC.
        if settings:
            value = await rpc('usage.autoCheckin', settings)
        if 'enabled' in patch:
            value = await rpc('usage.autoCheckin', {'enabled': patch['enabled']})
        return _auto_checkin(value)
    finally:
        _schedule_lock.release()


async def catalog(force: bool = False) -> dict:
    now = time.time()
    with _cache_lock:
        if not force and _cache.get('until', 0) > now:
            return {**_cache['payload'], 'cached': True, 'cache_age': int(now - _cache['at'])}
    try:
        upstream = upstreamsvc.resolve_for_key({'platform': 'ca'})
        async with config.http_client(25, connect=3, proxy='', lane='codearts-models') as client:
            response = await client.get(upstream['base_url'] + '/v1/models',
                                        headers={'Authorization': 'Bearer ' + upstreamsvc.forward_api_key(upstream)})
        if response.status_code != 200:
            raise CodeArtsError('CA 模型目录返回 HTTP ' + str(response.status_code))
        data = response.json().get('data')
        if not isinstance(data, list):
            raise CodeArtsError('CA 模型目录格式异常')
        details = await rpc('model.list', {'provider': 'codearts'})
        detail_map = {str(m.get('id')).removeprefix('codearts/'): m
                      for m in (details or {}).get('models', []) if isinstance(m, dict)}
        models = []
        for row in data:
            if not isinstance(row, dict) or not isinstance(row.get('id'), str) or not row['id'].startswith('codearts/'):
                continue
            mid = row['id']
            detail = detail_map.get(mid.removeprefix('codearts/'), {})
            if detail.get('disabled') or detail.get('dead'):
                continue
            reasoning = row.get('reasoning') if isinstance(row.get('reasoning'), dict) else {}
            declared = reasoning.get('efforts') or []
            efforts = reasoning.get('openai_efforts') or [v.get('canonical') or v.get('id') for v in declared if isinstance(v, dict)]
            default = reasoning.get('default') or ''
            default = next((v.get('canonical') or v.get('id') for v in declared
                            if isinstance(v, dict) and v.get('id') == default), default)
            inputs = row.get('input')
            models.append({
                'id': mid, 'platform': 'ca', 'name': detail.get('name') or row.get('name') or mid,
                'context_length': row.get('context_window') or row.get('context_length') or 0,
                'max_output_tokens': row.get('max_output_tokens') or row.get('max_tokens') or 0,
                'description': detail.get('description') or row.get('description') or '',
                'efforts': [str(v) for v in efforts if v], 'default_effort': default,
                'supports_reasoning': bool(efforts),
                'supports_tool_call': row.get('supports_tool_call'),
                'supports_images': 'image' in inputs if isinstance(inputs, list) else None,
                'native_modality': 'multimodal' if isinstance(inputs, list) and 'image' in inputs else 'text' if isinstance(inputs, list) and inputs else 'unknown',
                'native_modality_source': 'CodeArts 官方网关' if isinstance(inputs, list) and inputs else '',
                'credits': row.get('credits') or '', 'vendor': 'Huawei CodeArts',
                'tags': ['free'] if detail.get('isFree') or detail.get('free') else [],
                'series': modelcatalog.series_of(mid.removeprefix('codearts/')),
            })
        errors = [] if models else ['请先添加并启用一个华为云 CodeArts 账号，再刷新模型目录']
        payload = {'models': models, 'platform': 'ca', 'source': 'codearts',
                   'source_label': 'CodeArts 官方网关模型目录', 'via': 'codearts2api',
                   'errors': errors, 'cached': False, 'cache_age': 0}
    except Exception as exc:
        payload = {'models': [], 'platform': 'ca', 'source': 'none', 'source_label': 'CA 模型目录暂不可用',
                   'via': 'codearts2api', 'errors': [safe_error(str(exc))], 'cached': False, 'cache_age': 0}
    payload['summary'] = modelcatalog.summarize(payload['models'])
    with _cache_lock:
        _cache.update(payload=payload, at=now, until=now + (300 if payload['models'] else 15))
    return payload


def fetch_ids_blocking() -> set[str]:
    return {m['id'] for m in asyncio.run(catalog()).get('models', [])}
