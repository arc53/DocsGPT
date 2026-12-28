import { configureStore } from '@reduxjs/toolkit';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

// The streaming path is chosen when the slice module loads.
vi.hoisted(() => {
  window.__DOCSGPT_ENV__ = { VITE_API_STREAMING: 'true' };
});
const service = vi.hoisted(() => ({ answerStream: vi.fn() }));
vi.mock('../api/services/conversationService', () => ({ default: service }));

import { STREAM_IDLE_TIMEOUT_MS } from './conversationHandlers';
import reducer, {
  addQuery,
  fetchSharedAnswer,
  setClientApiKey,
  setIdentifier,
} from './sharedConversationSlice';

const VISIT = 'c0ffee00-0000-4000-8000-000000000001';

/** An event as ``/stream`` frames it. */
const frame = (id: number, data: object) =>
  `id: ${id}\ndata: ${JSON.stringify(data)}\n\n`;

type Ending = 'close' | 'drop' | 'silent';

/** A live stream of ``chunks``, one per read, that then ends as ``then`` says. */
const sse = (
  chunks: (string | Uint8Array)[],
  then: Ending = 'close',
  signal?: AbortSignal,
) => {
  const encoder = new TextEncoder();
  let sent = 0;
  return new Response(
    new ReadableStream<Uint8Array>({
      start(controller) {
        signal?.addEventListener('abort', () =>
          controller.error(new DOMException('aborted', 'AbortError')),
        );
      },
      pull(controller) {
        if (sent < chunks.length) {
          const chunk = chunks[sent++];
          controller.enqueue(
            typeof chunk === 'string' ? encoder.encode(chunk) : chunk,
          );
        } else if (then === 'close') controller.close();
        else if (then === 'drop')
          controller.error(new TypeError('network error'));
        else return new Promise<void>(() => {});
      },
    }),
    { headers: { 'Content-Type': 'text/event-stream; charset=utf-8' } },
  );
};

const visit = () => {
  const store = configureStore({
    reducer: {
      sharedConversation: reducer,
      preference: (state = {}) => state,
      upload: (state = { attachments: [] }) => state,
    },
  });
  store.dispatch(setIdentifier('link-1'));
  store.dispatch(setClientApiKey('key'));
  return {
    ask: (question: string) => {
      store.dispatch(addQuery({ prompt: question }));
      return store.dispatch(fetchSharedAnswer({ question }) as never);
    },
    retry: (question: string) =>
      store.dispatch(fetchSharedAnswer({ question }) as never),
    state: () => store.getState().sharedConversation,
  };
};

