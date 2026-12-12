"""Keep CodeArts requests below the upstream body-size limit.

Codex and similar agent clients resend the complete conversation on every turn.
Inline screenshots are therefore sent again on every request.  A long thread can
grow beyond the CodeArts gateway limit even when the actual token count still fits
the model context window.  The upstream currently reports that condition as the
generic ``InferHub.001001005.400`` invalid-request error.

Only images before the latest user turn are eligible for removal.  Every part
from the last ``role: user`` message through the end of the conversation is the
current input and is never rewritten.  Every omitted image leaves an explicit
text marker with a non-sensitive summary so the model knows that visual content
existed.  If the current turn alone exceeds the budget, or removing every older
image is insufficient, callers must reject the request before contacting the
upstream.
"""
from __future__ import annotations

from dataclasses import dataclass
import json


IMAGE_PLACEHOLDER = '【较早图片已省略：为避免 CodeArts 请求超过大小上限】'
_IMAGE_PART_TYPES = frozenset({'image_url', 'input_image'})


@dataclass(frozen=True)
class CompactionResult:
    before_bytes: int
    after_bytes: int
    removed_images: int

    @property
    def too_large(self) -> bool:
        return self.after_bytes > 0 and self._max_bytes > 0 and self.after_bytes > self._max_bytes

    _max_bytes: int = 0


def _json_bytes(value: object) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode('utf-8'))


def _image_url(part: dict) -> str:
    value = part.get('image_url')
    if isinstance(value, str):
        return value
    if isinstance(value, dict) and isinstance(value.get('url'), str):
        return value['url']
    value = part.get('url')
    return value if isinstance(value, str) else ''


def _base64_size(data: str) -> int | None:
    compact = data.rstrip()
    if not compact:
        return None
    padding = len(compact) - len(compact.rstrip('='))
    return max(0, (len(compact) * 3) // 4 - padding)


def _image_summary(part: dict) -> tuple[str, int | None]:
    url = _image_url(part)
    if not url.startswith('data:'):
        return ('remote', None) if url else ('unknown', None)
    header, separator, data = url.partition(',')
    if not separator or ';base64' not in header:
        return 'unknown', None
    media_type = header[5:].split(';', 1)[0] or 'image/*'
    return media_type, _base64_size(data)


def _format_size(size: int | None) -> str:
    if size is None:
        return '大小未知'
    if size >= 1024 * 1024:
        return f'{size / (1024 * 1024):.1f} MiB'
    if size >= 1024:
        return f'{size / 1024:.1f} KiB'
    return f'{size} B'


def _placeholder(part: dict, sequence: int) -> dict:
    media_type, size = _image_summary(part)
    return {
        'type': 'text',
        'text': f'{IMAGE_PLACEHOLDER}（第 {sequence} 张，{media_type}，约 {_format_size(size)}）',
    }


def compact_codearts_request(body: object, max_bytes: int) -> CompactionResult:
    """Compact images older than the latest user turn in a chat payload in place.

    The calculation uses the same compact UTF-8 JSON representation used by the
    HTTP client, so it tracks the actual wire payload closely.  The latest user
    turn is identified by the last ``role: user`` message and includes every
    later message, including tool results.  Images in that range are never
    changed, even when the request remains too large.
    """
    limit = max(1, int(max_bytes))
    before = _json_bytes(body)
    if before <= limit:
        return CompactionResult(before, before, 0, limit)
    if not isinstance(body, dict):
        return CompactionResult(before, before, 0, limit)
    messages = body.get('messages')
    if not isinstance(messages, list):
        return CompactionResult(before, before, 0, limit)

    latest_user_index = -1
    locations: list[tuple[int, int, int]] = []
    sequence = 0
    for message_index, message in enumerate(messages):
        if not isinstance(message, dict):
            continue
        if message.get('role') == 'user':
            latest_user_index = message_index
        content = message.get('content')
        if not isinstance(content, list):
            continue
        for part_index, part in enumerate(content):
            if isinstance(part, dict) and part.get('type') in _IMAGE_PART_TYPES:
                sequence += 1
                locations.append((message_index, part_index, sequence))

    current = before
    removed = 0
    for message_index, part_index, sequence in locations:
        if current <= limit:
            break
        if message_index >= latest_user_index >= 0:
            continue
        message = messages[message_index]
        content = message['content']
        old_part = content[part_index]
        new_part = _placeholder(old_part, sequence)
        delta = _json_bytes(old_part) - _json_bytes(new_part)
        if delta <= 0:
            continue
        content[part_index] = new_part
        current -= delta
        removed += 1

    after = _json_bytes(body)
    return CompactionResult(before, after, removed, limit)
