import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { type NodeProps, ReactFlowProvider } from 'reactflow';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, values?: Record<string, unknown>) =>
      key === 'agents.workflow.askPerson.meta'
        ? `${values?.who} · ${values?.wait}`
        : key,
  }),
}));

import { createDefaultAskPersonConfig } from '../askPersonConfig';
import { AskPersonWorkspaceContext } from '../AskPersonWorkspaceContext';
import AskPersonNode from './AskPersonNode';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

type Data = { title?: string; config?: unknown };

const props = (data: Data, selected = false) =>
  ({
    id: 'ask_1',
    type: 'ask_person',
    data,
    selected,
    isConnectable: true,
    xPos: 0,
    yPos: 0,
    zIndex: 0,
    dragging: false,
  }) as NodeProps<Data>;

describe('AskPersonNode', () => {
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

  const render = (data: Data, selected = false, personal = false) => {
    act(() => {
      root.render(
        <ReactFlowProvider>
          <AskPersonWorkspaceContext.Provider
            value={{ personal, teamId: personal ? null : 't1', teamName: '' }}
          >
            <AskPersonNode {...props(data, selected)} />
          </AskPersonWorkspaceContext.Provider>
        </ReactFlowProvider>,
      );
    });
    return container.firstElementChild as HTMLElement;
  };

  const defaults = () =>
    createDefaultAskPersonConfig({ approve: 'Approve', reject: 'Reject' });

  const sourceHandles = () =>
    Array.from(
      container.querySelectorAll('.react-flow__handle.source'),
    ) as HTMLElement[];

  it('draws one row and one handle per answer, then No answer', () => {
    render({ title: 'Approve refund over €500', config: defaults() });
    expect(container.textContent).toContain('Approve');
    expect(container.textContent).toContain('Reject');
    expect(container.textContent).toContain(
      'agents.workflow.askPerson.noAnswer',
    );
    expect(sourceHandles().map((h) => h.dataset.handleid)).toEqual([
      'approve',
      'reject',
      'no_answer',
    ]);
    // Answers take the warning tone; No answer is muted, like Else.
    const [approve, , none] = sourceHandles();
    expect(approve.className).toContain('bg-warning!');
    expect(none.className).toContain('bg-muted-foreground!');
  });

  it('is 270px wide and grows a row per answer', () => {
    const card = render({ config: defaults() });
    expect(card.style.width).toBe('270px');
    expect(card.style.height).toBe('114px');
    const four = {
      ...defaults(),
      answers: ['Renew', 'Change terms', 'End it', 'Ask legal'].map(
        (label, i) => ({ label, sourceHandle: `answer_${i + 1}` }),
      ),
    };
    const tall = render({ config: four });
    expect(tall.style.height).toBe('150px');
    expect(sourceHandles()).toHaveLength(5);
  });

  it('truncates a long title with the whole title as its tooltip', () => {
    const title = 'Approve the refund for a customer who asked twice';
    render({ title, config: defaults() });
    const heading = container.querySelector(`[title="${title}"]`)!;
    expect(heading.className).toContain('truncate');
  });

  it('says who is asked and how long it waits', () => {
    render({
      config: {
        ...defaults(),
        ask: { mode: 'roles', role: 'admin', people: [] },
      },
    });
    expect(container.textContent).toContain(
      'agents.workflow.askPerson.who.admins · agents.workflow.askPerson.wait.3d',
    );
  });

  it('asks whoever started the run in Personal, whatever the config says', () => {
    render(
      {
        config: {
          ...defaults(),
          ask: { mode: 'roles', role: 'admin', people: [] },
        },
      },
      false,
      true,
    );
    expect(container.textContent).toContain(
      'agents.workflow.askPerson.who.starter',
    );
  });

  it('draws the shared selected ring', () => {
    expect(render({ config: defaults() }).className).toContain('border-border');
    const selected = render({ config: defaults() }, true);
    expect(selected.className).toContain('border-primary');
    expect(selected.className).toContain('ring-3');
  });
});
