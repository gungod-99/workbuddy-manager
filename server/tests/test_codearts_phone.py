from __future__ import annotations

from server import db
from server.services import codearts, codearts_groups
from server.tests.test_codearts_platform import context


def _account_row():
    return {
        'id': 'codearts-a',
        'provider': 'codearts',
        'nickname': 'Huawei A',
        'enabled': True,
        'source': 'file',
        'expiresAt': 4_000_000_000_000,
        'refreshable': True,
    }


def test_admin_can_store_and_view_ca_account_phone(context, monkeypatch):
    async def rpc(method, payload=None, **_kwargs):
        assert method == 'account.list'
        return {'accounts': [_account_row()]}

    monkeypatch.setattr(codearts, 'rpc', rpc)
    client = context['client']

    result = client.patch(
        '/api/ca/accounts/codearts-a',
        json={'phone': '000000'},
    )
    assert result.status_code == 200, result.text

    row = client.get('/api/ca/accounts').json()['accounts'][0]
    assert row['phone'] == '000000'
    assert db.get_setting('codearts_account_contacts') == {
        'codearts-a': '000000',
    }

    client.cookies.clear()
    assert client.post(
        '/api/login',
        json={'username': 'viewer', 'password': 'test-password'},
    ).status_code == 200
    row = client.get('/api/ca/accounts').json()['accounts'][0]
    assert row['phone'] == '****00'

    client.cookies.clear()
    assert client.post(
        '/api/login',
        json={'username': 'admin', 'password': 'test-password'},
    ).status_code == 200
    assert client.patch(
        '/api/ca/accounts/codearts-a', json={'phone': ''},
    ).status_code == 200
    row = client.get('/api/ca/accounts').json()['accounts'][0]
    assert row['phone'] == ''


def test_ca_phone_rejects_invalid_characters(context):
    result = context['client'].patch(
        '/api/ca/accounts/codearts-a',
        json={'phone': 'call-me'},
    )
    assert result.status_code == 422


def test_stale_and_deleted_ca_accounts_drop_local_phone(context, monkeypatch):
    async def rpc(method, payload=None, **_kwargs):
        if method == 'account.list':
            return {'accounts': [_account_row()]}
        if method == 'account.delete':
            return None
        raise AssertionError(method)

    monkeypatch.setattr(codearts, 'rpc', rpc)
    db.set_setting('codearts_account_contacts', {
        'codearts-a': '000000',
        'codearts-stale': '111111',
    })
    client = context['client']

    assert client.get('/api/ca/accounts').status_code == 200
    assert db.get_setting('codearts_account_contacts') == {
        'codearts-a': '000000',
    }

    assert client.delete('/api/ca/accounts/codearts-a').status_code == 200
    assert db.get_setting('codearts_account_contacts') == {}


def test_phone_is_not_saved_when_official_update_fails(context, monkeypatch):
    async def rpc(method, payload=None, **_kwargs):
        if method == 'account.list':
            return {'accounts': [_account_row()]}
        if method == 'account.update':
            raise codearts.CodeArtsError('CA update failed')
        raise AssertionError(method)

    monkeypatch.setattr(codearts, 'rpc', rpc)
    result = context['client'].patch(
        '/api/ca/accounts/codearts-a',
        json={'enabled': False, 'phone': '000000'},
    )

    assert result.status_code == 502
    assert db.get_setting('codearts_account_contacts') is None


def test_admin_can_store_clear_and_prune_ca_account_note(context, monkeypatch):
    async def rpc(method, payload=None, **_kwargs):
        if method == 'account.list':
            return {'accounts': [_account_row()]}
        if method == 'account.delete':
            return None
        raise AssertionError(method)

    monkeypatch.setattr(codearts, 'rpc', rpc)
    client = context['client']
    db.set_account_note('wb-keep-uid', 'WB 备注不该被清理')
    db.set_account_note('codearts-stale', '失效 CA 备注')

    result = client.patch(
        '/api/ca/accounts/codearts-a',
        json={'note': '  测试   备注  '},
    )
    assert result.status_code == 200, result.text

    rows = client.get('/api/ca/accounts').json()['accounts']
    assert rows[0]['note'] == '测试 备注'
    notes = db.account_notes()
    assert notes.get('codearts-a') == '测试 备注'
    assert notes.get('wb-keep-uid') == 'WB 备注不该被清理'
    assert 'codearts-stale' not in notes

    assert client.patch('/api/ca/accounts/codearts-a', json={'note': ''}).status_code == 200
    assert client.get('/api/ca/accounts').json()['accounts'][0]['note'] == ''
    assert 'codearts-a' not in db.account_notes()

    assert client.patch('/api/ca/accounts/codearts-a', json={'note': '待删备注'}).status_code == 200
    assert client.delete('/api/ca/accounts/codearts-a').status_code == 200
    assert 'codearts-a' not in db.account_notes()


