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

test('a code block may open on the line of a list item', () => {
  for (const item of ['- ```md\n  ## Limitations\n  ```', '1. ~~~md\n   {/*\n   ~~~']) {
    assert.deepEqual(limitsProblems(page(`${item}\n\n${LIMITS}`)), [], item);
    assert.match(limitsProblems(page(`${LIMITS}\n\n${item}\n\n## Setup`))[0] ?? '', /"Setup" comes after/, item);
  }
});

test('an MDX comment holds no heading and no list', () => {
  const all = limitsProblems(page('{/*\n## Limits\n\n- A limit.\n*/}'));
  assert.match(all[0], /has no `## Limits` section/);
  assert.match(limitsProblems(page('{/* ## Limits */}\n\nText.'))[0], /has no `## Limits` section/);
  assert.match(limitsProblems(page('{\n  /*\n## Limits\n\n- A limit.\n  */\n}'))[0], /has no `## Limits` section/);
  for (const bullet of ['{/* - A limit. */}', '{/*\n- A limit.\n*/}', '- {/* A limit. */}']) {
    assert.match(limitsProblems(page(`## Limits\n\n${bullet}`))[0], /has no list/, bullet);
  }
});

test('an MDX comment does not hide or break what is around it', () => {
  const old = '{/* before\n## Limitations\n```\nafter */}';
  assert.deepEqual(limitsProblems(page(`${old}\n\n${LIMITS}`)), []);
  assert.deepEqual(limitsProblems(page(`${old}\r\n\r\n${LIMITS.replaceAll('\n', '\r\n')}`)), []);
  const related = '## Related\n\n- [One](/one)\n{/* - Two. */}\n- [Two](/two)';
  assert.deepEqual(limitsProblems(page(`${LIMITS} {/* checked */}\n\n{/* one\ntwo */}\n\n${related}`)), []);
});

test('a comment marker shown as code opens no comment', () => {
  const fenced = `\`\`\`mdx\n{/*\n\`\`\`\n\n${LIMITS}\n\n\`\`\`mdx\n*/}\n\`\`\``;
  assert.deepEqual(limitsProblems(page(fenced)), []);
  assert.deepEqual(limitsProblems(page(`Start with \`{/*\`.\n\n${LIMITS}\n- A comment ends with \`*/}\`.`)), []);
  assert.deepEqual(limitsProblems(page(`Write \\{/* as text.\n\n${LIMITS}\n- A comment ends with */}.`)), []);
});

test('a level-one or indented section after Limits is reported', () => {
  for (const heading of ['# Installation', '  ## Installation']) {
    assert.match(limitsProblems(page(`${LIMITS}\n\n${heading}\n\nRun setup.`))[0], /"Installation" comes after/);
  }
  assert.match(limitsProblems(page('## Limits\n\n# Related\n\n- [One](/one)'))[0], /has no list/);
});

test('feature groups under Limits are part of the section', () => {
  assert.deepEqual(limitsProblems(page('## Limits\n\n### Search\n\n- One.\n\n### Chat\n\n- Two.')), []);
});

test('a link in a closing section may be wrapped or hold nested items', () => {
  for (const list of [
    '- [Guide](/guide) describes the supported\n  configuration.\n- [Other](/other)',
    '- [Guide](/guide) describes the supported\nconfiguration.',
    '- The supported configuration is in the\n  [Guide](/guide).',
    '- [The guide to\n  agents](/guide)',
    '- [Guide](/guide)\n\n  It lists every setting.\n\n- [Other](/other)',
    '- [Guide](/guide)\n  - [Setup](/guide#setup) and\n    the rest.',
    '- [Guide](/guide)\n\n  ```text\n  Run it.\n  ```',
    '- Guides\n  - [One](/one)\n  - [Two](/two)',
  ]) {
    assert.deepEqual(limitsProblems(page(`${LIMITS}\n\n## Related\n\n${list}`)), [], list);
  }
});

test('text outside the items of a closing section is reported', () => {
  for (const body of [
    'Read these:\n\n- [Guide](/guide)',
    '- [Guide](/guide)\n\nRun the installer.',
    '- [Guide](/guide)\n\nSee [Other](/other).',
    '- [Guide](/guide)\n- The installer\n  wrapped.',
    '- The installer.\n- [Guide](/guide)',
    '- [Guide](/guide)\n### Setup',
    '- [Guide](/guide)\n```text\nRun it.\n```',
    '- [Guide](/guide)\n1. Run the installer.',
    '- [Guide](/guide)\n+ Run the installer.',
    '- ![Guide](/guide.png)',
    '- [Guide](/guide)\n<Cards></Cards>',
  ]) {
    const problems = limitsProblems(page(`${LIMITS}\n\n## Related\n\n${body}`));
    assert.match(problems[0] ?? '', /"Related" after Limits is not a list of links/, body);
  }
});
