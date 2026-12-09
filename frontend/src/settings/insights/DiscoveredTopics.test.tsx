import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { MemoryRouter } from 'react-router-dom';

import type { Agent } from '../../agents/types';
import type { DiscoveredTopic, DiscoveredTopics as Data } from '../types';

const store = vi.hoisted(() => ({
  state: { preference: { token: 'token', roles: [] as string[] } },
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
  promoteDiscoveredTopic: vi.fn(),
}));
vi.mock('../../api/services/userService', () => ({ default: service }));

import DiscoveredTopics, { formatChange } from './DiscoveredTopics';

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

let container: HTMLDivElement;
let root: Root;

beforeEach(() => {
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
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

  it('adds a topic to the agent’s own from its panel', async () => {
    service.promoteDiscoveredTopic.mockResolvedValue({
      ok: true,
      json: async () => ({ success: true, topic_id: 'owner01' }),
    });
    const { markPromoted, onTopicPromoted } = render(data());
    const row = container.querySelector(
      `[aria-label="${K}.openRow(SSO setup)"]`,
    ) as HTMLElement;
    act(() => row.click());
    expect(text()).toContain('Okta login fails');
    const add = Array.from(document.body.querySelectorAll('button')).find(
      (button) => button.textContent?.includes(`${K}.promote.button`),
    ) as HTMLButtonElement;
    await act(async () => add.click());
    expect(service.promoteDiscoveredTopic).toHaveBeenCalledWith(
      't1',
      { agent_id: 'a1' },
      'token',
    );
    expect(markPromoted).toHaveBeenCalledWith('t1', 'owner01');
    expect(onTopicPromoted).toHaveBeenCalled();
  });

  it('says why a promotion was refused', async () => {
    service.promoteDiscoveredTopic.mockResolvedValue({
      ok: false,
      json: async () => ({ success: false, code: 'topic_limit' }),
    });
    render(data());
    act(() =>
      (
        container.querySelector(
          `[aria-label="${K}.openRow(SSO setup)"]`,
        ) as HTMLElement
      ).click(),
    );
    const add = Array.from(document.body.querySelectorAll('button')).find(
      (button) => button.textContent?.includes(`${K}.promote.button`),
    ) as HTMLButtonElement;
    await act(async () => add.click());
    expect(text()).toContain(`${K}.promote.errors.topic_limit`);
  });

  it('keeps a refused promotion with its own topic', async () => {
    service.promoteDiscoveredTopic.mockResolvedValue({
      ok: false,
      json: async () => ({ success: false, code: 'name_taken' }),
    });
    render(data({ topics: [topic(), topic({ id: 't3', name: 'Billing' })] }));
    const open = (name: string) =>
      act(() =>
        (
          container.querySelector(
            `[aria-label="${K}.openRow(${name})"]`,
          ) as HTMLElement
        ).click(),
      );
    open('SSO setup');
    const add = Array.from(document.body.querySelectorAll('button')).find(
      (button) => button.textContent?.includes(`${K}.promote.button`),
    ) as HTMLButtonElement;
    await act(async () => add.click());
    expect(text()).toContain(`${K}.promote.errors.name_taken`);
    open('Billing');
    expect(text()).not.toContain(`${K}.promote.errors.name_taken`);
  });

  it('offers no promotion to someone who cannot edit the agent', () => {
    render(data(), {
      agent: { ...editor, access: 'viewer' } as unknown as Agent,
    });
    act(() =>
      (
        container.querySelector(
          `[aria-label="${K}.openRow(SSO setup)"]`,
        ) as HTMLElement
      ).click(),
    );
    expect(text()).not.toContain(`${K}.promote.button`);
  });
});
