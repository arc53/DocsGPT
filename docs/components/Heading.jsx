'use client';

import { useCopyButton } from 'fumadocs-ui/utils/use-copy-button';
import { CopyCheckIcon, LinkIcon } from 'lucide-react';

// The classes Fumadocs' button ends up with. Its buttonVariants() alone also
// returns p-2, which Fumadocs merges away and which makes the button 8px taller.
const BUTTON =
  'inline-flex items-center justify-center rounded-md text-sm font-medium duration-100 disabled:pointer-events-none disabled:opacity-50 focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-fd-ring hover:bg-fd-accent hover:text-fd-accent-foreground p-1 [&_svg]:size-4 not-prose shrink-0 text-fd-muted-foreground opacity-0 transition-opacity group-hover/heading:opacity-100 focus-visible:opacity-100';

/**
 * A heading with its anchor link and a button that copies the link.
 *
 * Fumadocs' own Heading (fumadocs-ui/components/heading) with one difference:
 * the button's label is its aria-label, not hidden text inside the heading,
 * which a crawler reads as "Docker Deployment Copy Anchor Link".
 *
 * @param {object} props The heading element's own props, and:
 * @param {'h1' | 'h2' | 'h3' | 'h4' | 'h5' | 'h6'} props.as The heading level.
 * @param {string | undefined} props.id The anchor. A heading without one gets no link and no button.
 * @returns {import('react').JSX.Element} The heading.
 */
export function Heading({ as: As, id, className, children, ...props }) {
  const [copied, copyLink] = useCopyButton(() => {
    const url = new URL(window.location.href);
    url.hash = id;
    return navigator.clipboard.writeText(url.href);
  });

  if (!id) {
    return (
      <As className={className} {...props}>
        {children}
      </As>
    );
  }
  return (
    <As
      id={id}
      className={['group/heading flex scroll-m-28 flex-row items-center gap-1', className].filter(Boolean).join(' ')}
      {...props}
    >
      <a data-card="" href={`#${id}`}>
        {children}
      </a>
      <button
        type="button"
        aria-live="polite"
        aria-label={copied ? 'Copied Anchor Link' : 'Copy Anchor Link'}
        className={BUTTON}
        onClick={copyLink}
      >
        {copied ? <CopyCheckIcon /> : <LinkIcon />}
      </button>
    </As>
  );
}
