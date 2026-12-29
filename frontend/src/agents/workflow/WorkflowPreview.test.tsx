import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

// What every selector reads, unless a test gives one its own value; the
// whole preview needs lists, not null.
const redux = vi.hoisted(() => ({
  selected: null as unknown,
  values: new Map<unknown, unknown>(),
  dispatch: vi.fn(),
}));
vi.mock('react-redux', () => ({
  useSelector: (selector: unknown) =>
    redux.values.has(selector) ? redux.values.get(selector) : redux.selected,
  useDispatch: () => redux.dispatch,
}));
// The composer as the preview drives it: what it was handed, and its submit.
type ComposerProps = {
  attachmentModel?: Model | null;
  sendBlocked?: boolean;
  onSubmit: (text: string) => void;
  queuedQuestion?: string | null;
  onQueuedQuestionConsumed?: () => void;
};
const composer = vi.hoisted(() => ({ props: null as unknown }));
vi.mock('../../components/MessageInput', () => ({
  default: (props: unknown) => {
    composer.props = props;
    return null;
  },
}));
vi.mock('../../conversation/ConversationBubble', () => ({
  default: ({
    type,
    message,
    error,
  }: {
    type: string;
    message: string;
    error?: string;
  }) => (
    <div data-type={type}>
      {message}
      {error}
    </div>
  ),
}));

vi.mock('./workflowPreviewSlice', async (importOriginal) => ({
  ...(await importOriginal<typeof import('./workflowPreviewSlice')>()),
  fetchWorkflowPreviewAnswer: vi.fn(),
}));
import type { Model } from '../../models/types';
import {
  selectSelectedModel,
  setAvailableModels,
  setSelectedModel,
} from '../../preferences/preferenceSlice';
import WorkflowPreview, { ExecutionDetails } from './WorkflowPreview';
import {
  addQuery,
  fetchWorkflowPreviewAnswer,
  selectWorkflowPreviewQueries,
  UNSAVED_DRAFT_ATTACHMENTS_MESSAGE,
} from './workflowPreviewSlice';
import type { WorkflowNode } from '../types/workflow';
import {
  selectAttachments,
  selectSendableAttachments,
  type Attachment,
} from '../../upload/uploadSlice';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const nodes = [
  {
    id: 'n1',
    type: 'agent',
    title: 'Summarise',
    position: { x: 0, y: 0 },
    data: {},
  },
] as unknown as WorkflowNode[];

const steps = [
  {
    nodeId: 'n1',
    nodeType: 'agent',
    nodeTitle: 'Summarise',
    status: 'completed',
    output: 'Three carriers expire this month.',
    stateDelta: { region: 'EU', query: 'ignored' },
  },
] as never;

