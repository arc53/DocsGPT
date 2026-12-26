// Run with `npm test` in docs/ (node --test).
import assert from 'node:assert/strict';
import { test } from 'node:test';

import { displayDate, structuredData } from '../page-meta.js';

test('writes the last-updated date in words, on the same day in every timezone', () => {
  const zone = process.env.TZ;
  try {
    for (const tz of ['Pacific/Pago_Pago', 'UTC', 'Pacific/Kiritimati']) {
      process.env.TZ = tz;
      assert.equal(displayDate('2026-03-01'), 'March 1, 2026');
    }
  } finally {
    if (zone === undefined) delete process.env.TZ;
    else process.env.TZ = zone;
  }
});

test('names the company and the product by the ids www.docsgpt.cloud uses', () => {
  const metadata = { title: 'Guide', description: 'A guide.', lastUpdated: '2026-03-01' };
  const [article] = structuredData({ route: '/guide', metadata, parents: [] });
  assert.equal(article.publisher['@id'], 'https://www.docsgpt.cloud/#organization');
  assert.equal(article.about['@id'], 'https://www.docsgpt.cloud/#software');
  assert.equal(article.dateModified, '2026-03-01');

  const [website] = structuredData({ route: '/', metadata, parents: [] });
  assert.equal(website.publisher['@id'], 'https://www.docsgpt.cloud/#organization');
});
