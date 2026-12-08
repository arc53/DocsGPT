import type { TFunction } from 'i18next';

import type { Doc } from '../models/misc';
import {
  addedByNote,
  indexedTextValue,
  shortModelName,
  sourceKindLine,
} from './SourceDetailsPanel';

const t = ((key: string, opts?: Record<string, unknown>) =>
  opts && 'formatted' in opts
    ? `${opts.formatted} files`
    : key) as unknown as TFunction;

const named = ((key: string, opts?: Record<string, unknown>) =>
  opts && 'name' in opts ? `${key}(${String(opts.name)})` : key) as TFunction;

const b64url = (value: object) =>
  btoa(JSON.stringify(value))
    .replace(/=+$/, '')
    .replace(/\+/g, '-')
    .replace(/\//g, '_');
const tokenFor = (sub: string) =>
  `${b64url({ alg: 'HS256' })}.${b64url({ sub })}.sig`;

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

  it('says "by you" for the reader, signed in or on an install without auth', () => {
    const me = { user_id: 'oidc|8f2c1d9e7a6b5c4d3e2f1a0b', label: 'x' };
    expect(addedByNote(named, me, tokenFor(me.user_id))).toBe(
      'settings.sources.details.addedByYou',
    );
    // No auth: every request is the user "local", and there is no token.
    expect(addedByNote(named, { user_id: 'local', label: 'local' }, null)).toBe(
      'settings.sources.details.addedByYou',
    );
  });

  it('names anyone else as the app does, a bare user id cut short', () => {
    expect(
      addedByNote(
        named,
        { user_id: 'u2', label: 'dana@meridian.example' },
        tokenFor('u1'),
      ),
    ).toBe('settings.sources.details.addedBy(dana@meridian.example)');
    const sub = 'oidc|8f2c1d9e7a6b5c4d3e2f1a0b9c8d';
    expect(
      addedByNote(named, { user_id: sub, label: sub }, tokenFor('u1')),
    ).toBe('settings.sources.details.addedBy(oidc|8f2c1d9…1a0b9c8d)');
    // Signed in as someone else, "local" is just another id.
    expect(
      addedByNote(named, { user_id: 'local', label: 'local' }, tokenFor('u1')),
    ).toBe('settings.sources.details.addedBy(local)');
  });

  it('adds no note for nobody or someone the reader may not see named', () => {
    expect(addedByNote(named, null, null)).toBeNull();
    expect(
      addedByNote(named, { user_id: null, label: null }, tokenFor('u1')),
    ).toBeNull();
  });
});
