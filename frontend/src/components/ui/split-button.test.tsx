import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { ShieldCheck } from 'lucide-react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { SplitButton } from './split-button';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

let container: HTMLDivElement;
let root: Root;

beforeEach(() => {
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
});

const render = async (element: React.ReactElement) => {
  await act(async () => root.render(element));
};

const halves = () =>
  Array.from(
    container.querySelectorAll<HTMLButtonElement>(
      '[data-slot="split-button"] > [data-slot="button"], [data-slot="split-button"] [data-slot="dropdown-menu-trigger"]',
    ),
  );

describe('SplitButton', () => {
  const onApprove = vi.fn();
  const onAlways = vi.fn();
  const split = (
    props: Partial<React.ComponentProps<typeof SplitButton>> = {},
  ) => (
    <SplitButton
      place="row"
      label="Approve"
      onClick={onApprove}
      menuLabel="More ways to approve"
      options={[
        {
          icon: ShieldCheck,
          label: "Approve, don't ask again",
          onClick: onAlways,
        },
      ]}
      {...props}
    />
  );

  it('is a text-only Main and a chevron half, both filled pills at the place size', async () => {
    await render(split());
    const [main, chevron] = halves();
    expect(main.textContent).toBe('Approve');
    expect(main.querySelector('svg')).toBeNull();
    expect(chevron.getAttribute('aria-label')).toBe('More ways to approve');
    expect(chevron.getAttribute('aria-haspopup')).toBe('menu');
    for (const half of [main, chevron]) {
      expect(half.getAttribute('data-variant')).toBe('default');
      expect(half.getAttribute('data-size')).toBe('sm');
    }
    // The two halves share one pill: square where they meet.
    expect(main.className).toContain('rounded-r-none');
    expect(chevron.className).toContain('rounded-l-none');
  });

  it('runs the Main on a click and the menu row on select', async () => {
    await render(split());
    const [main, chevron] = halves();
    await act(async () => main.click());
    expect(onApprove).toHaveBeenCalledTimes(1);
    await act(async () => {
      chevron.dispatchEvent(
        new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }),
      );
    });
    const item = document.querySelector<HTMLElement>(
      '[data-slot="dropdown-menu-item"]',
    )!;
    expect(item.textContent).toBe("Approve, don't ask again");
    await act(async () => item.click());
    expect(onAlways).toHaveBeenCalledTimes(1);
    expect(onApprove).toHaveBeenCalledTimes(1);
  });

  it('turns both halves off while busy or disabled', async () => {
    await render(split({ loading: true }));
    let [main, chevron] = halves();
    expect(main.getAttribute('aria-busy')).toBe('true');
    expect(chevron.disabled).toBe(true);
    await render(split({ disabled: true }));
    [main, chevron] = halves();
    expect(main.disabled).toBe(true);
    expect(chevron.disabled).toBe(true);
  });
});
