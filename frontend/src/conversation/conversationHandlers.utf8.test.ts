import { afterEach, describe, expect, it, vi } from 'vitest';

import conversationService from '../api/services/conversationService';
import {
  handleFetchSharedAnswerStreaming,
  handleV1ChatCompletionStreaming,
} from './conversationHandlers';

const TEXT = 'Año 日本 🎉';

/** A stream that delivers ``body`` one byte per read. */
const byteByByte = (body: string) => {
  const bytes = new TextEncoder().encode(body);
  return new Response(
    new ReadableStream({
      start(controller) {
        bytes.forEach((byte) => controller.enqueue(Uint8Array.of(byte)));
        controller.close();
      },
    }),
  );
};

const frames = (...events: object[]) =>
  events.map((event) => `data: ${JSON.stringify(event)}\n\n`).join('');

/** The same events as ``/stream`` frames them, a keepalive in between. */
const streamFrames = (...events: object[]) =>
  events
    .map((event, id) => `id: ${id}\ndata: ${JSON.stringify(event)}\n\n`)
    .join(': keepalive\n\n');

afterEach(() => {
  vi.restoreAllMocks();
});

describe('streams split inside a multibyte character', () => {
  it('keeps the text of a /v1 chat completion', async () => {
    vi.spyOn(conversationService, 'chatCompletions').mockResolvedValue(
      byteByByte(
        frames({ choices: [{ delta: { content: TEXT } }] }) +
          'data: [DONE]\n\n',
      ),
    );
    const received: Record<string, unknown>[] = [];
    void handleV1ChatCompletionStreaming(
      'hi',
      new AbortController().signal,
      'agent-key',
      [],
      (event) => received.push(JSON.parse(event.data)),
    );
    await vi.waitFor(() => expect(received.at(-1)).toEqual({ type: 'end' }));
    expect(received[0]).toEqual({ type: 'answer', answer: TEXT });
  });

  it('keeps the text of a shared conversation answer', async () => {
    vi.spyOn(conversationService, 'answerStream').mockResolvedValue(
      byteByByte(
        streamFrames({ type: 'answer', answer: TEXT }, { type: 'end' }),
      ),
    );
    const received: Record<string, unknown>[] = [];
    await handleFetchSharedAnswerStreaming(
      'hi',
      new AbortController().signal,
      'share-key',
      'share-1',
      null,
      [],
      (event) => received.push(JSON.parse(event.data)),
    );
    expect(received).toEqual([
      { type: 'answer', answer: TEXT },
      { type: 'end' },
    ]);
  });
});
