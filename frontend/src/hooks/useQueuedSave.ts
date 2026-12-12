import { useCallback, useRef } from 'react';

/**
 * Runs a form's saves one at a time, so an older save can't land after a
 * newer one: the inline Save and the leave dialog's Save both go through
 * it. A save asked for while another runs waits for that one to settle
 * (failed or not), then runs the newest `save`, so it sends what the form
 * holds by then, not what it held when it was asked for.
 *
 * Args:
 *   save: Sends the form; it rejects when the save fails. Its `queued()`
 *     says whether another save now waits behind it: that one sends the
 *     form as it stands, so this one's answer mustn't overwrite the form.
 *
 * Returns:
 *   A stable `run()` that settles as its own save does.
 */
export function useQueuedSave(
  save: (queued: () => boolean) => Promise<void>,
): () => Promise<void> {
  const saveRef = useRef(save);
  saveRef.current = save;
  const running = useRef<Promise<void>>(Promise.resolve());

  return useCallback(() => {
    // Only the caller of the failed save hears of its failure.
    const next: Promise<void> = running.current
      .catch(() => undefined)
      .then(() => saveRef.current(() => running.current !== next));
    running.current = next;
    return next;
  }, []);
}
