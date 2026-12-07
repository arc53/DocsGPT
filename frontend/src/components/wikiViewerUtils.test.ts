import { describe, expect, it, vi } from 'vitest';

import {
  buildWikiNavigator,
  embedStatusKey,
  findWikiPage,
  provenanceKey,
  saveWikiPage,
  stampWho,
  wikiLinkTarget,
  wikiPageLabel,
} from './wikiViewerUtils';
import { filterNavigatorLeaves } from './tree/navigatorUtils';

const jsonResponse = (status: number, body: unknown): Response =>
  ({
    ok: status >= 200 && status < 300,
    status,
    json: () => Promise.resolve(body),
  }) as unknown as Response;

describe('provenanceKey', () => {
  it('maps the current user to "you"', () => {
    expect(provenanceKey('human', 'user-1', 'user-1')).toBe('you');
  });

  it('maps agent and human writes', () => {
    expect(provenanceKey('agent', 'someone', 'user-1')).toBe('agent');
    expect(provenanceKey('human', 'someone', 'user-1')).toBe('human');
  });

  it('falls back to "unknown" for missing provenance', () => {
    expect(provenanceKey(null, null, null)).toBe('unknown');
    expect(provenanceKey('weird', 'someone', 'user-1')).toBe('unknown');
  });

  // Bug: the user's own agent's edits read "Edited by you".
  it('names the channel before the user', () => {
    expect(provenanceKey('agent', 'user-1', 'user-1')).toBe('agent');
    expect(provenanceKey(null, 'user-1', 'user-1')).toBe('unknown');
  });
});

describe('stampWho', () => {
  // The values a key is given; how it is interpolated is not part of the label.
  const t = (key: string, opts?: Record<string, unknown>) =>
    opts
      ? `${key}(${JSON.stringify(opts, (name, value) => (name === 'interpolation' ? undefined : value))})`
      : key;
  const page = (
    via: string,
    agent?: { id: string; name: string } | null,
    by: string | null = 'owner',
  ) => ({
    path: '/a.md',
    updated_via: via,
    updated_by: by,
    updated_agent: agent,
  });
  const bot = { id: 'a1', name: 'Support Bot' };

  it('names the agent behind a widget or API-key edit, not the owner', () => {
    expect(stampWho(page('widget', bot, null), 'owner', t)).toBe(
      'settings.sources.wiki.stamp.widget({"name":"Support Bot"})',
    );
    expect(stampWho(page('api_key', bot, null), 'owner', t)).toBe(
      'settings.sources.wiki.stamp.apiKey({"name":"Support Bot"})',
    );
  });

  it('falls back to "agent" when the agent is gone', () => {
    expect(stampWho(page('widget', null, null), 'owner', t)).toBe(
      'settings.sources.wiki.stamp.widget({"name":"settings.sources.wiki.stamp.agent"})',
    );
  });

  it('keeps a widget agent name with / and & as written', async () => {
    const { createInstance } = await import('i18next');
    const i18n = createInstance();
    await i18n.init({
      lng: 'en',
      resources: {
        en: {
          translation: {
            settings: {
              sources: { wiki: { stamp: { widget: '{{name}} (widget)' } } },
            },
          },
        },
      },
    });
    const named = { id: 'a1', name: 'Support / Bot & Co' };
    expect(
      stampWho(page('widget', named, null), 'owner', i18n.t.bind(i18n)),
    ).toBe('Support / Bot & Co (widget)');
  });

  it("names an agent's own edit by the agent", () => {
    expect(stampWho(page('agent', bot), 'owner', t)).toBe('Support Bot');
    expect(stampWho(page('agent', null), 'owner', t)).toBe(
      'settings.sources.wiki.stamp.agent',
    );
  });

  it('keeps "you" and "human" for people', () => {
    expect(stampWho(page('human', null, 'owner'), 'owner', t)).toBe(
      'settings.sources.wiki.stamp.you',
    );
    expect(stampWho(page('human', null, 'other'), 'owner', t)).toBe(
      'settings.sources.wiki.stamp.human',
    );
  });

  it('says a converted page came from a conversion', () => {
    expect(provenanceKey('conversion', 'owner', 'owner')).toBe('conversion');
    expect(stampWho(page('conversion'), 'owner', t)).toBe(
      'settings.sources.wiki.stamp.conversion',
    );
  });
});

