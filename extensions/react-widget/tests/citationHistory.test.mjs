// Run with Node 22 using node --experimental-strip-types --test tests/citationHistory.test.mjs
import assert from 'node:assert/strict';
import test from 'node:test';

import {
  createConversationStore,
  fromStoredTurn,
  toStoredTurn,
  upsertConversation,
} from '../src/utils/conversationStore.ts';
import { sourceHref } from '../src/utils/helper.ts';

test('a reload keeps each turn’s links across both changes to the source setting', (t) => {
  const storage = new Map();
  globalThis.window = {
    localStorage: {
      getItem: (key) => storage.get(key) ?? null,
      setItem: (key, value) => storage.set(key, value),
    },
  };
  t.after(() => delete globalThis.window);

  const file = { title: 'Plan', text: 'First step', source: 'Team/plan.pdf' };
  const page = { title: 'Guide', text: 'Next step', source: 'guide.md' };
  const original = 'https://drive.example.com/Original';
  const web = 'HTTPS://example.com/Guide';
  const latest = 'https://drive.example.com/Latest';
  const turns = [
    {
      prompt: 'Links on',
      response: 'See [1] and [2].',
      sources: [
        { ...file, url: original },
        { ...page, source: web },
      ],
    },
    {
      prompt: 'Links off',
      response: 'Again [1] and [2].',
      sources: [file, { ...page, title: web }],
    },
    {
      prompt: 'Links back on',
      response: 'Updated [1].',
      sources: [{ ...file, url: latest }],
    },
  ];

  const key = 'widget-history';
  createConversationStore(key).update((state) =>
    upsertConversation(state, {
      id: 'chat',
      conversationId: 'server-chat',
      title: 'Guide',
      updatedAt: 1,
      turns: turns.map((turn) => toStoredTurn(turn)),
    }),
  );
  const [chat] = createConversationStore(key).read().conversations;
  const restored = chat.turns.map((turn) =>
    fromStoredTurn(turn, 'Interrupted'),
  );
  assert.deepEqual(restored, turns);
  assert.deepEqual(
    restored.map((turn) => turn.sources.map(sourceHref)),
    [[original, web], [undefined, undefined], [latest]],
  );
});
