import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { MemoryRouter } from 'react-router-dom';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, opts?: unknown) =>
      opts ? `${key}:${JSON.stringify(opts)}` : key,
  }),
}));

import type { TFunction } from 'i18next';

import UsedByAgents, { usedByLabels, usedBySentence } from './UsedByAgents';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

describe('UsedByAgents', () => {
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

  // A draft's card doesn't open for anyone, and its chat refuses an
  // unfinished workflow: a reader who can't edit it gets its name, no link.
  it("names a draft the reader can't edit without linking it", async () => {
    await act(async () =>
      root.render(
        <MemoryRouter>
          <UsedByAgents
            usage={{
              agents: [
                {
                  id: 'a1',
                  name: 'Live',
                  can_edit: false,
                  status: 'published',
                },
                {
                  id: 'a2',
                  name: 'Their draft',
                  agent_type: 'workflow',
                  can_edit: false,
                  status: 'draft',
                },
                {
                  id: 'a3',
                  name: 'My draft',
                  agent_type: 'workflow',
                  can_edit: true,
                  status: 'draft',
                },
              ],
              others: 0,
            }}
          />
        </MemoryRouter>,
      ),
    );
    const trigger = container.querySelector('button')!;
    await act(async () => trigger.click());
    const content = document.querySelector('[data-slot="popover-content"]')!;
    const links = Array.from(content.querySelectorAll('a')).map((a) => [
      a.textContent,
      a.getAttribute('href'),
    ]);
    expect(links).toEqual([
      ['Live', '/agents/a1/c/new'],
      ['My draft', '/agents/manage/workflow/edit/a3'],
    ]);
    const items = Array.from(content.querySelectorAll('li')).map(
      (li) => li.textContent,
    );
    expect(items).toEqual(['Live', 'Their draft', 'My draft']);
    const plain = Array.from(content.querySelectorAll('li'))[1];
    expect(plain.querySelector('.truncate')?.getAttribute('title')).toBe(
      'Their draft',
    );
  });

  // A workflow is an agent too, but "2 agents" hides that the prompt runs in
  // a workflow's step: the count names workflows apart.
  it('counts workflows apart from agents', async () => {
    await act(async () =>
      root.render(
        <MemoryRouter>
          <UsedByAgents
            usage={{
              agents: [
                { id: 'a1', name: 'Helpdesk', can_edit: true },
                {
                  id: 'w1',
                  name: 'Triage',
                  agent_type: 'workflow',
                  can_edit: true,
                },
              ],
              others: 1,
            }}
          />
        </MemoryRouter>,
      ),
    );
    const trigger = container.querySelector('button')!;
    expect(trigger.textContent).toContain(
      'settings.usage.agentsAndWorkflowsShort',
    );
    expect(trigger.getAttribute('aria-label')).toContain(
      'settings.usage.agentsAndWorkflows',
    );
    await act(async () => trigger.click());
    const content = document.querySelector('[data-slot="popover-content"]')!;
    const icons = Array.from(content.querySelectorAll('li svg')).map((svg) =>
      svg.getAttribute('class'),
    );
    expect(icons[0]).toContain('lucide-bot');
    expect(icons[1]).toContain('lucide-workflow');
  });

  it('names workflows alone when only workflows use it', async () => {
    await act(async () =>
      root.render(
        <MemoryRouter>
          <UsedByAgents
            usage={{
              agents: [{ id: 'w1', name: 'Triage', agent_type: 'workflow' }],
              others: 0,
            }}
          />
        </MemoryRouter>,
      ),
    );
    expect(container.textContent).toContain('settings.usage.workflowsShort');
  });
});

describe('usedBySentence', () => {
  const t = ((key: string, opts?: Record<string, unknown>) =>
    opts ? `${key}:${JSON.stringify(opts)}` : key) as unknown as TFunction;

  // A delete confirm names the workflows apart, as the tile does, and counts
  // every use for its verb (one use reads in the singular).
  it('names agents and workflows apart and counts every use', () => {
    const usage = {
      agents: [
        { id: 'a1', name: 'Helpdesk' },
        { id: 'w1', name: 'Triage', agent_type: 'workflow' as const },
      ],
      others: 0,
    };
    expect(usedBySentence(t, usage)).toEqual({
      count: 2,
      usage: usedByLabels(t, usage).short,
    });
    expect(usedBySentence(t, usage).usage).toContain(
      'settings.usage.agentsAndWorkflowsShort',
    );
  });

  it("names a teammate's hidden workflow as a workflow", () => {
    const usage = { agents: [], others: 1, others_workflows: 1 };
    expect(usedBySentence(t, usage)).toEqual({
      count: 1,
      usage: 'settings.usage.workflowsShort:{"count":1,"formatted":"1"}',
    });
  });

  it('counts one use as one', () => {
    const usage = {
      agents: [{ id: 'w1', name: 'Triage', agent_type: 'workflow' as const }],
      others: 0,
    };
    expect(usedBySentence(t, usage)).toEqual({
      count: 1,
      usage: 'settings.usage.workflowsShort:{"count":1,"formatted":"1"}',
    });
  });
});
