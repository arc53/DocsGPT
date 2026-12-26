import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';

vi.mock('../api/services/teamsService', () => ({
  default: { searchAdminTeams: vi.fn() },
}));

import teamsService from '../api/services/teamsService';
import TeamPicker from './TeamPicker';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

describe('TeamPicker', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
  });

  it('is a field-height combobox', () => {
    act(() => {
      root.render(
        <TeamPicker value={null} onChange={() => undefined} token="tok" />,
      );
    });
    const trigger = container.querySelector('[role="combobox"]');
    expect(trigger?.getAttribute('data-size')).toBe('field');
  });

  it('is the shared Combobox: one rotating ChevronDown, modal, 18rem min', async () => {
    vi.mocked(teamsService.searchAdminTeams).mockResolvedValue({
      teams: [
        { id: 't1', name: 'Customer Support' },
        { id: 't2', name: 'People Ops' },
      ],
    });
    act(() => {
      root.render(
        <TeamPicker
          value={{ id: 't2', name: 'People Ops' }}
          onChange={() => undefined}
          token="tok"
        />,
      );
    });
    const trigger =
      container.querySelector<HTMLButtonElement>('[role="combobox"]')!;
    expect(trigger.dataset.slot).toBe('combobox-trigger');
    expect(trigger.getAttribute('aria-label')).toBe('Team');
    expect(trigger.className.split(' ')).toContain('w-52');
    expect(trigger.querySelector('.lucide-chevron-down')).not.toBeNull();
    expect(trigger.querySelector('.lucide-chevrons-up-down')).toBeNull();
    await act(async () => {
      trigger.dispatchEvent(
        new PointerEvent('pointerdown', { bubbles: true, button: 0 }),
      );
      trigger.click();
    });
    await act(async () => undefined);
    const content = document.body.querySelector<HTMLElement>(
      '[data-slot="popover-content"]',
    )!;
    expect(content.className).toContain(
      'min-w-(--radix-popover-trigger-width)',
    );
    expect(content.dataset.align).toBe('end');
    const items = Array.from(
      document.body.querySelectorAll<HTMLElement>('[data-slot="command-item"]'),
    );
    expect(items.map((i) => i.textContent)).toEqual([
      'Customer Support',
      'People Ops',
    ]);
    expect(items[1].dataset.checked).toBe('true');
  });

  describe('a reopened picker never lists a previous search', () => {
    const search = vi.mocked(teamsService.searchAdminTeams);
    type Team = { id: string; name: string };
    // A search that answers only when the test says so.
    const hold = () => {
      let answer!: (teams: Team[]) => void;
      search.mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            answer = (teams) => resolve({ teams });
          }),
      );
      return async (teams: Team[]) => {
        await act(async () => answer(teams));
        await act(async () => undefined);
      };
    };
    const answerNow = (teams: Team[]) =>
      search.mockResolvedValueOnce({ teams });
    const support = { id: 't1', name: 'Customer Support' };
    const ops = { id: 't2', name: 'People Ops' };
    const trigger = () =>
      container.querySelector<HTMLButtonElement>('[role="combobox"]')!;
    const items = () =>
      Array.from(
        document.body.querySelectorAll<HTMLElement>(
          '[data-slot="command-item"]',
        ),
      ).map((i) => i.textContent);
    const listText = () =>
      document.body.querySelector('[data-slot="popover-content"]')
        ?.textContent ?? '';
    const isOpen = () =>
      document.body.querySelector('[data-slot="popover-content"]') !== null;
    const openPicker = async () => {
      await act(async () => {
        trigger().dispatchEvent(
          new PointerEvent('pointerdown', { bubbles: true, button: 0 }),
        );
        trigger().click();
      });
      await act(async () => undefined);
      expect(isOpen()).toBe(true);
    };
    const closePicker = async () => {
      await act(async () => {
        document.activeElement?.dispatchEvent(
          new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }),
        );
      });
      await act(async () => undefined);
      expect(isOpen()).toBe(false);
    };
    const renderPicker = (bucket: 'all' | 'direct', onChange = vi.fn()) =>
      act(() => {
        root.render(
          <TeamPicker
            value={null}
            onChange={onChange}
            token="tok"
            bucket={bucket}
          />,
        );
      });

    beforeEach(() => search.mockReset());

    it('first open shows Searching… until the answer, then its teams', async () => {
      renderPicker('all');
      const answer = hold();
      await openPicker();
      expect(items()).toEqual([]);
      expect(listText()).toContain('Searching…');
      await answer([support]);
      expect(items()).toEqual(['Customer Support']);
    });

    it('after a bucket switch, lists none of the previous bucket’s teams', async () => {
      renderPicker('all');
      answerNow([support, ops]);
      await openPicker();
      expect(items()).toEqual(['Customer Support', 'People Ops']);
      await closePicker();

      renderPicker('direct');
      const answer = hold();
      await openPicker();
      expect(search).toHaveBeenLastCalledWith('tok', {
        q: '',
        withoutQuota: true,
        bucket: 'direct',
        limit: 20,
      });
      expect(items()).toEqual([]);
      expect(listText()).toContain('Searching…');
      await answer([ops]);
      expect(items()).toEqual(['People Ops']);
    });

    it('a bucket change while open hides the old list at once', async () => {
      renderPicker('all');
      answerNow([support]);
      await openPicker();
      expect(items()).toEqual(['Customer Support']);
      const answer = hold();
      renderPicker('direct');
      await act(async () => undefined);
      expect(items()).toEqual([]);
      expect(listText()).toContain('Searching…');
      await answer([ops]);
      expect(items()).toEqual(['People Ops']);
    });

    it('reopened in the same bucket after a pick, waits for a fresh list', async () => {
      const onChange = vi.fn();
      renderPicker('all', onChange);
      answerNow([support, ops]);
      await openPicker();
      await act(async () =>
        Array.from(
          document.body.querySelectorAll<HTMLElement>(
            '[data-slot="command-item"]',
          ),
        )
          .find((i) => i.textContent === 'Customer Support')!
          .click(),
      );
      expect(onChange).toHaveBeenCalledWith(support);
      expect(isOpen()).toBe(false);

      // Support got its allowance; the reopened picker must not offer it.
      const answer = hold();
      await openPicker();
      expect(items()).toEqual([]);
      expect(listText()).toContain('Searching…');
      await answer([ops]);
      expect(items()).toEqual(['People Ops']);
    });

    it('drops an answer that arrives after the picker closed', async () => {
      renderPicker('all');
      const late = hold();
      await openPicker();
      await closePicker();
      await late([support]);

      const answer = hold();
      await openPicker();
      expect(items()).toEqual([]);
      expect(listText()).toContain('Searching…');
      await answer([ops]);
      expect(items()).toEqual(['People Ops']);
    });
  });
});
