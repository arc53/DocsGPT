/**
 * Bound a request including consumption of its body. Race the abort so even
 * a reader that ignores cancellation cannot hold a save queue indefinitely.
 * A timeout leaves the result of a write unknown.
 */
export async function withDeadline<T>(
  run: (signal: AbortSignal) => Promise<T>,
): Promise<T> {
  const controller = new AbortController();
  const { signal } = controller;
  const timer = window.setTimeout(() => controller.abort(), 30_000);
  try {
    return await Promise.race([
      run(signal),
      new Promise<never>((_, reject) =>
        signal.addEventListener('abort', () => reject(signal.reason)),
      ),
    ]);
  } finally {
    window.clearTimeout(timer);
  }
}