def test_note_is_not_saved_when_official_update_fails(context, monkeypatch):
    async def rpc(method, payload=None, **_kwargs):
        if method == 'account.list':
            return {'accounts': [_account_row()]}
        if method == 'account.update':
            raise codearts.CodeArtsError('CA update failed')
        raise AssertionError(method)

    monkeypatch.setattr(codearts, 'rpc', rpc)
    result = context['client'].patch(
        '/api/ca/accounts/codearts-a',
        json={'enabled': False, 'note': '不该落库'},
    )

    assert result.status_code == 502
    assert 'codearts-a' not in db.account_notes()


def test_ca_relogin_deduplicates_and_inherits_metadata(context, monkeypatch):
    group = codearts_groups.save_group('77')
    gid = group['id']
    deleted = []
    rows = [
        {
            'id': 'codearts-old',
            'provider': 'codearts',
            'nickname': 'hw092882911567773',
            'enabled': True,
            'source': 'file',
            'createdAt': 1_000_000_000_000,
            'expiresAt': 1_000_000_100_000,
            'refreshable': False,
        },
    ]

    async def rpc(method, payload=None, **_kwargs):
        if method == 'loginPreferences.setEnabled':
            return None
        if method == 'account.create':
            rows.append({
                'id': 'codearts-new',
                'provider': 'codearts',
                'nickname': 'hw092882911567773',
                'enabled': True,
                'source': 'file',
                'createdAt': 4_000_000_000_000,
                'expiresAt': 4_000_003_600_000,
                'refreshable': True,
            })
            return {'accountId': 'codearts-new', 'loginUrl': 'https://codearts.huaweicloud.com/authorize'}
        if method == 'login.poll':
            return {'done': True, 'success': True}
        if method == 'account.list':
            return {'accounts': list(rows)}
        if method == 'account.delete':
            aid = payload['accountId']
            deleted.append(aid)
            rows[:] = [r for r in rows if r['id'] != aid]
            return None
        raise AssertionError(method)

    monkeypatch.setattr(codearts, 'rpc', rpc)
    client = context['client']
    assert client.patch('/api/ca/accounts/codearts-old', json={'phone': '13700003867', 'note': '旧备注'}).status_code == 200
    codearts_groups.assign(['codearts-old'], gid)

    started = client.post('/api/ca/auth/start', json={'group_id': None, 'replace_account_id': 'codearts-old'})
    assert started.status_code == 200, started.text
    assert started.json()['account_id'] == 'codearts-new'

    polled = client.get('/api/ca/auth/codearts-new/poll')
    assert polled.status_code == 200
    assert polled.json() == {'done': True, 'success': True}
    assert deleted == ['codearts-old']

    accounts = client.get('/api/ca/accounts').json()['accounts']
    assert [a['id'] for a in accounts] == ['codearts-new']
    assert accounts[0]['phone'] == '13700003867'
    assert accounts[0]['note'] == '旧备注'
    assert accounts[0]['group_id'] == gid
    assert 'codearts-old' not in db.account_notes()
    assert 'codearts-old' not in db.get_setting('codearts_account_contacts', {})


def test_ca_accounts_list_merges_existing_duplicates_and_keeps_distinct_users(context, monkeypatch):
    group = codearts_groups.save_group('77')
    gid = group['id']
    deleted = []
    rows = [
        {
            'id': 'codearts-dup1',
            'provider': 'codearts',
            'nickname': 'hw035877896661924',
            'enabled': True,
            'source': 'file',
            'createdAt': 1_795_595_832_278,
            'expiresAt': 1_797_571_032_506,
            'refreshable': True,
        },
        {
            'id': 'codearts-dup2',
            'provider': 'codearts',
            'nickname': 'hw035877896661924',
            'enabled': True,
            'source': 'file',
            'createdAt': 1_797_565_782_786,
            'expiresAt': 4_000_005_000_000,
            'refreshable': True,
        },
        {
            'id': 'codearts-other',
            'provider': 'codearts',
            'nickname': 'hw-other',
            'enabled': True,
            'source': 'file',
            'createdAt': 1_797_565_800_000,
            'expiresAt': 4_000_006_000_000,
            'refreshable': True,
        },
    ]

    async def rpc(method, payload=None, **_kwargs):
        if method == 'account.list':
            return {'accounts': list(rows)}
        if method == 'account.delete':
            aid = payload['accountId']
            deleted.append(aid)
            rows[:] = [r for r in rows if r['id'] != aid]
            return None
        raise AssertionError(method)

    monkeypatch.setattr(codearts, 'rpc', rpc)
    db.set_setting('codearts_account_contacts', {'codearts-dup1': '15600009188'})
    db.set_account_note('codearts-dup1', '傻傻')
    codearts_groups.assign(['codearts-dup1'], gid)

    accounts = context['client'].get('/api/ca/accounts').json()['accounts']
    assert deleted == ['codearts-dup1']
    assert [a['id'] for a in accounts] == ['codearts-dup2', 'codearts-other']
    assert accounts[0]['phone'] == '15600009188'
    assert accounts[0]['note'] == '傻傻'
    assert accounts[0]['group_id'] == gid
