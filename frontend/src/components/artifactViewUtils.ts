/**
 * Pure helpers for the document-artifact view: preview-mode mapping, version
 * ordering, sandbox srcdoc/CSP construction, and download-trigger plumbing.
 * Kept free of React so the logic is unit-testable in isolation.
 */

import type { FileKind } from '../filePreview/fileMessages';
import { downloadBlob } from '../utils/browserUtils';

export type ArtifactKind =
  | 'document'
  | 'spreadsheet'
  | 'presentation'
  | 'code'
  | 'html'
  | 'svg'
  | 'mermaid'
  | 'image'
  | 'pdf'
  | 'data'
  | 'file';

export type ArtifactVersion = {
  version: number;
  mime_type: string | null;
  filename: string | null;
  size: number | null;
  sha256: string | null;
  preview_text: string | null;
  produced_by: unknown;
  created_at: string | null;
};

export type DocumentArtifact = {
  id: string;
  kind: string;
  title: string | null;
  current_version: number;
  versions: ArtifactVersion[];
  spec: unknown;
};

/** How the sidebar should render an artifact's current version. */
export type PreviewMode = 'frame' | 'image' | 'card' | 'text';

/**
 * How fetched artifact BYTES should be rendered inline when the version has no
 * usable `spec`. Finer-grained than {@link PreviewMode}: it distinguishes the
 * markup family (html vs svg) and the text family (markdown vs plain) so the
 * renderer can pick the sandboxed iframe, a blob-URL `<img>`, the markdown
 * renderer, or an escaped `<pre>`. `card` means "not previewable inline".
 */
export type BytesPreviewMode =
  | 'iframe-html'
  | 'iframe-svg'
  | 'image'
  | 'text-markdown'
  | 'text-plain'
  | 'card';

/** Upper bound on fetched text rendered inline; larger bytes fall back to the card. */
export const MAX_INLINE_TEXT_BYTES = 512 * 1024;

const TEXT_PLAIN_MIME = new Set([
  'text/plain',
  'text/csv',
  'application/json',
  'text/xml',
  'application/xml',
]);

/**
 * Decide how to render downloadable artifact bytes from the version's
 * `mime_type` (falling back to `kind` when the mime is missing/coarse). Anything
 * else maps to `card`: a Word, Excel, PowerPoint or PDF file, which has a viewer
 * of its own (`claimedFileKind`), and what can only be downloaded.
 * Mermaid is intentionally NOT handled here — mermaid lives in `spec`, not as
 * stored bytes, so it stays on the spec-based frame path.
 */
export function bytesPreviewModeForMime(
  mimeType?: string | null,
  kind?: string | null,
): BytesPreviewMode {
  const mime = (mimeType ?? '').toLowerCase().split(';')[0].trim();
  const k = (kind ?? '').toLowerCase();

  if (mime === 'image/svg+xml') return 'iframe-svg';
  if (mime === 'text/html') return 'iframe-html';
  if (mime === 'text/markdown' || mime === 'text/x-markdown')
    return 'text-markdown';
  if (mime.startsWith('image/')) return 'image';
  if (TEXT_PLAIN_MIME.has(mime)) return 'text-plain';
  if (mime.startsWith('text/')) return 'text-plain';

  // Mime missing or coarse (e.g. application/octet-stream): fall back to kind.
  if (!mime || mime === 'application/octet-stream') {
    if (k === 'svg') return 'iframe-svg';
    if (k === 'html') return 'iframe-html';
    if (k === 'image') return 'image';
    if (k === 'code' || k === 'data') return 'text-plain';
  }

  return 'card';
}

const FILE_KIND_BY_MIME = new Map<string, FileKind>([
  [
    'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    'docx',
  ],
  ['application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', 'xlsx'],
  [
    'application/vnd.openxmlformats-officedocument.presentationml.presentation',
    'pptx',
  ],
  ['application/pdf', 'pdf'],
]);
const FILE_KINDS = new Set<string | undefined>(FILE_KIND_BY_MIME.values());

/**
 * The kind a version claims to be when it calls itself one of the four files
 * with a viewer, else null. Only its bytes say what it really is
 * (`filePreview/fileKind.ts`).
 */
export function claimedFileKind(
  version: Pick<ArtifactVersion, 'filename' | 'mime_type'>,
): FileKind | null {
  const extension = version.filename?.split('.').pop()?.toLowerCase();
  if (FILE_KINDS.has(extension)) return extension as FileKind;
  const mime = (version.mime_type ?? '').toLowerCase().split(';')[0].trim();
  return FILE_KIND_BY_MIME.get(mime) ?? null;
}

/** Whether the document generator wrote this version: its previews are exact. */
export function isGenerated(
  version: Pick<ArtifactVersion, 'produced_by'>,
): boolean {
  const source = version.produced_by as { tool?: unknown } | null | undefined;
  return source?.tool === 'artifact_generator';
}

