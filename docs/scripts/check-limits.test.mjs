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
  const two =
    `${LIMITS}\n\n## Related\n\n- [One](/one) — the first.\n* [Two](/two): the second.\n\n` +
    '## See also\n\n- [Three](/three)';
  assert.deepEqual(limitsProblems(page(two)), []);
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

test('a bullet inside a code block is not a list', () => {
  const fenced = limitsProblems(page('## Limits\n\n```text\n- Example.\n```'));
  assert.match(fenced[0], /has no list/);
  assert.deepEqual(limitsProblems(page('## Limits\n\n```text\n- Example.\n```\n\n- A real limit.')), []);
});

test('a fence with text after its marker does not close a code block', () => {
  const open = limitsProblems(page('## Limits\n\n~~~text\n~~~not-a-close\n- Example.\n~~~'));
  assert.match(open[0], /has no list/);
  assert.deepEqual(limitsProblems(page('## Limits\n\n~~~text\n- Example.\n~~~  \r\n\n- A real limit.')), []);
});

test('a line that starts with inline code in three backticks opens no code block', () => {
  assert.deepEqual(limitsProblems(page(`\`\`\`npm install\`\`\` adds it.\n\n${LIMITS}`)), []);
});

test('a closing section that is not a list of links is reported', () => {
  const prose = limitsProblems(page(`${LIMITS}\n\n## Next steps\n\nRun the installer, then sign in.`));
  assert.match(prose[0], /"Next steps" after Limits is not a list of links/);
  const plain = limitsProblems(page(`${LIMITS}\n\n## Related\n\n- The installer.`));
  assert.match(plain[0], /"Related" after Limits is not a list of links/);
  const fenced = limitsProblems(page(`${LIMITS}\n\n## Related\n\n- [One](/one)\n\n\`\`\`text\n- [Two](/two)\n\`\`\``));
  assert.match(fenced[0], /"Related" after Limits is not a list of links/);
  const empty = limitsProblems(page(`${LIMITS}\n\n## See also`));
  assert.match(empty[0], /"See also" after Limits is not a list of links/);
});

test('a page in a feature folder without the section is told how to exempt it', () => {
  assert.match(limitsProblems(page('## Pages\n\n- [One](/Tools/one)'))[0], /`EXEMPT`/);
});

test('headings inside code blocks are ignored', () => {
  const body = `## Setup\n\n\`\`\`md\n## Limitations\n### Limits\n\`\`\`\n\n${LIMITS}`;
  assert.deepEqual(limitsProblems(page(body)), []);
});
