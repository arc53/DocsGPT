#!/usr/bin/env node
// Fails when a feature page has no `## Limits` section, or has one that the
// website and other pages cannot link to as `#limits`.
//
// Every page that describes something DocsGPT does ends with that section:
// what the feature does not do, where it works, its caps and defaults. It has
// one name and one anchor on every page so a reader, and the website, can find
// it without reading the page. See docs/AGENTS.md, "The Limits section".
//
//   node scripts/check-limits.mjs

import { readdirSync, readFileSync, statSync } from 'node:fs';
import { dirname, join, relative, resolve, sep } from 'node:path';
import { fileURLToPath } from 'node:url';

const DOCS_ROOT = join(dirname(fileURLToPath(import.meta.url)), '..');
const CONTENT_DIR = join(DOCS_ROOT, 'content');
const PAGE_RE = /\.mdx?$/;

// Every page under these folders describes a feature.
export const FEATURE_FOLDERS = ['Agents', 'Sources', 'Tools', 'Using', 'Models', 'Extensions'];

// In these folders only some pages do; the others are guides and references.
export const FEATURE_PAGES = [
  'API/agent-api',
  'API/mcp-server',
  'API/openai-compatible',
  'API/personal-access-tokens',
  'API/realtime-events',
  'API/webhooks',
  'Deploying/Access-Control',
  'Deploying/Air-Gapped',
  'Deploying/Background-Jobs',
  'Deploying/OIDC-SSO',
  'Deploying/Observability',
  'Deploying/Sandbox',
  'Deploying/Usage-Quotas',
  'Deploying/Vector-Stores',
];

// Pages in a feature folder that describe no feature of DocsGPT itself, such as
// a folder index that only lists its pages.
export const EXEMPT = ['Extensions/community'];

// Names the section has had. Each gave the page a different anchor.
const OTHER_NAMES = /^(known limitations|limitations|caveats|scope and limitations)$/i;
// Sections of links that may close a page, after Limits.
const CLOSING = /^(related|next steps|see also|further reading)\b/i;

/**
 * Says whether a page must have a Limits section.
 *
 * @param {string} page The page's path from `content/`, such as `Agents/basics.mdx`.
 * @returns {boolean} True when the page describes a feature.
 */
export function needsLimits(page) {
  const name = page.split(sep).join('/').replace(PAGE_RE, '');
  if (EXEMPT.includes(name)) return false;
  if (FEATURE_PAGES.includes(name)) return true;
  return FEATURE_FOLDERS.includes(name.split('/')[0]);
}

/**
 * Marks the lines that belong to a fenced code block, its fences included.
 *
 * @param {string[]} lines The page's lines.
 * @returns {boolean[]} True for each line inside a code block.
 */
