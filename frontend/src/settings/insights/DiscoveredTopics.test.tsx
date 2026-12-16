import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { MemoryRouter } from 'react-router-dom';

import { DEFAULT_ANALYTICS } from '../../agents/analyticsConfig';
import type { Agent } from '../../agents/types';
import type { DiscoveredTopic, DiscoveredTopics as Data } from '../types';

const store = vi.hoisted(() => ({
  state: {
    preference: {
      token: 'token',
      roles: [] as string[],
      analyticsMaxTopics: 3,
    },
  },
}));
vi.mock('react-redux', () => ({
  useSelector: (selector: (state: unknown) => unknown) => selector(store.state),
}));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, opts?: Record<string, unknown>) => {
      if (!opts) return key;
      const shown = Object.entries(opts)
        .filter(([name]) => name !== 'interpolation' && name !== 'count')
        .map(([, value]) => value)
        .join('|');
      return shown ? `${key}(${shown})` : key;
    },
    i18n: { language: 'en' },
  }),
}));

const service = vi.hoisted(() => ({
  getTopicFolders: vi.fn(),
  promoteDiscoveredTopic: vi.fn(),
}));
vi.mock('../../api/services/userService', () => ({ default: service }));

import DiscoveredTopics, { formatChange } from './DiscoveredTopics';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const K = 'settings.analytics.discovered';

function topic(overrides: Partial<DiscoveredTopic> = {}): DiscoveredTopic {
  return {
    id: 't1',
    name: 'SSO setup',
    description: 'Single sign-on with Okta.',
    examples: ['How do I set up SAML?', 'Okta login fails'],
    status: 'new',
    questions: 41,
    history: [],
    change: null,
    not_answered: 0.58,
    first_seen: '2026-12-08T10:00:00+00:00',
    promoted_topic_id: null,
    ...overrides,
  };
}

function data(overrides: Partial<Data> = {}): Data {
  return {
    reason: null,
    grouped_at: '2026-12-08T10:00:00+00:00',
    weeks: 4,
    week: { questions: 60, unassigned: 10 },
    topics: [
      topic(),
      topic({
        id: 't2',
        name: 'API rate limits',
        status: 'rising',
        questions: 96,
        history: [40, 38, 42, 40],
        change: 1.4,
        not_answered: null,
      }),
    ],
    owner_topics: {},
    ...overrides,
  };
}

const editor = { id: 'a1', name: 'Docs bot' } as unknown as Agent;
const folders = (...names: string[]) => ({
  ok: true,
  json: async () => ({
    success: true,
    folders: names.map((name) => ({ name, description: 'Pages' })),
  }),
});
const own = (name: string, overlap = false) => ({
  id: name.toLowerCase(),
  name,
  description: '',
  overlap,
});

let container: HTMLDivElement;
let root: Root;

beforeEach(() => {
  store.state.preference.token = 'token';
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
  service.getTopicFolders.mockReset().mockResolvedValue(folders());
  service.promoteDiscoveredTopic.mockReset();
});

afterEach(() => {
  act(() => root.unmount());
  container.remove();
});

function render(
  value: Data | null,
  {
    status = 'ready',
    agent = editor,
    markPromoted = vi.fn<(topicId: string, ownerTopicId: string) => void>(),
    onTopicPromoted = vi.fn<() => void>(),
  }: {
    status?: 'loading' | 'error' | 'ready' | 'idle';
    agent?: Agent;
    markPromoted?: (topicId: string, ownerTopicId: string) => void;
    onTopicPromoted?: () => void;
  } = {},
) {
  act(() => {
    root.render(
      <MemoryRouter>
        <DiscoveredTopics
          agentId="a1"
          agent={agent}
          topics={{
            status,
            data: value,
            reload: vi.fn(),
            markPromoted,
          }}
          onTopicPromoted={onTopicPromoted}
        />
      </MemoryRouter>,
    );
  });
  return { markPromoted, onTopicPromoted };
}

