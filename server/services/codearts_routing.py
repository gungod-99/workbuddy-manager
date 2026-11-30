"""Opaque, key-scoped CodeArts session identity; no credentials or prompts leave here."""
from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Mapping


_SESSION_FIELDS = ('conversation_id', 'conversationId', 'session_id', 'sessionId',
                   'conversation', 'session')
_MAX_SESSION_ID = 1024


def _identifier(value: object) -> str | None:
    if isinstance(value, Mapping):
        value = next((value.get(field) for field in ('id', 'conversation_id', 'session_id')
                      if isinstance(value.get(field), str)), None)
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or len(value) > _MAX_SESSION_ID or any(ord(char) < 32 for char in value):
        return None
    return value


def _explicit_session(request: object, body: object) -> str | None:
    headers = getattr(request, 'headers', {})
    for name in ('x-wb-session-id', 'x-conversation-id', 'x-session-id'):
        value = _identifier(headers.get(name))
        if value is not None:
            return value
    if not isinstance(body, Mapping):
        return None
    for source in (body, body.get('metadata')):
        if isinstance(source, Mapping):
            for field in _SESSION_FIELDS:
                value = _identifier(source.get(field))
                if value is not None:
                    return value
    # Some stateless clients expose only their stable prompt-cache key. A user
    # identity (user / metadata.user_id) is deliberately not a conversation ID.
    return _identifier(body.get('prompt_cache_key'))


def _user_anchor(payload: object) -> dict | None:
    if not isinstance(payload, Mapping) or not isinstance(payload.get('messages'), list):
        return None
    for message in payload['messages']:
        if not isinstance(message, Mapping) or message.get('role') != 'user':
            continue
        content = message.get('content')
        parts = content if isinstance(content, list) else [content]
        texts, images = [], []
        for part in parts:
            if isinstance(part, str):
                texts.append(part)
            elif isinstance(part, Mapping):
                text = part.get('text')
                if isinstance(text, str) and part.get('type') in ('text', 'input_text', None):
                    texts.append(text)
                image = part.get('image_url')
                if isinstance(image, Mapping):
                    image = image.get('url')
                if isinstance(image, str) and image:
                    images.append(hashlib.sha256(image.encode('utf-8', 'surrogatepass')).hexdigest())
        text = '\n'.join(texts)
        if text.strip() or images:
            return {'text': text, 'images': images}
    return None


def routing_identity(key: dict, upstream: dict, admin_key: str, *, request: object = None,
                     body: object = None, chat_payload: object = None) -> dict:
    """Namespace each key/group; retain an append-only conversation's first user.

    Without an explicit client ID, identical first messages are indistinguishable.
    Callers needing separate conversations with identical prompts should send
    X-WB-Session-ID. A missing usable anchor means per-request round robin.
    """
    secret = admin_key.encode('utf-8')
    namespace_data = json.dumps([key.get('id'), key.get('created_at'), upstream.get('id'),
                                 key.get('ca_group_id')], separators=(',', ':')).encode()
    namespace = hmac.new(secret, b'wb-ca-routing-namespace-v1.' + namespace_data,
                         hashlib.sha256).hexdigest()
    explicit = _explicit_session(request, body)
    anchor = ['explicit', explicit] if explicit is not None else None
    if anchor is None:
        first_user = _user_anchor(chat_payload if chat_payload is not None else body)
        if first_user is not None:
            anchor = ['first-user', first_user]
    session = None
    if anchor is not None:
        encoded = json.dumps(anchor, ensure_ascii=True, sort_keys=True,
                             separators=(',', ':')).encode('utf-8')
        session = hmac.new(secret, b'wb-ca-routing-session-v1.' + namespace.encode() + b'\0' + encoded,
                           hashlib.sha256).hexdigest()
    return {'v': 1, 'namespace': namespace, 'session': session}