function codeLines(lines) {
  let fence;
  return lines.map((line) => {
    const [, mark, rest] = line.match(/^\s*(`{3,}|~{3,})(.*)/s) ?? [];
    if (fence) {
      // Only a bare fence closes the block; one with text after it is part of the code.
      if (mark?.[0] === fence[0] && mark.length >= fence.length && !rest.trim()) fence = undefined;
      return true;
    }
    // Backticks later on the line make it inline code, not a fence.
    if (mark && !(mark[0] === '`' && rest.includes('`'))) fence = mark;
    return Boolean(fence);
  });
}

/**
 * Lists a page's headings, leaving out the ones inside code blocks.
 *
 * @param {string[]} lines The page's lines.
 * @param {boolean[]} code Which lines are inside code blocks.
 * @returns {{ level: number, title: string, anchor: string | undefined, line: number }[]} The headings in order.
 */
function headings(lines, code) {
  const found = [];
  lines.forEach((line, index) => {
    if (code[index]) return;
    const heading = line.match(/^(#{1,6})\s+(.*?)\s*$/);
    if (!heading) return;
    const anchor = heading[2].match(/\s*\[#([^\]]+)\]$/);
    found.push({
      level: heading[1].length,
      title: anchor ? heading[2].slice(0, anchor.index) : heading[2],
      anchor: anchor?.[1],
      line: index,
    });
  });
  return found;
}

/**
 * Says what is wrong with a feature page's Limits section, if anything.
 *
 * @param {string} text The page's source.
 * @returns {string[]} The problems, empty when the section is in order.
 */
export function limitsProblems(text) {
  const lines = text.split('\n');
  const code = codeLines(lines);
  const all = headings(lines, code);
  const problems = all
    .filter((heading) => OTHER_NAMES.test(heading.title))
    .map((heading) => `calls a section "${heading.title}"; the section is \`## Limits\` on every page`);

  const named = all.filter((heading) => heading.title === 'Limits');
  if (named.length === 0) {
    return [
      ...problems,
      'has no `## Limits` section; a page that describes no feature, such as a folder index that only lists its ' +
        'pages, goes in `EXEMPT` in docs/scripts/check-limits.mjs',
    ];
  }
  if (named.length > 1) problems.push('has more than one Limits heading; a page has one, at level 2');
  for (const heading of named) {
    if (heading.level !== 2) problems.push('has its Limits heading at another level; make it level 2 (`## Limits`)');
    if (heading.anchor) problems.push('gives its Limits heading a custom anchor; other pages link to `#limits`');
  }

  const section = named.find((heading) => heading.level === 2 && !heading.anchor);
  if (!section) return problems;
  const after = all.filter((heading) => heading.level === 2 && heading.line > section.line);
  // The non-blank lines from `start` up to the next level-2 heading, with whether each is code.
  const body = (start) => {
    const end = after.find((heading) => heading.line > start)?.line ?? lines.length;
    return lines
      .slice(start + 1, end)
      .map((line, offset) => ({ line, inCode: code[start + 1 + offset] }))
      .filter(({ line }) => line.trim());
  };
  for (const heading of after) {
    if (!CLOSING.test(heading.title)) {
      problems.push(
        `"${heading.title}" comes after Limits; only a closing section of links (Related, Next steps, See also) may`,
      );
      continue;
    }
    const items = body(heading.line);
    const isLink = ({ line, inCode }) => !inCode && /^\s*[-*]\s+.*\[[^\]]+\]\([^)]+\)/.test(line);
    if (items.length === 0 || !items.every(isLink)) {
      problems.push(`"${heading.title}" after Limits is not a list of links; write one \`- [Page](/path)\` per line`);
    }
  }
  if (!body(section.line).some(({ line, inCode }) => !inCode && /^\s*[-*]\s+\S/.test(line))) {
    problems.push('has no list under `## Limits`; write one limit per bullet');
  }
  return problems;
}

/**
 * Lists every page file under a folder.
 *
 * @param {string} dir Absolute folder path.
 * @returns {string[]} Absolute page paths.
 */
function listPages(dir) {
  return readdirSync(dir).flatMap((name) => {
    const path = join(dir, name);
    if (statSync(path).isDirectory()) return listPages(path);
    return PAGE_RE.test(name) ? [path] : [];
  });
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const repoRoot = join(DOCS_ROOT, '..');
  let failures = 0;
  let checked = 0;
  for (const path of listPages(CONTENT_DIR).sort()) {
    if (!needsLimits(relative(CONTENT_DIR, path))) continue;
    checked += 1;
    const file = relative(repoRoot, path).split(sep).join('/');
    for (const problem of limitsProblems(readFileSync(path, 'utf8'))) {
      failures += 1;
      if (process.env.GITHUB_ACTIONS) console.log(`::error file=${file}::${file} ${problem}`);
      else console.log(`error: ${file} ${problem}`);
    }
  }
  if (failures) {
    console.error(`${failures} problem(s) with Limits sections. See docs/AGENTS.md, "The Limits section".`);
    process.exit(1);
  }
  console.log(`${checked} feature pages each have a Limits section.`);
}