describe('an answer streamed to a shared page', () => {
  beforeEach(() => {
    service.answerStream.mockReset();
    vi.spyOn(console, 'error').mockImplementation(() => undefined);
    vi.spyOn(console, 'warn').mockImplementation(() => undefined);
  });
  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it('shows the answer and asks the next question in the same conversation', async () => {
    service.answerStream.mockImplementation(async () =>
      sse([
        frame(0, {
          type: 'message_id',
          message_id: 'm1',
          conversation_id: VISIT,
        }),
        ': keepalive\n\n',
        frame(1, { type: 'answer', answer: 'Hello' }) +
          frame(2, { type: 'answer', answer: ' world' }),
        frame(3, { type: 'id', id: VISIT }),
        frame(4, { type: 'end' }),
      ]),
    );
    const page = visit();
    await page.ask('first');
    expect(page.state().status).toBe('idle');
    expect(page.state().queries[0]).toEqual({
      prompt: 'first',
      response: 'Hello world',
    });
    await page.ask('second');
    const sent = service.answerStream.mock.calls.map(([body]) => body);
    expect(sent.map((body) => body.conversation_id)).toEqual([null, VISIT]);
  });

  it('takes the conversation from the id event alone', async () => {
    service.answerStream.mockResolvedValue(
      sse([frame(0, { type: 'id', id: VISIT }), frame(1, { type: 'end' })]),
    );
    const page = visit();
    await page.ask('first');
    expect(page.state().conversationId).toBe(VISIT);
  });

  it('reads a frame, and a character, split between two chunks', async () => {
    const bytes = new TextEncoder().encode(
      frame(0, { type: 'answer', answer: '日本 🎉' }) +
        frame(1, { type: 'end' }),
    );
    // Inside the ``id:`` line, then inside the emoji's four bytes.
    const inEmoji = bytes.indexOf(0xf0) + 2;
    service.answerStream.mockResolvedValue(
      sse([bytes.slice(0, 2), bytes.slice(2, inEmoji), bytes.slice(inEmoji)]),
    );
    const page = visit();
    await page.ask('first');
    expect(page.state().queries[0].response).toBe('日本 🎉');
    expect(page.state().status).toBe('idle');
  });

  it.each([
    [429, { success: false, message: 'Exceeding usage limit' }],
    [404, { error: 'Exceeding usage limit' }],
  ])('ends with the reason of a JSON %s sent instead', async (status, body) => {
    service.answerStream.mockResolvedValue(
      new Response(JSON.stringify(body), {
        status,
        headers: { 'Content-Type': 'application/json' },
      }),
    );
    const page = visit();
    await page.ask('first');
    expect(page.state().status).toBe('failed');
    expect(page.state().queries[0].error).toBe('Exceeding usage limit');
  });

  describe.each(['share_link_not_found', 'conversation_not_found'])(
    'refused with %s',
    (code) => {
      it.each([
        [
          'an event stream',
          'text/event-stream; charset=utf-8',
          `data: ${JSON.stringify({ type: 'error', error: 'Gone.', code })}\n\n`,
        ],
        ['JSON', 'application/json', JSON.stringify({ error: 'Gone.', code })],
      ])('keeps the code sent as %s', async (_, type, body) => {
        service.answerStream.mockResolvedValue(
          new Response(body, {
            status: 404,
            headers: { 'Content-Type': type },
          }),
        );
        const page = visit();
        await page.ask('first');
        expect(page.state().status).toBe('failed');
        expect(page.state().queries[0]).toMatchObject({
          error: 'Gone.',
          errorCode: code,
        });
      });
    },
  );

  it.each<Ending>(['close', 'drop'])(
    'fails the turn as a lost connection when the stream ends early (%s)',
    async (ending) => {
      service.answerStream.mockResolvedValue(
        sse([frame(0, { type: 'answer', answer: 'Part' })], ending),
      );
      const page = visit();
      await page.ask('first');
      expect(page.state().status).toBe('failed');
      expect(page.state().queries[0]).toMatchObject({
        response: 'Part',
        errorCode: 'connection_lost',
      });
    },
  );

  it('does the same when the stream goes silent', async () => {
    vi.useFakeTimers();
    service.answerStream.mockImplementation(async (_body, _token, signal) =>
      sse([frame(0, { type: 'answer', answer: 'Part' })], 'silent', signal),
    );
    const page = visit();
    const asked = page.ask('first') as Promise<unknown>;
    await vi.advanceTimersByTimeAsync(STREAM_IDLE_TIMEOUT_MS + 1);
    await asked;
    expect(page.state().status).toBe('failed');
    expect(page.state().queries[0].errorCode).toBe('connection_lost');
  });

  it('keeps the part of an answer that was aborted, with no error', async () => {
    service.answerStream.mockImplementation(async (_body, _token, signal) =>
      sse([frame(0, { type: 'answer', answer: 'Part' })], 'silent', signal),
    );
    const page = visit();
    const asked = page.ask('first') as Promise<unknown> & { abort(): void };
    await vi.waitFor(() =>
      expect(page.state().queries[0].response).toBe('Part'),
    );
    asked.abort();
    await asked;
    expect(page.state().status).toBe('idle');
    expect(page.state().queries).toEqual([
      { prompt: 'first', response: 'Part' },
    ]);
  });

  it('fails the turn when the request never reached the server', async () => {
    service.answerStream.mockRejectedValue(new TypeError('Failed to fetch'));
    const page = visit();
    await page.ask('first');
    expect(page.state().status).toBe('failed');
    expect(page.state().queries[0].error).toBe('Something went wrong');
  });

  it('starts a retried answer over, without the error or the part it had', async () => {
    service.answerStream
      .mockResolvedValueOnce(
        sse([
          frame(0, { type: 'thought', thought: 'Hm' }),
          frame(1, { type: 'answer', answer: 'Part' }),
        ]),
      )
      .mockResolvedValueOnce(
        sse([
          frame(0, { type: 'answer', answer: 'Whole' }),
          frame(1, { type: 'end' }),
        ]),
      );
    const page = visit();
    await page.ask('first');
    await page.retry('first');
    expect(page.state().queries).toEqual([
      { prompt: 'first', response: 'Whole' },
    ]);
  });
});
