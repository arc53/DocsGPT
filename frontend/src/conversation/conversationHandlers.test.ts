import { beforeEach, describe, expect, it, vi } from 'vitest';

const service = vi.hoisted(() => ({ answerStream: vi.fn(), answer: vi.fn() }));
vi.mock('../api/services/conversationService', () => ({ default: service }));

import {
  handleFetchAnswer,
  handleFetchAnswerSteaming,
  handleFetchSharedAnswer,
  handleFetchSharedAnswerStreaming,
  handleSubmitToolActions,
} from './conversationHandlers';

// A stream that ends at once, as the server ends a finished turn.
const ended = () =>
  new Response(`data: ${JSON.stringify({ type: 'end' })}\n\n`, {
    headers: { 'Content-Type': 'text/event-stream' },
  });

describe('stream requests say the app renders question forms', () => {
  beforeEach(() => {
    service.answerStream.mockReset().mockImplementation(async () => ended());
  });

  it('on a new turn', async () => {
    await handleFetchAnswerSteaming(
      'write the deck',
      new AbortController().signal,
      'tok',
      [],
      'conv-1',
      null,
      () => {},
    );
    expect(service.answerStream.mock.calls[0][0]).toMatchObject({
      question: 'write the deck',
      capabilities: ['forms'],
    });
  });

  it('recognizes an untyped SSE conflict from a competing resume', async () => {
    service.answerStream.mockResolvedValue(
      new Response(
        'data: {"type":"error","error":"Resume already in progress for this conversation."}\n\n',
        { status: 409, headers: { 'Content-Type': 'text/event-stream' } },
      ),
    );
    const events: unknown[] = [];
    await handleSubmitToolActions(
      'conv-1',
      [{ call_id: 'ask-1', skipped: true }],
      'tok',
      new AbortController().signal,
      (event) => events.push(JSON.parse(event.data)),
    );
    expect(events).toMatchObject([
      { type: 'error', code: 'resume_in_progress' },
    ]);
    expect(service.answerStream).toHaveBeenCalledTimes(1);
  });

  it('on a resume, answers included', async () => {
    await handleSubmitToolActions(
      'conv-1',
      [{ call_id: 'ask-1', answer: 'Which quarter? → Q3' }],
      'tok',
      new AbortController().signal,
      () => {},
    );
    expect(service.answerStream.mock.calls[0][0]).toEqual({
      conversation_id: 'conv-1',
      tool_actions: [{ call_id: 'ask-1', answer: 'Which quarter? → Q3' }],
      capabilities: ['forms'],
    });
  });
});

describe('requests say the app draws visuals, where they are on', () => {
  const signal = new AbortController().signal;
  beforeEach(() => {
    service.answerStream.mockReset().mockImplementation(async () => ended());
    service.answer
      .mockReset()
      .mockImplementation(async () => new Response('{"answer":"42"}'));
  });

  it('on a new turn', async () => {
    const ask = (...more: [visuals?: boolean]) =>
      handleFetchAnswerSteaming(
        'late fees by month',
        signal,
        'tok',
        [],
        'conv-1',
        null,
        () => {},
        undefined,
        undefined,
        undefined,
        true,
        undefined,
        undefined,
        [],
        undefined,
        ...more,
      );
    await ask(true);
    await ask();
    const sent = service.answerStream.mock.calls.map(
      ([payload]) => payload.capabilities,
    );
    expect(sent).toEqual([['forms', 'visuals'], ['forms']]);
  });

  it('on a resume', async () => {
    await handleSubmitToolActions(
      'conv-1',
      [{ call_id: 'ask-1', skipped: true }],
      'tok',
      signal,
      () => {},
      undefined,
      true,
    );
    expect(service.answerStream.mock.calls[0][0].capabilities).toEqual([
      'forms',
      'visuals',
    ]);
  });

  it('with live answers switched off, without the forms', async () => {
    await handleFetchAnswer(
      'late fees by month',
      signal,
      'tok',
      [],
      'conv-1',
      null,
      undefined,
      undefined,
      true,
      undefined,
      undefined,
      [],
      undefined,
      true,
    );
    expect(service.answer.mock.calls[0][0].capabilities).toEqual(['visuals']);
  });
});

describe('questions on a shared page', () => {
  const signal = new AbortController().signal;
  const ids = { share_link_id: 'link-1', conversation_id: 'visit-1' };

  beforeEach(() => {
    service.answerStream.mockReset().mockImplementation(async () => ended());
    service.answer
      .mockReset()
      .mockResolvedValue(
        new Response(
          JSON.stringify({ answer: 'hi', sources: [], conversation_id: 'new' }),
        ),
      );
  });

  it('streams with the link and the visit, and no history of its own', async () => {
    const events: unknown[] = [];
    await handleFetchSharedAnswerStreaming(
      'q',
      signal,
      'key',
      'link-1',
      'visit-1',
      [],
      (event) => events.push(event.data),
    );
    expect(events).toHaveLength(1);
    const payload = service.answerStream.mock.calls[0][0];
    expect(payload).toMatchObject({ question: 'q', api_key: 'key', ...ids });
    expect(payload).not.toHaveProperty('history');
    expect(payload).not.toHaveProperty('save_conversation');
  });

  it('asks without streaming the same way, and returns the conversation', async () => {
    const answer = await handleFetchSharedAnswer(
      'q',
      signal,
      'key',
      'link-1',
      'visit-1',
    );
    const payload = service.answer.mock.calls[0][0];
    expect(payload).toMatchObject({ question: 'q', api_key: 'key', ...ids });
    expect(payload).not.toHaveProperty('history');
    expect(answer.conversationId).toBe('new');
  });
});
