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

describe('stream requests say the app renders question forms and visuals', () => {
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
      capabilities: ['forms', 'visuals'],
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
      capabilities: ['forms', 'visuals'],
    });
  });
});

it('a request with live answers off says the app draws visuals, not forms', async () => {
  service.answer.mockReset().mockResolvedValue(new Response('{"answer":"42"}'));
  await handleFetchAnswer(
    'late fees by month',
    new AbortController().signal,
    'tok',
    [],
    'conv-1',
    null,
  );
  expect(service.answer.mock.calls[0][0].capabilities).toEqual(['visuals']);
});

it('sends moved sliders with the question, streamed or not', async () => {
  const slider_values = [
    { visual: 'Late fee', label: 'Days late', value: '12' },
  ];
  service.answer
    .mockReset()
    .mockImplementation(async () => new Response('{"answer":"42"}'));
  service.answerStream.mockReset().mockImplementation(async () => ended());
  const { signal } = new AbortController();
  const none = undefined;
  const ask = (values?: typeof slider_values) => [
    // prettier-ignore
    handleFetchAnswer('q', signal, 't', [], null, null, none, none, true, none, none, [], none, values),
    // prettier-ignore
    handleFetchAnswerSteaming('q', signal, 't', [], null, null, () => {}, none, none, none, true, none, none, [], none, values),
  ];
  await Promise.all([...ask(slider_values), ...ask([]), ...ask()]);
  for (const { mock } of [service.answer, service.answerStream])
    expect(mock.calls.map(([payload]) => payload.slider_values)).toEqual([
      slider_values,
      undefined,
      undefined,
    ]);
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
