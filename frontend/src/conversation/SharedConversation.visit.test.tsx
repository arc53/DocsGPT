import { configureStore } from '@reduxjs/toolkit';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { Provider } from 'react-redux';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { Query } from './conversationModels';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));
const answer = vi.hoisted(() => vi.fn());
vi.mock('../api/services/conversationService', () => ({
  default: {
    answer,
    getSharedConversation: async () =>
      new Response(
        JSON.stringify({
          success: true,
          title: 'Carrier onboarding',
          timestamp: '2026-12-22T08:41:00Z',
          queries: [
            {
              prompt: 'the shared question',
              response: 'hi',
              attachments: [{ fileName: 'plan.pdf' }],
            },
          ],
          api_key: 'key',
        }),
      ),
  },
}));
const composer = vi.hoisted(() => ({
  submit: (_text: string) => {},
  stop: undefined as (() => void) | undefined,
}));
vi.mock('../components/MessageInput', () => ({
  default: ({
    onSubmit,
    onStop,
  }: {
    onSubmit: (text: string) => void;
    onStop?: () => void;
  }) => {
    composer.submit = onSubmit;
    composer.stop = onStop;
    return null;
  },
}));
vi.mock('./ConversationMessages', () => ({
  default: ({
    queries,
    handleQuestion,
  }: {
    queries: Query[];
    handleQuestion: (args: { question: string; isRetry: boolean }) => void;
  }) => (
    <ul>
      {queries.map((query, index) => (
        <li key={index}>
          {query.prompt}
          {query.error && (
            <button
              onClick={() =>
                handleQuestion({ question: query.prompt, isRetry: true })
              }
            />
          )}
        </li>
      ))}
    </ul>
  ),
}));

import { SharedConversation } from './SharedConversation';
import sharedConversation from './sharedConversationSlice';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

describe('a visit to a shared chat', () => {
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
    localStorage.clear();
  });

  const prompts = () =>
    Array.from(container.querySelectorAll('li')).map(
      (item) => item.textContent,
    );
  const open = async (attachments: object[] = []) => {
    const store = configureStore({
      reducer: {
        sharedConversation,
        preference: (state = { token: null }) => state,
        upload: (state = { attachments }) => state,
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
    await vi.waitFor(() => expect(prompts()).toEqual(['the shared question']));
    return store;
  };

  it('starts with the shared chat only, not follow-ups saved by an earlier version', async () => {
    localStorage.setItem(
      'link-1',
      JSON.stringify([{ prompt: 'an old follow-up', response: 'x' }]),
    );
    const store = await open();
    expect(store.getState().sharedConversation.conversationId).toBeNull();
  });

  it("sends the visitor's own files, and none of the shared chat's", async () => {
    answer
      .mockReset()
      .mockImplementation(
        async () => new Response(JSON.stringify({ answer: 'ok', sources: [] })),
      );
    await open();
    await act(async () => composer.submit('no files'));
    expect(answer.mock.calls[0][0].attachments).toBeUndefined();
    act(() => root.unmount());
    root = createRoot(container);

    await open([
      {
        id: 'row-1',
        attachmentId: 'mine-1',
        fileName: 'mine.pdf',
        status: 'completed',
      },
    ]);
    await act(async () => composer.submit('with my file'));
    expect(answer.mock.calls[1][0].attachments).toEqual(['mine-1']);
  });

  it('ends the running answer on Stop, and takes the next question', async () => {
    answer
      .mockReset()
      .mockImplementationOnce(
        (_body: object, _token: unknown, signal: AbortSignal) =>
          new Promise((_resolve, reject) =>
            signal.addEventListener('abort', () => reject(signal.reason)),
          ),
      )
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ answer: 'done', sources: [] })),
      );
    const store = await open();
    const state = () => store.getState().sharedConversation;
    await act(async () => composer.submit('first'));
    expect(state().status).toBe('loading');

    await act(async () => composer.stop?.());
    await vi.waitFor(() => expect(state().status).toBe('idle'));
    expect(answer.mock.calls[0][2].aborted).toBe(true);

    await act(async () => composer.submit('second'));
    await vi.waitFor(() =>
      expect(state().queries.at(-1)?.response).toBe('done'),
    );
    expect(prompts()).toEqual(['the shared question', 'first', 'second']);
  });

  describe('after a question failed', () => {
    const answered = (text: string) =>
      new Response(JSON.stringify({ answer: text, sources: [] }));
    const sent = () => answer.mock.calls.map(([body]) => body.question);

    const failFirst = async () => {
      answer
        .mockReset()
        .mockResolvedValueOnce(
          new Response(JSON.stringify({ error: 'Broken.' }), { status: 500 }),
        );
      const store = await open();
      await act(async () => composer.submit('OLD question'));
      const last = () => store.getState().sharedConversation.queries.at(-1);
      await vi.waitFor(() => expect(last()?.error).toBe('Broken.'));
      return last;
    };

    it('sends the new question typed, in the place of the failed one', async () => {
      const last = await failFirst();
      answer.mockResolvedValueOnce(answered('done'));
      await act(async () => composer.submit('NEW question'));
      await vi.waitFor(() => expect(last()?.response).toBe('done'));
      expect(sent()).toEqual(['OLD question', 'NEW question']);
      expect(prompts()).toEqual(['the shared question', 'NEW question']);
      expect(last()?.error).toBeUndefined();
    });

    it('sends the failed question again on Retry, and shows its answer', async () => {
      const last = await failFirst();
      answer.mockResolvedValueOnce(answered('done'));
      await act(async () => container.querySelector('button')!.click());
      await vi.waitFor(() => expect(last()?.response).toBe('done'));
      expect(sent()).toEqual(['OLD question', 'OLD question']);
      expect(prompts()).toEqual(['the shared question', 'OLD question']);
      expect(last()?.error).toBeUndefined();
    });

    it('adds the next question after a retry that answered', async () => {
      const last = await failFirst();
      answer.mockResolvedValueOnce(answered('done'));
      await act(async () => container.querySelector('button')!.click());
      await vi.waitFor(() => expect(last()?.response).toBe('done'));
      answer.mockResolvedValueOnce(answered('more'));
      await act(async () => composer.submit('next'));
      await vi.waitFor(() => expect(last()?.response).toBe('more'));
      expect(prompts()).toEqual([
        'the shared question',
        'OLD question',
        'next',
      ]);
    });
  });
});
