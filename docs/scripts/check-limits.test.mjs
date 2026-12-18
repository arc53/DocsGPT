// Run with `npm test` in docs/ (node --test).
import assert from 'node:assert/strict';
import { test } from 'node:test';

import { limitsProblems, needsLimits } from './check-limits.mjs';

const page = (body) => `---\ntitle: Guide\nlastUpdated: 2026-03-01\n---\n\n${body}\n`;
const LIMITS = '## Limits\n\n- A guide answers one question at a time.';

test('feature folders need the section, page by page', () => {
  assert.equal(needsLimits('Agents/basics.mdx'), true);
  assert.equal(needsLimits('Sources/Connectors/github.mdx'), true);
  assert.equal(needsLimits('Sources/Connectors/index.mdx'), true);
  assert.equal(needsLimits('Tools/a-page-added-later.mdx'), true);
});

test('API and Deploying need it only on the listed pages', () => {
  assert.equal(needsLimits('API/webhooks.mdx'), true);
  assert.equal(needsLimits('API/reference.mdx'), false);
  assert.equal(needsLimits('API/endpoints/index.mdx'), false);
  assert.equal(needsLimits('Deploying/Sandbox.mdx'), true);
  assert.equal(needsLimits('Deploying/Docker-Deploying.mdx'), false);
  assert.equal(needsLimits('Deploying/Settings-Reference.mdx'), false);
});

test('pages outside the feature folders and exempt pages do not need it', () => {
  assert.equal(needsLimits('changelog.mdx'), false);
  assert.equal(needsLimits('Concepts/Architecture.mdx'), false);
  assert.equal(needsLimits('Extensions/community.mdx'), false);
});

test('a page that ends with a Limits list passes', () => {
  assert.deepEqual(limitsProblems(page(`## Setup\n\nText.\n\n${LIMITS}`)), []);
});

test('a closing section of links may follow', () => {
  assert.deepEqual(limitsProblems(page(`${LIMITS}\n\n## Related\n\n- [Other](/other)`)), []);
  assert.deepEqual(limitsProblems(page(`${LIMITS}\n\n## Next steps\n\n- [Other](/other)`)), []);
});

test('a missing section is reported', () => {
  assert.match(limitsProblems(page('## Setup\n\nText.'))[0], /has no `## Limits` section/);
});

test('another name for the section is reported', () => {
  for (const name of ['Limitations', 'Known limitations', 'Caveats', 'Scope and limitations']) {
    const problems = limitsProblems(page(`## ${name}\n\n- One.`));
    assert.ok(
      problems.some((problem) => problem.includes(`"${name}"`)),
      `${name}: ${problems.join(' | ')}`,
    );
  }
});

test('a feature section about one limit is not mistaken for the section', () => {
  const body = `## Rate limits\n\nText.\n\n## Per-agent context limit\n\nText.\n\n${LIMITS}`;
  assert.deepEqual(limitsProblems(page(body)), []);
});

test('the wrong level, a custom anchor and a second section are reported', () => {
  assert.match(limitsProblems(page('## Setup\n\n### Limits\n\n- One.'))[0], /level 2/);
  assert.match(limitsProblems(page('## Limits [#caveats]\n\n- One.'))[0], /custom anchor/);
  const twice = limitsProblems(page(`## Jobs\n\n### Limits\n\n- One.\n\n${LIMITS}`));
  assert.ok(twice.some((problem) => /more than one/.test(problem)), twice.join(' | '));
});

test('a section after Limits that is not a closing list of links is reported', () => {
  const problems = limitsProblems(page(`${LIMITS}\n\n## Extending\n\nText.`));
  assert.match(problems[0], /"Extending" comes after/);
});

test('a section with no list is reported', () => {
  assert.match(limitsProblems(page('## Limits\n\nNone worth naming.'))[0], /has no list/);
});

test('headings inside code blocks are ignored', () => {
  const body = `## Setup\n\n\`\`\`md\n## Limitations\n### Limits\n\`\`\`\n\n${LIMITS}`;
  assert.deepEqual(limitsProblems(page(body)), []);
});
