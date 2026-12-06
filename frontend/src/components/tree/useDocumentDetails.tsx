import { type ReactNode, useState } from 'react';

import DocumentDetailsPanel from './DocumentDetailsPanel';

/**
 * A document's Details panel for a view with no file tree of its own (a flat
 * source's chunk list): `open` takes the document a chunk names (its path in
 * the source) and shows its catalog row; render `panel` once.
 *
 * @param sourceId The source the documents belong to.
 * @returns `open` (Chunks' `onOpenDocument`) and the `panel` to render.
 */
export function useDocumentDetails(sourceId: string): {
  open: (document: { path: string }) => void;
  panel: ReactNode;
} {
  // Kept while the panel closes, so it doesn't empty as it slides out.
  const [path, setPath] = useState<string | null>(null);
  const [isOpen, setIsOpen] = useState(false);
  const open = (document: { path: string }) => {
    setPath(document.path);
    setIsOpen(true);
  };
  const panel = path ? (
    <DocumentDetailsPanel
      open={isOpen}
      onOpenChange={setIsOpen}
      sourceId={sourceId}
      path={path}
      name={path.split('/').pop() || path}
    />
  ) : null;
  return { open, panel };
}
