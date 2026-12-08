import React, { useMemo } from 'react';
import ReactMarkdown, {
  type Components,
  type ExtraProps,
} from 'react-markdown';
import { Link } from 'react-router-dom';
import remarkGfm from 'remark-gfm';

import { markdownCode, markdownHeadings, markdownTables } from '@/lib/markdown';

import { Button } from './ui/button';

type TableProps = React.ComponentProps<'table'> & ExtraProps;

// The shared table frame, with the paragraph's bottom margin so the next
// block does not butt against it.
const SharedTable = markdownTables.table as React.ComponentType<TableProps>;
const TableFrame = (props: TableProps) => (
  <div className="mb-3">
    <SharedTable {...props} />
  </div>
);

const components: Components = {
  ...markdownHeadings,
  ...markdownTables,
  // The shared inline chip; fenced code stays in the plain box below.
  ...markdownCode({}),
  table: TableFrame,
  p: ({ children }) => <p className="mb-3">{children}</p>,
  ul: ({ children }) => (
    <ul className="mb-3 list-outside list-disc pl-5">{children}</ul>
  ),
  ol: ({ children }) => (
    <ol className="mb-3 list-outside list-decimal pl-5">{children}</ol>
  ),
  a: ({ children, href }) => (
    <Button variant="link" size="text" asChild>
      <a href={href} target="_blank" rel="noreferrer">
        {children}
      </a>
    </Button>
  ),
  // Fenced and indented code keep their lines and scroll sideways in a
  // bordered box; the inline chip's fill, padding and line folding are reset
  // inside it.
  pre: ({ children }) => (
    <pre className="border-border mb-3 overflow-x-auto rounded-md border p-3 font-mono text-xs leading-5 [&>code]:rounded-none [&>code]:bg-transparent [&>code]:p-0 [&>code]:whitespace-pre">
      {children}
    </pre>
  ),
  mark: ({ children }) => (
    <mark className="bg-secondary text-foreground rounded-xs px-0.5">
      {children}
    </mark>
  ),
};

/**
 * Where a link inside the source goes, when it is not a web address: a page
 * of the same wiki opened in place (`onOpen`), a place in the app (`to`), or
 * `'text'` for one that leads nowhere (a page that does not exist).
 */
export type SourceLink = { onOpen: () => void } | { to: string } | 'text';

type MdNode = {
  type: string;
  value?: string;
  children?: MdNode[];
  data?: { hName?: string };
};

