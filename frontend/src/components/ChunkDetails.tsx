import { useId } from 'react';
import { useTranslation } from 'react-i18next';

import { ChunkType } from '../settings/types';
import { formatDateOnly } from '../utils/dateTimeUtils';
import {
  addedOutsideFile,
  chunkAuthor,
  chunkDocument,
  chunkLink,
  chunkLocation,
  chunkModified,
  chunkTitle,
} from './chunkUtils';
import { Button } from './ui/button';
import { Collapsible, CollapsibleTrigger } from './ui/collapsible';
import { DescriptionItem, DescriptionList } from './ui/description-list';

/**
 * The open chunk's facts behind a "Details" toggle at the top of the reader:
 * its document, title, location, date, author and link, the allowlisted
 * metadata answers cite it with (M08). Read-only; a row with no value is
 * left out, and nothing is drawn when every row is empty (an unattached
 * chunk added by hand with no title). A chunk added by hand outside any file
 * names no document: the source's own name it was added under is no file.
 */
export default function ChunkDetails({
  metadata,
  open,
  onOpenChange,
  onOpenDocument,
  sourceName,
}: {
  metadata: ChunkType['metadata'];
  /** Held by the reader, so the toggle stays as it was while stepping. */
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /**
   * Opens the chunk's document (its path, and its id when the chunk has
   * one); without it the document is plain text.
   */
  onOpenDocument?: (document: { path: string; docId?: string }) => void;
  /** The source's name, which a chunk added outside any file names as its `source`. */
  sourceName?: string;
}) {
  const { t } = useTranslation();
  const bodyId = useId();
  const newTabHintId = useId();

  const noFile = addedOutsideFile(metadata, sourceName);
  const documentPath = noFile ? null : chunkDocument(metadata);
  const title = chunkTitle(
    noFile ? { ...metadata, source: undefined } : metadata,
  );
  const location = chunkLocation(metadata, t);
  const modified = chunkModified(metadata);
  const author = chunkAuthor(metadata);
  const link = chunkLink(metadata);
  const docId =
    typeof metadata?.doc_id === 'string' ? metadata.doc_id : undefined;
  if (!documentPath && !title && !location && !modified && !author && !link)
    return null;

  return (
    <div className="mb-4" data-testid="chunk-details">
      <CollapsibleTrigger
        open={open}
        onOpenChange={onOpenChange}
        controls={bodyId}
        chevron="sm"
      >
        {t('settings.sources.chunkDetails.details')}
      </CollapsibleTrigger>
      <Collapsible id={bodyId} open={open}>
        <div className="pt-2">
          <DescriptionList size="xs">
            {documentPath ? (
              <DescriptionItem
                label={t('settings.sources.chunkDetails.document')}
              >
                {onOpenDocument ? (
                  <Button
                    type="button"
                    variant="link"
                    size="text"
                    className="wrap-anywhere"
                    onClick={() =>
                      onOpenDocument({ path: documentPath, docId })
                    }
                  >
                    {documentPath}
                  </Button>
                ) : (
                  <span className="wrap-anywhere">{documentPath}</span>
                )}
              </DescriptionItem>
            ) : null}
            {title ? (
              <DescriptionItem label={t('settings.sources.chunkDetails.title')}>
                {title}
              </DescriptionItem>
            ) : null}
            {location ? (
              <DescriptionItem
                label={t('settings.sources.chunkDetails.location')}
              >
                {location}
              </DescriptionItem>
            ) : null}
            {modified ? (
              <DescriptionItem
                label={t('settings.sources.chunkDetails.modified')}
              >
                {formatDateOnly(modified)}
              </DescriptionItem>
            ) : null}
            {author ? (
              <DescriptionItem
                label={t('settings.sources.chunkDetails.author')}
              >
                {author}
              </DescriptionItem>
            ) : null}
            {link ? (
              <DescriptionItem label={t('settings.sources.chunkDetails.link')}>
                <Button variant="link" size="text" asChild>
                  <a
                    href={link}
                    target="_blank"
                    rel="noopener noreferrer"
                    className="wrap-anywhere"
                    aria-describedby={newTabHintId}
                  >
                    {link}
                  </a>
                </Button>
                <span id={newTabHintId} hidden>
                  {t('conversation.opensInNewTab')}
                </span>
              </DescriptionItem>
            ) : null}
          </DescriptionList>
          <p className="text-muted-foreground mt-1.5 text-xs">
            {t('settings.sources.chunkDetails.hint')}
          </p>
        </div>
      </Collapsible>
    </div>
  );
}
