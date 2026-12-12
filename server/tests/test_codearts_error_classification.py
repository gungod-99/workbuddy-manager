from __future__ import annotations

import pytest
import httpx

from server import db
from server.services import tap
from server.tests.test_codearts_platform import context, create, install_transport


CODEX_ERROR = {
    'code': 'upstream_error',
    'message': (
        'codearts: The request param is invalid, Please check it '
        '(error_code=InferHub.001001005.400)'
    ),
}


def _body(text_size: int, *, stream: bool) -> dict:
    return {
        'model': 'codearts/model-a',
        'messages': [{'role': 'user', 'content': 'x' * text_size}],
        'max_tokens': 1,
        'stream': stream,
    }


@pytest.mark.parametrize('stream', [False, True])
def test_large_codearts_invalid_request_becomes_non_retryable_413(
        context, monkeypatch, stream):
    tap.save_settings({
        'enabled': True,
        'max_body': 1_000_000,
        'retention_days': 1,
        'max_sessions': 30,
    })
    sent = install_transport(
        monkeypatch,
        lambda request: httpx.Response(502, json=CODEX_ERROR),
    )
    ca = create(context['client'], 'ca')
    result = context['client'].post(
        '/v1/chat/completions',
        json=_body(2_200_000, stream=stream),
        headers={'Authorization': 'Bearer ' + ca['key']},
    )

    assert result.status_code == 413, result.text
    assert result.json()['error']['code'] == 'request_too_large'
    assert len([request for request in sent if request.method == 'POST']) == 1

    log = db.query_one(
        'SELECT status FROM request_logs WHERE key_id=? ORDER BY id DESC LIMIT 1',
        (ca['id'],),
    )
    assert log['status'] == 413

    turn = db.query_one(
        'SELECT status, response_text, client_response_text '
        'FROM tap_turns ORDER BY id DESC LIMIT 1'
    )
    assert turn['status'] == 413
    assert 'InferHub.001001005.400' in turn['response_text']
    assert 'request_too_large' in turn['client_response_text']


def test_small_codearts_invalid_request_stays_a_non_retryable_400(
        context, monkeypatch):
    sent = install_transport(
        monkeypatch,
        lambda request: httpx.Response(502, json=CODEX_ERROR),
    )
    ca = create(context['client'], 'ca')
    result = context['client'].post(
        '/v1/chat/completions',
        json=_body(16, stream=False),
        headers={'Authorization': 'Bearer ' + ca['key']},
    )

    assert result.status_code == 400, result.text
    assert result.json()['error']['code'] == 'codearts_invalid_request'
    assert len([request for request in sent if request.method == 'POST']) == 1
