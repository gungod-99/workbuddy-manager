from __future__ import annotations

import json

import httpx

from server import db
from server.routers import gateway
from server.services.codearts_payload import IMAGE_PLACEHOLDER, compact_codearts_request
from server.tests.test_codearts_platform import context, create, install_transport


def _image(size: int, media_type: str = 'image/jpeg') -> dict:
    return {'type': 'image_url',
            'image_url': {'url': f'data:{media_type};base64,' + 'A' * size}}


def _wire_size(body: object) -> int:
    return len(json.dumps(body, ensure_ascii=False, separators=(',', ':')).encode())


def test_small_request_is_unchanged():
    body = {'model': 'codearts/model', 'messages': [{'role': 'user', 'content': 'hello'}]}
    before = json.loads(json.dumps(body))

    result = compact_codearts_request(body, 4096)

    assert body == before
    assert result.removed_images == 0
    assert result.before_bytes == result.after_bytes
    assert not result.too_large


def test_old_images_are_replaced_first_and_latest_context_is_retained():
    body = {'model': 'codearts/model', 'messages': [
        {'role': 'user', 'content': [{'type': 'text', 'text': 'old'},
                                    _image(600_000)]},
        {'role': 'assistant', 'content': 'old answer'},
        {'role': 'user', 'content': [{'type': 'text', 'text': 'new'},
                                    _image(500_000)]},
    ]}

    result = compact_codearts_request(body, 600_000)

    assert result.removed_images == 1
    assert result.after_bytes <= 600_000
    replacement = body['messages'][0]['content'][1]
    assert replacement['type'] == 'text'
    assert replacement['text'].startswith(IMAGE_PLACEHOLDER)
    assert '第 1 张' in replacement['text']
    assert 'image/jpeg' in replacement['text']
    assert 'MiB' in replacement['text'] or 'KiB' in replacement['text']
    assert body['messages'][2]['content'][1]['type'] == 'image_url'


def test_oversized_text_only_request_is_marked_too_large():
    body = {'model': 'codearts/model', 'messages': [
        {'role': 'user', 'content': 'x' * 10_000},
    ]}

    result = compact_codearts_request(body, 4096)

    assert result.removed_images == 0
    assert result.after_bytes == _wire_size(body)
    assert result.too_large


def test_multiple_images_in_a_message_are_compacted_oldest_first():
    body = {'model': 'codearts/model', 'messages': [
        {'role': 'user', 'content': [
            _image(400_000), _image(350_000), _image(300_000),
        ]},
        {'role': 'assistant', 'content': 'old answer'},
        {'role': 'user', 'content': 'new question'},
    ]}

    result = compact_codearts_request(body, 500_000)

    assert result.removed_images == 2
    assert body['messages'][0]['content'][0]['type'] == 'text'
    assert body['messages'][0]['content'][1]['type'] == 'text'
    assert body['messages'][0]['content'][2]['type'] == 'image_url'


def test_latest_user_turn_images_are_never_removed():
    body = {'model': 'codearts/model', 'messages': [
        {'role': 'user', 'content': [
            {'type': 'text', 'text': 'inspect these screenshots'},
            _image(500_000, 'image/png'),
            _image(450_000, 'image/jpeg'),
        ]},
    ]}
    before = json.loads(json.dumps(body))

    result = compact_codearts_request(body, 100_000)

    assert body == before
    assert result.removed_images == 0
    assert result.too_large


def test_latest_user_turn_includes_later_tool_messages():
    current_image = _image(200_000, 'image/webp')
    body = {'model': 'codearts/model', 'messages': [
        {'role': 'user', 'content': [{'type': 'text', 'text': 'old'}, _image(500_000)]},
        {'role': 'assistant', 'content': 'answer'},
        {'role': 'user', 'content': 'run the tool'},
        {'role': 'assistant', 'content': 'calling'},
        {'role': 'tool', 'tool_call_id': 'call-1',
         'content': [{'type': 'text', 'text': 'tool image'}, current_image]},
    ]}

    result = compact_codearts_request(body, 250_000)

    assert result.removed_images == 1
    assert body['messages'][0]['content'][1]['type'] == 'text'
    assert body['messages'][4]['content'][1] == current_image


