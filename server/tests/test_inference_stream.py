"""Observe upstream SSE outcomes without turning an accepted HTTP stream into success."""
from __future__ import annotations

import asyncio
import json

import pytest

from server.services.inference_stream import InferenceStream, guard_empty_chat


PROVIDER_MESSAGE = ('codearts: The request param is invalid, Please check it '
                    '(error_code=InferHub.001001005.400)')
PROVIDER_CODE = 'upstream_error'


def frame(value, *, newline='\n'):
    return ('data: ' + json.dumps(value, ensure_ascii=False) + newline + newline).encode()


def delta(value, *, finish=None):
    return {'choices': [{'index': 0, 'delta': value, 'finish_reason': finish}]}


def test_error_message_and_code_survive_bytewise_utf8_and_crlf_boundaries():
    observed = InferenceStream()
    raw = b': keep-alive\r\n\r\n' + frame({'error': {
        'code': PROVIDER_CODE, 'message': PROVIDER_MESSAGE + ' 参数无效', 'status': 400,
    }}, newline='\r\n') + b'data: [DONE]\r\n\r\n'
    for byte in raw:
        assert observed.feed(bytes([byte])) is False
    observed.finish()
    assert PROVIDER_MESSAGE in observed.error_text
    assert '参数无效' in observed.error_text
    assert observed.error_code == PROVIDER_CODE
    assert not observed.has_output
    assert observed.effective_status(200) == 502
    assert observed.effective_status(429) == 429


def test_codearts_top_level_error_code_and_error_msg_are_recognized():
    observed = InferenceStream()
    observed.feed(frame({
        'error_code': 'InferHub.001001005.400',
        'error_msg': PROVIDER_MESSAGE,
    }))
    observed.finish()
    assert PROVIDER_MESSAGE in observed.error_text
    assert observed.error_code == 'InferHub.001001005.400'
    assert observed.effective_status(200) == 502


@pytest.mark.parametrize('body', [
    b'', b': keep-alive\n\n', b'data: [DONE]\n\n',
    frame(delta({'role': 'assistant'})) + b'data: [DONE]\n\n',
    frame({'choices': [], 'usage': {'prompt_tokens': 7, 'completion_tokens': 0}})
    + b'data: [DONE]\n\n',
    frame(delta({'content': ' \t\r\n'})) + b'data: [DONE]\n\n',
])
def test_ca_empty_streams_are_errors_but_wb_empty_policy_is_unchanged(body):
    observed = InferenceStream()
    observed.feed(body)
    observed.finish()
    assert not observed.has_output
    message, code = observed.failure(empty_is_error=True)
    assert message and code == 'empty_model_response'
    assert observed.effective_status(200, empty_is_error=True) == 502
    assert observed.failure(empty_is_error=False) == (None, None)
    assert observed.effective_status(200, empty_is_error=False) == 200


@pytest.mark.parametrize('value', [
    {'content': '你好'},
    {'reasoning_content': '需要先思考'},
    {'refusal': 'I cannot answer that request.'},
    {'tool_calls': [{'index': 0, 'id': 'call_test', 'type': 'function',
                     'function': {'name': 'lookup', 'arguments': ''}}]},
    {'function_call': {'name': 'lookup', 'arguments': '{}'}},
])
def test_legal_nonempty_output_channels_are_not_empty_responses(value):
    observed = InferenceStream()
    raw = frame(delta(value, finish='tool_calls' if 'tool_calls' in value else 'stop'))
    # Splitting inside multibyte content must not lose its output classification.
    for byte in raw + b'data: [DONE]\n\n':
        observed.feed(bytes([byte]))
    observed.finish()
    assert observed.has_output
    assert observed.failure(empty_is_error=True) == (None, None)
    assert observed.effective_status(200, empty_is_error=True) == 200


def test_usage_after_finish_reason_is_kept_and_frames_after_done_are_ignored():
    observed = InferenceStream()
    assert observed.feed(frame(delta({'content': 'ready'}, finish='stop')))
    usage = {'prompt_tokens': 11, 'completion_tokens': 7, 'total_tokens': 18}
    observed.feed(frame({'choices': [], 'usage': usage}))
    observed.feed(b'data: [DONE]\n\n')
    observed.feed(frame({'error': {'code': 'late_error', 'message': 'after terminal'}}))
    observed.finish()
    assert observed.completed
    assert observed.usage == usage
    assert observed.error_text is None
    assert observed.effective_status(200) == 200


