import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { Provider } from 'react-redux';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';

import store from '@/store';

import BadgeSection from './BadgeSection';
import ButtonSection from './ButtonSection';
import CardSection from './CardSection';
import OverlaySection from './OverlaySection';
import TableSection from './TableSection';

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

// The sections draw route tabs and footer links; the Overlays recipes
// (the agent preview) read the store.
const render = async (element: React.ReactElement) => {
  await act(async () =>
    root.render(
      <Provider store={store}>
        <MemoryRouter>{element}</MemoryRouter>
      </Provider>,
    ),
  );
};

/** An Example's body, found by its title. */
const example = (title: string): HTMLElement => {
  const heading = Array.from(container.querySelectorAll('h3')).find(
    (h3) => h3.textContent === title,
  );
  expect(heading, title).toBeDefined();
  return heading!.parentElement!.parentElement!.lastElementChild as HTMLElement;
};

describe('the Buttons gallery follows the button rules', () => {
  it('draws links with a trailing icon only (Which icon, step 2)', async () => {
    await render(<ButtonSection />);
    const body = example(
      'Links: in running text, standalone, with an icon, in a status Alert',
    );
    const links = Array.from(
      body.querySelectorAll<HTMLElement>('[data-variant="link"]'),
    );
    expect(links.length).toBeGreaterThan(0);
    for (const link of links)
      expect(link.firstChild?.nodeName, link.textContent!).not.toBe('svg');
    // A standalone link carries its arrow.
    const standalone = links.filter((l) => l.dataset.size === 'inline');
    expect(standalone.length).toBeGreaterThan(0);
    for (const link of standalone)
      expect(link.lastChild?.nodeName, link.textContent!).toBe('svg');
  });

  it('draws the labelled pressed toggle as a ToggleChip', async () => {
    await render(<ButtonSection />);
    const body = example('Pressed toggles');
    expect(
      body.querySelector('[data-slot="button"][data-variant="secondary"]'),
    ).toBeNull();
    const chips = body.querySelectorAll(
      '[data-slot="toggle-chip"][aria-pressed="true"]',
    );
    expect(chips.length).toBeGreaterThan(0);
  });

  it('places the Action menu samples instead of sizing them', async () => {
    await render(<ButtonSection />);
    const body = example('Action menu');
    const preview = Array.from(body.querySelectorAll('button')).find(
      (button) => button.textContent === 'Preview',
    );
    expect(preview?.dataset.place).toBe('chrome');
    expect(preview?.querySelector('.lucide-eye')).not.toBeNull();
    const save = Array.from(body.querySelectorAll('button')).find(
      (button) => button.textContent === 'Save',
    );
    expect(save?.dataset.place).toBe('chrome');
    const actions = Array.from(body.querySelectorAll('button')).find(
      (button) => button.textContent === 'Actions',
    );
    expect(actions?.dataset.place).toBe('footer');
  });

  it('shows an ActionBar in a row with segmented views and no menu of its own', async () => {
    await render(<ButtonSection />);
    const bar = container.querySelector<HTMLElement>(
      '[data-slot="action-bar"][data-place="row"]',
    );
    expect(bar).not.toBeNull();
    // Views without `to` are a segmented group, not route tabs.
    expect(bar!.querySelector('[data-slot="toggle-group"]')).not.toBeNull();
    expect(bar!.querySelector('nav')).toBeNull();
    // No `menu`: at full width there is no ⋯; a » appears once items move.
    expect(
      bar!.querySelector('[data-slot="dropdown-menu-trigger"]'),
    ).toBeNull();
  });
});

describe('the Overlays gallery shows every ModalActions extra', () => {
  const open = async (label: string) => {
    await render(<OverlaySection />);
    const trigger = Array.from(container.querySelectorAll('button')).find(
      (button) => button.textContent === label,
    );
    expect(trigger, label).toBeDefined();
    await act(async () => trigger!.click());
    const footer = document.body.querySelector(
      '[data-slot="modal-footer-start"]',
    );
    expect(footer, label).not.toBeNull();
    return footer as HTMLElement;
  };

  it('a link', async () => {
    const start = await open('md, extra link');
    const link = start.querySelector('a');
    expect(link?.getAttribute('href')).toBeTruthy();
    expect(link?.querySelector('.lucide-arrow-right')).not.toBeNull();
  });

  it('a note', async () => {
    const start = await open('md, extra note');
    expect(start.querySelector('p')).not.toBeNull();
    expect(start.querySelector('button')).toBeNull();
  });

  it('a destructive action', async () => {
    const start = await open('md, destructive extra');
    const button = start.querySelector('button');
    expect(button?.dataset.variant).toBe('ghost-destructive');
  });

  it('a disabled action with its reason', async () => {
    const start = await open('md, disabled extra');
    const button = start.querySelector('button');
    expect(button?.disabled).toBe(true);
    // The reason's tooltip hangs on a focusable wrapper.
    expect(start.querySelector('span[tabindex="0"]')).not.toBeNull();
  });
});