describe('WorkflowPreview execution sections', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
  });

  const renderDetails = async (isOpen = true) => {
    await act(async () => {
      root.render(
        <ExecutionDetails
          steps={steps}
          nodes={nodes}
          isOpen={isOpen}
          onToggle={() => undefined}
        />,
      );
    });
  };

  // The answer's step-row recipe (AnswerFlow): ghost sm at ml-3.5, a muted
  // icon, muted text, and a chevron that turns while open.
  it('draws the Execution details toggle as an answer step row', async () => {
    await renderDetails();
    const toggle = container.querySelector<HTMLButtonElement>('button')!;
    expect(toggle.dataset.variant).toBe('ghost');
    expect(toggle.dataset.size).toBe('sm');
    expect(toggle.getAttribute('aria-expanded')).toBe('true');
    expect(toggle.className).toContain('ml-3.5');
    const icons = toggle.querySelectorAll('svg');
    expect(icons[0].getAttribute('class')).toContain('text-muted-foreground');
    expect(icons[icons.length - 1].getAttribute('class')).toContain(
      'rotate-180',
    );
    expect(toggle.querySelector('p')).toBeNull();
  });

  it('opens the steps in a Collapsible on the answer column', async () => {
    await renderDetails(false);
    const toggle = container.querySelector<HTMLButtonElement>('button')!;
    const body = container.querySelector<HTMLElement>(
      '[data-slot="collapsible"]',
    )!;
    expect(body).not.toBeNull();
    expect(toggle.getAttribute('aria-controls')).toBe(body.id);
    expect(body.dataset.state).toBe('closed');
    expect(body.className).toContain('ml-6');
    await renderDetails(true);
    expect(body.dataset.state).toBe('open');
  });

  it('draws each step as a subtle panel with its output in a filled well', async () => {
    await renderDetails();
    const step = container.querySelector<HTMLElement>(
      '[data-slot="card"][data-variant="subtle"]',
    )!;
    expect(step.dataset.padding).toBe('sm');
    expect(
      step.querySelector('[data-level=success]')?.getAttribute('aria-label'),
    ).toBe('actions.done');
    const well = step.querySelector<HTMLElement>(
      '[data-slot="card"][data-variant="filled"]',
    )!;
    expect(well.dataset.padding).toBe('sm');
    expect(well.textContent).toContain('Three carriers expire this month.');
    // No hand-rolled muted boxes: a muted box in a muted box disappears.
    expect(
      container.querySelector(
        'div.bg-muted:not([data-slot="card"]), span.bg-muted',
      ),
    ).toBeNull();
  });

  it('announces a failed step error as a plain line', async () => {
    await act(async () => {
      root.render(
        <ExecutionDetails
          steps={[
            {
              nodeId: 'n1',
              nodeType: 'agent',
              nodeTitle: 'Summarise',
              status: 'failed',
              error: 'The email tool timed out after 30 s.',
            },
          ]}
          nodes={nodes}
          isOpen
          onToggle={() => undefined}
        />,
      );
    });
    const line = container.querySelector('p[role="status"]');
    expect(line?.textContent).toContain('The email tool timed out after 30 s.');
    expect(line?.classList.contains('text-sm')).toBe(true);
    expect(line?.classList.contains('text-foreground')).toBe(true);
  });

  it('shows state changes as mono neutral badges, without query', async () => {
    await renderDetails();
    const badges = Array.from(
      container.querySelectorAll<HTMLElement>('[data-slot="badge"]'),
    );
    expect(badges).toHaveLength(1);
    expect(badges[0].dataset.variant).toBe('neutral');
    expect(badges[0].className).toContain('font-mono');
    expect(badges[0].textContent).toContain('region');
    expect(badges[0].textContent).toContain('EU');
  });
});

