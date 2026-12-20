import { configureStore } from '@reduxjs/toolkit';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { Provider } from 'react-redux';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

const getQuotas = vi.fn();
const deleteQuota = vi.fn();
const setQuota = vi.fn();
const searchTeams = vi.fn();
vi.mock('../api/services/adminService', () => ({
  default: {
    setQuota: (...args: unknown[]) => setQuota(...args),
    getQuotas: (...a: unknown[]) => getQuotas(...a),
    deleteQuota: (...a: unknown[]) => deleteQuota(...a),
  },
}));
vi.mock('../api/services/teamsService', () => ({
  default: { searchAdminTeams: (...a: unknown[]) => searchTeams(...a) },
}));

import { prefSlice } from '../preferences/preferenceSlice';
import Quotas from './Quotas';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const policy = (i: number, scope: 'team' | 'user') => ({
  scope,
  subject_id: `${scope}-${i}`,
  bucket: 'all',
  enabled: true,
  token_limit: 1000,
  token_unlimited: false,
  cost_limit_usd: null,
  cost_unlimited: true,
  note: null,
  updated_at: null,
  team_name: scope === 'team' ? `Team ${i}` : undefined,
  member_count: 3,
  email: null as string | null,
});

const quotas = (teamsTotal: number, usersTotal: number) => ({
  json: async () => ({
    success: true,
    period: 'month',
    resets_at: '2026-10-01T00:00:00Z',
    instance: [],
    teams: Array.from({ length: Math.min(25, teamsTotal) }, (_, i) =>
      policy(i, 'team'),
    ),
    users: Array.from({ length: Math.min(25, usersTotal) }, (_, i) =>
      policy(i, 'user'),
    ),
    unpriced_models: [],
    teams_total: teamsTotal,
    users_total: usersTotal,
    bucket_counts: { all: teamsTotal + usersTotal, direct: 2, agent: 0 },
  }),
});

