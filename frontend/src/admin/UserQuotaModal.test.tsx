import { configureStore } from '@reduxjs/toolkit';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { Provider } from 'react-redux';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

const getUserQuota = vi.fn();
const setQuota = vi.fn();
const deleteQuota = vi.fn();
vi.mock('../api/services/adminService', () => ({
  default: {
    getUserQuota: (...a: unknown[]) => getUserQuota(...a),
    setQuota: (...a: unknown[]) => setQuota(...a),
    deleteQuota: (...a: unknown[]) => deleteQuota(...a),
  },
}));
vi.mock('../api/services/teamsService', () => ({
  default: { listAll: async () => ({ teams: [] }) },
}));

import { prefSlice } from '../preferences/preferenceSlice';
import UserQuotaModal from './UserQuotaModal';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const status = (bucket: string, used: number, limit: number | null) => ({
  bucket,
  tokens: { limit, used, source: limit === null ? null : 'user' },
  cost: { limit: null, used: 0, source: null },
  resets_at: '2027-01-01T00:00:00Z',
});

const body = {
  success: true,
  period: 'month',
  policies: [
    {
      scope: 'user',
      subject_id: 'u1',
      bucket: 'direct',
      token_limit: 500,
      token_unlimited: false,
      cost_limit_usd: null,
      cost_unlimited: false,
      enabled: true,
      note: 'Direct chat capped',
    },
  ],
  effective: [
    status('all', 64, null),
    status('direct', 41, 500),
    status('agent', 23, null),
  ],
};

describe('UserQuotaModal buckets', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    getUserQuota.mockReset().mockResolvedValue({ json: async () => body });
    setQuota.mockReset().mockResolvedValue({
      ok: true,
      json: async () => ({ success: true }),
    });
    deleteQuota.mockReset().mockResolvedValue({
      ok: true,
      json: async () => ({ success: true }),
    });
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });
  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
  });

  const settle = async () => {
    for (let i = 0; i < 5; i += 1) await act(async () => Promise.resolve());
  };
  const render = async () => {
    const store = configureStore({
      reducer: { preference: prefSlice.reducer },
    });
    await act(async () =>
      root.render(
        <Provider store={store}>
          <UserQuotaModal userId="u1" onClose={() => undefined} />
        </Provider>,
      ),
    );
    await settle();
  };
  const dialog = () => document.querySelector('[role="dialog"]')!;
  const radio = (label: string) =>
    Array.from(
      dialog().querySelectorAll<HTMLButtonElement>('[role="radio"]'),
    ).find((b) => b.textContent === label)!;
  const click = async (label: string, parent: ParentNode = dialog()) => {
    await act(async () =>
      Array.from(parent.querySelectorAll('button'))
        .find((button) => button.textContent === label)!
        .click(),
    );
    await settle();
  };
  const note = () =>
    dialog().querySelector<HTMLInputElement>('input[aria-label="Note"]')!;

  it('opens on All traffic and says how the buckets combine', async () => {
    await render();
    expect(
      Array.from(dialog().querySelectorAll('[role="radio"]')).map(
        (b) => b.textContent,
      ),
    ).toEqual(['All traffic', 'Direct traffic', 'Agent traffic']);
    expect(radio('All traffic').getAttribute('aria-checked')).toBe('true');
    expect(dialog().textContent).toContain(
      'Every request counts toward All traffic and toward its own bucket',
    );
    expect(dialog().textContent).toContain('64 · no limit');
    expect(note().value).toBe('');
  });

  it("shows the picked bucket's usage and override, and saves that bucket", async () => {
    await render();
    await act(async () => radio('Direct traffic').click());
    await settle();
    expect(dialog().textContent).toContain('41 of 500');
    expect(dialog().textContent).not.toContain('64 · no limit');
    expect(note().value).toBe('Direct chat capped');
    await click('Save');
    expect(setQuota.mock.lastCall!.slice(0, 2)).toEqual(['user', 'u1']);
    expect(setQuota.mock.lastCall![2]).toMatchObject({
      bucket: 'direct',
      token_limit: 500,
      note: 'Direct chat capped',
    });
  });

  it("removes only the picked bucket's override", async () => {
    await render();
    await act(async () => radio('Direct traffic').click());
    await settle();
    await click('Remove');
    const confirm = Array.from(
      document.querySelectorAll('[role="dialog"]'),
    ).find((d) => d.textContent?.includes('Remove this quota?'))!;
    await click('Remove', confirm);
    expect(deleteQuota.mock.calls[0].slice(0, 3)).toEqual([
      'user',
      'u1',
      'direct',
    ]);
  });
});
