import { ACTIONS } from '@/components/ui/actions';
import type { TFunction } from 'i18next';
import type { ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { useSelector } from 'react-redux';

import { sourceIcon } from '../components/sourcePickerItems';
import { providerLabel } from '../components/tree/providerLabel';
import { Alert, AlertDescription } from '../components/ui/alert';
import { Button } from '../components/ui/button';
import {
  DescriptionItem,
  DescriptionList,
} from '../components/ui/description-list';
import { IconButton } from '../components/ui/icon-button';
import { SectionHeader } from '../components/ui/section-header';
import { PanelBody, PanelHeader, SidePanel } from '../components/ui/side-panel';
import { selectWorkspaceConnections } from '../connectors/connectorsSlice';
import type { Connection } from '../connectors/types';
import type { Doc } from '../models/misc';
import { selectToken } from '../preferences/preferenceSlice';
import {
  EMPTY_VALUE,
  formatCount,
  formatDateTime,
  formatRelative,
} from '../utils/dateTimeUtils';
import {
  isReader,
  personLabel,
  readerIdFromToken,
  type PersonLike,
} from '../utils/personLabel';
import { formatBytes } from '../utils/stringUtils';
import {
  connectionOf,
  lastSyncedAt,
  scheduleLabel,
  websiteHostsLabel,
} from './sourceDetails';
import { sourceKindOf } from './sourceKinds';

const KEY = 'settings.sources.details';

// The user every request is on an install without auth, which has no token
// (`docsgpt/auth.py`).
const NO_AUTH_READER = 'local';

/**
 * Who added a source, as the note under its date: "by you" for the reader,
 * else the person as the app names them (`personLabel`).
 *
 * Args:
 *   t: The translator.
 *   creator: The source's `created_by`.
 *   token: The reader's session token; null on an install without auth.
 *
 * Returns:
 *   The note, or null for nobody or someone the reader may not see named.
 */
export function addedByNote(
  t: TFunction,
  creator: PersonLike | null | undefined,
  token: string | null,
): string | null {
  const readerId = token ? readerIdFromToken(token) : NO_AUTH_READER;
  if (isReader(creator, readerId)) return t(`${KEY}.addedByYou`);
  const name = personLabel(creator);
  return name
    ? t(`${KEY}.addedBy`, { name, interpolation: { escapeValue: false } })
    : null;
}

/**
 * The line under a source's name in its details: its kind, then where it
 * comes from and how often it syncs ("Website · meridianfreight.com ·
 * Weekly", "Google Drive · 7 files · Weekly", "Upload · 1 file").
 *
 * Args:
 *   t: The translator.
 *   doc: The source.
 *   connection: The caller's connection it syncs from, when they can see it.
 *
 * Returns:
 *   The line.
 */
export function sourceKindLine(
  t: TFunction,
  doc: Doc,
  connection?: Pick<Connection, 'name'>,
): string {
  const kind = sourceKindOf(doc);
  const files =
    doc.files != null
      ? t(`${KEY}.files`, {
          count: doc.files,
          formatted: formatCount(doc.files),
        })
      : null;
  const provider = doc.provider ? providerLabel(doc.provider) : null;
  const parts: (string | null | undefined)[] =
    kind === 'websites' && doc.website
      ? [
          t(`${KEY}.kind.websites`),
          websiteHostsLabel(t, doc.website),
          scheduleLabel(t, doc),
        ]
      : kind === 'wikis'
        ? [t(`${KEY}.kind.wikis`)]
        : kind === 'synced'
          ? [
              provider ?? t(`${KEY}.kind.synced`),
              connection?.name,
              files,
              scheduleLabel(t, doc),
            ]
          : [provider ?? t(`${KEY}.kind.files`), files];
  return parts.filter(Boolean).join(' · ');
}

/**
 * An embedding model as the panel names it: the part after its last slash
 * ("all-mpnet-base-v2" for "huggingface_sentence-transformers/all-mpnet-base-v2").
 */
export const shortModelName = (model: string): string =>
  model.split('/').filter(Boolean).pop() ?? model;

/** A date row's value: the date and time, how long ago, and a muted line on what it means. */
function DateValue({
  value,
  relative = true,
  note,
}: {
  value?: string | null;
  relative?: boolean;
  note?: ReactNode;
}) {
  const ago = relative ? formatRelative(value) : null;
  return (
    <>
      {value ? formatDateTime(value) : EMPTY_VALUE}
      {value && ago ? ` · ${ago}` : null}
      {note ? (
        <span className="text-muted-foreground block text-xs">{note}</span>
      ) : null}
    </>
  );
}

/** A count's value, or the em dash while it is unknown. */
const countValue = (value?: number | null, format = formatCount): string =>
  value == null ? EMPTY_VALUE : format(value);

/**
 * The indexed text's size, or the em dash while it is unknown. Zero (every
 * chunk deleted) says so: `formatBytes` leaves it blank.
 */
export const indexedTextValue = (t: TFunction, value?: number | null): string =>
  countValue(value, (bytes) =>
    bytes === 0 ? t(`${KEY}.zeroBytes`) : formatBytes(bytes),
  );

interface SourceDetailsPanelProps {
  /** The source; the panel keeps the last one while it closes. */
  doc: Doc | null;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** Opens the source's settings (editors only): the header's pencil. */
  onEdit?: () => void;
  /** Opens the settings at its description (editors only): "Add one". */
  onAddDescription?: () => void;
}

/**
 * A source's details (M02, D7–D9): its description, its dates with what
 * each one means, and its index (tokens, chunks, indexed text, embedding
 * model). Read-only: the pencil opens Source settings, where it is edited. A
 * count not known yet shows "—" and keeps its row, so every source has the
 * same layout.
 */
export default function SourceDetailsPanel({
  doc,
  open,
  onOpenChange,
  onEdit,
  onAddDescription,
}: SourceDetailsPanelProps) {
  const { t } = useTranslation();
  const connections = useSelector(selectWorkspaceConnections);
  const token = useSelector(selectToken);
  if (!doc) return null;
  const connection = connectionOf(doc, connections);
  const description = doc.description?.trim();
  const uncounted = doc.chunk_count == null || doc.byte_size == null;
  const creator = addedByNote(t, doc.created_by, token);

  return (
    <SidePanel open={open} onOpenChange={onOpenChange}>
      <PanelHeader
        leading={sourceIcon(doc, connection, 'mt-0.5 size-6')}
        title={doc.name}
        description={sourceKindLine(t, doc, connection) || undefined}
        actions={
          onEdit ? (
            <IconButton
              place="row"
              variant="ghost-muted"
              side="bottom"
              label={t('settings.sources.editConfig')}
              icon={ACTIONS.edit.icon}
              onClick={onEdit}
            />
          ) : undefined
        }
      />
      <PanelBody>
        <section className="flex flex-col gap-2">
          <SectionHeader as="h3" size="xs" title={t(`${KEY}.description`)} />
          {description ? (
            <p className="text-sm wrap-break-word whitespace-pre-line">
              {description}
            </p>
          ) : (
            <p className="text-muted-foreground text-sm">
              {t(`${KEY}.noDescription`)}
              {onAddDescription ? (
                <>
                  {' '}
                  <Button variant="link" size="text" onClick={onAddDescription}>
                    {t(`${KEY}.addDescription`)}
                  </Button>
                </>
              ) : null}
            </p>
          )}
        </section>
        <section className="flex flex-col gap-3">
          <SectionHeader as="h3" size="xs" title={t(`${KEY}.dates`)} />
          <DescriptionList>
            <DescriptionItem label={t(`${KEY}.added`)}>
              <DateValue
                value={doc.created_at}
                relative={false}
                note={creator}
              />
            </DescriptionItem>
            <DescriptionItem label={t(`${KEY}.indexed`)}>
              <DateValue
                value={lastSyncedAt(doc)}
                note={t(`${KEY}.indexedHint`)}
              />
            </DescriptionItem>
            <DescriptionItem label={t(`${KEY}.changed`)}>
              <DateValue
                value={doc.updated_at}
                note={t(`${KEY}.changedHint`)}
              />
            </DescriptionItem>
          </DescriptionList>
        </section>
        <section className="flex flex-col gap-3">
          <SectionHeader as="h3" size="xs" title={t(`${KEY}.index`)} />
          {doc.model_current === false ? (
            <Alert variant="warning">
              <AlertDescription>
                {/* A wiki isn't re-ingested: its next page edit re-embeds every page. */}
                {t(
                  sourceKindOf(doc) === 'wikis'
                    ? `${KEY}.olderModelWiki`
                    : `${KEY}.olderModel`,
                )}
              </AlertDescription>
            </Alert>
          ) : null}
          <DescriptionList>
            <DescriptionItem label={t('settings.sources.tokens')}>
              <span className="tabular-nums">{countValue(doc.tokens)}</span>
            </DescriptionItem>
            <DescriptionItem label={t('settings.sources.chunks')}>
              <span className="tabular-nums">
                {countValue(doc.chunk_count)}
              </span>
            </DescriptionItem>
            <DescriptionItem label={t(`${KEY}.indexedText`)}>
              <span className="tabular-nums">
                {indexedTextValue(t, doc.byte_size)}
              </span>
            </DescriptionItem>
            <DescriptionItem label={t(`${KEY}.model`)} mono>
              {doc.model ? (
                <span title={doc.model}>{shortModelName(doc.model)}</span>
              ) : (
                EMPTY_VALUE
              )}
            </DescriptionItem>
          </DescriptionList>
          {uncounted ? (
            <p className="text-muted-foreground text-xs">
              {t(`${KEY}.notCounted`)}
            </p>
          ) : null}
        </section>
      </PanelBody>
    </SidePanel>
  );
}
