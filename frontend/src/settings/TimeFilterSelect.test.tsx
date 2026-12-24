import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

import TimeFilterSelect from './TimeFilterSelect';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

describe('TimeFilterSelect', () => {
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

  it('is named, grows with its value, and opens a menu as wide as its longest window', async () => {
    act(() =>
      root.render(<TimeFilterSelect value="last_30_days" onChange={vi.fn()} />),
    );
    const trigger = container.querySelector<HTMLElement>(
      '[data-slot="select-trigger"]',
    )!;
    expect(trigger.getAttribute('aria-label')).toBe(
      'activity.history.periodFilter',
    );
    const classes = trigger.className.split(' ');
    expect(classes).toContain('min-w-[125px]');
    expect(classes.some((c) => /^w-\[/.test(c))).toBe(false);
    await act(async () => {
      trigger.dispatchEvent(
        new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }),
      );
    });
    const menu = document.querySelector<HTMLElement>(
      '[data-slot="select-content"]',
    )!;
    expect(menu.className.split(' ')).toContain('w-auto');
  });

  const openOptions = async () => {
    const trigger = container.querySelector<HTMLElement>(
      '[data-slot="select-trigger"]',
    )!;
    await act(async () => {
      trigger.dispatchEvent(
        new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }),
      );
    });
    return Array.from(document.querySelectorAll('[role="option"]')).map(
      (option) => option.textContent,
    );
  };

  it('offers 90 days after 30 days', async () => {
    const onChange = vi.fn();
    act(() =>
      root.render(
        <TimeFilterSelect value="last_30_days" onChange={onChange} />,
      ),
    );
    const P = 'settings.analytics.filterOptions';
    expect(await openOptions()).toEqual([
      `${P}.hour`,
      `${P}.last24Hours`,
      `${P}.last7Days`,
      `${P}.last15Days`,
      `${P}.last30Days`,
      `${P}.last90Days`,
    ]);
    const ninety = Array.from(
      document.querySelectorAll<HTMLElement>('[role="option"]'),
    ).find((option) => option.textContent === `${P}.last90Days`)!;
    await act(async () => {
      ninety.dispatchEvent(
        new PointerEvent('pointerup', { bubbles: true, pointerType: 'mouse' }),
      );
      ninety.click();
    });
    expect(onChange).toHaveBeenCalledWith('last_90_days');
  });

  it('leaves out the windows longer than maxDays, but never the one picked', async () => {
    const P = 'settings.analytics.filterOptions';
    act(() =>
      root.render(
        <TimeFilterSelect
          value="last_7_days"
          maxDays={14}
          onChange={vi.fn()}
        />,
      ),
    );
    expect(await openOptions()).toEqual([
      `${P}.hour`,
      `${P}.last24Hours`,
      `${P}.last7Days`,
    ]);
    act(() => root.unmount());
    root = createRoot(container);
    act(() =>
      root.render(
        <TimeFilterSelect
          value="last_30_days"
          maxDays={60}
          onChange={vi.fn()}
        />,
      ),
    );
    expect((await openOptions()).at(-1)).toBe(`${P}.last30Days`);
  });
});