describe('the status demos say a status once', () => {
  const STATUS_VARIANTS = ['success', 'warning', 'destructive', 'info'];

  it.each([
    ['TableSection', TableSection],
    ['CardSection', CardSection],
    ['ButtonSection', ButtonSection],
  ] as const)(
    '%s draws a state as a StatusTag, never a coloured Badge',
    async (_name, Component) => {
      await render(<Component />);
      const coloured = Array.from(
        container.querySelectorAll<HTMLElement>('[data-slot="badge"]'),
      ).filter((badge) => STATUS_VARIANTS.includes(badge.dataset.variant!));
      expect(coloured.length).toBeGreaterThan(0);
      for (const badge of coloured)
        expect(badge.dataset.statusLevel, badge.textContent!).toBeDefined();
    },
  );

  it('names the states of the old demos with their decided levels', async () => {
    await render(<TableSection />);
    const levels = Array.from(
      example('Table with a status column').querySelectorAll<HTMLElement>(
        '[data-status-level]',
      ),
    ).map((tag) => [tag.dataset.statusLevel, tag.textContent]);
    expect(levels).toEqual([
      ['success', 'Success'],
      ['progress', 'Running'],
      ['neutral', 'Skipped'],
      ['danger', 'Timed out'],
    ]);

    await render(<ButtonSection />);
    const guardrails = example('Section panel toggle');
    expect(
      guardrails.querySelector('[data-status-level="danger"]')?.textContent,
    ).toBe('1 needs setup');

    await render(<CardSection />);
    expect(
      container.querySelector('[data-status-level="warning"]')?.textContent,
    ).toBe('Needs reconnecting');
  });

  it('shows one example per form', async () => {
    await render(<BadgeSection />);
    const forms = example('Status forms');
    expect(
      Array.from(forms.querySelectorAll(':scope > div > div > span')).map(
        (label) => label.textContent,
      ),
    ).toEqual([
      'nothing',
      'icon only',
      'tag',
      'tag + reason',
      'hint',
      'hint in a row',
      'long word',
      'Alert',
      'InlineMessage',
    ]);
    // The hint opens on a tap, except inside a row that is the control.
    const hinted = Array.from(
      forms.querySelectorAll<HTMLElement>('[data-status-level="warning"]'),
    ).filter((tag) => tag.textContent === 'Needs reconnecting');
    expect(hinted.map((tag) => tag.getAttribute('tabindex'))).toEqual([
      '0',
      null,
    ]);
    expect(hinted[1].closest('button')).not.toBeNull();
    // A reason beside a tag is plain.
    const reason = Array.from(forms.querySelectorAll('p')).find((p) =>
      p.textContent?.startsWith('Lena Fischer left the team'),
    );
    expect(reason?.className).toContain('text-muted-foreground');
    expect(
      Array.from(
        forms.querySelectorAll<HTMLElement>('[data-slot="inline-message"]'),
      ).map((message) => message.dataset.level),
    ).toEqual(['danger', 'warning', 'info']);
  });

  it('fills every slot of the step timeline, the ring for neutral', async () => {
    await render(<BadgeSection />);
    const steps = Array.from(
      example('Status column: a step timeline').querySelectorAll('li'),
    );
    const slots = steps.map((step) =>
      step.querySelector<HTMLElement>(
        '[data-slot="status-glyph"], [data-slot="status-mark"]',
      )!,
    );
    expect(slots.map((slot) => slot.dataset.level)).toEqual([
      'success',
      'danger',
      'progress',
      'warning',
      'neutral',
    ]);
    // The failed step has a hint, so it is a mark, and not a tab stop.
    expect(slots[1].dataset.slot).toBe('status-mark');
    expect(slots[1].hasAttribute('tabindex')).toBe(false);
    expect(slots[4].getAttribute('aria-label')).toBe('Not started');
  });

  it('puts a tag under an OptionCard title', async () => {
    await render(<BadgeSection />);
    const cards = example('A tag in a picker').querySelectorAll(
      '[data-slot="option-card"]',
    );
    expect(
      Array.from(cards).map(
        (card) =>
          card.querySelector<HTMLElement>('[data-status-level]')?.dataset
            .statusLevel,
      ),
    ).toEqual(['success', 'warning']);
  });

  it('gives the info Alert an info-level message, not progress', async () => {
    await render(<BadgeSection />);
    const info = container.querySelector(
      '[data-slot="alert"][data-variant="info"]',
    );
    expect(info?.textContent).not.toMatch(/in progress/i);
  });
});
