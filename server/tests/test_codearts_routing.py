"""Key namespaces and conversation affinity reach every CA protocol without serialization."""
from __future__ import annotations

import asyncio
import copy
import json
import re
from types import SimpleNamespace

import httpx
import pytest
from starlette.datastructures import Headers

from server import config, keysvc
from server.services import codearts_groups, codearts_routing, tap
from server.tests.test_codearts_groups import account, decode_scope, transport
from server.tests.test_codearts_platform import capability_response, context, create, install_transport, request_body


ROUTES = ['/v1/chat/completions', '/v2/chat/completions', '/v1/responses', '/v1/messages']
KEY = {'id': 23, 'created_at': 1700000000, 'ca_group_id': None}
UPSTREAM = {'id': 7}
ADMIN = 'routing-test-secret-only'


def identity(body=None, *, headers=None, payload=None, key=None, upstream=None):
    return codearts_routing.routing_identity(KEY if key is None else key,
        UPSTREAM if upstream is None else upstream, ADMIN,
        request=SimpleNamespace(headers=Headers(headers or {})),
        body=body, chat_payload=payload)


def chat(text='first private prompt'):
    return {'messages': [{'role': 'system', 'content': 'system changes independently'},
                         {'role': 'user', 'content': text}]}


def test_fallback_first_user_survives_later_turns_system_changes_and_model_changes():
    original = chat()
    followup = copy.deepcopy(original)
    followup['messages'][0]['content'] = 'a newer system message'
    followup['messages'].extend([{'role': 'assistant', 'content': 'answer'},
                                {'role': 'user', 'content': 'followup'}])
    followup['model'] = 'codearts/another-model'
    first = identity(original)
    assert identity(followup) == first
    assert identity(chat('a separate conversation'))['session'] != first['session']
    assert first['v'] == 1
    assert re.fullmatch('[a-f0-9]{64}', first['namespace'])
    assert re.fullmatch('[a-f0-9]{64}', first['session'])
    assert 'private prompt' not in json.dumps(first) and ADMIN not in json.dumps(first)


@pytest.mark.parametrize('change', ['id', 'created_at', 'ca_group_id', 'upstream'])
def test_namespaces_isolate_keys_recreated_keys_upstreams_and_groups(change):
    key, upstream = dict(KEY), dict(UPSTREAM)
    if change == 'upstream':
        upstream['id'] += 1
    else:
        key[change] = 99
    assert identity(chat(), key=key, upstream=upstream)['namespace'] != identity(chat())['namespace']
    assert identity(chat(), key=key, upstream=upstream)['session'] != identity(chat())['session']


@pytest.mark.parametrize('body', [
    {'session_id': 'conversation-A'}, {'sessionId': 'conversation-A'},
    {'conversation_id': 'conversation-A'}, {'conversationId': 'conversation-A'},
    {'session': 'conversation-A'}, {'conversation': {'id': 'conversation-A'}},
    {'metadata': {'session_id': 'conversation-A'}},
    {'metadata': {'conversation': {'id': 'conversation-A'}}},
    {'prompt_cache_key': 'conversation-A'},
])
def test_explicit_body_metadata_and_cache_ids_are_equivalent_and_opaque(body):
    expected = identity({}, headers={'X-WB-Session-ID': 'conversation-A'})
    assert identity(body, payload=chat('changing prompt')) == expected
    assert 'conversation-A' not in json.dumps(expected)


def test_primary_session_header_wins_and_user_id_is_not_a_session():
    expected = identity({}, headers={'X-WB-Session-ID': 'header-session'})
    assert identity({'session_id': 'body-session', 'metadata': {'session_id': 'metadata-session'},
                     'prompt_cache_key': 'cache-session'}, headers={
        'X-WB-Session-ID': 'header-session', 'X-Session-ID': 'other-header'}, payload=chat()) == expected
    body = {'metadata': {'user_id': 'same-user'}, 'user': 'same-user'}
    assert identity(body, payload=chat('conversation one'))['session'] != \
        identity(body, payload=chat('conversation two'))['session']
    assert identity(body)['session'] is None


@pytest.mark.parametrize('value', ['', '   ', 123, [], {'other': 'id'}, 'x' * 1025, 'bad\x00id'])
def test_invalid_explicit_identifiers_do_not_collapse_unknown_requests(value):
    assert identity({'session_id': value})['session'] is None
    assert identity({'session_id': value}, payload=chat())['session'] == identity(chat())['session']