/**
 * Discriminates the legacy notes/todo response (`artifact_type`) from the
 * generalized document/file response (`kind`).
 */
export function isDocumentArtifact(value: unknown): value is DocumentArtifact {
  if (!value || typeof value !== 'object') return false;
  const rec = value as Record<string, unknown>;
  return (
    typeof rec.kind === 'string' &&
    typeof rec.id === 'string' &&
    Array.isArray(rec.versions)
  );
}

const FRAME_KINDS = new Set(['html', 'svg', 'mermaid']);
const CARD_KINDS = new Set([
  'document',
  'spreadsheet',
  'presentation',
  'pdf',
  'file',
]);
const TEXT_KINDS = new Set(['code', 'data']);

/**
 * Map a `kind` (with optional mime fallback) to a preview mode. SVG/PDF/image
 * are also inferred from the mime type when the coarse `kind` is `html`/`file`,
 * so a server that only emits the canonical kind set still previews correctly.
 */
export function previewModeForKind(
  kind: string | null | undefined,
  mimeType?: string | null,
): PreviewMode {
  const mime = (mimeType ?? '').toLowerCase();

  if (mime.startsWith('image/svg')) return 'frame';
  if (mime === 'application/pdf') return 'card';
  if (mime.startsWith('image/')) return 'image';

  const k = (kind ?? '').toLowerCase();
  if (FRAME_KINDS.has(k)) return 'frame';
  if (k === 'image') return 'image';
  if (CARD_KINDS.has(k)) return 'card';
  if (TEXT_KINDS.has(k)) return 'text';
  return 'text';
}

/** Versions sorted newest-first by version number (does not mutate input). */
export function sortVersionsDesc(
  versions: ArtifactVersion[],
): ArtifactVersion[] {
  return [...versions].sort((a, b) => b.version - a.version);
}

/** The version row matching `current_version`, or the highest if absent. */
export function findCurrentVersion(
  artifact: Pick<DocumentArtifact, 'current_version' | 'versions'>,
): ArtifactVersion | null {
  if (!artifact.versions.length) return null;
  const match = artifact.versions.find(
    (v) => v.version === artifact.current_version,
  );
  if (match) return match;
  return sortVersionsDesc(artifact.versions)[0] ?? null;
}

/** Human-readable byte size (e.g. 1536 -> "1.5 KB"). */
export function formatBytes(size: number | null | undefined): string {
  if (size == null || Number.isNaN(size) || size < 0) return '';
  if (size < 1024) return `${size} B`;
  const units = ['KB', 'MB', 'GB', 'TB'];
  let value = size / 1024;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  const rounded = value >= 10 ? Math.round(value) : Math.round(value * 10) / 10;
  return `${rounded} ${units[unit]}`;
}

/** Best display filename for a version, falling back to the artifact title/id. */
export function displayFilename(
  artifact: Pick<DocumentArtifact, 'id' | 'title'>,
  version: Pick<ArtifactVersion, 'filename'> | null,
): string {
  return version?.filename || artifact.title || `artifact-${artifact.id}`;
}

// `frame-ancestors` is ignored when delivered via a <meta> element (CSP spec),
// and these CSPs live in the srcdoc document's <meta> — there is no HTTP
// response to attach a real header to. It only produced a console warning while
// doing nothing; the preview iframe's framing is already constrained by its
// sandbox (no allow-same-origin), so the directive is omitted here.

/**
 * Restrictive CSP for the preview iframe. No network, no scripts from origins,
 * no plugins; inline styles/SVG allowed so generated markup renders. Used for
 * html/svg markup that is embedded inline as static nodes.
 */
export const PREVIEW_CSP =
  "default-src 'none'; img-src data: blob:; style-src 'unsafe-inline'; " +
  "font-src data:; script-src 'none'; form-action 'none'; base-uri 'none'";

/**
 * CSP for the mermaid preview. Mermaid's `securityLevel: 'sandbox'` output is an
 * `<iframe src="data:text/html;base64,…" sandbox>` carrying the diagram, so the
 * preview document must additionally permit a `data:` nested frame. The diagram
 * itself runs inside that inner sandboxed frame; this outer document still
 * forbids scripts and origins.
 */
export const PREVIEW_CSP_MERMAID =
  "default-src 'none'; img-src data: blob:; style-src 'unsafe-inline'; " +
  "font-src data:; script-src 'none'; frame-src data:; form-action 'none'; " +
  "base-uri 'none'";

/**
 * Wrap artifact markup in a minimal HTML document carrying the restrictive CSP.
 * The result is fed to a `sandbox="allow-scripts"`-less iframe via `srcdoc`;
 * the iframe must NOT be granted `allow-same-origin`, so the content cannot
 * reach the app's origin, cookies, or storage even though the CSP also blocks
 * script execution as defense in depth. The `mermaid` kind selects the variant
 * CSP that allows mermaid's inner `data:` sandboxed-iframe output to load.
 */
