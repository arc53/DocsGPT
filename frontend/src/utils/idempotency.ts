// Per-user-action key for the ``Idempotency-Key`` header. Server
// scopes by user, so cross-user reuse is harmless.
export function newIdempotencyKey(): string {
  if (
    typeof crypto !== 'undefined' &&
    typeof crypto.randomUUID === 'function'
  ) {
    return crypto.randomUUID();
  }
  // Fallback for older Safari / jsdom; uniqueness is enough.
  const rand = () => Math.random().toString(16).slice(2, 10);
  return `${rand()}-${rand()}-${rand()}-${rand()}`;
}

/** 53-bit string hash (cyrb53); ``seed`` picks one of a family. */
function cyrb53(text: string, seed: number): number {
  let h1 = 0xdeadbeef ^ seed;
  let h2 = 0x41c6ce57 ^ seed;
  for (let i = 0; i < text.length; i++) {
    const ch = text.charCodeAt(i);
    h1 = Math.imul(h1 ^ ch, 2654435761);
    h2 = Math.imul(h2 ^ ch, 1597334677);
  }
  h1 = Math.imul(h1 ^ (h1 >>> 16), 2246822507);
  h1 ^= Math.imul(h2 ^ (h2 >>> 13), 3266489909);
  h2 = Math.imul(h2 ^ (h2 >>> 16), 2246822507);
  h2 ^= Math.imul(h1 ^ (h1 >>> 13), 3266489909);
  return 4294967296 * (2097151 & h2) + (h1 >>> 0);
}

/**
 * Compare request bodies without retaining their contents. The portable
 * fallback on plain HTTP is for matching retries, never authentication.
 */
export async function idempotencyFingerprint(value: string): Promise<string> {
  const subtle = globalThis.crypto?.subtle;
  if (subtle) {
    try {
      const digest = await subtle.digest(
        'SHA-256',
        new TextEncoder().encode(value),
      );
      const hex = Array.from(new Uint8Array(digest), (byte) =>
        byte.toString(16).padStart(2, '0'),
      ).join('');
      return hex;
    } catch {
      // Fall through to the portable hash.
    }
  }
  const hex = [1, 2, 3, 4]
    .map((seed) => cyrb53(value, seed).toString(16).padStart(14, '0'))
    .join('');
  return `h:${hex}`;
}
