import i18next, { type TFunction } from 'i18next';
import { beforeAll, describe, expect, it } from 'vitest';

import en from '../locale/en.json';
import { exportAccessLines, type ExportBlocker } from './exportRefusal';

const item = (overrides: Partial<ExportBlocker>): ExportBlocker => ({
  type: 'tool',
  id: '1a2b3c4d-0000-4000-8000-000000000000',
  name: 'Search & fetch',
  reason: 'access',
  ...overrides,
});

describe('exportAccessLines', () => {
  let t: TFunction;

  beforeAll(async () => {
    const i18n = i18next.createInstance();
    t = await i18n.init({
      lng: 'en',
      resources: { en: { translation: en } },
    });
  });

  it('names what to ask access for, and gives an unnamed item its kind and a short id', () => {
    expect(
      exportAccessLines(t, [item({}), item({ type: 'source', name: null })]),
    ).toEqual([
      'You need Editor access to: Tool “Search & fetch” and Source 1a2b3c4d. Ask for it, or ask a colleague who has it to export the agent.',
    ]);
  });

  it('never suggests asking for access nobody can give', () => {
    const lines = exportAccessLines(t, [
      item({ type: 'model', name: 'House model', reason: 'private' }),
      item({ type: 'folder', name: null, reason: 'private' }),
      item({ type: 'prompt', name: 'Triage', reason: 'team_locked' }),
    ]);
    expect(lines).toHaveLength(2);
    expect(lines[0]).toContain('Model “House model” and Folder 1a2b3c4d');
    expect(lines[1]).toContain('Prompt “Triage”');
    expect(lines.join()).not.toContain('need Editor access');
  });

  it.each([undefined, [], [item({ reason: 'token' })]])(
    'falls back to the general rule when no known item is listed',
    (items) => {
      expect(exportAccessLines(t, items)).toEqual([
        en.agents.exportAccessRequired,
      ]);
    },
  );
});