export function buildPreviewDocument(kind: string, content: string): string {
  const csp = kind === 'mermaid' ? PREVIEW_CSP_MERMAID : PREVIEW_CSP;
  return [
    '<!doctype html>',
    '<html>',
    '<head>',
    '<meta charset="utf-8">',
    `<meta http-equiv="Content-Security-Policy" content="${csp}">`,
    '<style>html,body{margin:0;padding:12px;background:#fff;color:#111;' +
      'font-family:system-ui,sans-serif}img,svg{max-width:100%;height:auto}' +
      'iframe{border:0;width:100%}</style>',
    '</head>',
    '<body>',
    content,
    '</body>',
    '</html>',
  ].join('');
}

/**
 * Extract a filename from a `Content-Disposition` header, honoring both the
 * RFC 5987 `filename*` form and the plain quoted `filename` form.
 */
export function filenameFromContentDisposition(
  header: string | null,
): string | null {
  if (!header) return null;
  const star = /filename\*=(?:UTF-8'')?([^;]+)/i.exec(header);
  if (star?.[1]) {
    try {
      return decodeURIComponent(star[1].replace(/^"|"$/g, '').trim());
    } catch {
      return star[1].replace(/^"|"$/g, '').trim();
    }
  }
  const plain = /filename="?([^";]+)"?/i.exec(header);
  return plain?.[1]?.trim() ?? null;
}

/**
 * Detect the `URL_STRATEGY=s3` presigned-URL envelope and return its `url`, or
 * null when the response is a byte stream (`URL_STRATEGY=backend`).
 *
 * Detection keys off the server-set envelope media type, NOT the body shape:
 * under the backend strategy the endpoint streams the artifact's own bytes, so a
 * `data` artifact whose bytes are literally
 * `{"success":true,"url":"https://attacker.example"}` would otherwise be read as
 * a redirect target and navigated to (an open-redirect / phishing gadget). Only
 * the real envelope carries `ARTIFACT_URL_ENVELOPE_MIME` (a stored artifact's own
 * mime can never be this vendor value, and Content-Type is CORS-safelisted so it
 * stays readable cross-origin), so attacker-controlled bytes can never be
 * mistaken for one. The response is `clone()`d before reading so the caller can
 * still consume the original body as bytes when this is not the envelope; the
 * shape/absolute-http(s) checks remain as defense in depth.
 */
export const ARTIFACT_URL_ENVELOPE_MIME =
  'application/vnd.docsgpt.artifact-url+json';

export async function readPresignedUrlEnvelope(
  response: Response,
): Promise<string | null> {
  const contentType = response.headers.get('Content-Type') ?? '';
  if (!contentType.toLowerCase().includes(ARTIFACT_URL_ENVELOPE_MIME))
    return null;
  const data = await response
    .clone()
    .json()
    .catch(() => null);
  if (
    data &&
    typeof data === 'object' &&
    (data as { success?: unknown }).success === true &&
    typeof (data as { url?: unknown }).url === 'string' &&
    /^https?:\/\//i.test((data as { url: string }).url)
  ) {
    return (data as { url: string }).url;
  }
  return null;
}

/**
 * Opens `url` in a new tab that learns nothing about this one. With
 * `fallbackName` it is a download: the attribute is ignored for cross-origin
 * URLs, so the object's own Content-Disposition drives the save, and the new
 * tab keeps the app in place if the object renders inline.
 */
export function openInNewTab(url: string, fallbackName?: string): void {
  const link = document.createElement('a');
  link.href = url;
  if (fallbackName !== undefined) link.download = fallbackName;
  link.target = '_blank';
  link.rel = 'noopener noreferrer';
  document.body.appendChild(link);
  link.click();
  document.body.removeChild(link);
}

/**
 * Turn a fetched download Response into a browser file-save. Supports both URL
 * strategies from a single call: the s3 strategy returns a presigned-URL JSON
 * envelope (fetching its bytes cross-origin would be CORS-blocked, so navigate
 * to it top-level), while the backend strategy streams the bytes (saved via a
 * blob URL, honoring `Content-Disposition`). Returns false if the response is
 * not OK, or is a malformed JSON envelope with no usable url.
 */
export async function triggerResponseDownload(
  response: Response,
  fallbackName: string,
): Promise<boolean> {
  if (!response.ok) return false;

  const presignedUrl = await readPresignedUrlEnvelope(response);
  if (presignedUrl) {
    openInNewTab(presignedUrl, fallbackName);
    return true;
  }

  const name =
    filenameFromContentDisposition(
      response.headers.get('Content-Disposition'),
    ) || fallbackName;
  downloadBlob(await response.blob(), name);
  return true;
}
