import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, fallback?: string) => fallback ?? key,
  }),
}));

import PromptTextArea, { extractUpstreamVariables } from './PromptTextArea';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

describe('PromptTextArea mention menu', () => {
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
    document.body.innerHTML = '';
  });

  const render = (value: string) =>
    act(() => {
      root.render(
        <PromptTextArea
          value={value}
          onChange={() => undefined}
          nodes={[]}
          edges={[]}
          selectedNodeId="n1"
        />,
      );
    });

  const menu = () =>
    document.querySelector('[data-slot="popover-content"]') as HTMLElement;

  it('opens a portalled popover on "{{" and keeps focus in the textarea', () => {
    render('{{');
    const textarea = container.querySelector('textarea')!;
    act(() => {
      textarea.focus();
      textarea.setSelectionRange(2, 2);
      textarea.dispatchEvent(new KeyboardEvent('keyup', { bubbles: true }));
    });

    expect(menu()).not.toBeNull();
    expect(container.contains(menu())).toBe(false);
    expect(menu().textContent).toContain('source.content');
    expect(document.activeElement).toBe(textarea);
  });

  it('closes when the trigger text is gone', () => {
    render('{{');
    const textarea = container.querySelector('textarea')!;
    act(() => {
      textarea.focus();
      textarea.setSelectionRange(2, 2);
      textarea.dispatchEvent(new KeyboardEvent('keyup', { bubbles: true }));
    });
    render('hello');
    act(() => {
      textarea.setSelectionRange(5, 5);
      textarea.dispatchEvent(new KeyboardEvent('keyup', { bubbles: true }));
    });

    expect(menu()).toBeNull();
  });

  const openMenu = (value: string, onChange = vi.fn()) => {
    act(() => {
      root.render(
        <PromptTextArea
          value={value}
          onChange={onChange}
          nodes={[]}
          edges={[]}
          selectedNodeId="n1"
        />,
      );
    });
    const textarea = container.querySelector('textarea')!;
    act(() => {
      textarea.focus();
      textarea.setSelectionRange(value.length, value.length);
      textarea.dispatchEvent(new KeyboardEvent('keyup', { bubbles: true }));
    });
    return { textarea, onChange };
  };

  it('is a Command listbox: group headings and option rows', () => {
    openMenu('{{');
    expect(menu().querySelector('[data-slot="command"]')).not.toBeNull();
    expect(menu().querySelector('[role="listbox"]')).not.toBeNull();
    const headings = Array.from(
      menu().querySelectorAll('[cmdk-group-heading]'),
    ).map((h) => h.textContent);
    expect(headings).toContain('agents.workflow.variables.globalContext');
    // The CommandGroup heading, not a hand-written uppercase eyebrow.
    expect(menu().querySelector('.uppercase')).toBeNull();
    const options = Array.from(
      menu().querySelectorAll<HTMLElement>('[role="option"]'),
    );
    expect(options.map((o) => o.textContent)).toContain('source.content');
    expect(menu().querySelector('button')).toBeNull();
  });

  it('walks the menu with the arrow keys from the textarea and inserts on Enter', () => {
    const { textarea, onChange } = openMenu('{{');
    const key = (k: string) =>
      act(() => {
        textarea.dispatchEvent(
          new KeyboardEvent('keydown', { key: k, bubbles: true }),
        );
      });
    const active = () =>
      menu().querySelector('[data-selected="true"]')?.textContent;
    const options = Array.from(
      menu().querySelectorAll<HTMLElement>('[role="option"]'),
    ).map((o) => o.textContent);
    expect(active()).toBe(options[0]);
    key('ArrowDown');
    expect(active()).toBe(options[1]);
    key('Enter');
    expect(onChange).toHaveBeenCalledWith(`{{ ${options[1]} }}`);
  });

  it('puts Add context under the field as a standalone link that inserts at the caret', () => {
    const onChange = vi.fn();
    act(() => {
      root.render(
        <PromptTextArea
          label="Message"
          value="Refund for "
          onChange={onChange}
          nodes={[]}
          edges={[]}
          selectedNodeId="n1"
        />,
      );
    });
    const textarea = container.querySelector('textarea')!;
    const add = Array.from(container.querySelectorAll('button')).find(
      (b) => b.textContent === 'agents.workflow.variables.addContext',
    )!;
    // Nothing sits inside the field: the link is outside its frame.
    expect(textarea.parentElement!.contains(add)).toBe(false);
    expect(add.dataset.variant).toBe('link');
    expect(add.dataset.size).toBe('inline');
    expect(add.querySelector('svg')!.getAttribute('class')).toContain('size-4');

    act(() => textarea.setSelectionRange(11, 11));
    act(() => add.click());
    const option = Array.from(
      menu().querySelectorAll<HTMLElement>('[role="option"]'),
    ).find((o) => o.textContent === 'source.content')!;
    act(() => option.click());
    expect(onChange).toHaveBeenCalledWith('Refund for {{ source.content }}');
  });

  it("names the field's hint as the textarea's description", () => {
    act(() => {
      root.render(
        <PromptTextArea
          label="Message"
          hint="Sent as the step's instructions."
          value=""
          onChange={() => undefined}
          nodes={[]}
          edges={[]}
          selectedNodeId="n1"
        />,
      );
    });
    const textarea = container.querySelector('textarea')!;
    const describedBy = textarea.getAttribute('aria-describedby');
    expect(describedBy).not.toBeNull();
    expect(document.getElementById(describedBy!)!.textContent).toBe(
      "Sent as the step's instructions.",
    );
  });

  it('pads the text layer like the textarea, so the text keeps up with the caret', () => {
    render('hello');
    const textarea = container.querySelector('textarea')!;
    const overlay = textarea.parentElement!.querySelector('[aria-hidden]')!;
    for (const el of [textarea, overlay]) {
      expect(el.className).toMatch(/(^| )px-3( |$)/);
      expect(el.className).toMatch(/(^| )py-2( |$)/);
    }
    expect(textarea.className).not.toMatch(/\bp[tb]-/);
  });

  // One ring per control: the frame draws it, the textarea inside doesn't.
  it('draws one frame with Textarea’s radius, border and focus ring', () => {
    render('hello');
    const textarea = container.querySelector('textarea')!;
    const frame = textarea.parentElement!;
    expect(frame.className).toMatch(/(^| )focus-within:ring-3( |$)/);
    expect(frame.className).toMatch(/(^| )rounded-md( |$)/);
    expect(frame.className).toMatch(/(^| )border-input( |$)/);
    expect(textarea.className).not.toMatch(/ring|border/);
    expect(textarea.className).not.toMatch(/rounded-xl/);
  });

  it('filters by the text typed after "{{"', () => {
    openMenu('{{ system');
    const options = Array.from(
      menu().querySelectorAll<HTMLElement>('[role="option"]'),
    ).map((o) => o.textContent);
    expect(options.length).toBeGreaterThan(0);
    expect(options.every((o) => o?.startsWith('system.'))).toBe(true);
  });

  it('offers the local date and time after the UTC ones', () => {
    openMenu('{{ system');
    const options = Array.from(
      menu().querySelectorAll<HTMLElement>('[role="option"]'),
    ).map((o) => o.textContent);
    expect(options).toEqual([
      'system.date',
      'system.time',
      'system.local_date',
      'system.local_time',
      'system.timezone',
      'system.timestamp',
      'system.request_id',
      'system.user_id',
    ]);
  });
});

describe('extractUpstreamVariables', () => {
  it('offers an Ask a Person answer, whole and each part', () => {
    const nodes = [
      {
        id: 'ask_1',
        type: 'ask_person',
        position: { x: 0, y: 0 },
        data: {
          title: 'Approve refund',
          config: {
            output_variable: 'review',
            fields: [
              { key: 'amount', label: 'Amount', type: 'number' },
              { key: '', label: '', type: 'text' },
            ],
          },
        },
      },
      { id: 'n1', type: 'agent', position: { x: 0, y: 0 }, data: {} },
    ];
    const edges = [
      { id: 'e1', source: 'ask_1', target: 'n1', sourceHandle: 'approve' },
    ];
    const paths = extractUpstreamVariables(nodes, edges, 'n1')
      .filter((v) => v.section === 'Approve refund')
      .map((v) => v.templatePath);
    expect(paths).toEqual([
      'agent.node_ask_1_output',
      'agent.review',
      'agent.review.answer',
      'agent.review.comment',
      'agent.review.by',
      'agent.review.amount',
    ]);
  });
});