def test_partial_output_followed_by_error_is_not_a_success():
    observed = InferenceStream()
    assert observed.feed(frame(delta({'content': 'partial'})))
    observed.feed(frame({'choices': [], 'error': {
        'code': PROVIDER_CODE, 'message': PROVIDER_MESSAGE,
    }}))
    observed.finish()
    assert observed.has_output
    assert PROVIDER_MESSAGE in observed.error_text
    assert observed.error_code == PROVIDER_CODE
    assert observed.effective_status(200) == 502


def test_oversize_unterminated_data_is_unknown_instead_of_falsely_classified_empty():
    observed = InferenceStream()
    observed.feed(b'data: ' + b'x' * ((1 << 20) + 1))
    observed.finish()
    assert observed.inspection_limited
    assert observed.failure(empty_is_error=True) == (None, None)
    assert observed.effective_status(200, empty_is_error=True) == 200
    # Diagnostics must resume after an oversized event; a subsequent explicit
    # provider failure is stronger evidence than the unknown previous payload.
    next_observed = InferenceStream()
    next_observed.feed(b'data: ' + b'x' * ((1 << 20) + 1) + b'\n\n')
    next_observed.feed(frame({'error': {'code': PROVIDER_CODE, 'message': PROVIDER_MESSAGE}}))
    next_observed.finish()
    assert next_observed.effective_status(200, empty_is_error=True) == 502
    assert PROVIDER_MESSAGE in next_observed.error_text


def test_explicit_transport_failure_is_recorded_even_after_valid_content():
    observed = InferenceStream()
    observed.feed(frame(delta({'content': 'partial'})))
    observed.finish()
    assert observed.effective_status(200, error='upstream idle timeout') == 502
    assert observed.effective_status(503, error='upstream unavailable') == 503


def test_complete_keepalive_is_yielded_without_waiting_for_the_next_upstream_chunk():
    async def check():
        observed = InferenceStream()
        state = {'resumed': False}

        async def upstream():
            yield b': keep-alive\n\n'
            state['resumed'] = True
            yield frame(delta({'content': 'ready'}, finish='stop'))
            yield b'data: [DONE]\n\n'

        guarded = guard_empty_chat(upstream(), observed)
        assert await anext(guarded) == b': keep-alive\n\n'
        assert not state['resumed'], 'Waiting for model output delays the heartbeat'
        remaining = [chunk async for chunk in guarded]
        assert b''.join(remaining) == frame(delta({'content': 'ready'}, finish='stop')) + b'data: [DONE]\n\n'

    asyncio.run(check())


def test_guard_preserves_oversize_event_bytes_without_an_unfounded_empty_error():
    async def check():
        observed = InferenceStream()
        raw = b'data: ' + b'x' * ((1 << 20) + 1) + b'\n\ndata: [DONE]\n\n'

        async def upstream():
            for offset in range(0, len(raw), 65536):
                yield raw[offset:offset+65536]

        result = b''.join([chunk async for chunk in guard_empty_chat(upstream(), observed)])
        assert result == raw
        assert observed.inspection_limited
        assert observed.failure(empty_is_error=True) == (None, None)

    asyncio.run(check())


def test_client_disconnect_is_a_client_closure_unless_upstream_already_failed():
    from server.services.inference_stream import CLIENT_CLOSED_STATUS, CLIENT_DISCONNECTED

    waiting = InferenceStream()
    waiting.feed(b': keep-alive\n\n')
    waiting.aborted = True
    waiting.finish()
    assert waiting.effective_status(200, CLIENT_DISCONNECTED, empty_is_error=True) == CLIENT_CLOSED_STATUS == 499

    failed = InferenceStream()
    failed.feed(frame({'error': {'code': PROVIDER_CODE, 'message': PROVIDER_MESSAGE}}))
    failed.finish()
    assert failed.effective_status(200, CLIENT_DISCONNECTED) == 502
    assert InferenceStream().effective_status(429, CLIENT_DISCONNECTED) == 429
