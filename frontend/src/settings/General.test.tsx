import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const dispatch = vi.fn();
vi.mock('react-redux', () => ({
  useSelector: () => [],
  useDispatch: () => dispatch,
}));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string) => key,
    i18n: { changeLanguage: () => undefined, language: 'en' },
  }),
}));
vi.mock('../components/PageToolbar', () => ({ default: () => null }));
vi.mock('./TaskModelSection', () => ({
  default: () => <h2>settings.general.sections.models</h2>,
}));

import General from './General';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

let container: HTMLDivElement;
let root: Root;

beforeEach(() => {
  dispatch.mockClear();
  localStorage.setItem('selectedTheme', 'Light');
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
  localStorage.clear();
  document.documentElement.classList.remove('dark');
  document.body.classList.remove('dark');
});

describe('General theme', () => {
  it('keeps one theme selected and applies changes immediately', async () => {
    localStorage.setItem('selectedTheme', 'Dark');
    await act(async () => root.render(<General />));
    const group = container.querySelector('[role="radiogroup"]')!;
    expect(group?.getAttribute('aria-label')).toBe('settings.general.theme');
    const hint = document.getElementById(
      group.getAttribute('aria-describedby')!,
    );
    expect(hint?.textContent).toBe('settings.general.themeDescription');
    const [light, dark] =
      group.querySelectorAll<HTMLButtonElement>('[role="radio"]');
    expect(dark.getAttribute('aria-checked')).toBe('true');
    await act(async () => dark.click());
    expect(dark.getAttribute('aria-checked')).toBe('true');
    expect(localStorage.getItem('selectedTheme')).toBe('Dark');
    await act(async () => light.click());
    expect(light.getAttribute('aria-checked')).toBe('true');
    expect(dark.getAttribute('aria-checked')).toBe('false');
    expect(localStorage.getItem('selectedTheme')).toBe('Light');
    expect(document.documentElement.classList.contains('dark')).toBe(false);
  });
});

describe('General danger zone', () => {
  it('is the tinted card with the header inside and one field pill', async () => {
    await act(async () => root.render(<General />));
    const button = Array.from(container.querySelectorAll('button')).find(
      (b) => b.textContent === 'settings.general.deleteAllLabel',
    )!;
    expect(button.dataset.variant).toBe('destructive-outline');
    expect(button.dataset.size).toBe('field');
    expect(button.dataset.shape).toBe('pill');
    const card = button.closest<HTMLElement>('[data-slot="card"]')!;
    expect(card.dataset.tone).toBe('destructive');
    expect(card.dataset.padding).toBe('lg');
    const header = card.querySelector('[data-slot="section-header"]')!;
    expect(header.querySelector('h2')?.textContent).toBe(
      'settings.general.sections.dangerZone',
    );
    // It names the workspace whose chats it deletes.
    expect(header.textContent).toContain(
      'settings.general.deleteAllInWorkspace',
    );
    // No SettingRow left inside the zone.
    expect(card.querySelector('[data-slot="setting-row"]')).toBeNull();
    await act(async () => button.click());
    expect(dispatch).toHaveBeenCalled();
  });
});

describe('General sections', () => {
  it('groups appearance settings below a small heading in a full-width panel', async () => {
    await act(async () => root.render(<General />));
    const heading = container.querySelector('h2')!;
    const section = heading.closest('section')!;
    const panel = section.querySelector<HTMLElement>('[data-slot="card"]')!;
    expect(section.parentElement?.classList).not.toContain('max-w-3xl');
    expect(heading.classList).toContain('uppercase');
    expect(panel.dataset.variant).toBe('subtle');
    expect(panel.contains(heading)).toBe(false);
    expect(panel.querySelectorAll('[data-slot="setting-row"]')).toHaveLength(2);
  });

  // The chat prompt is picked on the Prompts page now.
  it('has Appearance, Models and the danger zone, and no Chat section', async () => {
    await act(async () => root.render(<General />));
    const headings = Array.from(container.querySelectorAll('h2')).map(
      (h) => h.textContent,
    );
    expect(headings).toEqual([
      'settings.general.sections.appearance',
      'settings.general.sections.models',
      'settings.general.sections.dangerZone',
    ]);
    expect(container.textContent).not.toContain('settings.general.prompt');
  });
});
