import { act } from 'react';
import { createRoot } from 'react-dom/client';

import FittingTrack from './FittingTrack';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

it('offers one reachable choice control and carries focus across both transitions', () => {
  const host = document.createElement('div');
  document.body.appendChild(host);
  const root = createRoot(host);
  let resize: () => void;
  vi.stubGlobal(
    'ResizeObserver',
    class {
      constructor(fit: () => void) {
        resize = fit;
      }
      observe() {}
      disconnect() {}
    },
  );
  try {
    act(() =>
      root.render(
        <FittingTrack picker={<button>Choices</button>}>
          <button data-state="on">Active</button>
          <button>Other</button>
        </FittingTrack>,
      ),
    );
    const active = host.querySelector('button')!;
    const track = active.parentElement!;
    const container = host.firstElementChild!;
    let width = 280;
    Object.defineProperty(container, 'clientWidth', { get: () => width });
    Object.defineProperty(track, 'scrollWidth', { value: 300 });
    active.focus();
    act(() => resize());
    expect(active.closest('[inert]')?.getAttribute('aria-hidden')).toBe('true');
    expect(document.activeElement?.textContent).toBe('Choices');

    width = 300;
    act(() => resize());
    expect(host.querySelector('[inert]')).toBeNull();
    expect(host.textContent).not.toContain('Choices');
    expect(document.activeElement).toBe(active);
  } finally {
    act(() => root.unmount());
    host.remove();
    vi.unstubAllGlobals();
  }
});
