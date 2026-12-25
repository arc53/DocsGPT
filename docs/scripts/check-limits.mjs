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

// The parts of a page in which a comment marker, a heading or a bullet is not one. The first to start wins:
// a fence shown in a comment opens no code block, and a comment shown in a code block hides nothing.
const OPAQUE = new RegExp(
  [
    // A fenced code block, up to a bare fence of its own kind; it may open on a list item's own line.
    // Backticks later on the line make it inline code.
    /^[ \t]*(?:(?:[-*+]|\d+[.)])[ \t]+)?(?<ticks>`{3,})[^`\n]*$(?:\n(?![ \t]*\k<ticks>`*[ \t]*$).*)*(?:\n.*)?/,
    /^[ \t]*(?:(?:[-*+]|\d+[.)])[ \t]+)?(?<tildes>~{3,}).*$(?:\n(?![ \t]*\k<tildes>~*[ \t]*$).*)*(?:\n.*)?/,
    // Inline code, and a character with a backslash before it.
    /(?<!`)(?<inline>`+)(?!`).*?(?<!`)\k<inline>(?!`)/,
    /\\./,
    /(?<comment>\{\s*(?:\/\*(?:(?!\*\/)[^])*\*\/\s*)+\})/,
  ]
    .map((part) => part.source)
    .join('|'),
  'gm',
);
// What each line of a code block becomes, after its indentation: text that is no heading, bullet or link.
const CODE = '```';

/**
 * Splits a page into lines, with its MDX comments emptied and its code blocks masked.
 *
 * @param {string} text The page's source.
 * @returns {string[]} The lines, as many as the page has.
 */
function pageLines(text) {
  return text
    .replace(/\r\n/g, '\n')
    .replace(OPAQUE, (match, ...args) => {
      const { ticks, tildes, comment } = args.at(-1);
      if (ticks || tildes) return match.replace(/\S.*/g, CODE);
      return comment ? match.replace(/.+/g, '') : match;
    })
    .split('\n');
}

/**
 * Lists a page's headings.
 *
 * @param {string[]} lines The page's lines, from `pageLines`.
 * @returns {{ level: number, title: string, anchor: string | undefined, line: number }[]} The headings in order.
 */
function headings(lines) {
  const found = [];
  lines.forEach((line, index) => {
    const heading = line.match(/^\s*(#{1,6})\s+(.*?)\s*$/);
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

const BULLET = /^\s*[-*]\s+(?=\S)/;
// What ends a list item without a blank line: a heading, code, a quote, a tag, a rule or another kind of list.
const NEW_BLOCK = /^\s*(?:#|```|[<>]|[-*_]{3,}\s*$|(?:\+|1[.)])\s)/;

/**
 * Says whether a section is one list in which every item has a link.
 *
 * An item runs over its wrapped lines, its indented paragraphs and the items nested in it.
 *
 * @param {string[]} lines The section's lines, from `pageLines`.
 * @returns {boolean} False for an empty section, an item with no link and any text outside the items.
 */
function isLinkList(lines) {
  const items = [];
  let indent = 0;
  let blank = true;
  for (const line of lines) {
    if (!line.trim()) {
      blank = true;
      continue;
    }
    const bullet = line.match(BULLET)?.[0];
    const nested = items.length > 0 && line.search(/\S/) >= indent;
    const wrapped = items.length > 0 && !blank && !bullet && !NEW_BLOCK.test(line);
    if (nested || wrapped) {
      items[items.length - 1] += `\n${line}`;
    } else if (bullet) {
      items.push(line);
      indent = bullet.length;
    } else {
      return false;
    }
    blank = false;
  }
  return items.length > 0 && items.every((item) => /(?<!!)\[[^\]]+\]\([^)]+\)/.test(item));
}

/**
 * Says what is wrong with a feature page's Limits section, if anything.
 *
 * @param {string} text The page's source.
 * @returns {string[]} The problems, empty when the section is in order.
 */
export function limitsProblems(text) {
  const lines = pageLines(text);
  const all = headings(lines);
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
  // A level-1 heading ends the section as well; the levels below group its limits.
  const after = all.filter((heading) => heading.level <= 2 && heading.line > section.line);
  const body = (start) => lines.slice(start + 1, after.find((heading) => heading.line > start)?.line);
  for (const heading of after) {
    if (!CLOSING.test(heading.title)) {
      problems.push(
        `"${heading.title}" comes after Limits; only a closing section of links (Related, Next steps, See also) may`,
      );
      continue;
    }
    if (!isLinkList(body(heading.line))) {
      problems.push(`"${heading.title}" after Limits is not a list of links; write one \`- [Page](/path)\` per item`);
    }
  }
  if (!body(section.line).some((line) => BULLET.test(line))) {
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
