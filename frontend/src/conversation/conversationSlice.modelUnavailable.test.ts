import { configureStore } from '@reduxjs/toolkit';
import { afterEach, expect, it, vi } from 'vitest';

import type { Model } from '../models/types';

const service = vi.hoisted(() => ({ answer: vi.fn(), answerStream: vi.fn() }));
vi.mock('../api/services/conversationService', () => ({ default: service }));

const initialEnv = window.__DOCSGPT_ENV__;
const refusal = { error: 'Choose another model.', code: 'model_unavailable' };
const removed = { id: 'removed' } as Model;
const replacement = { id: 'replacement' } as Model;

afterEach(() => {
  window.__DOCSGPT_ENV__ = initialEnv;
  localStorage.clear();
  vi.resetAllMocks();
  vi.resetModules();
});

// The slice reads the streaming setting at module load. Exercise the real
// request handler and reducer together for both modes.
async function openChat(streaming: boolean, listFailed = false) {
  window.__DOCSGPT_ENV__ = { VITE_API_STREAMING: String(streaming) };
  const {
    default: conversation,
    addQuery,
    fetchAnswer,
    setConversationId,
  } = await import('./conversationSlice');
  const {
    default: preference,
    modelsLoadFailed,
    prefListenerMiddleware,
    setAvailableModels,
    setSelectedModel,
    setSelectedAgent,
  } = await import('../preferences/preferenceSlice');
  const { default: upload } = await import('../upload/uploadSlice');
  const store = configureStore({
    reducer: { conversation, preference, upload },
    middleware: (getDefault) =>
      getDefault().prepend(prefListenerMiddleware.middleware),
  });
  store.dispatch(setConversationId('chat'));
  store.dispatch(listFailed ? modelsLoadFailed() : setSelectedModel(removed));
  store.dispatch(addQuery({ prompt: 'First', response: 'Done' }));
  store.dispatch(addQuery({ prompt: 'Next' }));
  return {
    store,
    send: () => store.dispatch(fetchAnswer({ question: 'Next' })),
    setAvailableModels,
    setSelectedModel,
    setSelectedAgent,
    setConversationId,
  };
}

it.each(['answer', 'stream', 'stream JSON'])(
  'preserves a mid-chat model refusal and clears the rejected choice on %s',
  async (mode) => {
    const { store, send } = await openChat(mode !== 'answer');
    const request = mode === 'answer' ? service.answer : service.answerStream;
    request.mockResolvedValueOnce(
      mode === 'stream'
        ? new Response(
            `data: ${JSON.stringify({ type: 'error', ...refusal })}\n\n`,
            {
              status: 400,
              headers: { 'Content-Type': 'text/event-stream' },
            },
          )
        : Response.json(refusal, { status: 400 }),
    );
    await send();
    expect(request).toHaveBeenCalledTimes(1);
    expect(request.mock.calls[0][0]).toMatchObject({
      conversation_id: 'chat',
      model_id: 'removed',
    });
    expect(store.getState().conversation).toMatchObject({
      status: 'failed',
      queries: [
        { prompt: 'First', response: 'Done' },
        { prompt: 'Next', error: refusal.error, errorCode: refusal.code },
      ],
    });
    expect(store.getState().preference.selectedModel).toBeNull();
  },
);

it('asks for a new choice after a refusal instead of taking the default on the next load', async () => {
  const { store, send, setAvailableModels, setSelectedModel } =
    await openChat(false);
  service.answer.mockResolvedValueOnce(Response.json(refusal, { status: 400 }));
  await send();
  store.dispatch(setAvailableModels([replacement], replacement.id));
  expect(store.getState().preference.selectedModel).toBeNull();
  // Picking a model settles it: later loads keep that choice.
  store.dispatch(setSelectedModel(replacement));
  store.dispatch(setAvailableModels([replacement], null));
  expect(store.getState().preference.selectedModel).toEqual(replacement);
});

it('keeps a replacement selected while the failed request was in flight', async () => {
  const { store, send, setSelectedModel } = await openChat(false);
  service.answer.mockResolvedValueOnce(Response.json(refusal, { status: 400 }));
  const pending = send();
  store.dispatch(setSelectedModel(replacement));
  await pending;
  expect(store.getState().conversation.queries[1].errorCode).toBe(refusal.code);
  expect(store.getState().preference.selectedModel).toEqual(replacement);
});

it('ignores a late refusal after switching chats', async () => {
  const { store, send, setConversationId } = await openChat(false);
  service.answer.mockResolvedValueOnce(Response.json(refusal, { status: 400 }));
  const pending = send();
  store.dispatch(setConversationId('another-chat'));
  await pending;
  expect(store.getState().conversation.queries[1].error).toBeUndefined();
  expect(store.getState().preference.selectedModel).toEqual(removed);
});

it('keeps the chat model when an agent model fails', async () => {
  const { store, send, setSelectedAgent } = await openChat(false);
  store.dispatch(
    setSelectedAgent({ id: 'agent', default_model_id: 'agent-model' }),
  );
  service.answer.mockResolvedValueOnce(Response.json(refusal, { status: 400 }));
  await send();
  expect(store.getState().conversation.queries[1].errorCode).toBe(refusal.code);
  expect(store.getState().preference.selectedModel).toEqual(removed);
});

it('keeps an untyped HTTP error generic', async () => {
  const { store, send } = await openChat(false);
  service.answer.mockResolvedValueOnce(
    new Response('Bad request', { status: 400 }),
  );
  await send();
  expect(store.getState().conversation.queries[1].error).toBe(
    'Something went wrong',
  );
  expect(store.getState().conversation.queries[1].errorCode).toBeUndefined();
  expect(store.getState().preference.selectedModel).toEqual(removed);
});

it.each([
  ['the saved choice', JSON.stringify(removed), 'removed'],
  ['no model id, for the instance default,', null, undefined],
])(
  'sends %s while the list cannot be loaded, and asks for a model once refused',
  async (_name, saved, modelId) => {
    if (saved) localStorage.setItem('DocsGPTSelectedModel', saved);
    const { store, send, setAvailableModels } = await openChat(false, true);
    service.answer.mockResolvedValueOnce(
      Response.json(refusal, { status: 400 }),
    );
    await send();
    expect(service.answer.mock.calls[0][0].model_id).toBe(modelId);
    expect(store.getState().preference.modelFallback).toBeNull();
    store.dispatch(setAvailableModels([replacement], replacement.id));
    expect(store.getState().preference.selectedModel).toBeNull();
  },
);
