import { type ReactNode, useState } from 'react';

import DocumentDetailsPanel from './DocumentDetailsPanel';

/**
 * A document's Details panel for a view with no file tree of its own (a flat
 * source's chunk list): `open` takes the document a chunk names (its path in
 * the source, and its id when it has one) and shows its catalog row; render
 * `panel` once. Another source
 * closes it: a path is only ever read in the source it was opened in.
 *
 * @param sourceId The source the documents belong to.
 * @returns `open` (Chunks' `onOpenDocument`) and the `panel` to render.
 */
export function useDocumentDetails(sourceId: string): {
  open: (document: { path: string; docId?: string }) => void;
  panel: ReactNode;
} {
  // Kept while the panel closes, so it doesn't empty as it slides out; with
  // its source, so a source change drops it.
  const [held, setHeld] = useState<{
    sourceId: string;
    path: string;
    docId?: string;
  } | null>(null);
  const [isOpen, setIsOpen] = useState(false);
  // Reset while rendering, so the panel never mounts with the new source
  // and the old path (its fetch runs before an effect of this hook could).
  if (held && held.sourceId !== sourceId) {
    setHeld(null);
    setIsOpen(false);
  }
  const open = (document: { path: string; docId?: string }) => {
    setHeld({ sourceId, path: document.path, docId: document.docId });
    setIsOpen(true);
  };
  const path = held && held.sourceId === sourceId ? held.path : null;
  const docId = held && held.sourceId === sourceId ? held.docId : undefined;
  const panel = path ? (
    <DocumentDetailsPanel
      open={isOpen}
      onOpenChange={setIsOpen}
      sourceId={sourceId}
      path={path}
      docId={docId}
      name={path.split('/').pop() || path}
    />
  ) : null;
  return { open, panel };
}
