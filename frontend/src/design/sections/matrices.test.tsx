import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';

import { ACTIONS, actionVariant } from '@/components/ui/actions';
import { badgeVariantNames } from '@/components/ui/badge';
import {
  buttonPlaceNames,
  buttonSizeNames,
  buttonVariantNames,
} from '@/components/ui/button';

import BadgeSection from './BadgeSection';
import ButtonSection from './ButtonSection';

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

// ButtonSection's ActionBar draws route tabs.
const render = async (element: React.ReactElement) => {
  await act(async () => root.render(<MemoryRouter>{element}</MemoryRouter>));
};

// The matrix columns: text sizes only (icon and link sizes have their own demos).
const MATRIX_SIZES = buttonSizeNames.filter(
  (size) => !size.startsWith('icon') && size !== 'inline' && size !== 'text',
);

describe('gallery matrices follow the cva config', () => {
  it('the Button matrix has one row per exported variant and one cell per size', async () => {
    await render(<ButtonSection />);
    const matrix = container.querySelector('[data-testid="button-matrix"]');
    expect(matrix).not.toBeNull();
    const rows = Array.from(matrix!.querySelectorAll(':scope > .contents'));
    expect(rows.map((row) => row.firstElementChild?.textContent)).toEqual(
      buttonVariantNames,
    );
    rows.forEach((row, index) => {
      const buttons = Array.from(row.querySelectorAll('[data-slot="button"]'));
      expect(buttons.map((b) => b.getAttribute('data-size'))).toEqual(
        MATRIX_SIZES,
      );
      buttons.forEach((b) =>
        expect(b.getAttribute('data-variant')).toBe(buttonVariantNames[index]),
      );
    });
  });

  it('lists every Button variant, including the special-purpose ones', () => {
    expect(buttonVariantNames).toEqual(
      expect.arrayContaining(['default', 'link', 'sidebar-item', 'combobox']),
    );
    expect(MATRIX_SIZES).toEqual(['xs', 'sm', 'default', 'lg', 'field']);
  });

  it('the Place matrix has one row per place, and every button in it names its place', async () => {
    await render(<ButtonSection />);
    const matrix = container.querySelector('[data-testid="button-places"]');
    expect(matrix).not.toBeNull();
    const rows = Array.from(matrix!.querySelectorAll(':scope > .contents'));
    expect(rows.map((row) => row.firstElementChild?.textContent)).toEqual(
      buttonPlaceNames,
    );
    rows.forEach((row, index) => {
      // An IconButton's data-slot is its tooltip trigger's, so match <button>.
      const buttons = Array.from(row.querySelectorAll('button'));
      expect(buttons.length).toBeGreaterThan(0);
      buttons.forEach((b) =>
        expect(b.getAttribute('data-place')).toBe(buttonPlaceNames[index]),
      );
      // Labelled and icon-only, except the footer, which has no icon place.
      const iconOnly = buttons.filter((b) => b.hasAttribute('aria-label'));
      expect(iconOnly.length > 0).toBe(buttonPlaceNames[index] !== 'footer');
    });
  });

  it('the verb table has one row per ACTIONS entry, drawn from the entry', async () => {
    await render(<ButtonSection />);
    const table = container.querySelector('[data-testid="action-verbs"]');
    expect(table).not.toBeNull();
    const rows = Array.from(table!.querySelectorAll(':scope > .contents'));
    expect(rows.map((row) => row.firstElementChild?.textContent)).toEqual(
      Object.keys(ACTIONS),
    );
    rows.forEach((row) => {
      const entry =
        ACTIONS[row.firstElementChild!.textContent as keyof typeof ACTIONS];
      const labelled = row.querySelector('button:not([aria-label])');
      if ('iconOnly' in entry) {
        // Download, Copy and Stop: the IconButton the app draws, no label.
        expect(labelled).toBeNull();
        const icon = row.querySelector('button[aria-label]');
        expect(icon?.getAttribute('data-variant')).toBe(
          entry.look === 'main' ? 'default' : 'ghost-muted',
        );
      } else {
        expect(labelled?.getAttribute('data-variant')).toBe(
          actionVariant(entry),
        );
      }
    });
  });

  it('shows one Badge per exported variant', async () => {
    await render(<BadgeSection />);
    // The matrix badges are labelled with their own variant name.
    const labels = Array.from(container.querySelectorAll('[data-slot="badge"]'))
      .filter(
        (badge) => badge.textContent === badge.getAttribute('data-variant'),
      )
      .map((badge) => badge.textContent);
    expect(labels).toEqual(badgeVariantNames);
  });
});
