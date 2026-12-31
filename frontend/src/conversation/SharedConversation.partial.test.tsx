import { configureStore } from '@reduxjs/toolkit';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { Provider } from 'react-redux';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

// The streaming path is chosen when the slice module loads.
vi.hoisted(() => {
  window.__DOCSGPT_ENV__ = { VITE_API_STREAMING: 'true' };
});
vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));
const answerStream = vi.hoisted(() => vi.fn());
vi.mock('../api/services/conversationService', () => ({
  default: {
    answerStream,
    getSharedConversation: async () =>
      new Response(
        JSON.stringify({
          success: true,
          title: 'Carrier onboarding',
          timestamp: '2026-12-22T08:41:00Z',
          queries: [{ prompt: 'shared', response: 'hi' }],
          api_key: 'key',
        }),
      ),
  },
}));
const composer = vi.hoisted(() => ({ submit: (_text: string) => {} }));
vi.mock('../components/MessageInput', () => ({
  default: ({ onSubmit }: { onSubmit: (text: string) => void }) => {
    composer.submit = onSubmit;
    return null;
  },
}));
vi.mock('./ConversationBubble', () => ({
  default: ({
    type,
    message,
    error,
    retryBtn,
  }: {
    type: string;
    message?: string;
    error?: string;
    retryBtn?: React.ReactNode;
  }) => (
    <div data-bubble={`${type}: ${message}`}>
      {message}
      {error && <p data-bubble={`ERROR: ${error}`} />}
      {retryBtn}
    </div>
  ),
}));
vi.mock('./StreamingStatusLine', () => ({ default: () => null }));

import { SharedConversation } from './SharedConversation';
import sharedConversation from './sharedConversationSlice';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

/** A stream of these events, closed after the last one. */
const sse = (...events: object[]) =>
  new Response(
    events.map((event) => `data: ${JSON.stringify(event)}\n\n`).join(''),
    { headers: { 'Content-Type': 'text/event-stream; charset=utf-8' } },
  );
const text = (answer: string) => ({ type: 'answer', answer });
const END = { type: 'end' };
const BROKEN = { type: 'error', error: 'Broken.' };

describe('an answer that failed part way on a shared page', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(async () => {
    answerStream.mockReset();
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
    const store = configureStore({
      reducer: {
        sharedConversation,
        preference: (state = { token: null }) => state,
        upload: (state = { attachments: [] }) => state,
        workspace: (state = { current: 'personal' }) => state,
      },
    });
    await act(async () =>
      root.render(
        <Provider store={store}>
          <MemoryRouter initialEntries={['/share/link-1']}>
            <Routes>
              <Route
                path="/share/:identifier"
                element={<SharedConversation />}
              />
            </Routes>
          </MemoryRouter>
        </Provider>,
      ),
    );
    await vi.waitFor(() =>
      expect(bubbles()).toEqual(['QUESTION: shared', 'ANSWER: hi']),
    );
  });
  afterEach(() => {
    act(() => root.unmount());
    container.remove();
  });

  const bubbles = () =>
    Array.from(container.querySelectorAll('[data-bubble]')).map((bubble) =>
      bubble.getAttribute('data-bubble'),
    );
  /** The visit's own bubbles, once there are as many as expected. */
  const shows = (...expected: string[]) =>
    vi.waitFor(() => expect(bubbles().slice(2)).toEqual(expected));
  const ask = (question: string, ...events: object[]) => {
    answerStream.mockResolvedValueOnce(sse(...events));
    return act(async () => composer.submit(question));
  };
  const retry = (...events: object[]) => {
    answerStream.mockResolvedValueOnce(sse(...events));
    return act(async () =>
      container
        .querySelector<HTMLButtonElement>('[aria-label="conversation.retry"]')!
        .click(),
    );
  };
  const LOST =
    'ERROR: Connection lost. The response could not be resumed; please try again.';

  it.each([
    ['the connection was lost', [], LOST],
    ['an error frame ended it', [BROKEN], 'ERROR: Broken.'],
    ['an error frame came before the end', [BROKEN, END], 'ERROR: Broken.'],
  ])('keeps the part when %s', async (_, ending, error) => {
    await ask('one', text('Half an '), text('ans'), ...ending);
    await shows('QUESTION: one', 'ANSWER: Half an ans', error);
  });

  it('keeps nothing a guardrail took back', async () => {
    await ask(
      'one',
      text('secret'),
      { type: 'guardrail', retract: true },
      BROKEN,
    );
    await shows('QUESTION: one', 'ERROR: Broken.');
  });

  it('starts over on Retry', async () => {
    await ask('one', text('Half'), BROKEN);
    await retry(text('Whole'), END);
    await shows('QUESTION: one', 'ANSWER: Whole');
  });

  it('leaves the answers after it alone on Retry', async () => {
    await ask('one', text('Half'), BROKEN);
    await ask('two', text('Second'), END);
    await retry(text('Whole'), END);
    await shows(
      'QUESTION: one',
      'ANSWER: Half',
      'ERROR: Broken.',
      'QUESTION: two',
      'ANSWER: Second',
      'QUESTION: one',
      'ANSWER: Whole',
    );
    expect(answerStream.mock.calls.map(([body]) => body.question)).toEqual([
      'one',
      'two',
      'one',
    ]);
  });
});
