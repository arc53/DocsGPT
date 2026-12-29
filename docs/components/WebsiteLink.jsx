import { ArrowUpRight } from 'lucide-react';

import websitePages from '../lib/website-pages.json';

const WEBSITE = 'https://www.docsgpt.cloud';

/**
 * The link from a docs page to the www.docsgpt.cloud page that presents the same feature.
 *
 * The page names the route in its frontmatter (`website: /product/agents`);
 * lib/website-pages.json holds the routes a page may name and each link's
 * text. See docs/AGENTS.md, "Linking to the website".
 *
 * @param {object} props
 * @param {string | undefined} props.route The page's `website` frontmatter field.
 * @returns {import('react').JSX.Element | null} The link, or nothing for a page without the field.
 */
export function WebsiteLink({ route }) {
  if (!route) return null;
  const text = websitePages[route];
  // Fails the build: a link to a page the list does not hold is never checked against the website.
  if (!text) throw new Error(`website: "${route}" is not listed in lib/website-pages.json`);
  return (
    <p className="mt-8 text-sm text-fd-muted-foreground">
      On the DocsGPT website:{' '}
      <a
        href={`${WEBSITE}${route}`}
        target="_blank"
        rel="noopener"
        className="font-medium text-fd-foreground underline decoration-fd-border underline-offset-4 hover:decoration-fd-foreground"
      >
        {text}
        <ArrowUpRight aria-hidden="true" className="ml-0.5 inline size-3.5 align-text-top" />
      </a>
    </p>
  );
}
