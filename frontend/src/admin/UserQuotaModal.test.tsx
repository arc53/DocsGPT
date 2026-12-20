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
  const render = async (userId: string | null = 'u1', onClose = vi.fn()) => {
    const store = configureStore({
      reducer: { preference: prefSlice.reducer },
    });
    await act(async () =>
      root.render(
        <Provider store={store}>
          <UserQuotaModal userId={userId} onClose={onClose} />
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

  describe('leaving an edited bucket', () => {
    const confirm = () =>
      Array.from(document.querySelectorAll('[role="dialog"]')).find((d) =>
        d.textContent?.includes('components.unsavedChanges.leaveTitle'),
      );
    const input = (label: string) =>
      dialog().querySelector<HTMLInputElement>(`input[aria-label="${label}"]`)!;
    const edit = async (label: string, value: string) => {
      const field = input(label);
      await act(async () => {
        Object.getOwnPropertyDescriptor(
          HTMLInputElement.prototype,
          'value',
        )!.set!.call(field, value);
        field.dispatchEvent(new Event('input', { bubbles: true }));
      });
    };
    const mode = async (budget: string, value: string) => {
      await act(async () => {
        dialog()
          .querySelector(`button[aria-label="${budget} mode"]`)!
          .dispatchEvent(
            new PointerEvent('pointerdown', {
              pointerType: 'mouse',
              button: 0,
              bubbles: true,
            }),
          );
      });
      await act(async () =>
        Array.from(document.querySelectorAll<HTMLElement>('[role="option"]'))
          .find((option) => option.textContent === value)!
          .click(),
      );
    };
    afterEach(() => {
      expect(setQuota).not.toHaveBeenCalled();
      expect(deleteQuota).not.toHaveBeenCalled();
    });

    it.each(['cancel', 'escape', 'dismiss'])(
      'keeps both budgets, note and usage after %s',
      async (action) => {
        const onClose = vi.fn();
        await render('u1', onClose);
        await mode('Tokens', 'Limit');
        await edit('Tokens', '2000000');
        await mode('Cost (USD)', 'Limit');
        await edit('Cost (USD)', '1.25');
        await edit('Note', 'Keep this draft');
        await click('Direct traffic');
        expect(confirm()).toBeDefined();
        if (action === 'cancel') await click('cancel', confirm());
        else if (action === 'dismiss') {
          await act(async () =>
            confirm()!
              .querySelector<HTMLButtonElement>('[aria-label="close"]')!
              .click(),
          );
        } else {
          await act(async () => {
            document.dispatchEvent(
              new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }),
            );
          });
        }
        await settle();
        expect(confirm()).toBeUndefined();
        expect(onClose).not.toHaveBeenCalled();
        expect(radio('All traffic').getAttribute('aria-checked')).toBe('true');
        expect(dialog().textContent).toContain('64 · no limit');
        expect(input('Tokens').value).toBe('2000000');
        expect(input('Cost (USD)').value).toBe('1.25');
        expect(note().value).toBe('Keep this draft');
      },
    );

    it('switches only after Leave, then reloads the stored policy on return', async () => {
      await render();
      await click('Direct traffic');
      await edit('Tokens', '650');
      await click('Direct traffic');
      expect(confirm()).toBeUndefined();
      await click('Agent traffic');
      expect(confirm()).toBeDefined();
      await click('components.unsavedChanges.leave', confirm());
      expect(dialog().textContent).toContain('23 · no limit');
      expect(input('Tokens')).toBeNull();
      expect(note().value).toBe('');
      await click('Direct traffic');
      expect(confirm()).toBeUndefined();
      expect(dialog().textContent).toContain('41 of 500');
      expect(input('Tokens').value).toBe('500');
      expect(note().value).toBe('Direct chat capped');
    });

    it('compares with the stored policy after a mode or note is reverted', async () => {
      await render();
      await mode('Tokens', 'Unlimited');
      await click('Agent traffic');
      expect(confirm()).toBeDefined();
      await click('cancel', confirm());
      await mode('Tokens', 'Not set here');
      await edit('Note', 'Only a note');
      await click('Agent traffic');
      expect(confirm()).toBeDefined();
      await click('cancel', confirm());
      await edit('Note', '');
      await click('Direct traffic');
      expect(confirm()).toBeUndefined();
      expect(note().value).toBe('Direct chat capped');
    });

    it('drops the pending switch when the subject changes or the modal reopens', async () => {
      await render();
      for (const userId of ['u2', null]) {
        await edit('Note', 'First draft');
        await click('Direct traffic');
        expect(confirm()).toBeDefined();
        await render(userId);
        if (!userId) await render();
        expect(confirm()).toBeUndefined();
        expect(note().value).toBe('');
        expect(radio('All traffic').getAttribute('aria-checked')).toBe('true');
      }
    });
  });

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

  describe('while a write is pending', () => {
    const store = () =>
      configureStore({ reducer: { preference: prefSlice.reducer } });
    const show = async (userId: string, onClose: () => void) => {
      await act(async () =>
        root.render(
          <Provider store={store()}>
            <UserQuotaModal userId={userId} onClose={onClose} />
          </Provider>,
        ),
      );
      await settle();
    };
    // A write that answers only when the test says so.
    const hold = (mock: typeof setQuota) => {
      let answer!: (res: unknown) => void;
      mock.mockImplementationOnce(
        () => new Promise((resolve) => (answer = resolve)),
      );
      return async (res: unknown) => {
        await act(async () => answer(res));
        await settle();
      };
    };
    const radios = () =>
      Array.from(
        dialog().querySelectorAll<HTMLButtonElement>('[role="radio"]'),
      );
    const checked = () =>
      radios().find((b) => b.getAttribute('aria-checked') === 'true')
        ?.textContent;
    const ok = { ok: true, json: async () => ({ success: true }) };
    const refused = {
      ok: false,
      json: async () => ({ message: 'Quota update refused' }),
    };

    it('keeps the bucket until a refused save settles, then shows its error there', async () => {
      const onClose = vi.fn();
      await show('u1', onClose);
      await act(async () => radio('Direct traffic').click());
      await settle();
      const answer = hold(setQuota);
      await click('Save');
      expect(radios().every((b) => b.disabled)).toBe(true);
      await act(async () => radio('Agent traffic').click());
      await settle();
      expect(checked()).toBe('Direct traffic');

      await answer(refused);
      expect(checked()).toBe('Direct traffic');
      expect(note().value).toBe('Direct chat capped');
      expect(dialog().textContent).toContain('Quota update refused');
      expect(radios().every((b) => !b.disabled)).toBe(true);
      expect(onClose).not.toHaveBeenCalled();
    });

    it('closes once when the save succeeds', async () => {
      const onClose = vi.fn();
      await show('u1', onClose);
      await act(async () => radio('Direct traffic').click());
      await settle();
      const answer = hold(setQuota);
      await click('Save');
      expect(radios().every((b) => b.disabled)).toBe(true);
      await answer(ok);
      expect(onClose).toHaveBeenCalledTimes(1);
    });

    it('keeps the remove confirm in front and the bucket fixed until it settles', async () => {
      const onClose = vi.fn();
      await show('u1', onClose);
      await act(async () => radio('Direct traffic').click());
      await settle();
      await click('Remove');
      const confirm = () =>
        Array.from(document.querySelectorAll('[role="dialog"]')).find((d) =>
          d.textContent?.includes('Remove this quota?'),
        );
      const answer = hold(deleteQuota);
      await click('Remove', confirm()!);
      expect(confirm()).toBeDefined();
      expect(radios().every((b) => b.disabled)).toBe(true);
      await answer(ok);
      expect(deleteQuota).toHaveBeenCalledTimes(1);
      expect(deleteQuota.mock.calls[0].slice(0, 3)).toEqual([
        'user',
        'u1',
        'direct',
      ]);
      expect(onClose).toHaveBeenCalledTimes(1);
    });

    it('another user opens on All with their own data', async () => {
      const onClose = vi.fn();
      await show('u1', onClose);
      await act(async () => radio('Direct traffic').click());
      await settle();
      hold(setQuota);
      await click('Save');
      getUserQuota.mockResolvedValueOnce({
        json: async () => ({
          ...body,
          policies: [
            {
              ...body.policies[0],
              subject_id: 'u2',
              bucket: 'all',
              note: 'Second user',
            },
          ],
        }),
      });
      await show('u2', onClose);
      expect(getUserQuota.mock.lastCall![0]).toBe('u2');
      expect(checked()).toBe('All traffic');
      expect(note().value).toBe('Second user');
    });
  });
});
