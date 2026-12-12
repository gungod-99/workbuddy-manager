from __future__ import annotations

import json

import httpx
import pytest

from server import db
from server.routers import gateway
from server.services import tap
from server.tests.test_codearts_platform import context, create, install_transport


MODEL = 'codearts/model-a'


def _responses_body(image_size: int, *, stream: bool = False) -> dict:
    old_image = 'data:image/jpeg;base64,' + 'A' * image_size
    current_image = 'data:image/png;base64,' + 'B' * image_size
    return {
        'model': MODEL,
        'stream': stream,
        'input': [
            {'role': 'user', 'content': [
                {'type': 'input_text', 'text': 'old'},
                {'type': 'input_image', 'image_url': old_image},
            ]},
            {'role': 'assistant', 'content': [
                {'type': 'output_text', 'text': 'old answer'},
            ]},
            {'role': 'user', 'content': [
                {'type': 'input_text', 'text': 'current'},
                {'type': 'input_image', 'image_url': current_image},
            ]},
        ],
    }


def _anthropic_body(image_size: int, *, stream: bool = False) -> dict:
    return {
        'model': MODEL,
        'max_tokens': 64,
        'stream': stream,
        'messages': [
            {'role': 'user', 'content': [
                {'type': 'text', 'text': 'old'},
                {'type': 'image', 'source': {
                    'type': 'base64', 'media_type': 'image/jpeg',
                    'data': 'A' * image_size,
                }},
            ]},
            {'role': 'assistant', 'content': [
                {'type': 'text', 'text': 'old answer'},
            ]},
            {'role': 'user', 'content': [
                {'type': 'text', 'text': 'current'},
                {'type': 'image', 'source': {
                    'type': 'base64', 'media_type': 'image/png',
                    'data': 'B' * image_size,
                }},
            ]},
        ],
    }


def _request_cases():
    return [
        ('/v1/responses', _responses_body),
        ('/v1/messages', _anthropic_body),
    ]


@pytest.mark.parametrize(('path', 'build_body'), _request_cases())
def test_codearts_protocols_compact_old_images_after_conversion(
        context, monkeypatch, path, build_body):
    limit = 250_000
    monkeypatch.setattr(gateway, 'CA_REQUEST_BODY_MAX_BYTES', limit)

    def respond(request):
        forwarded = json.loads(request.content)
        messages = forwarded['messages']
        assert len(request.content) <= limit
        assert messages[0]['content'][1]['type'] == 'text'
        assert '较早图片已省略' in messages[0]['content'][1]['text']
        assert messages[-1]['content'][1]['type'] == 'image_url'
        return httpx.Response(200, json={
            'id': 'chatcmpl-test',
            'model': MODEL,
            'choices': [{
                'index': 0,
                'message': {'role': 'assistant', 'content': 'ok'},
                'finish_reason': 'stop',
            }],
            'usage': {'prompt_tokens': 10, 'completion_tokens': 1},
        })

    sent = install_transport(monkeypatch, respond)
    ca = create(context['client'], 'ca')
    result = context['client'].post(
        path, json=build_body(150_000),
        headers={'Authorization': 'Bearer ' + ca['key']},
    )

    assert result.status_code == 200, result.text
    posts = [request for request in sent if request.method == 'POST']
    assert len(posts) == 1


@pytest.mark.parametrize(('path', 'build_body'), _request_cases())
@pytest.mark.parametrize('stream', [False, True])
def test_codearts_protocols_reject_unsplittable_current_image_before_upstream(
        context, monkeypatch, path, build_body, stream):
    limit = 120_000
    monkeypatch.setattr(gateway, 'CA_REQUEST_BODY_MAX_BYTES', limit)
    tap.save_settings({
        'enabled': True,
        'max_body': 1_000_000,
        'retention_days': 1,
        'max_sessions': 30,
    })
    sent = install_transport(
        monkeypatch,
        lambda request: (_ for _ in ()).throw(
            AssertionError('upstream must not be called')
        ),
        capability=False,
    )
    ca = create(context['client'], 'ca')
    body = build_body(160_000, stream=stream)
    # Keep one image only so there is no historical image available to remove.
    if path == '/v1/responses':
        body['input'] = [{
            'role': 'user',
            'content': [body['input'][2]['content'][1]],
        }]
    else:
        body['messages'] = [{
            'role': 'user',
            'content': [body['messages'][2]['content'][1]],
        }]

    result = context['client'].post(
        path, json=body,
        headers={'Authorization': 'Bearer ' + ca['key']},
    )

    assert result.status_code == 413, result.text
    if path == '/v1/responses':
        assert result.json()['error']['code'] == 'request_too_large'
    else:
        assert result.json()['type'] == 'error'
        assert result.json()['error']['type'] == 'request_too_large'
    assert sent == []

    log = db.query_one(
        'SELECT status, error FROM request_logs WHERE key_id=? '
        'ORDER BY id DESC LIMIT 1',
        (ca['id'],),
    )
    assert log['status'] == 413
    assert '超过安全上限' in log['error']

    turn = db.query_one(
        'SELECT status, request_json FROM tap_turns ORDER BY id DESC LIMIT 1'
    )
    assert turn['status'] == 413
    request_doc = json.loads(turn['request_json'])
    upstream_json = json.dumps(
        request_doc.get('upstream_body') or request_doc.get('body'),
        ensure_ascii=False,
    )
    assert 'image_url' in upstream_json
    assert '较早图片已省略' not in upstream_json


def _oversized_protocol_body(path: str, *, stream: bool) -> dict:
    text = 'x' * 2_200_000
    if path == '/v1/responses':
        return {
            'model': MODEL,
            'stream': stream,
            'input': [{'role': 'user', 'content': [
                {'type': 'input_text', 'text': text},
            ]}],
        }
    return {
        'model': MODEL,
        'max_tokens': 1,
        'stream': stream,
        'messages': [{'role': 'user', 'content': [
            {'type': 'text', 'text': text},
        ]}],
    }


@pytest.mark.parametrize(('path', '_build_body'), _request_cases())
@pytest.mark.parametrize('stream', [False, True])
def test_codearts_protocols_map_generic_upstream_400_to_413(
        context, monkeypatch, path, _build_body, stream):
    error = {
        'code': 'upstream_error',
        'message': (
            'codearts: The request param is invalid, Please check it '
            '(error_code=InferHub.001001005.400)'
        ),
    }
    sent = install_transport(
        monkeypatch,
        lambda request: httpx.Response(502, json=error),
    )
    ca = create(context['client'], 'ca')
    result = context['client'].post(
        path, json=_oversized_protocol_body(path, stream=stream),
        headers={'Authorization': 'Bearer ' + ca['key']},
    )

    assert result.status_code == 413, result.text
    if path == '/v1/responses':
        assert result.json()['error']['code'] == 'request_too_large'
    else:
        assert result.json()['error']['type'] == 'request_too_large'
    assert len([request for request in sent if request.method == 'POST']) == 1

    log = db.query_one(
        'SELECT status FROM request_logs WHERE key_id=? ORDER BY id DESC LIMIT 1',
        (ca['id'],),
    )
    assert log['status'] == 413