def test_placeholder_contains_mime_decoded_size_and_image_sequence():
    body = {'model': 'codearts/model', 'messages': [
        {'role': 'user', 'content': [{'type': 'text', 'text': 'old'},
                                    _image(4_096, 'image/png')]},
        {'role': 'assistant', 'content': 'old answer'},
        {'role': 'user', 'content': 'new question'},
    ]}

    result = compact_codearts_request(body, 1_000)

    replacement = body['messages'][0]['content'][1]
    assert result.removed_images == 1
    assert replacement['text'].startswith(IMAGE_PLACEHOLDER)
    assert '第 1 张' in replacement['text']
    assert 'image/png' in replacement['text']
    assert '3.0 KiB' in replacement['text']


def test_no_removable_images_and_oversized_text_marks_too_large():
    body = {'model': 'codearts/model', 'messages': [
        {'role': 'user', 'content': [
            {'type': 'text', 'text': 'x' * 10_000},
            _image(2_000, 'image/png'),
        ]},
    ]}
    before = json.loads(json.dumps(body))

    result = compact_codearts_request(body, 4_096)

    assert body == before
    assert result.removed_images == 0
    assert result.after_bytes == _wire_size(body)
    assert result.too_large


def test_ca_gateway_forwards_compacted_images(context, monkeypatch):
    monkeypatch.setattr(gateway, 'CA_REQUEST_BODY_MAX_BYTES', 220_000)

    def respond(request):
        forwarded = json.loads(request.content)
        replacement = forwarded['messages'][0]['content'][1]
        assert replacement['type'] == 'text'
        assert replacement['text'].startswith(IMAGE_PLACEHOLDER)
        assert '第 1 张' in replacement['text']
        assert 'image/jpeg' in replacement['text']
        assert forwarded['messages'][2]['content'][1]['type'] == 'image_url'
        assert len(request.content) <= gateway.CA_REQUEST_BODY_MAX_BYTES
        raw = ('data: ' + json.dumps({
            'choices': [{'index': 0, 'delta': {'content': 'ok'}}],
        }) + '\n\n'
               + 'data: [DONE]\n\n').encode()
        return httpx.Response(200, content=raw,
                              headers={'content-type': 'text/event-stream'})

    sent = install_transport(monkeypatch, respond)
    key = create(context['client'], 'ca')
    result = context['client'].post('/v1/chat/completions', json={
        'model': 'codearts/model-a',
        'messages': [
            {'role': 'user', 'content': [{'type': 'text', 'text': 'old'}, _image(140_000)]},
            {'role': 'assistant', 'content': 'old answer'},
            {'role': 'user', 'content': [{'type': 'text', 'text': 'new'}, _image(140_000)]},
        ],
        'stream': True,
    }, headers={'Authorization': 'Bearer ' + key['key']})

    assert result.status_code == 200, result.text
    assert [request.url.path for request in sent] == [
        '/v1/wb-account-scope', '/v1/chat/completions',
    ]
    log = db.query_one(
        'SELECT status FROM request_logs WHERE key_id=? ORDER BY id DESC LIMIT 1',
        (key['id'],),
    )
    assert log['status'] == 200


def test_ca_gateway_rejects_oversized_text_without_calling_upstream(context, monkeypatch):
    monkeypatch.setattr(gateway, 'CA_REQUEST_BODY_MAX_BYTES', 100_000)
    sent = install_transport(
        monkeypatch,
        lambda request: (_ for _ in ()).throw(AssertionError('upstream must not be called')),
        capability=False,
    )
    key = create(context['client'], 'ca')
    result = context['client'].post('/v1/chat/completions', json={
        'model': 'codearts/model-a',
        'messages': [{'role': 'user', 'content': 'x' * 120_000}],
    }, headers={'Authorization': 'Bearer ' + key['key']})

    assert result.status_code == 413, result.text
    assert result.json()['error']['code'] == 'request_too_large'
    assert sent == []
    log = db.query_one(
        'SELECT status, error FROM request_logs WHERE key_id=? ORDER BY id DESC LIMIT 1',
        (key['id'],),
    )
    assert log['status'] == 413
    assert '超过安全上限' in log['error']
