"""Observe inference outcomes without changing model or tool payloads."""
from __future__ import annotations

import codecs
from collections.abc import AsyncIterator
import json
import re


MAX_EVENT_BYTES = 1 << 20
EMPTY_RESPONSE_MESSAGE = 'CA upstream stream ended without any model output'
# The client went away before the stream finished (Codex stop, closed tab,
# client-side timeout). That is not an upstream failure, so it is logged with
# nginx's "client closed request" status rather than as a 502.
CLIENT_DISCONNECTED = 'client disconnected'
CLIENT_CLOSED_STATUS = 499
_EVENT_END = re.compile(rb'\r\n\r\n|\r\n\n|\n\r\n|\n\n|\r\r')


def _text(value: object) -> bool:
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, list):
        return any(_text(part.get('text')) or _text(part.get('refusal'))
                   for part in value if isinstance(part, dict))
    return False


class InferenceStream:
    """Keep bounded diagnostics alongside an OpenAI-compatible SSE stream.

    An SSE connection can be HTTP 200 while its model operation fails. The
    effective status is for request logs, not a claim about already sent headers.
    Oversized events are left unclassified rather than mistaken for empty output.
    """

    def __init__(self) -> None:
        self.usage: dict = {}
        self.error_text: str | None = None
        self.error_code: str | None = None
        self.has_output = False
        self.completed = False
        self.aborted = False
        self.inspection_limited = False
        self.saw_done = False
        self._decoder = codecs.getincrementaldecoder('utf-8')('replace')
        self._line = ''
        self._data: list[str] = []
        self._data_size = 0
        self._discard_line = False
        self._discard_event = False
        self._trailing_cr = False
        self._finished = False
        self._content_seen = False

    def _error(self, error: object) -> None:
        if self.error_text is not None:
            return
        if isinstance(error, dict):
            message = error.get('message') or error.get('msg') or 'upstream model request failed'
            code = error.get('code')
            hint = error.get('gateway_hint')
        elif isinstance(error, str) and error.strip():
            message, code, hint = error, None, None
        else:
            return
        self.error_code = str(code)[:128] if isinstance(code, (str, int)) else 'upstream_error'
        detail = str(message)[:500]
        if self.error_code and self.error_code not in detail:
            detail = f'{detail[:340]} (code={self.error_code})'
        if isinstance(hint, str) and hint.strip():
            detail += f' ({hint[:160]})'
        self.error_text = detail[:500]

    def _object(self, value: object) -> None:
        if not isinstance(value, dict) or self.saw_done:
            return
        if value.get('error') is not None:
            self._error(value['error'])
        elif value.get('type') == 'error':
            self._error(value)
        elif value.get('error_code') is not None or value.get('error_msg') is not None:
            self._error({
                'code': value.get('error_code'),
                'message': value.get('error_msg') or value.get('message'),
            })
        if isinstance(value.get('usage'), dict):
            self.usage.update(value['usage'])
        choices = value.get('choices')
        if not isinstance(choices, list):
            return
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            delta = choice.get('delta') or choice.get('message') or {}
            if not isinstance(delta, dict):
                continue
            textual = any(_text(delta.get(field)) for field in
                          ('content', 'reasoning_content', 'reasoning', 'refusal'))
            self._content_seen |= textual
            calls = delta.get('tool_calls')
            tools = isinstance(calls, list) and any(
                isinstance(call, dict) and (
                    _text(call.get('id')) or isinstance(call.get('function'), dict)
                    and any(_text(call['function'].get(field)) for field in ('name', 'arguments')))
                for call in calls)
            legacy = delta.get('function_call')
            function = isinstance(legacy, dict) and any(_text(legacy.get(field))
                                                       for field in ('name', 'arguments'))
            audio = delta.get('audio')
            sound = isinstance(audio, dict) and _text(audio.get('data'))
            self.has_output |= bool(textual or tools or function or sound)
            if choice.get('finish_reason'):
                self.completed = True

    def _event(self) -> None:
        if not self._discard_event and self._data and not self.saw_done:
            payload = '\n'.join(self._data).strip()
            if payload == '[DONE]':
                self.saw_done = True
                self.completed = True
            elif payload:
                try:
                    self._object(json.loads(payload))
                except (ValueError, RecursionError):
                    pass
        self._data.clear()
        self._data_size = 0
        self._discard_event = False

    def _consume_line(self, line: str) -> None:
        if not line:
            self._event()
        elif line.startswith('data:') and not self._discard_event:
            value = line[5:].lstrip(' ')
            self._data_size += len(value.encode('utf-8'))
            if self._data_size > MAX_EVENT_BYTES:
                self.inspection_limited = True
                self._discard_event = True
                self._data.clear()
            else:
                self._data.append(value)

    def _feed_text(self, text: str) -> None:
        if self._trailing_cr and text.startswith('\n'):
            text = text[1:]
        self._trailing_cr = text.endswith('\r')
        text = text.replace('\r\n', '\n').replace('\r', '\n')
        for index, fragment in enumerate(text.split('\n')):
            if index:
                if not self._discard_line:
                    self._consume_line(self._line)
                self._line = ''
                self._discard_line = False
            if not self._discard_line:
                if len(self._line) + len(fragment) > MAX_EVENT_BYTES:
                    self.inspection_limited = True
                    self._discard_line = True
                    self._discard_event = True
                    self._line = ''
                    self._data.clear()
                else:
                    self._line += fragment

    def feed(self, chunk: bytes) -> bool:
        before = self._content_seen
        if not self._finished:
            self._feed_text(self._decoder.decode(chunk))
        return self._content_seen and not before

    def finish(self) -> None:
        if self._finished:
            return
        self._feed_text(self._decoder.decode(b'', final=True))
        if self._line and not self._discard_line:
            self._consume_line(self._line)
        self._line = ''
        self._event()
        self._finished = True

    def failure(self, empty_is_error: bool = False) -> tuple[str | None, str | None]:
        if self.error_text:
            return self.error_text, self.error_code
        if empty_is_error and not self.has_output and not self.inspection_limited:
            return EMPTY_RESPONSE_MESSAGE + ' (code=empty_model_response)', 'empty_model_response'
        return None, None

    def effective_status(self, http_status: int, error: str | None = None,
                         empty_is_error: bool = False) -> int:
        if http_status < 400 and error == CLIENT_DISCONNECTED and self.error_text is None:
            return CLIENT_CLOSED_STATUS
        failure, _ = self.failure(empty_is_error)
        return 502 if http_status < 400 and (failure or error) else http_status


