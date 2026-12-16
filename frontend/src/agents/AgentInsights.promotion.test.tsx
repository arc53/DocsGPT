import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { Provider } from 'react-redux';
import { MemoryRouter, Route, Routes } from 'react-router-dom';

import userService from '../api/services/userService';
import en from '../locale/en.json';
import i18n from '../locale/i18n';
import examples from '../settings/insights/fixtures/apiExamples.json';
import store from '../store';
import AgentInsights from './AgentInsights';
import type { AnalyticsTopic } from './types';

vi.mock('../drafter/drafterApi', () => ({
  getDrafterConfig: async () => ({ enabled: false }),
}));

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const copy = en.settings.analytics.discovered.promote;
const topic = {
  id: 'discovered1',
  name: 'Single sign-on',
  description: 'Configure SAML.',
  examples: ['How do I connect Okta?'],
  status: 'new',
  questions: 41,
  history: [],
  change: null,
  not_answered: 0.58,
  first_seen: '2026-12-08T10:00:00Z',
};

function figures(rate: number) {
  return Response.json({
    ...examples.insights,
    coverage: {
      ...examples.insights.coverage,
      conversations: 100,
      labelled_conversations: 100,
      turns: 120,
      labelled_turns: 120,
    },
    totals: {
      ...examples.insights.totals,
      goal_met: { n: 100, options: { yes: { rate } } },
    },
  });
}

const dialog = () => document.querySelector<HTMLElement>('[role="dialog"]');
const settingsButton = () =>
  Array.from(
    document.querySelectorAll('[data-slot="page-toolbar"] button'),
  ).find(
    (button) =>
      button.textContent === en.settings.analytics.insights.settings.button,
  ) as HTMLButtonElement | undefined;
const goalMet = () =>
  document.querySelector('[data-testid="insight-goalMet"]')?.textContent;
const add = () =>
  Array.from(dialog()!.querySelectorAll('button')).find((button) =>
    button.textContent?.includes(copy.button),
  )!;

