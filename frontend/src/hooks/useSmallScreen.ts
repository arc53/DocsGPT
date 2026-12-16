import { useSyncExternalStore } from 'react';

/** Below Tailwind's `sm` (640px): where a modal footer stacks its buttons. */
export const SMALL_SCREEN_QUERY = '(max-width: 639.98px)';

function subscribe(onChange: () => void): () => void {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function')
    return () => undefined;
  const media = window.matchMedia(SMALL_SCREEN_QUERY);
  media.addEventListener('change', onChange);
  return () => media.removeEventListener('change', onChange);
}

function getSnapshot(): boolean {
  return (
    typeof window.matchMedia === 'function' &&
    window.matchMedia(SMALL_SCREEN_QUERY).matches
  );
}

/**
 * True below 640px, the `sm` breakpoint. Not `useMediaQuery().isMobile`,
 * which is below 1024px. Read on the first render, so what it lays out is
 * right before the first paint.
 *
 * Returns:
 *   Whether the screen is narrower than 640px.
 */
export function useSmallScreen(): boolean {
  return useSyncExternalStore(subscribe, getSnapshot, () => false);
}
