import { Pencil } from 'lucide-react';
import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useDispatch, useSelector } from 'react-redux';

import userService from '../../api/services/userService';
import { showActionToast } from '../../notifications/actionToastSlice';
import { selectToken } from '../../preferences/preferenceSlice';
import {
  UNKNOWN_TOKEN_COUNT,
  chunkSaveError,
  formatChunkTokens,
  labelLocation,
} from '../chunkUtils';
import SourceMarkdown from '../SourceMarkdown';
import SourceEditSheet from '../tree/SourceEditSheet';
import { Alert, AlertDescription } from '../ui/alert';
import { Button } from '../ui/button';
import { EmptyState } from '../ui/empty-state';
import { FormField } from '../ui/form-field';
import { Input } from '../ui/input';
import { SectionHeader } from '../ui/section-header';
import { PanelBody, PanelFooter, PanelHeader } from '../ui/side-panel';
import {
  formatEdgeWeight,
  type GraphChunkFact,
  type GraphNodeChunk,
} from '../graphViewUtils';
import {
  chunkFactText,
  chunkFileName,
  chunkFilePath,
  chunkHeading,
} from './graphCanvasUtils';

interface GraphChunkReaderProps {
  docId: string;
  chunk: GraphNodeChunk;
  /**
   * Marked in the rendered chunk: the entity's name, or a citation's quote
   * then the name, the first found (`SourceMarkdown`).
   */
  highlight: string | readonly string[];
  /** The relationships the chunk supports; omitted shows no list. */
  facts?: GraphChunkFact[];
  /**
   * Set when the facts failed to load: an error with this Retry shows in
   * place of their list.
   */
  onRetryFacts?: () => void;
  /** The entity the panel shows, so a fact reads from its side. */
  nodeId?: string;
  /** Back to the entity (the header's arrow, Open in Files, a saved edit). */
  onBack: () => void;
  /** Show the chunk's file on the Files tab; omitted hides the button. */
  onOpenInFiles?: (path: string) => void;
  /** Called after a saved edit, to refetch the node detail. */
  onSaved?: () => void;
  /** Whether the reader offers Edit (`can(source, 'edit')`). */
  canEdit?: boolean;
}

/**
 * A source chunk of a graph entity, the second level of the node's side
 * panel: a Back arrow, the chunk rendered (the entity's name marked), then
 * "Open in Files" and Edit. Edit opens the shared modal edit drawer over it.
 * Render it inside the node's SidePanel, keyed on the chunk.
 */
