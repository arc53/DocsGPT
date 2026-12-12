// Provider names are brand names, so they are not translated.
const PROVIDER_LABELS: Record<string, string> = {
  google_drive: 'Google Drive',
  share_point: 'SharePoint',
  sharepoint: 'SharePoint',
  confluence: 'Confluence',
  github: 'GitHub',
  s3: 'Amazon S3',
};

/** The loaders whose documents are web pages (a Website source and its older kinds). */
export const WEB_PROVIDERS: ReadonlySet<string> = new Set([
  'url',
  'crawler',
  'sitemap',
  'website',
]);

/**
 * The display name of a connector provider: a known brand name, else the raw
 * id with underscores as spaces, title-cased ("box_sync" → "Box Sync").
 */
export function providerLabel(provider: string): string {
  const known = PROVIDER_LABELS[provider.toLowerCase()];
  if (known) return known;
  return provider
    .split('_')
    .filter(Boolean)
    .map((word) => word.charAt(0).toUpperCase() + word.slice(1))
    .join(' ');
}