describe('WorkflowPreview starters', () => {
  let container: HTMLDivElement;
  let root: Root;
  const chat = { id: 'chat', display_name: 'Chat' } as Model;
  const alternative = {
    id: 'alternative',
    display_name: 'Alternative',
  } as Model;

  beforeEach(() => {
    redux.selected = [];
    redux.values = new Map();
    redux.dispatch.mockReset();
    vi.mocked(fetchWorkflowPreviewAnswer).mockClear();
    composer.props = null;
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
    redux.selected = null;
  });

  const renderPreview = async (
    starters?: string[],
    workflowId: string | null = null,
    chooseModel = false,
    runModels = [chat, alternative],
  ) => {
    await act(async () => {
      root.render(
        <WorkflowPreview
          workflowData={{ name: 'Renewal desk', nodes, edges: [] }}
          workflowId={workflowId}
          chooseModel={chooseModel}
          runModels={runModels}
          modelNames={{}}
          starters={starters}
        />,
      );
    });
  };
  const props = () => composer.props as ComposerProps;
  const picker = () =>
    container.querySelector<HTMLButtonElement>('[data-slot="select-trigger"]')!;
  const pick = async (name: string) => {
    await act(async () => {
      picker().dispatchEvent(
        new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }),
      );
    });
    const option = Array.from(
      document.querySelectorAll<HTMLElement>('[role="option"]'),
    ).find((item) => item.textContent === name)!;
    await act(async () => {
      option.dispatchEvent(
        new PointerEvent('pointerup', { bubbles: true, pointerType: 'mouse' }),
      );
      option.click();
    });
  };
  const clickStarter = () =>
    act(async () =>
      container
        .querySelector('[data-testid="hero-suggestions"]')!
        .querySelector<HTMLButtonElement>('button')!
        .click(),
    );
  const file = (status: Attachment['status']): Attachment => ({
    id: 'a1',
    fileName: 'rates.pdf',
    progress: status === 'completed' ? 100 : 40,
    status,
    taskId: 't1',
    attachmentId: 'att-1',
  });
  const setFiles = (files: Attachment[]) => {
    redux.values.set(selectAttachments, files);
    redux.values.set(
      selectSendableAttachments,
      files.filter((f) => f.status === 'completed'),
    );
  };

  it('translates the failed step and loop item in the preview error', async () => {
    redux.values.set(selectWorkflowPreviewQueries, [
      {
        prompt: 'Review',
        error: 'Choose another model for Review.',
        errorCode: 'workflow_model_unavailable',
        errorParams: { step: 'Review', loop: 'Orders', item: 3, total: 4 },
      },
    ]);
    await renderPreview();
    expect(container.textContent).toContain(
      'conversation.errors.workflowLoopModelUnavailable',
    );
  });

  it('shows an error after a part of the answer in the same bubble', async () => {
    redux.values.set(selectWorkflowPreviewQueries, [
      { prompt: 'Review', response: 'First item', error: 'Broken.' },
    ]);
    await renderPreview();
    const bubbles = [...container.querySelectorAll('[data-type]')];
    expect(bubbles.map((bubble) => bubble.getAttribute('data-type'))).toEqual([
      'QUESTION',
      'ANSWER',
    ]);
    expect(bubbles[1].textContent).toBe('First itemBroken.');
  });

  it('takes an answer of blank lines before an error for none', async () => {
    redux.values.set(selectWorkflowPreviewQueries, [
      { prompt: 'Review', response: '\n\n', error: 'Broken.' },
    ]);
    await renderPreview();
    const bubbles = [...container.querySelectorAll('[data-type]')];
    expect(bubbles.map((bubble) => bubble.getAttribute('data-type'))).toEqual([
      'QUESTION',
      'ERROR',
    ]);
  });

  it.each([
    ['a different prompt', 'New question', false],
    ['a different attachment', 'Review', true],
  ] as const)(
    'starts a separate run for %s after a failed preview',
    async (_, prompt, withFile) => {
      redux.values.set(selectWorkflowPreviewQueries, [
        {
          prompt: 'Review',
          response: 'First item',
          error: 'Choose another model for Review.',
          errorCode: 'workflow_model_unavailable',
        },
      ]);
      if (withFile) setFiles([file('completed')]);
      await renderPreview([], 'wf-1');
      await act(async () => props().onSubmit(prompt));
      expect(redux.dispatch).toHaveBeenCalledWith(addQuery({ prompt }));
      expect(fetchWorkflowPreviewAnswer).toHaveBeenCalledWith(
        expect.objectContaining({ question: prompt, indx: undefined }),
      );
    },
  );

  it('asks for an available preview model without an instance default, including for starters', async () => {
    redux.values.set(selectSelectedModel, null);
    await renderPreview(['Start here'], null, true);
    expect(picker()).not.toBeNull();
    expect(props().sendBlocked).toBe(true);
    await clickStarter();
    expect(redux.dispatch).not.toHaveBeenCalledWith(
      addQuery({ prompt: 'Start here' }),
    );
    await pick('Alternative');
    expect(props().sendBlocked).toBe(false);
    await clickStarter();
    expect(redux.dispatch).toHaveBeenCalledWith(
      addQuery({ prompt: 'Start here' }),
    );
  });

  it('keeps a run choice through sends and retries without reading or writing the chat choice', async () => {
    redux.values.set(selectSelectedModel, chat);
    await renderPreview([], 'wf-1', true);
    expect(props().sendBlocked).toBe(true);
    await pick('Alternative');
    expect(props().attachmentModel).toBe(alternative);
    await act(async () => props().onSubmit('Summarise'));
    redux.values.set(selectWorkflowPreviewQueries, [
      { prompt: 'Summarise', error: 'Interrupted' },
    ]);
    await renderPreview([], 'wf-1', true);
    await act(async () => props().onSubmit('Summarise'));
    expect(
      vi.mocked(fetchWorkflowPreviewAnswer).mock.calls.map(([arg]) => arg),
    ).toMatchObject([
      { question: 'Summarise', modelId: 'alternative', indx: undefined },
      { question: 'Summarise', modelId: 'alternative', indx: 0 },
    ]);
    expect(
      redux.dispatch.mock.calls.some(
        ([action]) =>
          setSelectedModel.match(action) || setAvailableModels.match(action),
      ),
    ).toBe(false);
  });

  it('stops using a run model refused by the server while the builder is still open', async () => {
    await renderPreview([], 'wf-1', true);
    await pick('Alternative');
    await act(async () => props().onSubmit('Summarise'));
    redux.values.set(selectWorkflowPreviewQueries, [
      { prompt: 'Summarise', error: 'Removed', errorCode: 'model_unavailable' },
    ]);
    await renderPreview([], 'wf-1', true);
    expect(props().sendBlocked).toBe(true);
    expect(picker().textContent).toContain('conversation.selectModel');
    await pick('Chat');
    await act(async () => props().onSubmit('Summarise'));
    expect(fetchWorkflowPreviewAnswer).toHaveBeenLastCalledWith(
      expect.objectContaining({ modelId: 'chat', indx: 0 }),
    );
  });

  it('requires a new choice when the selected run model disappears', async () => {
    redux.values.set(selectSelectedModel, null);
    await renderPreview([], 'wf-1', true);
    await pick('Alternative');
    await renderPreview([], 'wf-1', true, [chat]);
    expect(props().sendBlocked).toBe(true);
    expect(container.textContent).toContain('conversation.models.choose');
    await act(async () => props().onSubmit('Must wait'));
    expect(fetchWorkflowPreviewAnswer).not.toHaveBeenCalled();
    await renderPreview([], 'wf-1', true);
    expect(props().sendBlocked).toBe(true);
    await pick('Chat');
    await act(async () => props().onSubmit('Ready'));
    expect(fetchWorkflowPreviewAnswer).toHaveBeenCalledWith(
      expect.objectContaining({ modelId: 'chat' }),
    );
  });

  // As the agent preview: the starters under the empty chat, each sending
  // itself.
  it('offers the starters on an empty chat and sends one when picked', async () => {
    await renderPreview(['Which carriers renew this month?']);
    const rows = container.querySelector('[data-testid="hero-suggestions"]');
    expect(rows?.textContent).toContain('Which carriers renew this month?');
    await act(async () =>
      rows!.querySelector<HTMLButtonElement>('button')!.click(),
    );
    expect(redux.dispatch).toHaveBeenCalledWith(
      addQuery({ prompt: 'Which carriers renew this month?' }),
    );
  });

  it('shows only the empty state without starters', async () => {
    await renderPreview([]);
    expect(
      container.querySelector('[data-testid="hero-suggestions"]'),
    ).toBeNull();
    expect(container.textContent).toContain(
      'agents.workflow.preview.emptyTitle',
    );
  });

  // Sending now would run without the file still uploading; the composer's
  // armed send waits for it instead.
  it('queues a starter into the composer while a file uploads, then sends it', async () => {
    setFiles([file('uploading')]);
    await renderPreview(['Which carriers renew this month?'], 'wf-1');
    await clickStarter();
    expect(redux.dispatch).not.toHaveBeenCalledWith(
      addQuery({ prompt: 'Which carriers renew this month?' }),
    );
    expect(props().queuedQuestion).toBe('Which carriers renew this month?');

    await act(async () => props().onQueuedQuestionConsumed?.());
    expect(props().queuedQuestion).toBeNull();

    // The file is ready: the composer flushes the armed question.
    setFiles([file('completed')]);
    await renderPreview(['Which carriers renew this month?'], 'wf-1');
    await act(async () => props().onSubmit('Which carriers renew this month?'));
    expect(redux.dispatch).toHaveBeenCalledWith(
      addQuery({ prompt: 'Which carriers renew this month?' }),
    );
  });

  // The queued send still meets the unsaved-draft block once its file is in.
  it('still blocks a queued starter on an unsaved draft once the file is ready', async () => {
    setFiles([file('uploading')]);
    await renderPreview(['Which carriers renew this month?']);
    await clickStarter();
    expect(props().queuedQuestion).toBe('Which carriers renew this month?');
    await act(async () => props().onQueuedQuestionConsumed?.());

    setFiles([file('completed')]);
    await renderPreview(['Which carriers renew this month?']);
    await act(async () => props().onSubmit('Which carriers renew this month?'));
    expect(redux.dispatch).not.toHaveBeenCalledWith(
      addQuery({ prompt: 'Which carriers renew this month?' }),
    );
    expect(container.textContent).toContain(UNSAVED_DRAFT_ATTACHMENTS_MESSAGE);
  });
});
