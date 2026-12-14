import { act } from 'react';
import { createRoot } from 'react-dom/client';

import FittingTrack from './FittingTrack';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

it.each([false, true])(
  'carries focus across both transitions (portalled menu open: %s)',
  (open) => {
    const host = document.createElement('div');
    const menu = document.createElement('div');
    menu.id = 'kind-options';
    const option = document.createElement('button');
    menu.appendChild(option);
    document.body.append(host, menu);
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
          <FittingTrack
            picker={
              <button aria-controls={menu.id} aria-expanded={open}>
                Choices
              </button>
            }
          >
            <button tabIndex={0}>Other</button>
            <button data-state="on" tabIndex={-1}>
              Active
            </button>
          </FittingTrack>,
        ),
      );
      const active = host.querySelector<HTMLButtonElement>('[data-state=on]')!;
      const track = active.parentElement!;
      const container = host.firstElementChild!;
      let width = 280;
      Object.defineProperty(container, 'clientWidth', { get: () => width });
      Object.defineProperty(track, 'scrollWidth', { value: 300 });
      active.focus();
      act(() => resize());
      expect(active.closest('[inert]')?.getAttribute('aria-hidden')).toBe(
        'true',
      );
      expect(document.activeElement?.textContent).toBe('Choices');

      width = 300;
      if (open) {
        option.focus();
        // Radix dismisses the list on resize before the observer runs.
        act(() => {
          window.dispatchEvent(new Event('resize'));
          menu.remove();
        });
      }
      act(() => resize());
      expect(host.querySelector('[inert]')).toBeNull();
      expect(host.textContent).not.toContain('Choices');
      expect(document.activeElement).toBe(active);
    } finally {
      act(() => root.unmount());
      host.remove();
      menu.remove();
      vi.unstubAllGlobals();
    }
  },
);

it('reserves the neighboring picker and gap even after collapsing', () => {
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
    const render = (visible: boolean) =>
      act(() =>
        root.render(
          <FittingTrack
            beside={<button>Usage</button>}
            picker={<button>Choices</button>}
          >
            {visible && <button>All</button>}
          </FittingTrack>,
        ),
      );
    render(true);
    const group = host.firstElementChild as HTMLElement;
    const usage = group.lastElementChild!.querySelector('button')!;
    const track = group.querySelector('button')!.parentElement!;
    let width = 421;
    group.style.columnGap = '12px';
    Object.defineProperty(group, 'clientWidth', { get: () => width });
    Object.defineProperty(usage.parentElement, 'offsetWidth', { value: 110 });
    Object.defineProperty(track, 'scrollWidth', { value: 300 });
    usage.focus();
    act(() => resize());
    expect(host.textContent).toContain('Choices');
    width = 422;
    act(() => resize());
    expect(host.textContent).not.toContain('Choices');
    expect(document.activeElement).toBe(usage);
    // Selecting a usage can leave just one kind, hiding that filter.
    render(false);
    expect(group.children).toHaveLength(1);
    expect(document.activeElement).toBe(usage);
  } finally {
    act(() => root.unmount());
    host.remove();
    vi.unstubAllGlobals();
  }
});
