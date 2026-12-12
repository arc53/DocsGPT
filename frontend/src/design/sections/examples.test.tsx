import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { Provider } from 'react-redux';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';

import store from '@/store';

import ButtonSection from './ButtonSection';
import OverlaySection from './OverlaySection';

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
