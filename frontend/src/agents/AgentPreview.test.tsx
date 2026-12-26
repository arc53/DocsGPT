import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

// Each selector reads its own value; anything unset reads null.
const redux = vi.hoisted(() => ({
  values: new Map<unknown, unknown>(),
  dispatch: vi.fn(),
}));
vi.mock('react-redux', () => ({
  useSelector: (selector: unknown) => redux.values.get(selector) ?? null,
  useDispatch: () => redux.dispatch,
}));

// The composer as the preview drives it: what it was handed, and its submit.
type ComposerProps = {
  onSubmit: (text: string) => void;
  queuedQuestion?: string | null;
  onQueuedQuestionConsumed?: () => void;
};
const composer = vi.hoisted(() => ({ props: null as unknown }));
vi.mock('../components/MessageInput', () => ({
  default: (props: unknown) => {
    composer.props = props;
    return null;
  },
}));
const sliders = vi.hoisted(() => ({
  report: null as null | { move: (moved: unknown) => void },
}));
vi.mock('../conversation/ConversationMessages', async () => {
  const { useContext } = await import('react');
  const { MovedSlidersContext } = await import('../conversation/movedSliders');
  return {
    default: function Messages() {
      sliders.report = useContext(MovedSlidersContext) as never;
      return null;
    },
  };
});

import AgentPreview from './AgentPreview';
import {
  addQuery,
  selectPreviewQueries,
  selectPreviewStatus,
  updateQuery,
} from './agentPreviewSlice';
import { selectSelectedAgent } from '../preferences/preferenceSlice';
import { selectAttachments, type Attachment } from '../upload/uploadSlice';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const file = (status: Attachment['status']): Attachment => ({
  id: 'a1',
  fileName: 'rates.pdf',
  progress: status === 'completed' ? 100 : 40,
  status,
  taskId: 't1',
  attachmentId: 'att-1',
});

const QUESTION = 'Which carriers renew this month?';

describe('AgentPreview starters', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    redux.values = new Map<unknown, unknown>([
      [selectPreviewQueries, []],
      [selectPreviewStatus, 'idle'],
      [selectSelectedAgent, { id: 'a1', starters: [QUESTION] }],
      [selectAttachments, []],
    ]);
    redux.dispatch.mockReset();
    composer.props = null;
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
  });

  const render = () => act(async () => root.render(<AgentPreview />));
  const props = () => composer.props as ComposerProps;
  const clickStarter = () =>
    act(async () =>
      container
        .querySelector('[data-testid="hero-suggestions"]')!
        .querySelector<HTMLButtonElement>('button')!
        .click(),
    );

  it('sends a starter at once when no file is pending', async () => {
    await render();
    await clickStarter();
    expect(redux.dispatch).toHaveBeenCalledWith(addQuery({ prompt: QUESTION }));
  });

  // Sending now would go without the file still uploading; the composer's
  // armed send waits for it instead.
  it('queues a starter into the composer while a file uploads, then sends it', async () => {
    redux.values.set(selectAttachments, [file('uploading')]);
    await render();
    await clickStarter();
    expect(redux.dispatch).not.toHaveBeenCalled();
    expect(props().queuedQuestion).toBe(QUESTION);

    await act(async () => props().onQueuedQuestionConsumed?.());
    expect(props().queuedQuestion).toBeNull();

    // The file is ready: the composer flushes the armed question.
    redux.values.set(selectAttachments, [file('completed')]);
    await render();
    await act(async () => props().onSubmit(QUESTION));
    expect(redux.dispatch).toHaveBeenCalledWith(addQuery({ prompt: QUESTION }));
  });

  // Of any height: moved sliders or files make the composer's part taller.
  it('gives the messages the room above the composer, never under it', async () => {
    await render();
    const [messages, below] = container.firstElementChild!.children;
    expect(messages.className).toMatch(/min-h-0 flex-1/);
    expect(below.textContent).toContain('agents.preview.testMessage');
    for (const part of [messages, below])
      expect(part.className).not.toContain('absolute');
  });

  it('shows a moved slider and sends it with the next question', async () => {
    redux.values.set(selectPreviewQueries, [{ prompt: 'q', response: 'a' }]);
    await render();
    const value = { visual: 'Late fee', label: 'Days late', value: '12' };
    const move = () =>
      act(async () =>
        sliders.report?.move({ visualId: 'v1', slider: 0, value }),
      );
    await move();
    expect(container.textContent).toContain('Days late 12');
    await act(async () => props().onSubmit('Why?'));
    expect(redux.dispatch).toHaveBeenCalledWith(
      addQuery({ prompt: 'Why?', sliderValues: [value] }),
    );
    expect(container.textContent).not.toContain('Days late 12');

    // After a failure the next question takes the failed one's place.
    redux.values.set(selectPreviewQueries, [{ prompt: 'q', error: 'Failed' }]);
    await render();
    await move();
    await act(async () => props().onSubmit('q'));
    expect(redux.dispatch).toHaveBeenCalledWith(
      updateQuery({ index: 0, query: { sliderValues: [value] } }),
    );
  });
});