def test_no_anchor_is_per_request_and_text_parts_match_plain_text():
    assert identity({'messages': [{'role': 'system', 'content': 'only system'}]})['session'] is None
    assert identity({'messages': [{'role': 'user', 'content': [{'type': 'text', 'text': 'same'}]}]}) == identity(chat('same'))
    one = {'messages': [{'role': 'user', 'content': [{'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,private-image'}}]}]}
    two = copy.deepcopy(one)
    two['messages'].append({'role': 'user', 'content': 'next'})
    assert identity(one) == identity(two)
    assert 'private-image' not in json.dumps(identity(one))


def test_json_surrogate_content_and_identifiers_remain_hashable():
    assert re.fullmatch('[a-f0-9]{64}', identity({'session_id': '\ud800'})['session'])
    assert re.fullmatch('[a-f0-9]{64}', identity(chat('\ud800'))['session'])
    value = {'messages': [{'role': 'user', 'content': [{'type': 'image_url', 'image_url': '\ud800'}]}]}
    assert re.fullmatch('[a-f0-9]{64}', identity(value)['session'])


@pytest.mark.parametrize('route', ROUTES)
@pytest.mark.parametrize('stream', [False, True])
@pytest.mark.parametrize('grouped', [False, True])
def test_signed_routing_reaches_all_protocols_and_ignores_forged_internal_scope(
        context, monkeypatch, route, stream, grouped):
    c = context['client']
    gid = None
    if grouped:
        gid = codearts_groups.save_group('routing group')['id']
        codearts_groups.assign(['codearts-a'], gid)
    key = create(c, 'ca', ca_group_id=gid)
    sent = transport(monkeypatch, [account('a'), account('outside')])
    body = request_body('codearts/model-a', route, stream=stream)
    body['metadata'] = {'session_id': 'metadata-session', 'user_id': 'private-user'}
    headers = {'Authorization': 'Bearer ' + key['key'],
               'X-WB-CA-Scope': 'forged-internal-token',
               'X-WB-Session-ID': 'explicit-private-session'}
    result = c.post(route, json=body, headers=headers)
    assert result.status_code == 200, result.text
    requests = [r for r in sent if r.url.path != '/api/jet-hub']
    assert [r.url.path for r in requests] == ['/v1/wb-account-scope', '/v1/chat/completions']
    info = [decode_scope(r.headers['x-wb-ca-scope']) for r in requests]
    for scope, request in zip(info, requests):
        assert scope['accounts'] == (['codearts-a'] if grouped else None)
        assert scope['path'] == request.url.path
        assert scope['routing']['v'] == 1
        assert re.fullmatch('[a-f0-9]{64}', scope['routing']['namespace'])
        assert re.fullmatch('[a-f0-9]{64}', scope['routing']['session'])
        assert 'explicit-private-session' not in json.dumps(scope)
        assert 'metadata-session' not in json.dumps(scope)
        assert 'private-user' not in json.dumps(scope)
        assert 'forged-internal-token' not in request.headers['x-wb-ca-scope']
        assert 'x-wb-session-id' not in request.headers
    assert info[0]['routing'] == info[1]['routing']
    expected = codearts_routing.routing_identity(keysvc.resolve(key['key']), context['ca'],
        'ca-admin-sentinel', request=SimpleNamespace(headers=Headers(headers)), body=body)
    assert info[1]['routing'] == expected


@pytest.mark.parametrize('route', ROUTES)
def test_append_only_turns_are_sticky_and_same_key_new_sessions_are_distinct(context, monkeypatch, route):
    c = context['client']
    first_key, second_key = create(c, 'ca'), create(c, 'ca')
    sent = transport(monkeypatch, [])
    body = request_body('codearts/model-a', route)
    def invoke(value, key=first_key):
        result = c.post(route, json=value, headers={'Authorization': 'Bearer ' + key['key']})
        assert result.status_code == 200, result.text
        return decode_scope(sent[-1].headers['x-wb-ca-scope'])['routing']
    first = invoke(body)
    continued = copy.deepcopy(body)
    if route == '/v1/responses':
        continued['input'] = [{'role': 'user', 'content': 'hello'},
                              {'role': 'assistant', 'content': 'answer'},
                              {'role': 'user', 'content': 'followup'}]
    else:
        continued['messages'].extend([{'role': 'assistant', 'content': 'answer'},
                                      {'role': 'user', 'content': 'followup'}])
    assert invoke(continued) == first
    another = request_body('codearts/model-a', route)
    if route == '/v1/responses':
        another['input'] = 'a different conversation'
    else:
        another['messages'][0]['content'] = 'a different conversation'
    assert invoke(another)['session'] != first['session']
    second = invoke(body, second_key)
    assert second['namespace'] != first['namespace'] and second['session'] != first['session']


