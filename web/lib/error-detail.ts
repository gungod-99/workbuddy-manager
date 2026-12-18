/**
 * 将后端错误体（包括 FastAPI 422 的对象数组 detail）规范化为可安全渲染的字符串。
 *
 * 为什么不能直接拿 `data.detail` 喂给 Toast/React：
 * FastAPI / Pydantic 参数校验失败时，`detail` 是
 * `[{type, loc, msg, input, ctx}, ...]` 数组而非字符串；若原样传进 JSX，
 * React 会直接抛出 "Objects are not valid as a React child" 导致整页崩溃。
 */
export function extractErrorDetail(raw: unknown): string {
  if (typeof raw === 'string') return raw;
  if (Array.isArray(raw)) {
    const parts = raw
      .map((item) => extractErrorDetail(item).replace(/^Value error,\s*/i, '').trim())
      .filter(Boolean);
    return parts.join('；');
  }
  if (raw && typeof raw === 'object') {
    const obj = raw as Record<string, unknown>;
    for (const key of ['msg', 'message', 'detail', 'error'] as const) {
      const text = extractErrorDetail(obj[key]).replace(/^Value error,\s*/i, '').trim();
      if (text) return text;
    }
    return '';
  }
  return '';
}
