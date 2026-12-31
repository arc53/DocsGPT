type AccountHandler = () => void;

const deactivatedHandlers = new Set<AccountHandler>();

/**
 * Calls `handler` when the server answers 403 `account_deactivated`: the
 * signed-in account was turned off, so every other request is refused too.
 *
 * Returns:
 *   A function that removes the handler.
 */
export function onAccountDeactivated(handler: AccountHandler): () => void {
  deactivatedHandlers.add(handler);
  return () => {
    deactivatedHandlers.delete(handler);
  };
}

/**
 * Reports an account refusal the API client read from a response body.
 *
 * Args:
 *   status: The response's HTTP status.
 *   error: The body's `error` code.
 */
export function reportAccountRefusal(status: number, error: unknown): void {
  if (status !== 403 || error !== 'account_deactivated') return;
  deactivatedHandlers.forEach((handler) => handler());
}

/**
 * The same for a request outside the API client, from its body as text (an
 * upload's XHR).
 *
 * Args:
 *   status: The response's HTTP status.
 *   text: The body; one that isn't JSON reports nothing.
 */
export function reportAccountRefusalText(status: number, text: string): void {
  if (status !== 403) return;
  try {
    reportAccountRefusal(status, JSON.parse(text)?.error);
  } catch {
    // Not JSON: nothing to report.
  }
}