@pytest.mark.parametrize('grouped', [False, True])
@pytest.mark.parametrize('capability', [
    {'version': 1}, {'version': 1, 'balancing': 0}, {'version': 1, 'balancing': True},
    {'version': 1, 'balancing': '1'}, {'version': True, 'balancing': 1},
    {'version': 2, 'balancing': 1}, [], None,
])
def test_old_or_malformed_balancing_capability_fails_closed(context, monkeypatch, grouped, capability):
    c = context['client']
    gid = None
    if grouped:
        gid = codearts_groups.save_group('restricted')['id']
        codearts_groups.assign(['codearts-a'], gid)
    key = create(c, 'ca', ca_group_id=gid)
    def reply(request):
        if request.url.path == '/api/jet-hub':
            return httpx.Response(200, json={'result': {'ok': True, 'value': {'accounts': [account('a')]}}})
        assert request.url.path == '/v1/wb-account-scope'
        return httpx.Response(200, json=capability, headers={'x-wb-ca-scope': 'v1'})
    sent = install_transport(monkeypatch, reply, capability=False)
    result = c.post('/v1/chat/completions', json=request_body('codearts/model-a', '/v1/chat/completions'),
                    headers={'Authorization': 'Bearer ' + key['key']})
    assert result.status_code == 503, result.text
    assert not any(r.url.path == '/v1/chat/completions' for r in sent)
    assert keysvc.get_key(key['id'])['used_tokens'] == 0


def test_internal_scope_is_masked_in_captured_headers():
    token = codearts_groups.scope_token(None, ADMIN, '/v1/chat/completions', routing=identity(chat()))
    captured = tap.redact_headers([('X-WB-CA-Scope', token), ('x-wb-ca-scope', token)])
    assert all(value.endswith('***') and token not in value for value in captured.values())
    assert token.split('.')[1] not in json.dumps(captured)


@pytest.mark.parametrize('route', ROUTES)
@pytest.mark.parametrize('stream', [False, True])
def test_two_sessions_on_one_key_enter_upstream_before_either_completes(context, monkeypatch, route, stream):
    c = context['client']
    key = create(c, 'ca')
    entered, sessions = [], []

    async def scenario():
        both_entered = asyncio.Event()
        async def reply(request):
            capability = capability_response(request)
            if capability is not None:
                return capability
            entered.append(request.url.path)
            sessions.append(decode_scope(request.headers['x-wb-ca-scope'])['routing'])
            if len(entered) == 2:
                both_entered.set()
            await asyncio.wait_for(both_entered.wait(), timeout=2)
            body = json.loads(request.content)
            result = {'id': 'chatcmpl-concurrent', 'model': body['model'],
                      'choices': [{'index': 0, 'message': {'role': 'assistant', 'content': 'parallel'},
                                   'finish_reason': 'stop'}]}
            if body.get('stream'):
                chunk = {'id': result['id'], 'model': body['model'], 'choices': [
                    {'index': 0, 'delta': {'content': 'parallel'}, 'finish_reason': 'stop'}]}
                return httpx.Response(200, content=('data: ' + json.dumps(chunk) + '\n\ndata: [DONE]\n\n').encode(),
                                      headers={'content-type': 'text/event-stream'})
            return httpx.Response(200, json=result)
        monkeypatch.setattr(config, 'http_client', lambda *args, **kwargs:
            httpx.AsyncClient(transport=httpx.MockTransport(reply), trust_env=False))
        from server.main import app
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://testserver') as client:
            return await asyncio.gather(*(client.post(route, json=request_body('codearts/model-a', route, stream=stream),
                headers={'Authorization': 'Bearer ' + key['key'], 'X-WB-Session-ID': 'session-' + str(i)})
                for i in range(2)))
    results = asyncio.run(scenario())
    assert all(result.status_code == 200 and 'parallel' in result.text for result in results)
    assert entered == ['/v1/chat/completions', '/v1/chat/completions']
    assert sessions[0]['namespace'] == sessions[1]['namespace']
    assert sessions[0]['session'] != sessions[1]['session']