describe('Promoting a discovered topic on AgentInsights', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(async () => {
    await i18n.changeLanguage('en');
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
    vi.restoreAllMocks();
  });

  async function openTopic(
    savedTopic: AnalyticsTopic = {
      id: 'owner001',
      name: topic.name,
      description: topic.description,
      overlap: false,
    },
    initialTopics: AnalyticsTopic[] = [],
  ) {
    // The save and the following read can finish independently.
    const refresh = Promise.withResolvers<Response>();
    const save = Promise.withResolvers<Response>();
    let saved = false;
    const promote = vi
      .spyOn(userService, 'promoteDiscoveredTopic')
      .mockImplementation(async () => {
        const response = await save.promise;
        saved = response.ok;
        return response;
      });
    const insights = vi
      .spyOn(userService, 'getConversationInsights')
      .mockResolvedValueOnce(figures(0.82))
      .mockReturnValue(refresh.promise);
    const readAgent = () =>
      Response.json({
        id: 'a1',
        name: 'Docs bot',
        allowed_actions: ['edit', 'view_logs', 'view'],
        updated_at: saved ? '2' : '1',
        config: { analytics: { topics: saved ? [savedTopic] : initialTopics } },
      });
    const agent = vi
      .spyOn(userService, 'getAgent')
      .mockImplementation(async () => readAgent());
    vi.spyOn(userService, 'getDiscoveredTopics').mockImplementation(async () =>
      Response.json({
        success: true,
        topics: [{ ...topic, promoted_topic_id: saved ? savedTopic.id : null }],
      }),
    );
    vi.spyOn(userService, 'getTopicFolders').mockImplementation(async () =>
      Response.json({ success: true, folders: [] }),
    );
    vi.spyOn(userService, 'getDocsGaps').mockImplementation(async () =>
      Response.json(examples.gaps),
    );
    await act(async () => {
      root.render(
        <Provider store={store}>
          <MemoryRouter initialEntries={['/agents/manage/insights/a1']}>
            <Routes>
              <Route
                path="/agents/manage/insights/:agentId"
                element={<AgentInsights />}
              />
            </Routes>
          </MemoryRouter>
        </Provider>,
      );
    });
    expect(goalMet()).toContain('82%');
    const row = container.querySelector<HTMLElement>(
      '#discovered-topics tbody tr',
    )!;
    row.focus();
    await act(async () => {
      row.dispatchEvent(
        new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }),
      );
    });
    expect(dialog()?.textContent).toContain(topic.examples[0]);
    const confirm = () =>
      act(async () =>
        save.resolve(
          Response.json({
            success: true,
            topic_id: savedTopic.id,
            topic: savedTopic,
          }),
        ),
      );
    return { row, confirm, refresh, promote, insights, agent, readAgent };
  }

  it('keeps the figures, panel and focus through a failed promotion, retry and delayed refresh', async () => {
    const { row, confirm, refresh, promote, insights } = await openTopic();
    const panel = dialog()!;
    promote.mockResolvedValueOnce(
      Response.json({ success: false }, { status: 500 }),
    );
    await act(async () => add().click());
    expect(panel.textContent).toContain(copy.errors.failed);
    expect(insights).toHaveBeenCalledTimes(1);

    const retry = add();
    await act(async () => {
      retry.focus();
      retry.click();
    });
    expect(retry.dataset.place).toBe('form');
    expect(retry.getAttribute('aria-busy')).toBe('true');
    expect(retry.disabled).toBe(true);
    expect(panel.contains(document.activeElement)).toBe(true);
    await act(async () => retry.click());
    expect(promote).toHaveBeenCalledTimes(2);
    await confirm();
    expect(insights).toHaveBeenCalledTimes(2);
    expect(dialog()).toBe(panel);
    expect(panel.textContent).toContain(copy.done);
    expect(panel.textContent).not.toContain(copy.errors.failed);
    expect(panel.contains(document.activeElement)).toBe(true);
    expect(goalMet()).toContain('82%');

    await act(async () => refresh.resolve(figures(0.93)));
    expect(goalMet()).toContain('93%');
    expect(dialog()).toBe(panel);
    expect(panel.textContent).toContain(copy.done);
    expect(panel.contains(document.activeElement)).toBe(true);
    await act(async () => {
      document.dispatchEvent(
        new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }),
      );
    });
    await vi.waitFor(() => expect(document.activeElement).toBe(row));
    expect(dialog()).toBeNull();
  });

  it('refreshes the agent and source folders in place after a preview conflict', async () => {
    const { agent, promote, insights } = await openTopic();
    const panel = dialog()!;
    promote.mockResolvedValueOnce(
      Response.json({ success: false, code: 'stale_write' }, { status: 409 }),
    );
    await act(async () => add().click());
    expect(agent).toHaveBeenCalledTimes(2);
    expect(userService.getTopicFolders).toHaveBeenCalledTimes(2);
    expect(dialog()).toBe(panel);
    expect(panel.textContent).toContain(copy.errors.stale_write);
    expect(panel.contains(document.activeElement)).toBe(true);
    expect(insights).toHaveBeenCalledTimes(1);
    expect(add().disabled).toBe(false);
  });

  it.each([false, true])(
    'preserves the saved topic when Settings opens before refresh (cached topic: %s)',
    async (cached) => {
      const saved = {
        id: 'owner001',
        name: 'Identity',
        description: 'Sign-in issues.',
        overlap: true,
      };
      const initial = cached ? [{ ...saved, name: 'Old name' }] : [];
      const { row, confirm, agent, readAgent } = await openTopic(
        saved,
        initial,
      );
      const pending = Promise.withResolvers<Response>();
      agent.mockReturnValueOnce(pending.promise);
      const update = vi
        .spyOn(userService, 'updateAgent')
        .mockResolvedValue(Response.json({ success: true }));
      await act(async () => add().click());
      await confirm();
      await act(async () => {
        document.dispatchEvent(
          new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }),
        );
      });
      await vi.waitFor(() => expect(document.activeElement).toBe(row));
      await act(async () => settingsButton()!.click());
      expect(dialog()?.textContent).toContain(saved.name);

      // The refresh finishes after the sheet took its draft. Change only the digest.
      await act(async () => pending.resolve(readAgent()));
      const digest = dialog()!.querySelector<HTMLButtonElement>(
        '[data-testid="analytics-digest"]',
      )!;
      await act(async () => digest.click());
      const save = Array.from(dialog()!.querySelectorAll('button')).find(
        (button) => button.textContent === en.agents.form.buttons.save,
      )!;
      await act(async () => save.click());
      const form = update.mock.calls[0][1] as FormData;
      expect(JSON.parse(form.get('config') as string).analytics).toMatchObject({
        digest: false,
        topics: [saved],
      });
    },
  );

  it('keeps a confirmed save and the last figures if refreshing them fails', async () => {
    const { confirm, refresh, insights } = await openTopic();
    await act(async () => add().click());
    await confirm();
    expect(insights).toHaveBeenCalledTimes(2);
    await act(async () =>
      refresh.resolve(Response.json({ success: false }, { status: 500 })),
    );
    expect(dialog()).not.toBeNull();
    expect(dialog()?.textContent).toContain(copy.done);
    expect(goalMet()).toContain('82%');
  });

  it.each([400, 500])(
    'keeps the confirmation if loading the saved agent returns %i',
    async (status) => {
      const { confirm, refresh, agent, row } = await openTopic();
      agent.mockResolvedValueOnce(
        Response.json({ success: false }, { status }),
      );
      await act(async () => add().click());
      await confirm();
      expect(agent).toHaveBeenCalledTimes(2);
      await act(async () => refresh.resolve(figures(0.93)));
      expect(dialog()).not.toBeNull();
      expect(dialog()?.textContent).toContain(copy.done);
      expect(goalMet()).toContain('93%');
      await act(async () => {
        document.dispatchEvent(
          new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }),
        );
      });
      await vi.waitFor(() => expect(document.activeElement).toBe(row));
      // Opening settings must not start a draft that drops the confirmed topic.
      await act(async () => settingsButton()!.click());
      expect(dialog()?.textContent).toContain(topic.name);
    },
  );

  it.each([401, 403, 404])(
    'removes the panel and editor controls on %i',
    async (status) => {
      const { agent, confirm } = await openTopic();
      agent.mockResolvedValueOnce(
        Response.json({ success: false }, { status }),
      );
      await act(async () => add().click());
      await confirm();
      expect(dialog()).toBeNull();
      expect(settingsButton()).toBeUndefined();
      expect(goalMet()).toBeUndefined();
    },
  );
});
