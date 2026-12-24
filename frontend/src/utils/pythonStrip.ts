/**
 * Python's str.strip() also strips U+001C to U+001F and U+0085,
 * and keeps U+FEFF.
 */
const PY_SPACE =
  '\\t\\n\\v\\f\\r\\u001c-\\u001f \\u0085\\u00a0\\u1680\\u2000-\\u200a\\u2028\\u2029\\u202f\\u205f\\u3000';
const PY_STRIP = new RegExp(`^[${PY_SPACE}]+|[${PY_SPACE}]+$`, 'g');

export function pythonStrip(value: string): string {
  return value.replace(PY_STRIP, '');
}