export default function GraphChunkReader({
  docId,
  chunk,
  highlight,
  facts,
  onRetryFacts,
  nodeId,
  onBack,
  onOpenInFiles,
  onSaved,
  canEdit = true,
}: GraphChunkReaderProps) {
  const { t } = useTranslation();
  const dispatch = useDispatch();
  const token = useSelector(selectToken);
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState('');
  const [draftTitle, setDraftTitle] = useState('');
  const [saving, setSaving] = useState(false);
  // Why the last save failed: the source was busy, or else.
  const [saveError, setSaveError] = useState<
    'busy' | 'reingest' | 'failed' | null
  >(null);

  // Every newly opened chunk starts in the reader.
  useEffect(() => {
    setEditing(false);
    setSaveError(null);
  }, [chunk.chunk_id]);

  const file = chunkFileName(chunk.metadata);
  // The tree path "Open in Files" opens (a web page's is not its URL).
  const path = chunkFilePath(chunk.metadata);
  const tokens = formatChunkTokens(
    (chunk.metadata ?? {}) as Parameters<typeof formatChunkTokens>[0],
  );
  const hasTokens = tokens !== UNKNOWN_TOKEN_COUNT;
  const heading = chunkHeading(chunk.text);
  // The API names the chunk by its document (and where in it the chunk sits);
  // an older one leaves the heading and file name to do it.
  const documentTitle = (chunk.document_title ?? '').trim();
  const tokenText = hasTokens
    ? t('settings.sources.graphrag.view.chunkTokens', { tokens })
    : '';
  // Worded in the UI language from its parts; an older API sends only the
  // English location.
  const location = labelLocation(chunk, t) ?? '';
  const located = [location, tokenText].filter(Boolean).join(' · ');
  const title =
    documentTitle ||
    heading ||
    file ||
    t('settings.sources.graphrag.view.chunk');
  // A chunk that names no document still says where it sits; an older one
  // without a location keeps the file and token line.
  const meta = documentTitle
    ? located
    : location
      ? [file, located].filter(Boolean).join(' · ')
      : file && hasTokens
        ? t('settings.sources.graphrag.view.chunkMeta', {
            file,
            tokens,
            interpolation: { escapeValue: false },
          })
        : hasTokens
          ? t('settings.sources.graphrag.view.chunkTokens', { tokens })
          : file;
  // When the file name is already the title, the read header shows only the
  // location and token count; the edit drawer keeps the full line.
  const readMeta = documentTitle || heading || !file ? meta : located;
  const relatedTo = t('settings.sources.graphrag.view.relatedTo');

  const showOpenInFiles = !!onOpenInFiles && !!path;

  const close = () => {
    setEditing(false);
    setSaveError(null);
    onBack();
  };

  // Leaving the edit drawer without saving returns to the reader.
  const leaveEdit = () => {
    setEditing(false);
    setSaveError(null);
  };

  const savedTitle =
    typeof chunk.metadata?.title === 'string' ? chunk.metadata.title : '';

  const startEdit = () => {
    setDraft(chunk.text ?? '');
    setDraftTitle(savedTitle);
    setSaveError(null);
    setEditing(true);
  };

  const save = async () => {
    setSaving(true);
    setSaveError(null);
    // The backend merges metadata: send a title only when the chunk had one
    // (clearing it sends '') or one was entered, never '' onto an untitled
    // one. As Chunks does.
    const sendTitle = !!savedTitle || !!draftTitle.trim();
    try {
      const response = await userService.updateChunk(
        {
          id: docId,
          chunk_id: chunk.chunk_id,
          text: draft,
          ...(sendTitle ? { metadata: { title: draftTitle.trim() } } : {}),
        },
        token,
      );
      if (!response.ok) {
        setSaveError(await chunkSaveError(response));
        return;
      }
      close();
      onSaved?.();
      dispatch(
        showActionToast({
          variant: 'success',
          message: t('settings.sources.graphrag.view.chunkSaved'),
        }),
      );
    } catch (error) {
      console.error('Error saving chunk:', error);
      setSaveError('failed');
    } finally {
      setSaving(false);
    }
  };

  return (
    <>
      <PanelHeader
        title={title}
        description={
          readMeta ? (
            <span className="wrap-anywhere">{readMeta}</span>
          ) : undefined
        }
        onBack={onBack}
      />
      <PanelBody>
        <SourceMarkdown content={chunk.text ?? ''} highlight={highlight} />
        {onRetryFacts ? (
          <EmptyState
            size="xs"
            tone="destructive"
            illustration="none"
            title={t('settings.sources.graphrag.view.chunkFactsLoadFailed')}
            onRetry={onRetryFacts}
          />
        ) : facts && facts.length > 0 ? (
          <section className="flex flex-col gap-2">
            <SectionHeader
              as="h4"
              size="xs"
              title={t('settings.sources.graphrag.view.chunkFacts')}
              count={facts.length}
            />
            <ul className="text-sm">
              {facts.map((fact) => {
                const weight = formatEdgeWeight(fact.weight);
                return (
                  <li
                    key={fact.id}
                    className="flex items-baseline justify-between gap-3 py-1"
                  >
                    <span className="min-w-0 wrap-break-word">
                      {chunkFactText(fact, nodeId, relatedTo)}
                    </span>
                    {weight ? (
                      <span className="text-muted-foreground shrink-0 text-xs tabular-nums">
                        {t('settings.sources.graphrag.view.weight', { weight })}
                      </span>
                    ) : null}
                  </li>
                );
              })}
            </ul>
          </section>
        ) : null}
      </PanelBody>
      {/* A reader with nothing to open or edit gets no action row. */}
      {showOpenInFiles || canEdit ? (
        <PanelFooter>
          {showOpenInFiles ? (
            <Button
              type="button"
              variant="outline"
              size="lg"
              shape="pill"
              onClick={() => {
                close();
                onOpenInFiles?.(path);
              }}
            >
              {t('settings.sources.graphrag.view.openInFiles')}
            </Button>
          ) : null}
          {canEdit ? (
            <Button type="button" size="lg" shape="pill" onClick={startEdit}>
              <Pencil />
              {t('modals.chunk.edit')}
            </Button>
          ) : null}
        </PanelFooter>
      ) : null}
      <SourceEditSheet
        open={canEdit && editing}
        onClose={leaveEdit}
        title={t('settings.sources.graphrag.view.editChunk')}
        description={meta || undefined}
        value={draft}
        onChange={setDraft}
        dirty={draft !== (chunk.text ?? '') || draftTitle.trim() !== savedTitle}
        fields={
          <FormField
            label={t('modals.chunk.title')}
            hint={t('settings.sources.chunkTitleHint')}
            labelSurface="background"
          >
            <Input
              value={draftTitle}
              onChange={(event) => setDraftTitle(event.target.value)}
              disabled={saving}
            />
          </FormField>
        }
        onSave={save}
        saving={saving}
        saveLabel={t('modals.chunk.save')}
        alert={
          saveError ? (
            <Alert variant="destructive">
              <AlertDescription>
                {saveError === 'busy'
                  ? t('settings.sources.chunkErrors.busy')
                  : saveError === 'reingest'
                    ? t('settings.sources.chunkErrors.reingest')
                    : t('settings.sources.chunkErrors.save')}
              </AlertDescription>
            </Alert>
          ) : null
        }
        fieldLabel={t('modals.chunk.bodyText')}
      />
    </>
  );
}