describe('embedStatusKey', () => {
  it('says a pending page is indexing and a failed one is not indexed', () => {
    expect(embedStatusKey('pending')).toBe('indexing');
    expect(embedStatusKey('failed')).toBe('notIndexed');
  });

  it('says nothing for an embedded page or no status', () => {
    expect(embedStatusKey('embedded')).toBeNull();
    expect(embedStatusKey(undefined)).toBeNull();
  });
});

describe('saveWikiPage', () => {
  it('sends expected_version and returns the saved page', async () => {
    const updateWikiPage = vi
      .fn()
      .mockResolvedValue(
        jsonResponse(200, { page: { path: '/a.md', version: 3 } }),
      );
    const getWikiPage = vi.fn();
    const service = { updateWikiPage, getWikiPage };

    const outcome = await saveWikiPage(
      service,
      'src-1',
      '/a.md',
      'new body',
      2,
      'tok',
    );

    expect(updateWikiPage).toHaveBeenCalledWith(
      'src-1',
      { path: '/a.md', content: 'new body', expected_version: 2 },
      'tok',
    );
    expect(getWikiPage).not.toHaveBeenCalled();
    expect(outcome).toEqual({
      status: 'saved',
      page: { path: '/a.md', version: 3 },
    });
  });

  it('reloads the latest page on a 409 conflict', async () => {
    const updateWikiPage = vi.fn().mockResolvedValue(jsonResponse(409, {}));
    const getWikiPage = vi.fn().mockResolvedValue(
      jsonResponse(200, {
        page: { path: '/a.md', version: 5, content: 'their edit' },
      }),
    );
    const service = { updateWikiPage, getWikiPage };

    const outcome = await saveWikiPage(
      service,
      'src-1',
      '/a.md',
      'my edit',
      2,
      'tok',
    );

    expect(getWikiPage).toHaveBeenCalledWith('src-1', '/a.md', 'tok');
    expect(outcome).toEqual({
      status: 'conflict',
      page: { path: '/a.md', version: 5, content: 'their edit' },
    });
  });

  it('reports a page deleted since it was opened when the reload finds none', async () => {
    const updateWikiPage = vi.fn().mockResolvedValue(jsonResponse(409, {}));
    const getWikiPage = vi
      .fn()
      .mockResolvedValue(
        jsonResponse(404, { success: false, message: 'Page not found' }),
      );
    const service = { updateWikiPage, getWikiPage };

    const outcome = await saveWikiPage(
      service,
      'src-1',
      '/a.md',
      'my edit',
      2,
      'tok',
    );

    expect(outcome).toEqual({ status: 'deleted' });
  });

  it('reports forbidden on 403 without reloading', async () => {
    const updateWikiPage = vi.fn().mockResolvedValue(jsonResponse(403, {}));
    const getWikiPage = vi.fn();
    const service = { updateWikiPage, getWikiPage };

    const outcome = await saveWikiPage(
      service,
      'src-1',
      '/a.md',
      'x',
      1,
      'tok',
    );

    expect(getWikiPage).not.toHaveBeenCalled();
    expect(outcome).toEqual({ status: 'forbidden' });
  });

  it('reports a page over the size cap on 413 without reloading', async () => {
    const updateWikiPage = vi
      .fn()
      .mockResolvedValue(
        jsonResponse(413, { success: false, message: 'Page too large' }),
      );
    const getWikiPage = vi.fn();
    const service = { updateWikiPage, getWikiPage };

    const outcome = await saveWikiPage(
      service,
      'src-1',
      '/a.md',
      'x',
      1,
      'tok',
    );

    expect(getWikiPage).not.toHaveBeenCalled();
    expect(outcome).toEqual({ status: 'tooLarge' });
  });

  it('reports a generic error on other failures', async () => {
    const updateWikiPage = vi.fn().mockResolvedValue(jsonResponse(400, {}));
    const getWikiPage = vi.fn();
    const service = { updateWikiPage, getWikiPage };

    const outcome = await saveWikiPage(
      service,
      'src-1',
      '/a.md',
      'x',
      1,
      'tok',
    );

    expect(outcome).toEqual({ status: 'error' });
  });
});

