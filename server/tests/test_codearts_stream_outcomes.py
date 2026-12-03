"""CA SSE failures retain their reason and never inflate successful request counts."""
from __future__ import annotations

import json

import httpx
import pytest

from server import config, db
from server.tests.test_codearts_platform import (
    capability_response, context, create, request_body,
)


ROUTES = ('/v1/chat/completions', '/v2/chat/completions', '/v1/responses', '/v1/messages')
MESSAGE = ('codearts: The request param is invalid, Please check it '
           '(error_code=InferHub.001001005.400)')
CODE = 'upstream_error'


def frame(value):
    return ('data: ' + json.dumps(value, ensure_ascii=False) + '\n\n').encode()


def delta(value, finish=None):
    return {'choices': [{'index': 0, 'delta': value, 'finish_reason': finish}]}


def call_stream(context, monkeypatch, route, chunks, *, platform='ca', thinking=False):
    class Stream(httpx.AsyncByteStream):
        closed = False

        async def __aiter__(self):
            for chunk in chunks:
                yield chunk

        async def aclose(self):
            self.closed = True

    stream = Stream()

    def respond(request):
        capability = capability_response(request)
        if capability is not None:
            return capability
        return httpx.Response(200, stream=stream, headers={'content-type': 'text/event-stream'})

    monkeypatch.setattr(config, 'http_client', lambda *args, **kwargs:
                        httpx.AsyncClient(transport=httpx.MockTransport(respond), trust_env=False))
    key = create(context['client'], platform)
    model = 'codearts/model-a' if platform == 'ca' else 'glm-5.2'
    body = request_body(model, route, stream=True)
    if route == '/v1/messages' and thinking:
        body['thinking'] = {'type': 'enabled', 'budget_tokens': 1024}
        body['max_tokens'] = 2048
    result = context['client'].post(route, json=body,
        headers={'Authorization': 'Bearer ' + key['key']})
    log = db.query_one('SELECT * FROM request_logs WHERE key_id=? ORDER BY id DESC LIMIT 1', (key['id'],))
    assert stream.closed
    assert log is not None
    return result, log


def assert_failed(result, route, message):
    assert message in result.text
    if route in ('/v1/chat/completions', '/v2/chat/completions'):
        assert result.text.index(message) < result.text.index('data: [DONE]')
    elif route == '/v1/responses':
        assert 'event: response.failed' in result.text
        assert 'event: response.completed' not in result.text
    else:
        assert result.text.index('event: error') < result.text.index('event: message_stop')


@pytest.mark.parametrize('route', ROUTES)
@pytest.mark.parametrize('prefix', [b'', frame(delta({'role': 'assistant'})),
                                    frame(delta({'content': 'partial'}))])
def test_sse_provider_errors_are_logged_as_failed_and_preserve_provider_reason(
        context, monkeypatch, route, prefix):
    error = frame({'choices': [], 'error': {'message': MESSAGE, 'code': CODE, 'status': 400}})
    raw = prefix + error + b'data: [DONE]\n\n'
    result, log = call_stream(context, monkeypatch, route, [raw])
    # Response headers have already been committed for an accepted SSE stream.
    assert result.status_code == 200
    assert log['status'] == 502
    assert MESSAGE in log['error'] and CODE in log['error']
    assert_failed(result, route, MESSAGE)
    if route in ('/v1/chat/completions', '/v2/chat/completions'):
        assert result.content == raw


@pytest.mark.parametrize('route', ROUTES)
@pytest.mark.parametrize('raw', [b'', b'data: [DONE]\n\n',
    frame(delta({'role': 'assistant'})) + b'data: [DONE]\n\n',
    frame({'choices': [], 'usage': {'prompt_tokens': 7, 'completion_tokens': 0}})
    + b'data: [DONE]\n\n'])
def test_ca_empty_stream_returns_explicit_failure_and_logs_502(context, monkeypatch, route, raw):
    result, log = call_stream(context, monkeypatch, route, [b': keep-alive\n\n', raw])
    assert result.status_code == 200
    assert log['status'] == 502
    assert 'empty_model_response' in log['error']
    if route in ('/v1/chat/completions', '/v2/chat/completions'):
        assert_failed(result, route, 'empty_model_response')
        assert result.text.count('data: [DONE]') == 1
    elif route == '/v1/responses':
        assert 'event: response.failed' in result.text
        assert 'event: response.completed' not in result.text
    else:
        assert result.text.index('event: error') < result.text.index('event: message_stop')
    assert result.text.startswith(': keep-alive\n\n')


