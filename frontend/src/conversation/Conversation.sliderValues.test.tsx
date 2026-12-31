import { act, useContext } from 'react';
import { createRoot, type Root } from 'react-dom/client';

const VALUE = { visual: 'Late fee', label: 'Days late', value: '12' };
const FEE = { visual: 'Late fee', label: 'Fee', value: '€720', result: true };
const OLD = { ...VALUE, value: '9' };
const state = {
  preference: {
    token: null,
    selectedAgent: null,
    selectedModel: { id: 'chosen' },
    agents: [],
  },
  conversation: {
    conversationId: 'conv-1',
    queries: [] as unknown[],
    status: 'idle',
  },
  upload: { attachments: [] },
};
const dispatch = vi.hoisted(() => vi.fn());
vi.mock('react-redux', () => ({
  useSelector: (selector: (s: typeof state) => unknown) => selector(state),
  useDispatch: () => dispatch,
}));
vi.mock('react-router-dom', () => ({
  useNavigate: () => vi.fn(),
  useParams: () => ({ conversationId: 'conv-1' }),
}));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key, i18n: { language: 'en' } }),
}));
const chat = vi.hoisted(() => ({
  submit: null as unknown as (text: string) => void,
  sliders: null as unknown,
}));
vi.mock('../components/MessageInput', () => ({
  default: (props: { onSubmit: (text: string) => void }) => {
    chat.submit = props.onSubmit;
    return null;
  },
}));
vi.mock('./ConversationMessages', async () => {
  const { MovedSlidersContext } = await import('./movedSliders');
  return {
    default: function Messages() {
      chat.sliders = useContext(MovedSlidersContext);
      return null;
    },
  };
});
vi.mock('./conversationSlice', async (importOriginal) => ({
  ...(await importOriginal<typeof import('./conversationSlice')>()),
  fetchAnswer: (arg: unknown) => ({ type: 'fetchAnswer', payload: arg }),
}));

import Conversation from './Conversation';
import type { MovedSlidersContext } from './movedSliders';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

let container: HTMLDivElement;
let root: Root;

beforeEach(async () => {
  dispatch.mockReset();
  state.conversation.queries = [{ prompt: 'Show it', response: 'Here' }];
  container = document.createElement('div');
  document.body.append(container);
  root = createRoot(container);
});
afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
});

const render = () => act(async () => root.render(<Conversation />));
const move = () =>
  act(async () =>
    (
      chat.sliders as NonNullable<React.ContextType<typeof MovedSlidersContext>>
    ).move({ visualId: 'v1', slider: 0, value: VALUE }),
  );
const show = () =>
  act(async () =>
    (
      chat.sliders as NonNullable<React.ContextType<typeof MovedSlidersContext>>
    ).show('v1', [FEE as never]),
  );
const send = (text: string) => act(async () => chat.submit(text));
const shown = () =>
  container.querySelector('[data-slot="slider-values"]')?.textContent;
const sent = (type: string) =>
  dispatch.mock.calls
    .map(([action]) => action)
    .filter((action) => action?.type === type)
    .map((action) => action.payload);

it('shows a moved slider before it goes with one question', async () => {
  await render();
  expect(shown()).toBeUndefined();
  await move();
  expect(shown()).toContain('Days late 12');
  await send('Why?');
  await send('And now?');
  expect(shown()).toBeUndefined();
  expect(sent('conversation/addQuery')).toMatchObject([
    { prompt: 'Why?', sliderValues: [VALUE] },
    { prompt: 'And now?', sliderValues: undefined },
  ]);
});

it('has the slider back when the question was refused', async () => {
  await render();
  await move();
  await send('Why?');
  expect(shown()).toBeUndefined();
  await act(async () => sent('fetchAnswer')[0].onRefused());
  expect(shown()).toContain('Days late 12');
});

it('sends the results the visual showed with its slider, and never alone', async () => {
  await render();
  await show();
  expect(shown()).toBeUndefined();
  await move();
  await show();
  expect(shown()).toContain('Fee €720');
  await send('Why?');
  await show(); // the reader changes something else in the visual
  expect(shown()).toBeUndefined();
  await send('And now?');
  expect(sent('conversation/addQuery')).toMatchObject([
    { prompt: 'Why?', sliderValues: [VALUE, FEE] },
    { prompt: 'And now?', sliderValues: undefined },
  ]);
});

it('leaves room for the message box however much is moved', async () => {
  await render();
  await move();
  const words = container.querySelector('[data-slot="slider-values"] p')!;
  expect(words.parentElement!.className).toMatch(/max-h-.*overflow-y-auto/);
});

it('sends nothing once the reader removed it', async () => {
  await render();
  await move();
  await show();
  await act(async () =>
    container
      .querySelector<HTMLButtonElement>(
        '[aria-label="conversation.sliderValues.remove"]',
      )!
      .click(),
  );
  expect(shown()).toBeUndefined();
  await send('Why?');
  expect(sent('conversation/addQuery')[0].sliderValues).toBeUndefined();
});

it.each([
  ['Why?', false, [OLD]],
  ['Why?', true, [VALUE]],
  ['Other', false, undefined],
  ['Other', true, [VALUE]],
])(
  'after a failure "%s" with moved=%s goes with %j',
  async (question, moves, values) => {
    const failed = { prompt: 'Why?', error: 'Failed', sliderValues: [OLD] };
    state.conversation.queries = [failed];
    await render();
    if (moves) await move();
    await send(question);
    const changed = sent('conversation/updateQuery');
    const isSame = values?.[0] === OLD;
    expect(changed).toEqual(
      isSame
        ? []
        : [{ index: 0, query: { prompt: question, sliderValues: values } }],
    );
    // Other values are another request: the first one's key must not answer it.
    expect(sent('conversation/resendQuery')).toMatchObject([
      { index: 0, prompt: question, keepIdempotencyKey: isSame },
    ]);
    expect(shown()).toBeUndefined();
  },
);

it('keeps them for later while an answer to the open questions is typed', async () => {
  const call = {
    call_id: 'ask-1',
    tool_name: 'ask_user',
    action_name: 'ask_user',
    arguments: {},
    status: 'awaiting_answer',
    questions: [{ id: 'q1', text: 'Which quarter?', options: [] }],
  };
  await render();
  await move();
  state.conversation.queries = [{ prompt: 'Show it', tool_calls: [call] }];
  await render();
  expect(shown()).toBeUndefined();
  state.conversation.queries = [{ prompt: 'Show it', response: 'Here' }];
  await render();
  expect(shown()).toContain('Days late 12');
});
