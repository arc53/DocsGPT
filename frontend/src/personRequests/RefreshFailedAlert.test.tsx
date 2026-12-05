import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import '../locale/i18n';

import RefreshFailedAlert from './RefreshFailedAlert';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

let container: HTMLDivElement;
let root: Root;

beforeEach(() => {
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(() => {
  act(() => root.unmount());
  container.remove();
});

const retryButton = () => {
  const button = container.querySelector('button');
  if (!button) throw new Error('no Retry button');
  return button;
};

describe('RefreshFailedAlert', () => {
  it('shows the Retry busy while the reload runs, and idle again once it settles', async () => {
    let finish: () => void = () => undefined;
    const onRetry = vi.fn(
      () =>
        new Promise<void>((resolve) => {
          finish = resolve;
        }),
    );
    act(() => root.render(<RefreshFailedAlert onRetry={onRetry} />));
    expect(retryButton().getAttribute('aria-busy')).toBeNull();

    act(() => retryButton().click());

    expect(onRetry).toHaveBeenCalledTimes(1);
    expect(retryButton().getAttribute('aria-busy')).toBe('true');
    expect(retryButton().disabled).toBe(true);

    await act(async () => finish());

    expect(retryButton().getAttribute('aria-busy')).toBeNull();
    expect(retryButton().disabled).toBe(false);
  });

  it('is idle again after a reload that rejects', async () => {
    let fail: () => void = () => undefined;
    const onRetry = vi.fn(
      () =>
        new Promise<void>((_, reject) => {
          fail = () => reject(new Error('offline'));
        }),
    );
    act(() => root.render(<RefreshFailedAlert onRetry={onRetry} />));
    act(() => retryButton().click());
    expect(retryButton().getAttribute('aria-busy')).toBe('true');

    await act(async () => {
      fail();
      await Promise.resolve();
    });

    expect(retryButton().getAttribute('aria-busy')).toBeNull();
  });
});
