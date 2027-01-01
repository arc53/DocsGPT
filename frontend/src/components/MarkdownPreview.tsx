import {
  createContext,
  useContext,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from 'react';
import ReactMarkdown, { type Components } from 'react-markdown';
import remarkGfm from 'remark-gfm';

import { markdownCode, markdownHeadings, markdownTables } from '@/lib/markdown';

import { checkedLink } from '../filePreview/fileMessages';
import OpenLinkDialog from '../filePreview/OpenLinkDialog';
import { useDarkTheme } from '../hooks';
import { Button } from './ui/button';

const InLink = createContext(false);

/** Only look for the fragment inside this file. Markdown headings have no DOM IDs. */
function jumpToHeading(box: HTMLElement | null, fragment: string) {
  if (!box) return;
  let name: string;
  try {
    name = decodeURIComponent(fragment.slice(1)).toLowerCase();
  } catch {
    return;
  }
  if (!name || name === 'top') {
    box.scrollTop = 0;
    return;
  }
  // Reserve generated names too. A later heading can itself be named "Notes-1".
  const nextSuffix = new Map<string, number>();
  for (const heading of box.querySelectorAll('h1,h2,h3,h4,h5,h6')) {
    const slug = (heading.textContent ?? '')
      .trim()
      .toLowerCase()
      .replace(/[^\p{L}\p{N}\p{M} _-]/gu, '')
      .replaceAll(' ', '-');
    let id = slug;
    let suffix = nextSuffix.get(slug) ?? 1;
    while (nextSuffix.has(id)) id = `${slug}-${suffix++}`;
    nextSuffix.set(slug, suffix);
    if (id !== slug) nextSuffix.set(id, 1);
    if (name === id) {
      heading.scrollIntoView({ block: 'start' });
      return;
    }
  }
}

/** Linked images use their enclosing link. Standalone images offer the source to the reader. */
function PreviewLink({
  href,
  children,
}: {
  href?: string;
  children: ReactNode;
}) {
  const [open, setOpen] = useState(false);
  const inside = useContext(InLink);
  const address = checkedLink(href);
  if (inside || !address) return <>{children}</>;
  return (
    <>
      <Button variant="link" size="text" onClick={() => setOpen(true)}>
        <InLink.Provider value>{children}</InLink.Provider>
      </Button>
      {open && (
        <OpenLinkDialog address={address} open onClose={() => setOpen(false)} />
      )}
    </>
  );
}

/**
 * Minimal GFM markdown renderer for artifact text previews. ReactMarkdown
 * parses to React elements (no `dangerouslySetInnerHTML`), so untrusted
 * markdown bytes never become raw DOM in the app origin.
 */
export default function MarkdownPreview({ content }: { content: string }) {
  const [isDarkTheme] = useDarkTheme();
  const box = useRef<HTMLDivElement>(null);
  // Replacing a renderer unmounts its links, including any open confirmation dialog.
  const components = useMemo<Components>(
    () => ({
      ...markdownHeadings,
      ...markdownTables,
      ...markdownCode({ surface: 'muted', isDarkTheme }),
      a({ children, href }) {
        if (href?.startsWith('#')) {
          return (
            <Button
              variant="link"
              size="text"
              onClick={() => jumpToHeading(box.current, href)}
            >
              <InLink.Provider value>{children}</InLink.Provider>
            </Button>
          );
        }
        return (
          <PreviewLink key={href} href={href}>
            {children}
          </PreviewLink>
        );
      },
      img({ src, alt }) {
        const url = typeof src === 'string' ? src : undefined;
        return (
          <PreviewLink key={url} href={url}>
            {alt || url}
          </PreviewLink>
        );
      },
      p({ children }) {
        return <p className="whitespace-pre-wrap">{children}</p>;
      },
      ul({ children }) {
        return (
          <ul className="list-inside list-disc pl-4 whitespace-normal">
            {children}
          </ul>
        );
      },
      ol({ children }) {
        return (
          <ol className="list-inside list-decimal pl-4 whitespace-normal">
            {children}
          </ol>
        );
      },
      blockquote({ children }) {
        return (
          <blockquote className="border-border border-l-4 pl-4 italic">
            {children}
          </blockquote>
        );
      },
    }),
    [isDarkTheme],
  );
  return (
    <div ref={box} className="h-full overflow-auto p-4">
      <div className="text-foreground flex flex-col gap-3 text-sm leading-normal wrap-break-word whitespace-pre-wrap">
        <ReactMarkdown remarkPlugins={[remarkGfm]} components={components}>
          {content}
        </ReactMarkdown>
      </div>
    </div>
  );
}