/** Inline nodes: a term is found across them, as across a line break. */
const PHRASING = new Set([
  'text',
  'emphasis',
  'strong',
  'delete',
  'link',
  'linkReference',
  'inlineCode',
]);
/** Inline markdown markers, skipped on both sides of a match. */
const MARKER = /[*_~`]/;
const SPACE = /\s/;

/**
 * A term as it is matched: a link's text kept, markdown markers dropped,
 * whitespace runs folded to one space, lowercased.
 */
function matchText(term: string): string {
  return foldSigma(
    term
      .replace(/!?\[([^\]]*)\]\([^)]*\)/g, '$1')
      .split('')
      .filter((char) => !MARKER.test(char))
      .join('')
      .replace(/\s+/g, ' ')
      .trim()
      .toLowerCase(),
  );
}

/**
 * Greek's final sigma as the plain one. A whole term lowercases a word's last
 * Σ to ς, while the text is lowercased a letter at a time (Σ to σ), so both
 * sides fold it the same way for an upper-case word to match.
 */
function foldSigma(text: string): string {
  return text.replace(/ς/g, 'σ');
}

/**
 * A remark plugin that marks, in text (never in code), every
 * case-insensitive match of the first of `terms` that has one. A match is
 * found across whitespace differences, inline formatting, links and block
 * breaks, so a quote collapsed to one line still marks the passage it came
 * from; each text piece it covers gets its own `<mark>`.
 */
function remarkHighlight(terms: string[]) {
  const mark = (tree: MdNode) => {
    // The rendered text, folded as `matchText` folds a term, each unit
    // pointing back at the text (or code) node and offset it came from.
    const leaves: MdNode[] = [];
    const units: string[] = [];
    const origin: ([number, number] | null)[] = [];
    const space = (from: [number, number] | null) => {
      if (units.length && units[units.length - 1] !== ' ') {
        units.push(' ');
        origin.push(from);
      }
    };
    const collect = (node: MdNode) => {
      for (const child of node.children ?? []) {
        if (child.type === 'text' || child.type === 'inlineCode') {
          const leaf = leaves.push(child) - 1;
          const value = child.value ?? '';
          for (let i = 0; i < value.length; i += 1) {
            const char = value[i];
            if (SPACE.test(char)) space([leaf, i]);
            else if (!MARKER.test(char)) {
              for (const unit of foldSigma(char.toLowerCase()).split('')) {
                units.push(unit);
                origin.push([leaf, i]);
              }
            }
          }
        } else if (PHRASING.has(child.type)) {
          collect(child);
        } else {
          space(null);
          collect(child);
          space(null);
        }
      }
    };
    collect(tree);
    const text = units.join('');

    for (const term of terms) {
      const needle = matchText(term);
      if (!needle) continue;
      // Text node -> the [from, to) ranges to mark in it, in order.
      const ranges = new Map<MdNode, [number, number][]>();
      let at = text.indexOf(needle);
      while (at !== -1) {
        let current: { leaf: number; range: [number, number] } | null = null;
        for (let k = at; k < at + needle.length; k += 1) {
          const from = origin[k];
          if (!from || leaves[from[0]].type !== 'text') continue;
          const [leaf, offset] = from;
          if (current && current.leaf === leaf) {
            current.range[1] = offset + 1;
            continue;
          }
          current = { leaf, range: [offset, offset + 1] };
          const node = leaves[leaf];
          ranges.set(node, [...(ranges.get(node) ?? []), current.range]);
        }
        at = text.indexOf(needle, at + needle.length);
      }
      if (ranges.size === 0) continue;
      const split = (node: MdNode): MdNode[] => {
        const value = node.value ?? '';
        const out: MdNode[] = [];
        let from = 0;
        for (const [start, end] of ranges.get(node) ?? []) {
          if (start > from)
            out.push({ type: 'text', value: value.slice(from, start) });
          out.push({
            type: 'highlight',
            data: { hName: 'mark' },
            children: [{ type: 'text', value: value.slice(start, end) }],
          });
          from = end;
        }
        if (from < value.length)
          out.push({ type: 'text', value: value.slice(from) });
        return out;
      };
      const walk = (node: MdNode) => {
        if (!node.children) return;
        node.children = node.children.flatMap((child) => {
          if (ranges.has(child)) return split(child);
          walk(child);
          return [child];
        });
      };
      walk(tree);
      return;
    }
  };
  return () => mark;
}

/**
 * Markdown as a source view renders it: a wiki page, an open chunk, the edit
 * drawer's preview. The chat answer's headings and tables, lists outside the
 * text, links as `link inline`. `highlight` marks an entity's name or a
 * citation's quote (the graph's chunk drawer); given several terms, the first
 * found is marked, so a quote the text no longer holds falls back to the name.
 * `resolveLink` sends a link between wiki pages somewhere that
 * exists, where a new tab would open a route the app does not have.
 */
export default function SourceMarkdown({
  content,
  highlight,
  resolveLink,
}: {
  content: string;
  highlight?: string | readonly string[];
  /**
   * Where each link goes; null keeps it a new-tab link as written. Unset,
   * every link is one.
   */
  resolveLink?: (href: string) => SourceLink | null;
}) {
  const terms = (
    typeof highlight === 'string' ? [highlight] : (highlight ?? [])
  )
    .map((term) => term.trim())
    .filter(Boolean);
  const linked = useMemo<Components>(() => {
    if (!resolveLink) return components;
    const WebLink = components.a as React.ComponentType<
      React.ComponentProps<'a'> & ExtraProps
    >;
    return {
      ...components,
      a: (props) => {
        const target = props.href ? resolveLink(props.href) : null;
        if (target === null) return <WebLink {...props} />;
        if (target === 'text') return <>{props.children}</>;
        if ('to' in target) {
          return (
            <Button variant="link" size="text" asChild>
              <Link to={target.to}>{props.children}</Link>
            </Button>
          );
        }
        return (
          <Button
            variant="link"
            size="text"
            type="button"
            onClick={target.onOpen}
          >
            {props.children}
          </Button>
        );
      },
    };
  }, [resolveLink]);
  return (
    <div className="text-foreground text-sm leading-relaxed wrap-break-word">
      <ReactMarkdown
        remarkPlugins={
          terms.length ? [remarkGfm, remarkHighlight(terms)] : [remarkGfm]
        }
        components={linked}
      >
        {content}
      </ReactMarkdown>
    </div>
  );
}