describe('Quotas paging', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    getQuotas.mockReset();
    deleteQuota.mockReset().mockResolvedValue({
      ok: true,
      json: async () => ({ success: true }),
    });
    searchTeams.mockReset().mockResolvedValue({ teams: [] });
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });
  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
  });

  const render = async () => {
    const store = configureStore({
      reducer: { preference: prefSlice.reducer },
    });
    await act(async () =>
      root.render(
        <Provider store={store}>
          <Quotas />
        </Provider>,
      ),
    );
    for (let i = 0; i < 5; i += 1) await act(async () => Promise.resolve());
  };
  const pagers = () =>
    Array.from(
      container.querySelectorAll<HTMLElement>('[data-slot="pagination-full"]'),
    );

  it('a user override names the user by email over the user id', async () => {
    const res = quotas(0, 2);
    getQuotas.mockResolvedValue({
      json: async () => {
        const body = await res.json();
        body.users[0].email = 'u0@example.com';
        return body;
      },
    });
    await render();
    const cells = Array.from(
      container.querySelectorAll('tbody tr td:first-child'),
    ).map((td) => td.textContent);
    expect(cells).toContainEqual(expect.stringContaining('u0@example.com'));
    expect(cells).toContainEqual(expect.stringContaining('user-0'));
    expect(cells).toContainEqual(expect.stringContaining('user-1'));
  });

  it('asks for the first page of each table, 25 rows each', async () => {
    getQuotas.mockResolvedValue(quotas(2, 1));
    await render();
    expect(getQuotas.mock.calls[0][1]).toEqual({
      teamsPage: 1,
      usersPage: 1,
      pageSize: 25,
      teamsQ: '',
      usersQ: '',
      bucket: 'all',
    });
    // Small tables: no search and no pager, as before.
    expect(
      container.querySelector('input[placeholder="Search teams"]'),
    ).toBeNull();
    expect(pagers()).toHaveLength(0);
  });

  it('a long table gets its own search and pager', async () => {
    getQuotas.mockResolvedValue(quotas(57, 64));
    await render();
    expect(
      container.querySelector('input[placeholder="Search teams"]'),
    ).not.toBeNull();
    expect(
      container.querySelector('input[placeholder="Search users"]'),
    ).not.toBeNull();
    expect(pagers().map((p) => p.textContent)).toEqual([
      expect.stringContaining('1–25 of 57 teams'),
      expect.stringContaining('1–25 of 64 users'),
    ]);
    await act(async () =>
      pagers()[1]
        .querySelector<HTMLButtonElement>(
          '[aria-label="pagination.goToPage"]:not([aria-current])',
        )!
        .click(),
    );
    for (let i = 0; i < 5; i += 1) await act(async () => Promise.resolve());
    expect(getQuotas.mock.lastCall![1]).toMatchObject({
      teamsPage: 1,
      usersPage: 2,
    });
  });

  // The last row on the last page was removed: the reload of that page
  // comes back empty, so step back to the new last page.
  it('steps back a page when its last row is gone', async () => {
    getQuotas.mockResolvedValue(quotas(57, 64));
    await render();
    const emptyTeamsPage = quotas(25, 64);
    getQuotas.mockResolvedValueOnce({
      json: async () => ({ ...(await emptyTeamsPage.json()), teams: [] }),
    });
    await act(async () =>
      pagers()[0]
        .querySelector<HTMLButtonElement>(
          '[aria-label="pagination.goToPage"]:not([aria-current])',
        )!
        .click(),
    );
    for (let i = 0; i < 5; i += 1) await act(async () => Promise.resolve());
    expect(getQuotas.mock.lastCall![1]).toMatchObject({ teamsPage: 1 });
    expect(container.textContent).not.toContain('No team has an allowance');
  });

  it('picks a team without an allowance by searching the server', async () => {
    getQuotas.mockResolvedValue(quotas(2, 1));
    await render();
    const picker =
      container.querySelector<HTMLButtonElement>('[role="combobox"]')!;
    expect(picker.textContent).toContain('Choose a team');
    await act(async () => picker.click());
    for (let i = 0; i < 5; i += 1) await act(async () => Promise.resolve());
    expect(searchTeams).toHaveBeenCalledWith(null, {
      q: '',
      withoutQuota: true,
      bucket: 'all',
      limit: 20,
    });
  });

  it('keeps the Team allowances row at the 38px field height', async () => {
    getQuotas.mockResolvedValue(quotas(57, 1));
    await render();
    const add = Array.from(container.querySelectorAll('button')).find(
      (b) => b.textContent === 'Add allowance',
    )!;
    expect(add.className).toContain('h-9.5');
    expect(add.className).not.toContain('h-8');
  });

  it('keeps disabled policy input and the error when a save is refused', async () => {
    getQuotas.mockResolvedValue({
      json: async () => ({
        ...(await quotas(0, 0).json()),
        instance: [
          {
            ...policy(0, 'team'),
            scope: 'instance',
            subject_id: null,
            enabled: false,
          },
        ],
      }),
    });
    setQuota.mockResolvedValue({
      ok: false,
      json: async () => ({ message: 'Quota update refused' }),
    });
    await render();
    const click = async (label: string) => {
      await act(async () =>
        Array.from(document.querySelectorAll('button'))
          .find((b) => b.textContent === label)!
          .click(),
      );
    };
    await click('Edit');
    const note = document.querySelector<HTMLInputElement>(
      'input[aria-label="Note"]',
    )!;
    expect(
      document.querySelector('[role="dialog"] [data-slot="alert"]')
        ?.textContent,
    ).toContain('disabled');
    act(() => {
      Object.getOwnPropertyDescriptor(
        HTMLInputElement.prototype,
        'value',
      )!.set!.call(note, 'draft');
      note.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await click('Save');
    expect(setQuota.mock.lastCall![2]).toMatchObject({
      enabled: false,
      note: 'draft',
    });
    expect(document.querySelector('[role="dialog"]')?.textContent).toContain(
      'Quota update refused',
    );
    expect(note.value).toBe('draft');
  });

  it('asks before saving a cleared policy and leaves its edits intact after Cancel', async () => {
    getQuotas.mockResolvedValue(quotas(1, 0));
    await render();
    const click = async (label: string, parent: ParentNode = document) => {
      await act(async () =>
        Array.from(parent.querySelectorAll('button'))
          .find((button) => button.textContent === label)!
          .click(),
      );
    };
    await click('Edit');
    for (const name of ['Tokens mode', 'Cost (USD) mode']) {
      const trigger = document.querySelector<HTMLButtonElement>(
        `button[aria-label="${name}"]`,
      )!;
      await act(async () => {
        trigger.dispatchEvent(
          new PointerEvent('pointerdown', {
            pointerType: 'mouse',
            button: 0,
            bubbles: true,
          }),
        );
      });
      const inherit = Array.from(
        document.querySelectorAll<HTMLElement>('[role="option"]'),
      ).find((el) => el.textContent === 'Not set here')!;
      await act(async () => {
        inherit.click();
      });
    }
    await click('Save');
    const confirm = Array.from(
      document.querySelectorAll('[role="dialog"]'),
    ).find((d) => d.textContent?.includes('Remove this quota?'))!;
    expect(confirm).toBeDefined();
    expect(deleteQuota).not.toHaveBeenCalled();
    await click('cancel', confirm);
    expect(
      document.querySelector('button[aria-label="Tokens mode"]')?.textContent,
    ).toContain('Not set here');
    expect(deleteQuota).not.toHaveBeenCalled();
  });
  // Remove deletes the quota only once its confirm is accepted.
  it('asks before Remove deletes a quota', async () => {
    getQuotas.mockResolvedValue(quotas(2, 1));
    await render();
    const buttons = (root: ParentNode = document.body) =>
      Array.from(root.querySelectorAll<HTMLButtonElement>('button'));
    const named = (label: string, root?: ParentNode) =>
      buttons(root).filter((b) => b.textContent === label);
    const confirmDialog = () =>
      Array.from(document.querySelectorAll('[role="dialog"]')).find((d) =>
        d.textContent?.includes('Remove this quota?'),
      );
    const openConfirm = async () => {
      await act(async () => named('Remove')[0].click());
      for (let i = 0; i < 3; i += 1) await act(async () => Promise.resolve());
    };

    await act(async () => named('Edit')[0].click());
    expect(named('Remove')).toHaveLength(1);
    const footer = named('Remove')[0].closest('[data-slot="modal-footer"]');
    expect(footer).not.toBeNull();
    expect(footer?.textContent).toContain('Save');
    expect(footer?.textContent).toContain('Cancel');
    expect(named('Remove')[0].dataset.variant).toBe('ghost-destructive');

    await openConfirm();
    expect(deleteQuota).not.toHaveBeenCalled();
    expect(confirmDialog()).toBeDefined();

    await act(async () => named('cancel', confirmDialog())[0].click());
    for (let i = 0; i < 3; i += 1) await act(async () => Promise.resolve());
    expect(confirmDialog()).toBeUndefined();
    expect(deleteQuota).not.toHaveBeenCalled();

    await openConfirm();
    await act(async () => named('Remove', confirmDialog())[0].click());
    for (let i = 0; i < 5; i += 1) await act(async () => Promise.resolve());
    expect(deleteQuota).toHaveBeenCalledTimes(1);
    expect(deleteQuota.mock.calls[0].slice(0, 3)).toEqual([
      'team',
      'team-0',
      'all',
    ]);
  });
  describe('bucket picker', () => {
    const COMBINE =
      'Every request counts toward All traffic and toward its own bucket: Direct is usage without an agent (such as chat, OCR and graph extraction), Agent is anything that runs through an agent. A request must fit both.';
    const directInstance = {
      ...policy(0, 'team'),
      scope: 'instance',
      subject_id: null,
      bucket: 'direct',
      token_limit: 250,
    };
    const directTeam = { ...policy(7, 'team'), bucket: 'direct' };
    // The server answers with the bucket it was asked for.
    const byBucket = () =>
      getQuotas.mockImplementation(
        async (_token: unknown, opts: { bucket: string }) => {
          const body = await quotas(1, 0).json();
          if (opts.bucket !== 'direct') return { json: async () => body };
          return {
            json: async () => ({
              ...body,
              instance: [directInstance],
              teams: [directTeam],
              teams_total: 1,
            }),
          };
        },
      );
    const radio = (label: string) =>
      Array.from(
        container.querySelectorAll<HTMLButtonElement>('[role="radio"]'),
      ).find((b) => b.textContent?.startsWith(label))!;
    const pick = async (label: string) => {
      await act(async () => radio(label).click());
      for (let i = 0; i < 5; i += 1) await act(async () => Promise.resolve());
    };
    const click = async (label: string, parent: ParentNode = document) => {
      await act(async () =>
        Array.from(parent.querySelectorAll('button'))
          .find((button) => button.textContent === label)!
          .click(),
      );
      for (let i = 0; i < 3; i += 1) await act(async () => Promise.resolve());
    };

    it('offers the three buckets with their counts and says how they combine', async () => {
      getQuotas.mockResolvedValue(quotas(2, 1));
      await render();
      expect(
        Array.from(container.querySelectorAll('[role="radio"]')).map(
          (b) => b.textContent,
        ),
      ).toEqual(['All traffic3', 'Direct traffic2', 'Agent traffic0']);
      expect(radio('All traffic').getAttribute('aria-checked')).toBe('true');
      expect(container.textContent).toContain(COMBINE);
    });

    it('asks the server for the picked bucket from the first page', async () => {
      getQuotas.mockResolvedValue(quotas(57, 64));
      await render();
      await act(async () =>
        pagers()[1]
          .querySelector<HTMLButtonElement>(
            '[aria-label="pagination.goToPage"]:not([aria-current])',
          )!
          .click(),
      );
      for (let i = 0; i < 5; i += 1) await act(async () => Promise.resolve());
      await pick('Agent traffic');
      expect(getQuotas.mock.lastCall![1]).toMatchObject({
        bucket: 'agent',
        teamsPage: 1,
        usersPage: 1,
      });
    });

    it("shows the picked bucket's instance default and edits that bucket", async () => {
      byBucket();
      setQuota.mockResolvedValue({
        ok: true,
        json: async () => ({ success: true }),
      });
      await render();
      expect(container.textContent).not.toContain('250 tokens');
      await pick('Direct traffic');
      expect(container.textContent).toContain('Tokens: 250 tokens');
      expect(container.textContent).not.toContain('direct traffic');
      // Every row of the bucket can be edited, the instance default first.
      const edits = Array.from(container.querySelectorAll('button')).filter(
        (b) => b.textContent === 'Edit',
      );
      expect(edits).toHaveLength(2);
      await act(async () => edits[0].click());
      expect(document.querySelector('[role="dialog"]')?.textContent).toContain(
        'Instance default · Direct traffic',
      );
      await click('Save');
      expect(setQuota.mock.lastCall!.slice(0, 2)).toEqual(['instance', null]);
      expect(setQuota.mock.lastCall![2]).toMatchObject({
        bucket: 'direct',
        token_limit: 250,
      });
    });

    it("removes the picked bucket's team allowance only", async () => {
      byBucket();
      await render();
      await pick('Direct traffic');
      const edits = Array.from(container.querySelectorAll('button')).filter(
        (b) => b.textContent === 'Edit',
      );
      await act(async () => edits[1].click());
      await click('Remove');
      const confirm = Array.from(
        document.querySelectorAll('[role="dialog"]'),
      ).find((d) => d.textContent?.includes('Remove this quota?'))!;
      await click('Remove', confirm);
      for (let i = 0; i < 3; i += 1) await act(async () => Promise.resolve());
      expect(deleteQuota.mock.calls[0].slice(0, 3)).toEqual([
        'team',
        'team-7',
        'direct',
      ]);
    });

    it('looks for teams without an allowance in the picked bucket', async () => {
      byBucket();
      await render();
      await pick('Direct traffic');
      const picker =
        container.querySelector<HTMLButtonElement>('[role="combobox"]')!;
      await act(async () => picker.click());
      for (let i = 0; i < 5; i += 1) await act(async () => Promise.resolve());
      expect(searchTeams).toHaveBeenLastCalledWith(null, {
        q: '',
        withoutQuota: true,
        bucket: 'direct',
        limit: 20,
      });
    });
  });
});
