import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import conversationService from './conversationService';

const bodies: Record<string, unknown>[] = [];

beforeEach(() => {
  bodies.length = 0;
  vi.stubGlobal(
    'fetch',
    vi.fn((_url: string, init: RequestInit) => {
      bodies.push(JSON.parse(String(init.body)));
      return Promise.resolve(new Response('{}'));
    }),
  );
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

const zone = Intl.DateTimeFormat().resolvedOptions().timeZone;
const signal = new AbortController().signal;

describe('conversationService sends the browser time zone', () => {
  // It fills the prompt's {{ system.local_date }} and {{ system.local_time }}.
  it('with a streamed answer', async () => {
    await conversationService.answerStream({ question: 'Hi' }, 'tok', signal);
    expect(bodies[0]).toEqual({ question: 'Hi', timezone: zone });
  });

  it('with an answer', async () => {
    await conversationService.answer({ question: 'Hi' }, 'tok', signal);
    expect(bodies[0]).toEqual({ question: 'Hi', timezone: zone });
  });

  it('and leaves it out when the browser names none', async () => {
    vi.spyOn(Intl, 'DateTimeFormat').mockImplementation(() => {
      throw new RangeError('no zone');
    });
    await conversationService.answerStream({ question: 'Hi' }, 'tok', signal);
    expect(bodies[0]).toEqual({ question: 'Hi' });
  });

  it('with a /v1 chat completion, next to its other docsgpt fields', async () => {
    const messages = [{ role: 'user', content: 'Hi' }];
    await conversationService.chatCompletions(
      { messages, docsgpt: { attachments: ['a1'] } },
      'key',
      signal,
    );
    expect(bodies[0]).toEqual({
      messages,
      docsgpt: { attachments: ['a1'], timezone: zone },
    });
  });

  it('with a /v1 chat completion that has no docsgpt fields', async () => {
    const messages = [{ role: 'user', content: 'Hi' }];
    await conversationService.chatCompletions({ messages }, 'key', signal);
    expect(bodies[0]).toEqual({ messages, docsgpt: { timezone: zone } });
  });

  it('and leaves it out of a /v1 chat completion when the browser names none', async () => {
    vi.spyOn(Intl, 'DateTimeFormat').mockImplementation(() => {
      throw new RangeError('no zone');
    });
    const messages = [{ role: 'user', content: 'Hi' }];
    await conversationService.chatCompletions({ messages }, 'key', signal);
    expect(bodies[0]).toEqual({ messages });
  });
});
