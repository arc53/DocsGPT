import i18n from 'i18next';
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { expect, it } from 'vitest';

import de from '../locale/de.json';
import ResearchProgress from './ResearchProgress';

it('keeps the translated research summary and time when opening a completed plan', async () => {
  const messages = i18n.createInstance();
  await messages.use(initReactI18next).init({
    lng: 'de',
    resources: { de: { translation: de } },
  });
  const container = document.createElement('div');
  const root = createRoot(container);
  const research = {
    plan: ['Rates', 'Routes', 'Carriers'].map((query) => ({
      query,
      status: 'complete' as const,
    })),
    status: 'complete',
    elapsed_seconds: 48,
  };
  try {
    act(() => {
      root.render(
        <I18nextProvider i18n={messages}>
          <ResearchProgress research={research} />
        </I18nextProvider>,
      );
    });
    const header = container.querySelector('button')!;
    expect(header.textContent).toBe('3 Themen recherchiert');
    expect(header.getAttribute('aria-expanded')).toBe('false');
    expect(container.textContent).toContain('Abgeschlossen · 48s');
    act(() => header.click());
    expect(header.getAttribute('aria-expanded')).toBe('true');
    expect(container.querySelectorAll('[data-level="success"]')).toHaveLength(
      3,
    );
    expect(container.textContent).toContain('Carriers');
    expect(container.textContent).toContain('Abgeschlossen · 48s');
  } finally {
    act(() => root.unmount());
  }
});