def _empty_error() -> bytes:
    value = {'error': {'message': EMPTY_RESPONSE_MESSAGE, 'type': 'api_error',
                       'code': 'empty_model_response', 'status': 502}}
    return ('data: ' + json.dumps(value, separators=(',', ':')) + '\n\n').encode()


async def guard_empty_chat(chunks: AsyncIterator[bytes],
                           observation: InferenceStream) -> AsyncIterator[bytes]:
    """Preserve CA payload bytes, inserting an error before an empty terminal.

    Only the incomplete SSE event is held, with a strict cap. Keepalive events
    pass as soon as their separator arrives; no wait for model output is added.
    After output or a provider error, the remaining chunks pass through directly.
    """
    pending = b''
    transparent = False
    inserted = False
    terminated = False
    async for chunk in chunks:
        if transparent:
            observation.feed(chunk)
            yield chunk
            continue
        pending += chunk
        while match := _EVENT_END.search(pending):
            event, pending = pending[:match.end()], pending[match.end():]
            observation.feed(event)
            if observation.completed and not observation.has_output and not observation.error_text:
                if not observation.inspection_limited:
                    inserted = True
                    yield _empty_error()
            if observation.saw_done:
                terminated = True
            yield event
            if observation.has_output or observation.error_text or observation.completed or observation.saw_done:
                transparent = True
                if pending:
                    observation.feed(pending)
                    yield pending
                    pending = b''
                break
        if len(pending) > MAX_EVENT_BYTES:
            # Keep an oversized, possibly valid provider event byte-for-byte.
            # Its outcome is unknown, so do not manufacture an empty-output error.
            observation.inspection_limited = True
            observation.feed(pending)
            yield pending
            pending = b''
            transparent = True
    if pending:
        observation.feed(pending)
    observation.finish()
    failure, _ = observation.failure(empty_is_error=True)
    # A transport failure such as the content idle watchdog must retain its
    # truncated stream semantics. Only a cleanly ended empty CA stream becomes
    # an explicit empty-response error.
    if failure and not observation.error_text and not inserted and not observation.aborted and not terminated:
        yield _empty_error()
        if pending:
            yield pending
            pending = b''
        if not observation.saw_done:
            yield b'data: [DONE]\n\n'
    if pending:
        yield pending
