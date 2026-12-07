import { describe, expect, it, vi } from 'vitest';

import {
  restoreWikiRevision,
  revisionDetail,
  revisionLabel,
  type WikiRevisionNode,
} from './wikiHistoryUtils';

/** Echoes the key with its options, so a test reads which string was picked. */
const t = (key: string, opts?: Record<string, unknown>) => {
  const short = key.replace('settings.sources.wiki.', '');
  if (!opts) return short;
  const values = Object.entries(opts)
    .filter(([name]) => name !== 'interpolation')
    .map(([name, value]) => `${name}=${String(value)}`)
    .join(',');
  return `${short}(${values})`;
};

const revision = (fields: Partial<WikiRevisionNode>): WikiRevisionNode => ({
  id: 'r1',
  page_id: 'p1',
  path: '/a.md',
  version: 2,
  action: 'edit',
  ...fields,
});

const jsonResponse = (status: number, body: unknown = {}): Response =>
  ({
    ok: status >= 200 && status < 300,
    status,
    json: () => Promise.resolve(body),
  }) as unknown as Response;

describe('revisionLabel', () => {
  it('names a person by the name the API gives, and the reader as you', () => {
    expect(
      revisionLabel(
        revision({ channel: 'human', actor: 'u2', actor_name: 'lena@x.io' }),
        [],
        'u1',
        t,
      ),
    ).toBe('stamp.editedBy(who=lena@x.io)');
    expect(
      revisionLabel(revision({ channel: 'human', actor: 'u1' }), [], 'u1', t),
    ).toBe('stamp.editedBy(who=stamp.you)');
  });

  it('names an agent, and its widget and API key channels', () => {
    const agent = { id: 'a1', name: 'Support Bot' };
    expect(
      revisionLabel(
        revision({ channel: 'agent', actor: 'u1', agent }),
        [],
        'u1',
        t,
      ),
    ).toBe('stamp.editedBy(who=Support Bot)');
    expect(
      revisionLabel(revision({ channel: 'widget', agent }), [], 'u1', t),
    ).toBe('stamp.editedBy(who=stamp.widget(name=Support Bot))');
    expect(
      revisionLabel(revision({ channel: 'api_key', agent }), [], 'u1', t),
    ).toBe('stamp.editedBy(who=stamp.apiKey(name=Support Bot))');
  });

  it('reads just "Edited" with no channel or person, never "unknown"', () => {
    expect(revisionLabel(revision({}), [], 'u1', t)).toBe(
      'history.action.edited',
    );
  });

  it('names nobody for a person the reader is not shown', () => {
    const hidden = { channel: 'human', actor: null, actor_name: null };
    expect(revisionLabel(revision(hidden), [], 'u1', t)).toBe(
      'history.action.edited',
    );
    expect(
      revisionLabel(revision({ action: 'delete', ...hidden }), [], 'u1', t),
    ).toBe('history.action.deleted');
  });

  it('labels a conversion as one', () => {
    expect(
      revisionLabel(
        revision({ action: 'create', channel: 'conversion', actor: 'u1' }),
        [],
        'u1',
        t,
      ),
    ).toBe('stamp.conversion');
  });

  it('labels each action', () => {
    const who = { channel: 'human', actor: 'u2', actor_name: 'Lena' };
    expect(
      revisionLabel(revision({ action: 'create', ...who }), [], 'u1', t),
    ).toBe('history.action.createdBy(who=Lena)');
    expect(
      revisionLabel(revision({ action: 'rename', ...who }), [], 'u1', t),
    ).toBe('history.action.renamedBy(who=Lena)');
    expect(
      revisionLabel(revision({ action: 'delete', ...who }), [], 'u1', t),
    ).toBe('history.action.deletedBy(who=Lena)');
    expect(revisionLabel(revision({ action: 'delete' }), [], 'u1', t)).toBe(
      'history.action.deleted',
    );
  });

  it('names the version a restore copied when the list holds it', () => {
    const first = revision({ id: 'r0', version: 1, action: 'create' });
    const restore = revision({
      id: 'r3',
      version: 3,
      action: 'restore',
      restored_from: 'r0',
      channel: 'human',
      actor: 'u2',
      actor_name: 'Lena',
    });
    expect(revisionLabel(restore, [restore, first], 'u1', t)).toBe(
      'history.action.restoredVersionBy(version=1,who=Lena)',
    );
    expect(revisionLabel(restore, [restore], 'u1', t)).toBe(
      'history.action.restoredBy(who=Lena)',
    );
  });
});

describe('revisionDetail', () => {
  it('adds the path a rename came from', () => {
    const renamed = revision({ id: 'r2', action: 'rename', path: '/b.md' });
    const before = revision({ id: 'r1', version: 1, path: '/a.md' });
    expect(revisionDetail(renamed, [renamed, before])).toEqual({
      fromPath: '/a.md',
      origins: [],
    });
  });

  it('names a conversion origin by title, else path', () => {
    const converted = revision({
      action: 'create',
      channel: 'conversion',
      origin_documents: [
        { title: 'Contract A', path: 'contracts/a.pdf' },
        { path: 'contracts/b.pdf' },
        {},
      ],
    });
    expect(revisionDetail(converted, [converted]).origins).toEqual([
      'Contract A',
      'contracts/b.pdf',
    ]);
  });
});

describe('restoreWikiRevision', () => {
  it('returns the restored page', async () => {
    const service = {
      restoreWikiRevision: vi
        .fn()
        .mockResolvedValue(jsonResponse(200, { page: { path: '/a.md' } })),
    };
    await expect(
      restoreWikiRevision(service, 'doc', 'r1', 4, 'tok'),
    ).resolves.toEqual({ status: 'restored', page: { path: '/a.md' } });
    expect(service.restoreWikiRevision).toHaveBeenCalledWith(
      'doc',
      'r1',
      { expected_version: 4 },
      'tok',
    );
  });

  it('sends version 0 (a page read as deleted), none when unknown, and maps 409 and 403', async () => {
    const service = {
      restoreWikiRevision: vi
        .fn()
        .mockResolvedValueOnce(jsonResponse(409))
        .mockResolvedValueOnce(jsonResponse(409))
        .mockResolvedValueOnce(jsonResponse(403))
        .mockResolvedValueOnce(jsonResponse(500)),
    };
    await expect(
      restoreWikiRevision(service, 'doc', 'r1', 0, null),
    ).resolves.toEqual({ status: 'conflict' });
    expect(service.restoreWikiRevision.mock.calls[0][2]).toEqual({
      expected_version: 0,
    });
    await restoreWikiRevision(service, 'doc', 'r1', undefined, null);
    expect(service.restoreWikiRevision.mock.calls[1][2]).toEqual({});
    await expect(
      restoreWikiRevision(service, 'doc', 'r1', 1, null),
    ).resolves.toEqual({ status: 'forbidden' });
    await expect(
      restoreWikiRevision(service, 'doc', 'r1', 1, null),
    ).resolves.toEqual({ status: 'error' });
  });
});