@pytest.mark.parametrize('route', ROUTES)
@pytest.mark.parametrize('output', [
    {'tool_calls': [{'index': 0, 'id': 'call_test', 'type': 'function',
                     'function': {'name': 'lookup', 'arguments': '{}'}}]},
    {'reasoning_content': '需要先思考'},
    {'refusal': 'I cannot answer that request.'},
])
def test_legal_nontext_outputs_are_not_classified_as_empty(context, monkeypatch, route, output):
    finish = 'tool_calls' if 'tool_calls' in output else 'stop'
    raw = frame(delta(output, finish)) + frame({'choices': [], 'usage': {
        'prompt_tokens': 2, 'completion_tokens': 3, 'total_tokens': 5,
    }}) + b'data: [DONE]\n\n'
    result, log = call_stream(context, monkeypatch, route, [raw], thinking=True)
    assert result.status_code == 200
    assert log['status'] == 200
    assert not log['error']
    assert 'empty_model_response' not in result.text
    if route in ('/v1/chat/completions', '/v2/chat/completions'):
        assert result.content == raw


@pytest.mark.parametrize('route', ROUTES)
def test_fragmented_utf8_error_is_not_lost_between_transport_chunks(context, monkeypatch, route):
    raw = frame({'error': {'message': MESSAGE + ' 参数无效', 'code': CODE}}) + b'data: [DONE]\n\n'
    result, log = call_stream(context, monkeypatch, route, [bytes([byte]) for byte in raw])
    assert result.status_code == 200
    assert log['status'] == 502
    assert '参数无效' in log['error'] and CODE in log['error']
    assert '参数无效' in result.text
    if route in ('/v1/chat/completions', '/v2/chat/completions'):
        assert result.content == raw


@pytest.mark.parametrize('route', ROUTES)
def test_codearts_top_level_error_code_and_error_msg_are_logged(
        context, monkeypatch, route):
    raw = frame({
        'error_code': 'InferHub.001001005.400',
        'error_msg': MESSAGE,
    }) + b'data: [DONE]\n\n'
    result, log = call_stream(context, monkeypatch, route, [raw])
    assert result.status_code == 200
    assert log['status'] == 502
    assert MESSAGE in log['error']
    assert 'InferHub.001001005.400' in log['error']
    assert_failed(result, route, MESSAGE)


@pytest.mark.parametrize('route', ('/v1/chat/completions', '/v2/chat/completions'))
def test_normal_chat_bytes_are_preserved_across_fragmented_comments_and_content(
        context, monkeypatch, route):
    raw = (b': keep-alive\r\n\r\n' + frame(delta({'content': '你好'}))
           + frame(delta({}, 'stop')) + b'data: [DONE]\n\n')
    result, log = call_stream(context, monkeypatch, route, [bytes([byte]) for byte in raw])
    assert result.content == raw
    assert log['status'] == 200 and not log['error']


@pytest.mark.parametrize('route', ('/v1/chat/completions', '/v2/chat/completions'))
def test_ca_empty_stop_is_preceded_by_error_before_client_accepts_success(
        context, monkeypatch, route):
    raw = frame(delta({'role': 'assistant'}, 'stop')) + b'data: [DONE]\n\n'
    result, log = call_stream(context, monkeypatch, route, [raw])
    assert result.status_code == 200
    assert log['status'] == 502
    assert result.text.count('empty_model_response') == 1
    assert result.text.index('empty_model_response') < result.text.index('"finish_reason": "stop"')
    assert result.text.count('data: [DONE]') == 1


@pytest.mark.parametrize('route', ROUTES)
def test_empty_finish_reason_never_precedes_error(context, monkeypatch, route):
    raw = frame(delta({'role': 'assistant'}, 'stop')) + b'data: [DONE]\n\n'
    result, log = call_stream(context, monkeypatch, route, [raw])
    assert result.status_code == 200
    assert log['status'] == 502
    assert 'empty_model_response' in log['error']
    assert_failed(result, route, 'empty_model_response')


@pytest.mark.parametrize('route', ('/v1/chat/completions', '/v2/chat/completions'))
def test_wb_empty_chat_stream_retains_existing_passthrough_policy(context, monkeypatch, route):
    raw = frame(delta({'role': 'assistant'})) + b'data: [DONE]\n\n'
    result, log = call_stream(context, monkeypatch, route, [raw], platform='wb')
    assert result.content == raw
    assert log['status'] == 200 and not log['error']
