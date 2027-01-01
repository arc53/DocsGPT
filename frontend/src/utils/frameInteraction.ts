/** Count only accepted actions. A refused one never delays the next try. */
export function frameActionLimit(max: number, windowMs: number) {
  let recent: number[] = [];
  return () => {
    const now = performance.now();
    recent = recent.filter((at) => now - at < windowMs);
    if (recent.length >= max) return false;
    recent.push(now);
    return true;
  };
}
