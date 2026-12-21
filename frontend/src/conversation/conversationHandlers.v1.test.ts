import { afterEach, describe, expect, it, vi } from 'vitest';

import conversationService from '../api/services/conversationService';
import { handleV1ChatCompletionStreaming } from './conversationHandlers';

const sse = (...frames: (object | string)[]) =>
  new Response(
    frames
      .map((f) => `data: ${typeof f === 'string' ? f : JSON.stringify(f)}\n\n`)
      .join(''),
    { status: 200, headers: { 'Content-Type': 'text/event-stream' } },
  );

afterEach(() => {
  vi.restoreAllMocks();
});

describe('/v1 chat completions', () => {
  it('reads the waiting extension chunk as the minimal request (CONTRACT §11.6)', async () => {
    vi.spyOn(conversationService, 'chatCompletions').mockResolvedValue(
      sse(
        { choices: [{ delta: { content: 'Checking.' } }] },
        {
          docsgpt: {
            type: 'waiting',
            status: 'waiting',
            request_id: 'req-1',
            title: 'Approve refund',
            deadline: '2026-12-02T13:02:00Z',
          },
        },
        '[DONE]',
      ),
    );
    const frames: Record<string, unknown>[] = [];
    void handleV1ChatCompletionStreaming(
      'refund it',
      new AbortController().signal,
      'agent-key',
      [],
      (event) => frames.push(JSON.parse(event.data)),
    );
    await vi.waitFor(() => expect(frames.at(-1)).toEqual({ type: 'end' }));
    expect(frames).toContainEqual({
      type: 'person_request',
      request: {
        id: 'req-1',
        status: 'open',
        title: 'Approve refund',
        deadline: '2026-12-02T13:02:00Z',
      },
    });
  });

  it('forwards the closing tool_calls refs so a stored result can be downloaded', async () => {
    vi.spyOn(conversationService, 'chatCompletions').mockResolvedValue(
      sse(
        {
          docsgpt: {
            type: 'tool_call',
            data: { call_id: 'c1', status: 'completed', result: 'preview' },
          },
        },
        {
          docsgpt: {
            type: 'tool_calls',
            tool_calls: [{ call_id: 'c1', result_ref: 'r_abc' }],
          },
        },
        '[DONE]',
      ),
    );
    const frames: Record<string, unknown>[] = [];
    void handleV1ChatCompletionStreaming(
      'fetch it',
      new AbortController().signal,
      'agent-key',
      [],
      (event) => frames.push(JSON.parse(event.data)),
    );
    await vi.waitFor(() => expect(frames.at(-1)).toEqual({ type: 'end' }));
    expect(frames).toContainEqual({
      type: 'tool_calls',
      tool_calls: [{ call_id: 'c1', result_ref: 'r_abc' }],
    });
  });
});
