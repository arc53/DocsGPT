import type { TFunction } from 'i18next';

import type { Doc } from '../models/misc';
import {
  indexedTextValue,
  shortModelName,
  sourceKindLine,
} from './SourceDetailsPanel';

const t = ((key: string, opts?: Record<string, unknown>) =>
  opts && 'formatted' in opts
    ? `${opts.formatted} files`
    : key) as unknown as TFunction;

const doc = (fields: Partial<Doc>): Doc => ({
  name: 'S',
  date: '',
  model: '',
  ...fields,
});

describe('SourceDetailsPanel helpers', () => {
  it('names the kind, then where it comes from', () => {
    expect(sourceKindLine(t, doc({ files: 1 }))).toBe(
      'settings.sources.details.kind.files · 1 files',
    );
    expect(
      sourceKindLine(
        t,
        doc({
          website: { hosts: ['meridianfreight.com'], pages: 14 },
          syncFrequency: 'weekly',
        }),
      ),
    ).toBe(
      'settings.sources.details.kind.websites · meridianfreight.com · settings.sources.syncFrequency.weekly',
    );
    expect(
      sourceKindLine(
        t,
        doc({ type: 'connector:file', provider: 'google_drive', files: 7 }),
        { name: "Lena's Drive" },
      ),
    ).toBe("Google Drive · Lena's Drive · 7 files");
  });

  it('says the indexed text size, zero included; a dash while unknown', () => {
    expect(indexedTextValue(t, 0)).toBe('settings.sources.details.zeroBytes');
    expect(indexedTextValue(t, 2048)).toBe('2 KB');
    expect(indexedTextValue(t, null)).toBe('—');
    expect(indexedTextValue(t, undefined)).toBe('—');
  });

  it('shortens a model to its last segment', () => {
    expect(
      shortModelName('huggingface_sentence-transformers/all-mpnet-base-v2'),
    ).toBe('all-mpnet-base-v2');
    expect(shortModelName('text-embedding-3-small')).toBe(
      'text-embedding-3-small',
    );
  });
});
