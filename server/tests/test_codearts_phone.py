from __future__ import annotations

from server import db
from server.services import codearts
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
