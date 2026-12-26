// A docs page's head metadata: the canonical URL, the share card, the
// last-updated date and the JSON-LD.
// app/[[...slug]]/page.jsx and app/sitemap.js both build on these helpers,
// so the date a reader sees, the sitemap's lastmod and the structured data's
// dateModified always agree.

export const SITE_URL = 'https://docs.docsgpt.cloud';
export const SITE_NAME = 'DocsGPT Docs';
export const HOME_TITLE = 'DocsGPT Documentation';

const OG_IMAGE = {
  url: '/og/default.png',
  width: 1200,
  height: 630,
  alt: 'DocsGPT documentation: quickstart, sources, agents, deploying and the API.',
};

// The same organization and product www.docsgpt.cloud describes in its JSON-LD.
// The ids are permanent and must match src/data/schema.ts in the website's
// repository, or a crawler reads two companies and two products.
const PUBLISHER = {
  '@type': 'Organization',
  '@id': 'https://www.docsgpt.cloud/#organization',
  name: 'Arc53',
  url: 'https://www.arc53.com/',
  logo: 'https://www.docsgpt.cloud/web-app-manifest-512x512.png',
};

const PRODUCT = {
  '@type': 'SoftwareApplication',
  '@id': 'https://www.docsgpt.cloud/#software',
  name: 'DocsGPT',
  url: 'https://www.docsgpt.cloud/',
};

const WEBSITE_ID = `${SITE_URL}/#website`;

const DATE_RE = /^\d{4}-\d{2}-\d{2}$/;

/**
 * The route a page is served at.
 *
 * @param {string[] | undefined} slug The catch-all segments.
 * @returns {string} The route, "/" for the home page.
 */
export function routeOf(slug) {
  return slug?.length ? `/${slug.join('/')}` : '/';
}

/**
 * A page's frontmatter `lastUpdated` date.
 *
 * @param {Record<string, unknown> | undefined} frontMatter The page's frontmatter.
 * @returns {string | undefined} The date as YYYY-MM-DD, or undefined when absent or malformed.
 */
export function lastUpdatedOf(frontMatter) {
  const value = frontMatter?.lastUpdated;
  return typeof value === 'string' && DATE_RE.test(value) ? value : undefined;
}

/**
 * A date as the page's "Last updated" line shows it, the same for every reader.
 *
 * @param {string} date YYYY-MM-DD.
 * @returns {string} The date in words, for example "October 1, 2026".
 */
export function displayDate(date) {
  return new Date(date).toLocaleDateString('en-US', { dateStyle: 'long', timeZone: 'UTC' });
}

/**
 * The Next.js metadata for a page: title, description, canonical URL and share card.
 *
 * @param {string} route The page's route.
 * @param {Record<string, any>} metadata The page's frontmatter: title, description, lastUpdated.
 * @returns {import('next').Metadata} The page's metadata.
 */
export function pageMetadata(route, metadata) {
  const isHome = route === '/';
  const title = isHome ? HOME_TITLE : metadata.title;
  const { description } = metadata;
  const modified = lastUpdatedOf(metadata);
  return {
    title: isHome ? { absolute: HOME_TITLE } : title,
    description,
    alternates: { canonical: route },
    openGraph: {
      type: isHome ? 'website' : 'article',
      siteName: SITE_NAME,
      locale: 'en_US',
      url: route,
      title,
      description,
      images: [OG_IMAGE],
      ...(modified && !isHome ? { modifiedTime: modified } : {}),
    },
    twitter: {
      card: 'summary_large_image',
      site: '@docsgptai',
      title,
      description,
      images: [OG_IMAGE],
    },
  };
}

/**
 * Drops the emoji the sidebar titles open with.
 *
 * @param {unknown} title A sidebar title.
 * @returns {string | undefined} The plain text, or undefined when the title is not a string.
 */
function plainTitle(title) {
  if (typeof title !== 'string') return undefined;
  return title.replace(/[\p{Extended_Pictographic}\u{FE0F}\u{200D}]/gu, '').trim() || undefined;
}

/**
 * The page's JSON-LD: the docs WebSite on the home page; a TechArticle and its
 * BreadcrumbList everywhere else.
 *
 * @param {object} args
 * @param {string} args.route The page's route.
 * @param {Record<string, any>} args.metadata The page's frontmatter: title, description, lastUpdated.
 * @param {Array<{name: unknown, url?: string}>} args.parents The sidebar folders above the page, from the top
 *   level down (fumadocs-core's getBreadcrumbItems). Folders without a page of their own are skipped.
 * @returns {object[]} The JSON-LD objects to embed.
 */
export function structuredData({ route, metadata, parents }) {
  const url = `${SITE_URL}${route === '/' ? '/' : route}`;
  const website = {
    '@type': 'WebSite',
    '@id': WEBSITE_ID,
    name: SITE_NAME,
    url: `${SITE_URL}/`,
    inLanguage: 'en',
    publisher: PUBLISHER,
  };
  if (route === '/') {
    return [{ '@context': 'https://schema.org', ...website, description: metadata.description }];
  }

  const modified = lastUpdatedOf(metadata);
  const article = {
    '@context': 'https://schema.org',
    '@type': 'TechArticle',
    '@id': `${url}#article`,
    headline: metadata.title,
    description: metadata.description,
    url,
    mainEntityOfPage: url,
    inLanguage: 'en',
    image: `${SITE_URL}${OG_IMAGE.url}`,
    isPartOf: { '@type': 'WebSite', '@id': WEBSITE_ID, name: SITE_NAME, url: `${SITE_URL}/` },
    publisher: PUBLISHER,
    about: PRODUCT,
    ...(modified ? { dateModified: modified } : {}),
  };

  const crumbs = [{ name: SITE_NAME, item: `${SITE_URL}/` }];
  for (const step of parents) {
    if (!step.url || step.url === '/' || step.url === route) continue;
    const name = plainTitle(step.name);
    if (name) crumbs.push({ name, item: `${SITE_URL}${step.url}` });
  }
  crumbs.push({ name: metadata.title, item: url });
  const breadcrumbs = {
    '@context': 'https://schema.org',
    '@type': 'BreadcrumbList',
    itemListElement: crumbs.map((crumb, index) => ({
      '@type': 'ListItem',
      position: index + 1,
      name: crumb.name,
      item: crumb.item,
    })),
  };
  return [article, breadcrumbs];
}

/**
 * JSON for a <script type="application/ld+json"> body, with "<" escaped so
 * page text can never close the script element.
 *
 * @param {object} data The JSON-LD.
 * @returns {string} The serialized JSON.
 */
export function jsonLd(data) {
  return JSON.stringify(data).replace(/</g, '\\u003c');
}
