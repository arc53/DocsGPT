// Run with `npm test` in docs/ (node --test).
import assert from 'node:assert/strict';
import { once } from 'node:events';
import { createServer } from 'node:http';
import { test } from 'node:test';
import { setTimeout } from 'node:timers/promises';

import { fetchText, liveRoutes, readWebsite, sitemapLocations, sitemapRoutes, websiteProblems } from './check-website.mjs';

const page = (fields) => `---\ntitle: Guide\n${fields}lastUpdated: 2026-03-01\n---\n\n# Guide\n\nwebsite: /not/frontmatter\n`;
const CATALOGUE = { '/product/agents': 'Private AI agents', '/deploy': 'Deployment options' };
const PAGES = [
  { page: 'Agents/basics.mdx', website: '/product/agents' },
  { page: 'Deploying/index.mdx', website: '/deploy' },
];

test('reads the website route from the frontmatter only', () => {
  assert.equal(readWebsite(page('website: /product/agents\n')), '/product/agents');
  assert.equal(readWebsite(page("website: '/deploy'\n")), '/deploy');
  assert.equal(readWebsite(page('')), undefined);
  assert.equal(readWebsite('# No frontmatter\n\nwebsite: /product/agents\n'), undefined);
});

test('reads a quoted key and a space before the colon, as YAML does', () => {
  assert.equal(readWebsite(page('"website": /deploy\n')), '/deploy');
  assert.equal(readWebsite(page("'website' : '/deploy' # note\n")), '/deploy');
  assert.equal(readWebsite(page('website : /deploy\n')), '/deploy');
  assert.equal(readWebsite(page('websites: /deploy\n')), undefined);
});

test('leaves a YAML comment after the route out', () => {
  assert.equal(readWebsite(page('website: /deploy # note\n')), '/deploy');
  assert.equal(readWebsite(page('website: "/deploy" # note\n')), '/deploy');
  assert.equal(readWebsite(page('website: /deploy#note\n')), '/deploy#note');
  assert.equal(readWebsite(page('website: # /deploy\n')), '');
});

test('reads the routes of a sitemap, the home page as "/"', () => {
  const xml =
    '<urlset><url><loc>https://www.docsgpt.cloud/</loc></url>' +
    '<url><loc>https://www.docsgpt.cloud/product/agents</loc><lastmod>2026-12-01</lastmod></url>' +
    '<url><loc>https://www.docsgpt.cloud/deploy/</loc></url></urlset>';
  assert.deepEqual([...sitemapRoutes(xml)].sort(), ['/', '/deploy', '/product/agents']);
});

test('leaves out the pages a sitemap lists on another origin', () => {
  const xml =
    '<urlset><url><loc>https://www.docsgpt.cloud/deploy</loc></url>' +
    '<url><loc>https://staging.docsgpt.cloud/product/agents</loc></url>' +
    '<url><loc>http://www.docsgpt.cloud/product/search</loc></url></urlset>';
  assert.deepEqual([...sitemapRoutes(xml)], ['/deploy']);
});

test('a sitemap request follows no redirect', async (t) => {
  const asked = [];
  const server = createServer((request, response) => {
    asked.push(request.url);
    if (request.url === '/sitemap.xml') response.writeHead(302, { Location: '/elsewhere' });
    response.end('<urlset></urlset>');
  });
  t.after(() => server.close());
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  const origin = `http://127.0.0.1:${server.address().port}`;
  await assert.rejects(fetchText(`${origin}/sitemap.xml`), /answered 302/);
  assert.deepEqual(asked, ['/sitemap.xml']);
  assert.equal(await fetchText(`${origin}/sitemap-0.xml`), '<urlset></urlset>');
});

test('a website field that is not a route on one line fails, naming the page', () => {
  for (const field of ['website:\n  /deploy\n', 'website: !!str /deploy\n', 'website: # /deploy\n', '"website":\n']) {
    const website = readWebsite(page(field));
    assert.equal(website, '', field);
    const problems = websiteProblems({ pages: [...PAGES, { page: 'Tools/basics.mdx', website }], catalogue: CATALOGUE });
    assert.equal(problems.length, 1, field);
    assert.match(problems[0], /Tools\/basics\.mdx.*on one line/);
  }
});