const text = () => document.body.textContent ?? '';
const open = async (name = 'SSO setup') => {
  const row = container.querySelector<HTMLElement>(
    `[aria-label="${K}.openRow(${name})"]`,
  );
  await act(async () => row!.click());
};
const addButton = () =>
  Array.from(document.body.querySelectorAll('button')).find((button) =>
    button.textContent?.includes(`${K}.promote.button`),
  );

function fill(field: 'input' | 'textarea', value: string) {
  const element = document.querySelector(`[role="dialog"] ${field}`);
  expect(element).not.toBeNull();
  const prototype =
    field === 'input'
      ? HTMLInputElement.prototype
      : HTMLTextAreaElement.prototype;
  Object.getOwnPropertyDescriptor(prototype, 'value')!.set!.call(
    element,
    value,
  );
  act(() => {
    element!.dispatchEvent(new Event('input', { bubbles: true }));
  });
}

describe('formatChange', () => {
  it('signs a whole percent, and has a dash for none', () => {
    expect(formatChange(1.4)).toBe('+140%');
    expect(formatChange(-0.6)).toBe('−60%');
    expect(formatChange(null)).toBe('—');
  });
});

describe('DiscoveredTopics', () => {
  it('lists each topic with its status, change and not-answered rate', () => {
    render(data());
    const section = container.querySelector('#discovered-topics');
    expect(section).not.toBeNull();
    expect(text()).toContain('SSO setup');
    expect(text()).toContain('API rate limits');
    expect(text()).toContain(`${K}.status.new`);
    expect(text()).toContain(`${K}.status.rising`);
    expect(text()).toContain('+140%');
    expect(text()).toContain('58%');
  });

  it('says nothing where discovery is off for the agent or the server', () => {
    render(data({ reason: 'disabled', topics: [] }));
    expect(container.querySelector('#discovered-topics')).toBeNull();
    render(data({ reason: 'agent_off', topics: [] }));
    expect(container.querySelector('#discovered-topics')).toBeNull();
  });

  it('says when the server has no pgvector, and when nothing was found yet', () => {
    render(data({ reason: 'no_pgvector', topics: [] }));
    expect(text()).toContain(`${K}.noPgvector.title`);
    render(data({ topics: [] }));
    expect(text()).toContain(`${K}.empty.title`);
  });

  it('names an unnamed topic by its first example', () => {
    render(data({ topics: [topic({ name: null })] }));
    expect(text()).toContain('How do I set up SAML?');
  });

  it('keeps long unnamed examples in the scrollable panel body', async () => {
    const example = '問'.repeat(300);
    render(data({ topics: [topic({ name: null, examples: [example] })] }));
    await open(example);
    const panel = document.querySelector('[role="dialog"]');
    expect(panel?.querySelector('[data-slot="sheet-title"]')?.textContent).toBe(
      `${K}.unnamed`,
    );
    expect(
      panel?.querySelector('[data-slot="panel-body"]')?.textContent,
    ).toContain(example);
  });

  it('lets an editor name an unnamed topic without changing its kind', async () => {
    service.getTopicFolders.mockResolvedValue(folders('install'));
    service.promoteDiscoveredTopic.mockResolvedValue({
      ok: true,
      json: async () => ({ success: true, topic_id: 'owner01' }),
    });
    render(data({ topics: [topic({ name: null, description: '' })] }));
    await open('How do I set up SAML?');
    expect(
      document.querySelector('[role="dialog"] [role="switch"]'),
    ).toBeNull();
    expect(addButton()?.disabled).toBe(true);
    fill('input', 'none of these');
    expect(text()).toContain('agents.form.analytics.errors.topicNameReserved');
    fill('input', 'a'.repeat(61));
    expect(text()).toContain('agents.form.analytics.errors.topicNameTooLong');
    fill('input', 'INSTALL');
    expect(text()).toContain(`${K}.promote.errors.name_taken`);
    expect(addButton()?.disabled).toBe(true);
    fill('input', '  Identity  ');
    fill('textarea', '例'.repeat(51));
    expect(text()).toContain(
      'agents.form.analytics.errors.topicDescriptionTooLong',
    );
    expect(addButton()?.disabled).toBe(true);
    fill('textarea', '  Connecting an identity provider.  ');
    await act(async () => addButton()!.click());
    expect(service.promoteDiscoveredTopic).toHaveBeenCalledWith(
      't1',
      {
        agent_id: 'a1',
        expected_displaced_folder: null,
        name: 'Identity',
        description: 'Connecting an identity provider.',
      },
      'token',
    );
  });

  it('keeps the editor’s draft when automatic naming finishes while the panel is open', async () => {
    service.promoteDiscoveredTopic.mockResolvedValue({
      ok: true,
      json: async () => ({ success: true, topic_id: 'owner01' }),
    });
    render(data({ topics: [topic({ name: null, description: '' })] }));
    await open('How do I set up SAML?');
    fill('input', 'Identity');
    fill('textarea', 'Connect an identity provider.');
    render(data());
    expect(document.querySelector('input')?.value).toBe('Identity');
    expect(addButton()?.disabled).toBe(false);
    await act(async () => addButton()!.click());
    expect(service.promoteDiscoveredTopic).toHaveBeenCalledWith(
      't1',
      expect.objectContaining({
        name: 'Identity',
        description: 'Connect an identity provider.',
      }),
      'token',
    );
  });

  it('keeps a corrected name and description through a server collision and a retry', async () => {
    service.promoteDiscoveredTopic
      .mockResolvedValueOnce({
        ok: false,
        json: async () => ({ code: 'name_taken' }),
      })
      .mockResolvedValueOnce({
        ok: false,
        json: async () => ({ code: 'name_taken' }),
      })
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({ success: true, topic_id: 'owner01' }),
      });
    const { markPromoted } = render(data());
    await open();
    const panel = document.querySelector('[role="dialog"]');
    await act(async () => addButton()!.click());
    expect(panel?.querySelector('input')?.value).toBe('SSO setup');
    expect(document.activeElement).toBe(panel?.querySelector('input'));
    expect(addButton()?.disabled).toBe(true);
    fill('input', 'Login');
    expect(text()).not.toContain(`${K}.promote.errors.name_taken`);
    await act(async () => addButton()!.click());
    expect(panel?.querySelector('input')?.value).toBe('Login');
    expect(document.activeElement).toBe(panel?.querySelector('input'));
    expect(addButton()?.disabled).toBe(true);
    fill('input', 'Account access');
    await act(async () => addButton()!.click());
    expect(document.querySelector('[role="dialog"]')).toBe(panel);
    expect(service.promoteDiscoveredTopic).toHaveBeenLastCalledWith(
      't1',
      {
        agent_id: 'a1',
        expected_displaced_folder: null,
        name: 'Account access',
        description: topic().description,
      },
      'token',
    );
    expect(markPromoted).toHaveBeenCalledWith('t1', 'owner01');
  });

  it('adds a topic to the agent’s own from its panel', async () => {
    service.promoteDiscoveredTopic.mockResolvedValue({
      ok: true,
      json: async () => ({ success: true, topic_id: 'owner01' }),
    });
    const { markPromoted, onTopicPromoted } = render(data());
    await open();
    expect(text()).toContain('Okta login fails');
    await act(async () => addButton()!.click());
    expect(service.promoteDiscoveredTopic).toHaveBeenCalledWith(
      't1',
      { agent_id: 'a1', expected_displaced_folder: null },
      'token',
    );
    expect(markPromoted).toHaveBeenCalledWith('t1', 'owner01');
    expect(onTopicPromoted).toHaveBeenCalled();
  });

  it('ignores an old session’s save while the new session adds the same topic', async () => {
    const oldSave = Promise.withResolvers<Response>();
    const newSave = Promise.withResolvers<Response>();
    service.promoteDiscoveredTopic
      .mockReturnValueOnce(oldSave.promise)
      .mockReturnValueOnce(newSave.promise);
    const previous = render(data());
    await open();
    await act(async () => addButton()!.click());

    store.state.preference.token = 'new-session';
    const current = render(data());
    expect(document.querySelector('[role="dialog"]')).toBeNull();
    await open();
    await act(async () => addButton()!.click());
    expect(service.promoteDiscoveredTopic).toHaveBeenCalledTimes(2);
    const saved = () => Response.json({ success: true, topic_id: 'owner01' });
    await act(async () => oldSave.resolve(saved()));
    expect(previous.markPromoted).not.toHaveBeenCalled();
    expect(addButton()?.disabled).toBe(true);
    await act(async () => newSave.resolve(saved()));
    expect(current.markPromoted).toHaveBeenCalledWith('t1', 'owner01');
  });

  it('says why a promotion was refused', async () => {
    service.promoteDiscoveredTopic.mockResolvedValue({
      ok: false,
      json: async () => ({ success: false, code: 'topic_limit' }),
    });
    render(data());
    await open();
    await act(async () => addButton()!.click());
    expect(text()).toContain(`${K}.promote.errors.topic_limit`);
  });

  it('keeps a refused promotion with its own topic', async () => {
    service.promoteDiscoveredTopic.mockResolvedValue({
      ok: false,
      json: async () => ({ success: false, code: 'name_taken' }),
    });
    render(data({ topics: [topic(), topic({ id: 't3', name: 'Billing' })] }));
    await open();
    await act(async () => addButton()!.click());
    expect(text()).toContain(`${K}.promote.errors.name_taken`);
    await open('Billing');
    expect(text()).not.toContain(`${K}.promote.errors.name_taken`);
  });

  it('warns which folder will lose its place before the editor adds the topic', async () => {
    const read = Promise.withResolvers<ReturnType<typeof folders>>();
    service.getTopicFolders.mockReturnValue(read.promise);
    const analytics = {
      ...DEFAULT_ANALYTICS,
      topics: [own('Login'), own('Bugs', true)],
      hidden_folders: ['HIDDEN'],
    };
    render(data(), { agent: { ...editor, config: { analytics } } });
    expect(service.getTopicFolders).not.toHaveBeenCalled();
    await open();
    expect(service.getTopicFolders).toHaveBeenCalledWith('a1', 'token');
    expect(addButton()).toBeUndefined();
    await act(async () =>
      read.resolve(folders('billing', 'hidden', 'install', 'other')),
    );
    expect(text()).toContain(`${K}.promote.displaces(install)`);
    expect(text()).not.toContain('agents.form.analytics.notes.single');
    expect(addButton()?.disabled).toBe(false);
    expect(service.promoteDiscoveredTopic).not.toHaveBeenCalled();
  });

  it.each([
    { source: 'docs' },
    { sources: ['docs', 'guides'] },
    { folders: ['knowledge'] },
  ])('refreshes the folder preview for a workflow with %o', async (refs) => {
    service.getTopicFolders
      .mockResolvedValueOnce(folders('billing', 'login', 'install'))
      .mockResolvedValueOnce(folders('billing', 'login', 'support'));
    service.promoteDiscoveredTopic.mockResolvedValueOnce({
      ok: false,
      json: async () => ({ code: 'stale_write' }),
    });
    render(data(), { agent: { ...editor, agent_type: 'workflow', ...refs } });
    await open();
    expect(text()).toContain(`${K}.promote.displaces(install)`);
    await act(async () => addButton()!.click());
    expect(service.promoteDiscoveredTopic).toHaveBeenCalledWith(
      't1',
      { agent_id: 'a1', expected_displaced_folder: 'install' },
      'token',
    );
    expect(text()).toContain(`${K}.promote.displaces(support)`);
    expect(addButton()?.disabled).toBe(false);
  });

  it('checks for newly attached sources when a workflow preview is stale', async () => {
    service.getTopicFolders.mockResolvedValue(
      folders('billing', 'login', 'install'),
    );
    service.promoteDiscoveredTopic.mockResolvedValueOnce({
      ok: false,
      json: async () => ({ code: 'stale_write' }),
    });
    render(data(), { agent: { ...editor, agent_type: 'workflow' } });
    await open();
    expect(service.getTopicFolders).not.toHaveBeenCalled();
    await act(async () => addButton()!.click());
    expect(text()).toContain(`${K}.promote.displaces(install)`);
    expect(addButton()?.disabled).toBe(false);
    service.promoteDiscoveredTopic.mockResolvedValueOnce({
      ok: true,
      json: async () => ({ success: true, topic_id: 'owner01' }),
    });
    await act(async () => addButton()!.click());
    expect(service.promoteDiscoveredTopic).toHaveBeenLastCalledWith(
      't1',
      { agent_id: 'a1', expected_displaced_folder: 'install' },
      'token',
    );
  });

  it('requires a new save when a folder would be displaced after the preview', async () => {
    const refreshed = Promise.withResolvers<ReturnType<typeof folders>>();
    service.getTopicFolders
      .mockResolvedValueOnce(folders('billing', 'login'))
      .mockReturnValueOnce(refreshed.promise);
    service.promoteDiscoveredTopic
      .mockResolvedValueOnce({
        ok: false,
        json: async () => ({ code: 'stale_write' }),
      })
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({ success: true, topic_id: 'owner01' }),
      });
    const { markPromoted } = render(data());
    await open();
    const panel = document.querySelector('[role="dialog"]');
    expect(text()).not.toContain(`${K}.promote.displaces`);
    await act(async () => addButton()!.click());
    expect(service.getTopicFolders).toHaveBeenCalledTimes(2);
    expect(service.promoteDiscoveredTopic).toHaveBeenCalledWith(
      't1',
      { agent_id: 'a1', expected_displaced_folder: null },
      'token',
    );
    expect(markPromoted).not.toHaveBeenCalled();
    expect(addButton()?.disabled).toBe(true);
    expect(panel?.contains(document.activeElement)).toBe(true);
    await act(async () =>
      refreshed.resolve(folders('billing', 'login', 'install')),
    );
    expect(text()).toContain(`${K}.promote.errors.stale_write`);
    expect(text()).toContain(`${K}.promote.displaces(install)`);
    expect(service.promoteDiscoveredTopic).toHaveBeenCalledTimes(1);
    await act(async () => addButton()!.click());
    expect(service.promoteDiscoveredTopic).toHaveBeenLastCalledWith(
      't1',
      { agent_id: 'a1', expected_displaced_folder: 'install' },
      'token',
    );
    expect(markPromoted).toHaveBeenCalledWith('t1', 'owner01');
  });

  it('updates the preview when a new folder claims the name during promotion', async () => {
    const refreshed = Promise.withResolvers<ReturnType<typeof folders>>();
    service.getTopicFolders
      .mockResolvedValueOnce(folders())
      .mockReturnValueOnce(refreshed.promise);
    service.promoteDiscoveredTopic.mockResolvedValueOnce({
      ok: false,
      json: async () => ({ code: 'name_taken' }),
    });
    render(data({ topics: [topic({ name: null, description: '' })] }));
    await open('How do I set up SAML?');
    expect(text()).toContain('agents.form.analytics.notes.single');
    fill('input', 'SSO setup');
    fill('textarea', 'Set up sign-in.');
    await act(async () => addButton()!.click());
    const input = document.querySelector<HTMLInputElement>(
      '[role="dialog"] input',
    );
    expect(document.activeElement).toBe(input);
    expect(input?.value).toBe('SSO setup');
    fill('input', 'Billing');
    expect(addButton()?.disabled).toBe(true);
    await act(async () =>
      refreshed.resolve(folders('sso setup', 'billing', 'install')),
    );
    expect(text()).not.toContain('agents.form.analytics.notes.single');
    expect(text()).toContain(`${K}.promote.displaces(install)`);
    expect(document.activeElement).toBe(input);
    expect(input?.value).toBe('Billing');
    expect(document.querySelector('textarea')?.value).toBe('Set up sign-in.');
    expect(text()).toContain(`${K}.promote.errors.name_taken`);
    expect(addButton()?.disabled).toBe(true);
    fill('input', 'Sign-in');
    expect(addButton()?.disabled).toBe(false);
  });

  it('updates the one-topic notice if the refreshed agent gained a folder', async () => {
    service.getTopicFolders
      .mockResolvedValueOnce(folders())
      .mockResolvedValue(folders('billing'));
    render(data(), { agent: { ...editor, updated_at: '1' } });
    await open();
    expect(text()).toContain('agents.form.analytics.notes.single');
    const promoted = data({
      topics: [topic({ promoted_topic_id: 'owner001' })],
    });
    const agent = {
      ...editor,
      updated_at: '2',
      config: {
        analytics: {
          ...DEFAULT_ANALYTICS,
          topics: [{ ...own('SSO setup'), id: 'owner001' }],
        },
      },
    };
    render(promoted, { agent });
    await act(async () => undefined);
    expect(text()).toContain(`${K}.promote.done`);
    expect(text()).not.toContain('agents.form.analytics.notes.single');
  });

  it('allows a hidden name but reserves a cut folder and an overlapping topic', async () => {
    service.getTopicFolders.mockResolvedValue(
      folders('SSO Setup', 'a', 'b', 'c', 'api rate limits'),
    );
    const analytics = {
      ...DEFAULT_ANALYTICS,
      topics: [own('Bugs', true)],
      hidden_folders: ['sso setup'],
    };
    render(
      data({ topics: [...data().topics, topic({ id: 't3', name: 'BUGS' })] }),
      {
        agent: { ...editor, config: { analytics } },
      },
    );
    await open();
    expect(addButton()?.disabled).toBe(false);
    for (const name of ['API rate limits', 'BUGS']) {
      await open(name);
      expect(text()).toContain(`${K}.promote.errors.name_taken`);
      expect(addButton()?.disabled).toBe(true);
    }
  });

  it('refuses promotion when all slots are already owned', async () => {
    const analytics = {
      ...DEFAULT_ANALYTICS,
      topics: [own('A'), own('B'), own('C')],
    };
    render(data(), { agent: { ...editor, config: { analytics } } });
    await open();
    expect(text()).toContain(`${K}.promote.errors.topic_limit`);
    expect(addButton()?.disabled).toBe(true);
  });

  it.each(['classic', 'workflow'])(
    'lets a %s save its first topic and explains when sorting begins',
    async (agent_type) => {
      const agent = { ...editor, agent_type };
      render(data(), { agent });
      await open();
      expect(service.getTopicFolders).toHaveBeenCalledTimes(
        agent_type === 'workflow' ? 0 : 1,
      );
      expect(addButton()?.disabled).toBe(false);
      expect(text()).toContain('agents.form.analytics.notes.single');
      const promoted = data({
        topics: [topic({ promoted_topic_id: 'owner001' })],
      });
      render(promoted, { agent });
      expect(text()).toContain(`${K}.promote.done`);
      expect(text()).toContain('agents.form.analytics.notes.single');

      const first = { ...own('SSO setup'), id: 'owner001' };
      const withTopics = (...topics: ReturnType<typeof own>[]) => ({
        ...agent,
        config: { analytics: { ...DEFAULT_ANALYTICS, topics } },
      });
      render(promoted, { agent: withTopics(first, own('Bugs', true)) });
      expect(text()).toContain('agents.form.analytics.notes.single');
      render(promoted, { agent: withTopics(first, own('Billing')) });
      expect(text()).not.toContain('agents.form.analytics.notes.single');
    },
  );

  it('offers a retry before promotion when the folder check failed', async () => {
    service.getTopicFolders.mockRejectedValueOnce(new Error('offline'));
    render(data());
    await open();
    expect(text()).toContain('agents.form.analytics.notes.foldersFailed');
    expect(addButton()).toBeUndefined();
    const retry = Array.from(document.body.querySelectorAll('button')).find(
      (button) => button.textContent === 'retry',
    );
    await act(async () => retry!.click());
    expect(service.getTopicFolders).toHaveBeenCalledTimes(2);
    expect(addButton()?.disabled).toBe(false);
  });

  it('offers no promotion or folder details to someone who cannot edit the agent', async () => {
    render(data(), {
      agent: { ...editor, access: 'viewer' } as unknown as Agent,
    });
    await open();
    expect(service.getTopicFolders).not.toHaveBeenCalled();
    expect(text()).not.toContain(`${K}.promote.button`);
  });
});