describe('wikiPageLabel', () => {
  it('prefers the stored title', () => {
    expect(wikiPageLabel({ path: '/a/b.md', title: 'Hello' })).toBe('Hello');
  });

  it('turns a file name into sentence case', () => {
    expect(
      wikiPageLabel({ path: '/company/meeting-and-decision-norms.md' }),
    ).toBe('Meeting and decision norms');
    expect(wikiPageLabel({ path: '/people/leave_and_hours.md' })).toBe(
      'Leave and hours',
    );
  });

  it('calls the root index Home', () => {
    expect(wikiPageLabel({ path: '/index.md' })).toBe('Home');
    expect(wikiPageLabel({ path: '/sales/index.md' })).toBe('Index');
  });
});

describe('buildWikiNavigator', () => {
  it('puts root pages first (Home leading), then one group per top folder', () => {
    const nodes = buildWikiNavigator([
      { path: '/people/onboarding.md' },
      { path: '/company/mission.md' },
      { path: '/arc53.md' },
      { path: '/index.md' },
      { path: '/company/org/model.md' },
    ]);
    expect(nodes.map((n) => [n.kind, n.label])).toEqual([
      ['leaf', 'Home'],
      ['leaf', 'Arc53'],
      ['folder', 'company'],
      ['folder', 'people'],
    ]);
    expect(nodes[2].children!.map((n) => n.id)).toEqual([
      '/company/mission.md',
      '/company/org/model.md',
    ]);
    expect(nodes[2].count).toBe(2);
  });

  // A filter match's second line is the page's own folder, not only the top
  // folder its group is named after.
  it('gives each filter match its full parent path', () => {
    const nodes = buildWikiNavigator([
      { path: '/index.md' },
      { path: '/contracts/europe/2026/hamburg-port-dues.md' },
      { path: '/playbooks/hamburg-strike-plan.md' },
    ]);
    expect(
      filterNavigatorLeaves(nodes, 'hamburg').map((m) => m.parentPath),
    ).toEqual(['/contracts/europe/2026', '/playbooks']);
    expect(filterNavigatorLeaves(nodes, 'index')[0].parentPath).toBe('');
  });
});

describe('wikiLinkTarget', () => {
  it.each([
    [
      '/engineering/incident-response.md',
      '/index.md',
      'engineering/incident-response.md',
    ],
    [
      'data-classification.md',
      '/security/overview.md',
      'security/data-classification.md',
    ],
    [
      './data-classification.md',
      'security/overview.md',
      'security/data-classification.md',
    ],
    ['../people/leave.md', '/engineering/runbook.md', 'people/leave.md'],
    ['/a/b.md#section', '/index.md', 'a/b.md'],
    ['/Leave%20policy.md', '/index.md', 'Leave policy.md'],
  ])('resolves %s from %s', (href, from, expected) => {
    expect(wikiLinkTarget(href, from)).toBe(expected);
  });

  it.each(['https://www.arc53.com/', 'mailto:a@b.c', '#top', '//cdn.x/y', ''])(
    'leaves %s to the browser',
    (href) => {
      expect(wikiLinkTarget(href, '/index.md')).toBeNull();
    },
  );
});

describe('findWikiPage', () => {
  const pages = [
    { path: '/index.md', title: null, token_count: 1 },
    { path: '/people/leave.md', title: null, token_count: 1 },
  ];

  it('matches with or without the leading slash, and without .md', () => {
    expect(findWikiPage(pages, 'people/leave.md')?.path).toBe(
      '/people/leave.md',
    );
    expect(findWikiPage(pages, '/people/leave.md')?.path).toBe(
      '/people/leave.md',
    );
    expect(findWikiPage(pages, 'people/leave')?.path).toBe('/people/leave.md');
  });

  it('finds nothing for a page that does not exist', () => {
    expect(findWikiPage(pages, 'people/gone.md')).toBeUndefined();
  });
});