test('a sitemap that cannot be read whole gives no routes at all', async (t) => {
  const own = 'https://www.docsgpt.cloud';
  const urlset = `<urlset><url><loc>${own}/deploy</loc></url></urlset>`;
  const index = (...urls) =>
    `<sitemapindex>${urls.map((url) => `<sitemap><loc>${url}</loc></sitemap>`).join('')}</sitemapindex>`;
  let files;
  t.mock.method(globalThis, 'fetch', async (url) => new Response(files[new URL(url).pathname]));

  files = { '/sitemap.xml': index(`${own}/a.xml`, `${own}/b`), '/a.xml': urlset, '/b': '<urlset></urlset>' };
  assert.deepEqual(await liveRoutes(), new Set(['/deploy']));
  files = { '/sitemap.xml': urlset };
  assert.deepEqual(await liveRoutes(), new Set(['/deploy']));

  for (const broken of ['<!doctype html><title>Down</title>', '', '<urlset><url><loc>https://www.do', index(`${own}/c.xml`)]) {
    files = { '/sitemap.xml': index(`${own}/a.xml`, `${own}/b`), '/a.xml': urlset, '/b': broken };
    await assert.rejects(liveRoutes(), /\/b is not a sitemap/, broken);
  }
  const cutEntry = `<urlset><url><loc>${own}/deploy</loc></url><url><loc>${own}/product/agents</url></urlset>`;
  files = { '/sitemap.xml': cutEntry };
  await assert.rejects(liveRoutes(), /sitemap\.xml has entries without a readable URL/);
  const twoInOne = `<urlset><url><loc>${own}/a</loc><loc>${own}/b</loc></url><url></url></urlset>`;
  files = { '/sitemap.xml': twoInOne };
  await assert.rejects(liveRoutes(), /sitemap\.xml has entries without a readable URL/);
  const cdata = index(`${own}/a.xml`, `<![CDATA[${own}/b]]>`);
  files = { '/sitemap.xml': cdata, '/a.xml': urlset, '/b': urlset };
  await assert.rejects(liveRoutes(), /sitemap\.xml has entries without a readable URL/);
  files = { '/sitemap.xml': '<!doctype html>' };
  await assert.rejects(liveRoutes(), /sitemap\.xml is not a sitemap/);
  files = { '/sitemap.xml': index(`${own}/a.xml`, 'https://cdn.example.com/b.xml'), '/a.xml': urlset };
  await assert.rejects(liveRoutes(), /another origin/);
});

test('the time limit covers all the sitemaps together, not each one', async (t) => {
  const names = ['a', 'b', 'c', 'd', 'e', 'f', 'g', 'h'].map((name) => `https://www.docsgpt.cloud/${name}.xml`);
  const index = `<sitemapindex>${names.map((url) => `<sitemap><loc>${url}</loc></sitemap>`).join('')}</sitemapindex>`;
  // Each answer is slow but well inside the limit; the eight in a row are not.
  t.mock.method(globalThis, 'fetch', async (url, { signal }) => {
    await setTimeout(50, undefined, { signal });
    return new Response(names.includes(url) ? '<urlset></urlset>' : index);
  });
  await assert.rejects(liveRoutes(200), { name: /AbortError|TimeoutError/ });
});

test('lists the sitemaps a sitemap index names', () => {
  const xml = '<sitemapindex><sitemap><loc>https://www.docsgpt.cloud/sitemap-0.xml</loc></sitemap></sitemapindex>';
  assert.deepEqual(sitemapLocations(xml), ['https://www.docsgpt.cloud/sitemap-0.xml']);
});

test('pages that link to listed routes pass', () => {
  assert.deepEqual(websiteProblems({ pages: PAGES, catalogue: CATALOGUE }), []);
  const live = new Set(['/', '/product/agents', '/deploy']);
  assert.deepEqual(websiteProblems({ pages: PAGES, catalogue: CATALOGUE, live }), []);
});

test('a page without the field is left alone', () => {
  const pages = [...PAGES, { page: 'changelog.mdx', website: undefined }];
  assert.deepEqual(websiteProblems({ pages, catalogue: CATALOGUE }), []);
});

test('a route the list does not hold fails, naming the page', () => {
  const pages = [...PAGES, { page: 'Tools/basics.mdx', website: '/product/tools' }];
  const problems = websiteProblems({ pages, catalogue: CATALOGUE });
  assert.equal(problems.length, 1);
  assert.match(problems[0], /Tools\/basics\.mdx/);
  assert.match(problems[0], /\/product\/tools/);
});

test('a listed route must be a path with link text', () => {
  const catalogue = { ...CATALOGUE, 'https://www.docsgpt.cloud/pricing': 'Pricing', '/security/': 'Security', '/pricing': ' ' };
  const problems = websiteProblems({ pages: PAGES, catalogue });
  assert.equal(problems.filter((problem) => /https:\/\/www\.docsgpt\.cloud\/pricing/.test(problem)).length, 1);
  assert.equal(problems.filter((problem) => /"\/security\/"/.test(problem)).length, 1);
  assert.equal(problems.filter((problem) => /"\/pricing" has no link text/.test(problem)).length, 1);
});

test('a listed route no page links to fails, so the list stays in use', () => {
  const problems = websiteProblems({ pages: PAGES.slice(0, 1), catalogue: CATALOGUE });
  assert.equal(problems.length, 1);
  assert.match(problems[0], /"\/deploy"/);
});

test('a listed route the website no longer serves fails', () => {
  const problems = websiteProblems({ pages: PAGES, catalogue: CATALOGUE, live: new Set(['/', '/deploy']) });
  assert.equal(problems.length, 1);
  assert.match(problems[0], /"\/product\/agents"/);
  assert.match(problems[0], /sitemap/);
});
