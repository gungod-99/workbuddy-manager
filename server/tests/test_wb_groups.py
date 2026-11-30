"""Logical WB groups restrict existing runtime pools without moving credentials."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
from pathlib import Path
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

import httpx
import pytest

from server import config, db, keysvc, upstreamsvc
from server.routers import accounts, gateway
from server.services import accountcache, tap, tencent, wb_groups
from server.tests.test_codearts_platform import context, create, install_transport, request_body


SECRET = 'wb-runtime-sentinel'
USER = {'username': 'admin', 'role': 'admin'}


@pytest.fixture
def wb_context(context, tmp_path, monkeypatch):
    auth_dir = tmp_path / 'auths'
    auth_dir.mkdir()
    monkeypatch.setattr(config, 'AUTH_DIR', auth_dir)
    monkeypatch.setattr(config, 'WB2API_BASE', 'http://127.0.0.1:7863')
    monkeypatch.setattr(config, 'upstream_api_key', lambda: SECRET)
    monkeypatch.setattr(accounts.reload, 'request_reload_or_restart', mock.Mock())
    monkeypatch.setattr(accounts.reload, 'request_restart', mock.Mock())
    monkeypatch.setattr(accounts, '_schedule_revive_after_login', mock.Mock())
    monkeypatch.setattr(accounts.wb2api, 'get_status', mock.AsyncMock(return_value={'connected': False}))
    wb_groups._pending.clear()
    accountcache.clear()
    for name in ('_login_polls', '_login_tasks', '_login_regions', '_login_owner',
                 '_login_targets', '_login_ready', '_provisioned_states'):
        getattr(accounts, name).clear()
    yield {**context, 'auth_dir': auth_dir}
    wb_groups._pending.clear()
    accountcache.clear()
    for name in ('_login_polls', '_login_tasks', '_login_regions', '_login_owner',
                 '_login_targets', '_login_ready', '_provisioned_states'):
        getattr(accounts, name).clear()


def document(uid, token='old-token'):
    return {'account': {'uid': uid, 'nickname': uid},
            'auth': {'accessToken': token, 'refreshToken': 'rt', 'expiresAt': 4102444800,
                     'realm': 'cn', 'domain': 'copilot.tencent.com'}}


def write_account(ctx, uid, *, filename=None, disabled=False):
    name = filename or f'workbuddy-{uid}.json'
    if disabled:
        name += '.disabled'
    path = ctx['auth_dir'] / name
    path.write_text(json.dumps(document(uid)), encoding='utf-8')
    return path


def ready(uid, token='new-token'):
    return {'status': 'ready', 'uid': uid, 'nickname': uid, 'access_token': token,
            'refresh_token': 'new-rt', 'expires_at': 4102444800, 'realm': 'cn',
            'domain': 'copilot.tencent.com'}


def grouped_key(ctx, *uids, name='restricted'):
    gid = wb_groups.save_group(name)['id']
    if uids:
        wb_groups.assign(list(uids), gid)
    return create(ctx['client'], 'wb', wb_group_id=gid)


def decode_scope(token, secret=SECRET):
    encoded, signature = token.split('.')
    expected = hmac.new(secret.encode(), b'wb-account-scope-v1.' + encoded.encode(), hashlib.sha256).digest()
    assert hmac.compare_digest(base64.urlsafe_b64decode(signature + '=='), expected)
    return json.loads(base64.urlsafe_b64decode(encoded + '=='))


def transport(monkeypatch, *, capability='ok', handler=None):
    def reply(request):
        if request.url.path == wb_groups.SCOPE_PATH:
            if capability == 'exception':
                raise httpx.ConnectError('unavailable', request=request)
            if capability == '404':
                return httpx.Response(404)
            if capability == 'malformed':
                return httpx.Response(200, text='bad', headers={wb_groups.SCOPE_HEADER: 'v1'})
            return httpx.Response(200, json={'version': True if capability == 'boolean' else 1},
                                  headers={} if capability == 'header' else {wb_groups.SCOPE_HEADER: 'v1'})
        if handler:
            return handler(request)
        if request.url.path == '/v1/models':
            return httpx.Response(200, json={'object': 'list', 'data': [{'id': 'glm-5.2'}]})
        body = json.loads(request.content)
        if request.url.path == '/v1/tools/search':
            return httpx.Response(200, json={'results': []})
        usage = {'prompt_tokens': 2, 'completion_tokens': 3, 'total_tokens': 5}
        if body.get('stream'):
            chunk = {'id': 'chatcmpl-scoped', 'model': body['model'], 'choices': [
                {'index': 0, 'delta': {'content': 'within group'}, 'finish_reason': 'stop'}], 'usage': usage}
            return httpx.Response(200, content=('data: ' + json.dumps(chunk) + '\n\ndata: [DONE]\n\n').encode(),
                                  headers={'content-type': 'text/event-stream'})
        return httpx.Response(200, json={'id': 'chatcmpl-scoped', 'model': body['model'], 'choices': [
            {'index': 0, 'message': {'role': 'assistant', 'content': 'within group'}, 'finish_reason': 'stop'}],
            'usage': usage})
    return install_transport(monkeypatch, reply, capability=False)


def invoke(ctx, key, route='/v1/chat/completions', *, stream=False, headers=None):
    headers = {'Authorization': 'Bearer ' + key['key'], **(headers or {})}
    if route == '/v1/models':
        return ctx['client'].get(route, headers=headers)
    return ctx['client'].post(route, headers=headers, json=request_body('glm-5.2', route, stream=stream))


def test_group_lifecycle_and_uid_membership(wb_context):
    c = wb_context['client']
    one = write_account(wb_context, 'one')
    two = write_account(wb_context, 'two', disabled=True)
    assert c.post('/api/wb/groups', json={'name': '   '}).status_code == 400
    group = c.post('/api/wb/groups', json={'name': ' Team '}).json()
    gid = group['id']
    assert group['name'] == 'Team' and group['account_count'] == group['key_count'] == 0
    assert c.post('/api/wb/groups', json={'name': 'Team'}).status_code == 400
    assert c.patch(f'/api/wb/groups/{gid}', json={'name': 'Team A'}).json()['name'] == 'Team A'
    path = '/api/wb/accounts/group'
    assert c.put(path, json={'account_uids': ['one', 'missing'], 'group_id': gid}).status_code == 404
    assert wb_groups.memberships() == {}
    assert c.put(path, json={'account_uids': ['one', 'two', 'one'], 'group_id': gid}).status_code == 200
    assert wb_groups.memberships() == {'one': gid, 'two': gid}
    key = create(c, 'wb', wb_group_id=gid)
    assert keysvc.resolve(key['key'])['wb_group_id'] == gid
    group = c.get('/api/wb/groups').json()['groups'][0]
    assert group['account_count'] == 2 and group['key_count'] == 1
    assert one.exists() and two.exists() and len(list(wb_context['auth_dir'].iterdir())) == 2
    assert c.delete(f'/api/wb/groups/{gid}').status_code == 409
    assert c.put(path, json={'account_uids': ['one', 'two']}).status_code == 200
    assert c.delete(f'/api/wb/groups/{gid}').status_code == 409
    assert c.patch(f"/api/keys/{key['id']}", json={'platform': 'ca'}).json()['wb_group_id'] is None
    assert c.delete(f'/api/wb/groups/{gid}').status_code == 200


@pytest.mark.parametrize('bad', [0, -1, True, '1', 99999])
def test_group_key_validation_rejects_invalid_ids(wb_context, bad):
    c = wb_context['client']
    assert c.post('/api/keys', json={'name': 'bad', 'wb_group_id': bad}).status_code in (400, 422)


def test_key_upstream_binding_only_allows_default_pool_and_validates_edits(wb_context):
    c = wb_context['client']
    gid = wb_groups.save_group('same-pool')['id']
    assert c.post('/api/keys', json={'name': 'wrong', 'platform': 'ca', 'wb_group_id': gid}).status_code == 400
    assert c.post('/api/keys', json={'name': 'wrong', 'upstream_id': wb_context['wb']['id'],
                                   'wb_group_id': gid}).status_code == 400
    alias = upstreamsvc.create_upstream('alias', config.WB2API_BASE + '/', '')
    key = create(c, 'wb', upstream_id=alias['id'], wb_group_id=gid)
    assert key['upstream_id'] == alias['id']
    response = c.patch(f"/api/keys/{key['id']}", json={'upstream_id': wb_context['wb']['id']})
    assert response.status_code == 400
    assert keysvc.get_key(key['id'])['upstream_id'] == alias['id']
    with pytest.raises(ValueError):
        keysvc.update_key(key['id'], {'upstream_id': wb_context['wb']['id']})
    upstreamsvc.update_upstream(alias['id'], {'enabled': False})
    assert c.post('/api/keys', json={'name': 'disabled', 'upstream_id': alias['id'],
                                   'wb_group_id': gid}).status_code == 400


@pytest.mark.parametrize('uid', ['用户-一/opaque', 'x' * 256, ' spaced identity ', '😀-uid'])
def test_existing_runtime_uids_match_go_contract_without_becoming_filenames(wb_context, uid):
    write_account(wb_context, uid, filename='workbuddy-existing.json')
    group = wb_groups.save_group('wide uid')['id']
    wb_groups.assign([uid], group)
    assert wb_groups.actual_uids() == {uid}
    assert wb_groups.memberships() == {uid: group}
    scope = decode_scope(wb_groups.scope_token([uid], SECRET, '/v1/models', namespace='a' * 64, method='GET'))
    assert scope['accounts'] == [uid]
    with pytest.raises(ValueError):
        with wb_groups.account_write(uid, wb_context['auth_dir'], group):
            raise AssertionError('unsafe UID should never reach file writer')


@pytest.mark.parametrize('uid', ['', 'x' * 257, 'line\nbreak', 'null\x00uid', '\ud800'])
def test_invalid_runtime_identity_fails_closed(wb_context, uid):
    write_account(wb_context, uid, filename='workbuddy-invalid.json')
    assert not wb_groups.valid_uid(uid)
    with pytest.raises(wb_groups.WBGroupError):
        wb_groups.actual_uids()


def test_legacy_top_level_uid_fallback(wb_context):
    (wb_context['auth_dir'] / 'workbuddy-legacy.json').write_text(json.dumps({'uid': 'legacy'}))
    assert wb_groups.actual_uids() == {'legacy'}


@pytest.mark.parametrize('route', ['/v1/chat/completions', '/v2/chat/completions', '/v1/responses', '/v1/messages'])
@pytest.mark.parametrize('stream', [False, True])
def test_all_inference_protocols_sign_actual_method_path_and_ignore_client_scope(wb_context, monkeypatch, route, stream):
    write_account(wb_context, 'in')
    write_account(wb_context, 'disabled', disabled=True)
    write_account(wb_context, 'out')
    key = grouped_key(wb_context, 'in', 'disabled')
    sent = transport(monkeypatch)
    response = invoke(wb_context, key, route, stream=stream, headers={wb_groups.SCOPE_HEADER: 'forged-outside'})
    assert response.status_code == 200, response.text
    assert 'within group' in response.text
    expected = route if route.startswith('/v2/') else '/v1/chat/completions'
    assert [(r.method, r.url.path) for r in sent] == [('GET', wb_groups.SCOPE_PATH), ('POST', expected)]
    for request in sent:
        scope = decode_scope(request.headers[wb_groups.SCOPE_HEADER])
        assert scope['accounts'] == ['disabled', 'in']
        assert scope['path'] == request.url.path and scope['method'] == request.method
        assert scope['v'] == 1 and abs(scope['at'] - time.time()) < 10
        assert len(scope['namespace']) == 64
    assert sent[-1].headers['authorization'] == 'Bearer ' + SECRET
    assert SECRET not in response.text


@pytest.mark.parametrize('route', ['/v1/models', '/v1/tools/search'])
def test_models_and_search_are_scoped(wb_context, monkeypatch, route):
    write_account(wb_context, 'in')
    key = grouped_key(wb_context, 'in')
    sent = transport(monkeypatch)
    response = invoke(wb_context, key, route)
    assert response.status_code == 200, response.text
    scope = decode_scope(sent[-1].headers[wb_groups.SCOPE_HEADER])
    assert scope['accounts'] == ['in'] and scope['path'] == route
    assert scope['method'] == ('GET' if route == '/v1/models' else 'POST')


@pytest.mark.parametrize('route', ['/v1/chat/completions', '/v2/chat/completions', '/v1/responses',
                                   '/v1/messages', '/v1/models', '/v1/tools/search'])
def test_unbound_keys_keep_original_full_pool_protocol(wb_context, monkeypatch, route):
    key = create(wb_context['client'], 'wb')
    sent = transport(monkeypatch)
    monkeypatch.setattr(gateway.modelcatalog, 'catalog', mock.AsyncMock(return_value={}))
    assert invoke(wb_context, key, route).status_code == 200
    assert len(sent) == 1 and sent[0].url.path != wb_groups.SCOPE_PATH
    assert wb_groups.SCOPE_HEADER not in sent[0].headers


@pytest.mark.parametrize('failure', ['empty', 'missing', 'unreadable', 'removed-file', 'wrong-upstream',
                                     '404', 'header', 'boolean', 'malformed', 'exception'])
@pytest.mark.parametrize('route', ['/v1/chat/completions', '/v1/responses', '/v1/messages',
                                   '/v1/models', '/v1/tools/search'])
def test_scope_failures_never_send_inference_or_use_another_pool(wb_context, monkeypatch, failure, route):
    path = write_account(wb_context, 'in')
    key = grouped_key(wb_context, 'in')
    gid = key['wb_group_id']
    if failure == 'empty':
        wb_groups.assign(['in'], None)
    elif failure == 'missing':
        db.execute('DELETE FROM wb_groups WHERE id = ?', (gid,))
    elif failure == 'unreadable':
        path.write_text('{broken')
    elif failure == 'removed-file':
        path.unlink()
    elif failure == 'wrong-upstream':
        db.execute('UPDATE api_keys SET upstream_id=? WHERE id=?', (wb_context['wb']['id'], key['id']))
    sent = transport(monkeypatch, capability=failure)
    response = invoke(wb_context, key, route)
    assert response.status_code == 503, response.text
    assert not any(request.url.path != wb_groups.SCOPE_PATH for request in sent)
    assert keysvc.get_key(key['id'])['used_tokens'] == 0


def test_scope_namespace_is_stable_per_key_and_changes_with_group_members(wb_context, monkeypatch):
    write_account(wb_context, 'a')
    write_account(wb_context, 'b')
    key = grouped_key(wb_context, 'a')
    other = create(wb_context['client'], 'wb', wb_group_id=key['wb_group_id'])
    sent = transport(monkeypatch)
    namespaces = []
    for current in (key, key, other):
        assert invoke(wb_context, current).status_code == 200
        namespaces.append(decode_scope(sent[-1].headers[wb_groups.SCOPE_HEADER])['namespace'])
    assert namespaces[0] == namespaces[1] and namespaces[0] != namespaces[2]
    wb_groups.assign(['b'], key['wb_group_id'])
    assert invoke(wb_context, key).status_code == 200
    updated = decode_scope(sent[-1].headers[wb_groups.SCOPE_HEADER])
    assert updated['accounts'] == ['a', 'b'] and updated['namespace'] != namespaces[0]
    assert wb_context['client'].patch(f"/api/keys/{key['id']}", json={'wb_group_id': None}).status_code == 200
    sent.clear()
    assert invoke(wb_context, key).status_code == 200 and len(sent) == 1


def test_grouped_model_lists_do_not_query_shared_tencent_catalog(wb_context, monkeypatch):
    write_account(wb_context, 'a')
    write_account(wb_context, 'b')
    keys = [grouped_key(wb_context, uid, name=uid) for uid in ('a', 'b')]
    def reply(request):
        scope = decode_scope(request.headers[wb_groups.SCOPE_HEADER])
        return httpx.Response(200, json={'data': [{'id': 'glm-' + scope['accounts'][0]}]})
    transport(monkeypatch, handler=reply)
    catalog = mock.AsyncMock(side_effect=AssertionError('cross-group catalog access'))
    monkeypatch.setattr(gateway.modelcatalog, 'catalog', catalog)
    assert invoke(wb_context, keys[0], '/v1/models').json()['data'][0]['id'] == 'glm-a'
    assert invoke(wb_context, keys[1], '/v1/models').json()['data'][0]['id'] == 'glm-b'
    catalog.assert_not_awaited()


def test_same_key_scope_checks_run_concurrently(wb_context, monkeypatch):
    write_account(wb_context, 'a')
    key = grouped_key(wb_context, 'a')
    async def run():
        entered = 0
        gate = asyncio.Event()
        async def reply(request):
            nonlocal entered
            entered += 1
            if entered == 2:
                gate.set()
            await asyncio.wait_for(gate.wait(), timeout=2)
            return httpx.Response(200, json={'version': 1}, headers={wb_groups.SCOPE_HEADER: 'v1'})
        monkeypatch.setattr(config, 'http_client', lambda *a, **kw: httpx.AsyncClient(
            transport=httpx.MockTransport(reply), trust_env=False))
        result = await asyncio.gather(*(wb_groups.routing_headers(
            key, upstreamsvc.default_upstream(), '/v1/chat/completions') for _ in range(2)))
        assert entered == 2 and len(result) == 2
    asyncio.run(run())


def test_scope_header_is_redacted():
    token = wb_groups.scope_token(['a'], SECRET, '/v1/models', namespace='0' * 64)
    redacted = tap.redact_headers([(wb_groups.SCOPE_HEADER, token)])
    assert redacted[wb_groups.SCOPE_HEADER] != token and redacted[wb_groups.SCOPE_HEADER].endswith('***')


def test_default_account_list_annotations_invalidate_with_group_changes(wb_context):
    write_account(wb_context, 'a')
    c = wb_context['client']
    assert c.get('/api/accounts').json()['accounts'][0]['wb_group_id'] is None
    gid = wb_groups.save_group('new label')['id']
    wb_groups.assign(['a'], gid)
    row = c.get('/api/accounts').json()['accounts'][0]
    assert row['wb_group_id'] == gid and row['wb_group_name'] == 'new label'
    wb_groups.save_group('renamed', gid)
    assert c.get('/api/accounts').json()['accounts'][0]['wb_group_name'] == 'renamed'


def upload(ctx, uid, *, group=wb_groups.UNSET, overwrite=True, token='new-token'):
    data = {} if group is wb_groups.UNSET else {'wb_group_id': '' if group is None else str(group)}
    return ctx['client'].post('/api/accounts/upload', params={'overwrite': str(overwrite).lower()}, data=data,
                              files=[('files', ('account.json', json.dumps(document(uid, token)), 'application/json'))])


def test_import_explicit_group_null_and_missing_field_preserve_uid_identity(wb_context):
    path = write_account(wb_context, 'a', filename='workbuddy-noncanonical.json', disabled=True)
    gid = wb_groups.save_group('imported')['id']
    for group, expected in ((gid, {'a': gid}), (wb_groups.UNSET, {'a': gid}), (None, {})):
        response = upload(wb_context, 'a', group=group)
        assert response.status_code == 200 and response.json()['ok'], response.text
        assert wb_groups.memberships() == expected
        assert len(list(wb_context['auth_dir'].glob('workbuddy*'))) == 1
        assert json.loads(path.read_text())['auth']['accessToken'] == 'new-token'
    assert not list(wb_context['auth_dir'].glob('.wb-account-*'))


@pytest.mark.parametrize('exists', [False, True])
def test_failed_group_import_does_not_publish_partial_file_or_membership(wb_context, monkeypatch, exists):
    path = write_account(wb_context, 'a') if exists else wb_context['auth_dir'] / 'workbuddy-a.json'
    original = path.read_bytes() if exists else None
    gid = wb_groups.save_group('imported')['id']
    original_writer = tencent._atomic_write_json
    count = 0
    def fail_metadata(target, payload):
        nonlocal count
        count += 1
        if count == 2:
            raise OSError('metadata write failed')
        original_writer(target, payload)
    monkeypatch.setattr(tencent, '_atomic_write_json', fail_metadata)
    response = upload(wb_context, 'a', group=gid)
    assert response.json()['failed'] and not response.json()['uploaded']
    assert (path.read_bytes() if path.exists() else None) == original
    assert wb_groups.memberships() == {} and not list(wb_context['auth_dir'].glob('.wb-account-*'))


@pytest.mark.parametrize('raises', [False, True])
def test_concurrent_upstream_refresh_is_never_overwritten_by_group_import(wb_context, monkeypatch, raises):
    path = write_account(wb_context, 'a')
    gid = wb_groups.save_group('imported')['id']
    original_writer = tencent._atomic_write_json
    refreshed = json.dumps(document('a', 'newest-upstream-token')).encode()
    count = 0
    def refresh_during_metadata(target, payload):
        nonlocal count
        count += 1
        original_writer(target, payload)
        if count == 2:
            path.write_bytes(refreshed)
            if raises:
                raise OSError('metadata failed after upstream refresh')
    monkeypatch.setattr(tencent, '_atomic_write_json', refresh_during_metadata)
    response = upload(wb_context, 'a', group=gid)
    assert not response.json()['uploaded'] and (response.json()['failed'] or response.json()['rejected'])
    assert path.read_bytes() == refreshed and wb_groups.memberships() == {}


def test_pending_login_holds_group_before_network_and_saves_assignment(wb_context, monkeypatch):
    gid = wb_groups.save_group('new login')['id']
    async def start(realm):
        with pytest.raises(ValueError, match='正在添加'):
            wb_groups.delete_group(gid)
        return {'state': 'group-login', 'authUrl': 'https://example.test/login'}
    def no_background(coroutine):
        coroutine.close()
        return None
    monkeypatch.setattr(tencent, 'start_login', start)
    monkeypatch.setattr(accounts.asyncio, 'create_task', no_background)
    response = wb_context['client'].post('/api/auth/start', json={'wb_group_id': gid})
    assert response.status_code == 200, response.text
    assert wb_groups.login_assignment('group-login') == gid
    assert wb_context['client'].delete(f'/api/wb/groups/{gid}').status_code == 409
    result = accounts._save_and_finish(ready('new'), 'cn', '', 'group-login')
    assert result['status'] == 'success' and wb_groups.memberships() == {'new': gid}
    assert wb_groups.login_assignment('group-login') is wb_groups.UNSET
    assert json.loads((wb_context['auth_dir'] / result['file']).read_text())['auth']['accessToken'] == 'new-token'


def test_login_network_error_releases_group_hold(wb_context, monkeypatch):
    gid = wb_groups.save_group('failed login')['id']
    monkeypatch.setattr(tencent, 'start_login', mock.AsyncMock(side_effect=RuntimeError('offline')))
    response = wb_context['client'].post('/api/auth/start', json={'wb_group_id': gid})
    assert response.status_code == 502
    assert wb_groups._pending == {}
    assert wb_context['client'].delete(f'/api/wb/groups/{gid}').status_code == 200


def test_relogin_keeps_membership_and_disabled_file(wb_context):
    path = write_account(wb_context, 'a', filename='workbuddy-oldername.json', disabled=True)
    gid = wb_groups.save_group('keep')['id']
    wb_groups.assign(['a'], gid)
    accounts._login_targets['relogin'] = 'a'
    result = accounts._save_and_finish(ready('a'), 'cn', '', 'relogin')
    assert result['updated'] and result['file'] == path.name
    assert wb_groups.memberships() == {'a': gid}
    assert len(list(wb_context['auth_dir'].glob('workbuddy*'))) == 1


def test_expired_ready_login_does_not_save_after_assignment_cleanup(wb_context):
    gid = wb_groups.save_group('expired')['id']
    ticket = wb_groups.reserve_login(gid, 900)
    wb_groups.bind_login(ticket, 'stale')
    accounts._login_ready['stale'] = (ready('a'), 'cn', '', time.time() - accounts._LOGIN_RESULT_TTL - 1)
    response = wb_context['client'].get('/api/auth/poll', params={'state': 'stale'})
    assert response.json()['status'] == 'expired'
    assert not list(wb_context['auth_dir'].glob('workbuddy*'))
    assert wb_groups._pending == {}


def test_deleted_group_during_login_fails_closed_before_publishing(wb_context):
    gid = wb_groups.save_group('deleted')['id']
    ticket = wb_groups.reserve_login(gid, 900)
    wb_groups.bind_login(ticket, 'pending')
    db.execute('DELETE FROM wb_groups WHERE id=?', (gid,))
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as error:
        accounts._save_and_finish(ready('a'), 'cn', '', 'pending')
    assert error.value.status_code == 503
    assert not list(wb_context['auth_dir'].glob('workbuddy*'))


def test_account_deletion_removes_membership(wb_context):
    path = write_account(wb_context, 'a')
    gid = wb_groups.save_group('delete')['id']
    wb_groups.assign(['a'], gid)
    response = wb_context['client'].delete('/api/accounts/' + path.name)
    assert response.status_code == 200 and not path.exists()
    assert wb_groups.memberships() == {}
    wb_groups.delete_group(gid)


def test_file_and_database_locks_are_reentrant_and_delete_waits_without_deadlock(wb_context):
    from server.services.filelock import file_lock
    path = write_account(wb_context, 'a')
    gid = wb_groups.save_group('lock test')['id']
    with db._lock, file_lock(path):
        with wb_groups.account_write('a', wb_context['auth_dir'], gid) as stage:
            tencent.write_auth_file(ready('a'), stage)
        # The original writer uses the same reentrant per-file lock too.
        tencent.write_auth_file(ready('a', 'after-group'), wb_context['auth_dir'])
    entered = threading.Event()
    release = threading.Event()
    def publish():
        with wb_groups.account_write('a', wb_context['auth_dir'], gid) as stage:
            tencent.write_auth_file(ready('a', 'concurrent'), stage)
            entered.set()
            assert release.wait(3)
    def delete():
        assert entered.wait(3)
        return asyncio.run(accounts.account_delete(path.name, upstream_id=None, user=USER))
    with ThreadPoolExecutor(max_workers=2) as pool:
        publication = pool.submit(publish)
        deletion = pool.submit(delete)
        assert entered.wait(3)
        release.set()
        publication.result(timeout=4)
        assert deletion.result(timeout=4)['success']
    assert not path.exists() and wb_groups.memberships() == {}


def test_same_address_legacy_directories_cannot_receive_new_unloaded_accounts(wb_context, monkeypatch, tmp_path):
    legacy_dir = tmp_path / 'legacy-auths'
    legacy_dir.mkdir()
    alias = upstreamsvc.create_upstream('old partition', config.WB2API_BASE, '', auth_dir=str(legacy_dir))
    params = {'upstream_id': alias['id']}
    c = wb_context['client']
    login = mock.AsyncMock(return_value={'state': 'should-not-start'})
    monkeypatch.setattr(tencent, 'start_login', login)
    assert c.post('/api/auth/start', params=params, json={}).status_code == 409
    response = c.post('/api/accounts/upload', params=params, files=[
        ('files', ('a.json', json.dumps(document('a')), 'application/json'))])
    assert response.status_code == 409 and '逻辑分组' in response.json()['detail']
    path = write_account(wb_context, 'a')
    response = c.post('/api/accounts/' + path.name + '/move', json={'to_upstream_id': alias['id']})
    assert response.status_code == 409 and path.exists()
    assert list(legacy_dir.iterdir()) == []
    login.assert_not_awaited()
    # Real independent runtimes retain the existing physical-directory contract.
    independent_dir = tmp_path / 'independent'
    independent_dir.mkdir()
    independent = upstreamsvc.create_upstream('independent', 'http://independent.test:7864', '',
                                               auth_dir=str(independent_dir))
    response = c.post('/api/accounts/upload', params={'upstream_id': independent['id']}, files=[
        ('files', ('b.json', json.dumps(document('b')), 'application/json'))])
    assert response.status_code == 200 and response.json()['ok']
    assert (independent_dir / 'workbuddy-b.json').exists()


def test_viewer_reads_groups_but_cannot_change_them(wb_context):
    c = wb_context['client']
    c.post('/api/logout')
    c.cookies.clear()
    assert c.post('/api/login', json={'username': 'viewer', 'password': 'test-password'}).status_code == 200
    assert c.get('/api/wb/groups').status_code == 200
    for method, path, payload in [('POST', '/api/wb/groups', {'name': 'x'}),
                                  ('PATCH', '/api/wb/groups/1', {'name': 'x'}),
                                  ('DELETE', '/api/wb/groups/1', None),
                                  ('PUT', '/api/wb/accounts/group', {'account_uids': ['a']})]:
        assert c.request(method, path, json=payload).status_code == 403


def test_existing_database_migration_preserves_keys_without_binding_groups(wb_context, tmp_path, monkeypatch):
    original = Path(__file__).resolve().parent / 'fixtures/pre_codearts_schema.sql'
    old_db = tmp_path / 'before-wb-groups.db'
    token = 'wbk_original_sentinel'
    with sqlite3.connect(old_db) as old:
        old.executescript(original.read_text(encoding='utf-8'))
        old.execute('INSERT INTO api_keys(name,key_hash,key_plain,prefix,realm,created_at) VALUES(?,?,?,?,?,?)',
                    ('existing', keysvc._hash(token), token, token[:12], 'global', 1))
    db._conn.close()
    db._conn = None
    monkeypatch.setattr(config, 'DB_PATH', old_db)
    db.connect()
    key = keysvc.resolve(token)
    assert key['realm'] == 'global' and key['upstream_id'] is None and key['wb_group_id'] is None
    assert keysvc.reveal_key(key['id'])['key'] == token
    assert wb_groups.list_groups() == []
    assert db.query_one('PRAGMA integrity_check')[0] == 'ok'
