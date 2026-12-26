import { ACTIONS } from '@/components/ui/actions';
import {
  BookOpen,
  Eye,
  FolderInput,
  Info,
  Network,
  SlidersHorizontal,
  Users,
} from 'lucide-react';
import { type ReactNode, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useDispatch, useSelector } from 'react-redux';

import userService from '../api/services/userService';
import { canMoveToFolder } from '../components/folders/folderFiling';
import { selectFoldersInTeam } from '../components/folders/folderWorkspace';
import MoveToFolderModal from '../components/folders/MoveToFolderModal';
import type { MenuOption } from '../components/ui/dropdown-menu';
import { requestSync, syncRefusal } from '../connectors/syncRefusal';
import ConfirmationModal from '../modals/ConfirmationModal';
import type { Doc } from '../models/misc';
import { showActionToast } from '../notifications/actionToastSlice';
import { selectToken } from '../preferences/preferenceSlice';
import ShareToTeamModal from '../teams/ShareToTeamModal';
import {
  addUploadTask,
  removeUploadTask,
  selectUploadTasks,
  updateUploadTask,
} from '../upload/uploadSlice';
import { can, canOpenShare } from '../utils/accessUtils';
import { formatCount } from '../utils/dateTimeUtils';
import { agentUseCount } from '../utils/resourceUsage';
import { useMoveToWorkspace } from '../workspace/move/useMoveToWorkspace';
import useRetrievalAvailability from './components/useRetrievalAvailability';
import ConvertToWikiModal from './ConvertToWikiModal';
import EnableGraphRAGModal from './EnableGraphRAGModal';
import SourceConfigModal, { type ReingestOptions } from './SourceConfigModal';
import SourceDetailsPanel from './SourceDetailsPanel';
import {
  canSyncSource,
  isGraphSource,
  isWikiSource,
  syncNowIsPrimary,
} from './sourceKinds';
import TestRetrievalModal from './TestRetrievalModal';
import { usedBySentence } from './UsedByAgents';
import WikiSettingsModal from './WikiSettingsModal';
import { canCopyToWiki } from './wikiConvertUtils';

/** Where a source's menu shows: its card in the grid, or its opened view. */
export type SourceMenuPlace = 'card' | 'view';

/** A sync the server accepted: when its request went out and its task. */
export type AcceptedSync = { startedAt: number; taskId: string | null };

interface UseSourceActionsOptions {
  /** Opens the source (the card's View). */
  onView: (doc: Doc) => void;
  /** Deletes the source; a rejection keeps the confirm open with its message. */
  onDelete: (doc: Doc) => void | Promise<unknown>;
  /** After a delete: re-read the list and leave an open view of it. */
  onDeleted: (doc: Doc) => void;
  /** Re-reads the list (after a reingest, a conversion or a graph enable). */
  onChanged: () => void;
  /** Updates the source in place (a saved schedule or config), no refetch. */
  onPatched: (id: string, patch: Partial<Doc>) => void;
  /**
   * The source was filed into a folder (null: taken out of any), once the
   * server did it and the folder list reloaded.
   */
  onMoved?: (doc: Doc, folderId: string | null) => void;
  /** The source moved to another workspace: it leaves this list. */
  onMovedToWorkspace?: (doc: Doc) => void;
  /**
   * A sync the server accepted (Sync now from a menu or Source settings), so
   * an open view of the source can wait for it to finish.
   */
  onSyncStarted?: (doc: Doc, sync: AcceptedSync) => void;
  /**
   * The source whose sync an open view is still waiting for: its Sync now,
   * in the ⋯ and in Source settings, is off until the wait ends.
   */
  syncingId?: string | null;
}

/**
 * Every source-level action, for the card's menu and the opened source's ⋯,
 * so the two can't drift apart: the menu options, the dialogs they open
 * (Source settings, Wiki settings, Test retrieval, Share, Convert to wiki,
 * Enable GraphRAG, Move to team or Personal, the delete confirm) and Sync now
 * and Reingest with their toasts. Render `modals` once wherever the menus
 * show.
 *
 * @returns `menuOptions(doc, place)`, `openTestRetrieval`, `syncNow` and
 *   `modals`.
 */
export function useSourceActions({
  onView,
  onDelete,
  onDeleted,
  onChanged,
  onPatched,
  onMoved,
  onMovedToWorkspace,
  onSyncStarted,
  syncingId = null,
}: UseSourceActionsOptions) {
  const { t } = useTranslation();
  const dispatch = useDispatch();
  const token = useSelector(selectToken);
  const uploadTasks = useSelector(selectUploadTasks);
  const inTeam = useSelector(selectFoldersInTeam);
  const moveToWorkspace = useMoveToWorkspace('source');

  const [toConfigure, setToConfigure] = useState<Doc | null>(null);
  const [toTest, setToTest] = useState<Doc | null>(null);
  const [toShare, setToShare] = useState<Doc | null>(null);
  const [toConvert, setToConvert] = useState<Doc | null>(null);
  const [toGraph, setToGraph] = useState<Doc | null>(null);
  const [wikiSettingsOf, setWikiSettingsOf] = useState<Doc | null>(null);
  const [toDelete, setToDelete] = useState<Doc | null>(null);
  const [toMove, setToMove] = useState<Doc | null>(null);
  // The source whose Details panel shows; kept while it closes.
  const [detailsOf, setDetailsOf] = useState<Doc | null>(null);
  const [detailsOpen, setDetailsOpen] = useState(false);

  const {
    graphRAGAvailable,
    hybridAvailable,
    storeCapabilities,
    availableModels,
    decision,
    sourceOcr,
  } = useRetrievalAvailability(token, true, !!toTest || !!toConfigure);

  /** A failed action as a destructive toast: the forbidden message on a 403. */
  const showActionError = (message: string, status?: number) =>
    dispatch(
      showActionToast({
        variant: 'destructive',
        message:
          status === 403 ? t('settings.sources.errors.forbidden') : message,
      }),
    );

  /**
   * Starts a sync and says so, or says why it couldn't. An accepted one goes
   * to `onSyncStarted`, with when the request went out (before it, so the
   * sync's own events can't predate it) and its task.
   */
  const syncNow = async (doc: Doc) => {
    if (!doc.id) return;
    const failed = t('settings.sources.errors.sync');
    const startedAt = Date.now();
    try {
      const { accepted, status, data, taskId } = await requestSync(
        doc.id,
        doc.type,
        token,
      );
      if (!accepted) {
        showActionError(
          syncRefusal(t, data, { status, fallback: failed, forbidden: true }),
        );
        return;
      }
      dispatch(
        showActionToast({
          variant: 'success',
          message: t('settings.sources.syncStarted', {
            name: doc.name,
            interpolation: { escapeValue: false },
          }),
        }),
      );
      onSyncStarted?.(doc, { startedAt, taskId });
    } catch {
      showActionError(failed);
    }
  };

  /** Re-ingests a source; `removeManual` also deletes its chunks added by hand (D23). */
  const reingest = async (
    doc: Doc,
    { removeManual = false, storeRebuild }: ReingestOptions = {},
  ) => {
    if (!doc.id) return;
    const sourceId = doc.id;
    // Drop stale toast rows for this source (a finished/dismissed task
    // would swallow the reingest's SSE events), then open a fresh one.
    uploadTasks
      .filter((task) => task.sourceId === sourceId)
      .forEach((task) => dispatch(removeUploadTask(task.id)));
    const taskId = `reingest-${sourceId}-${Date.now()}`;
    dispatch(
      addUploadTask({
        id: taskId,
        fileName: doc.name || sourceId,
        progress: 0,
        status: 'training',
        sourceId,
      }),
    );
    const fail = (errorMessage?: string) =>
      dispatch(
        updateUploadTask({
          id: taskId,
          updates: { status: 'failed', errorMessage },
        }),
      );
    try {
      const response = await userService.reingestSource(
        {
          source_id: sourceId,
          ...(removeManual ? { remove_manual: true } : {}),
          ...(storeRebuild ? { store_rebuild: storeRebuild } : {}),
        },
        token,
      );
      const data = await response.json().catch(() => ({}));
      // Some chunks added by hand could not be removed (the store deleted
      // fewer, or the index could not be read): said whether the reingest was
      // queued or not, in the app's words rather than the server's.
      const warnManualLeft = () => {
        if (!data?.manual_chunks_error) return;
        const removed = data.manual_chunks_removed;
        dispatch(
          showActionToast({
            variant: 'warning',
            message:
              typeof removed === 'number' && removed > 0
                ? t('settings.sources.manualChunksSomeRemoved', {
                    count: removed,
                    formatted: formatCount(removed),
                  })
                : t('settings.sources.manualChunksNotAllRemoved'),
          }),
        );
      };
      if (!response.ok || !data?.success) {
        // A remote source's reingest is a sync: its refusals share the codes.
        const refusal = syncRefusal(t, data, {
          status: response.status,
          fallback: t('settings.sources.errors.reingest'),
        });
        fail(refusal);
        showActionError(refusal, response.status);
        // The upload row says the reingest failed; the toast, which shows one
        // result at a time, is left to the chunks that were not removed.
        warnManualLeft();
        return;
      }
      warnManualLeft();
      onChanged();
    } catch {
      showActionError(t('settings.sources.errors.reingest'));
      fail();
    }
  };

  const openTestRetrieval = (doc: Doc) => setToTest(doc);

  /**
   * Where a source's Details pencil goes: Wiki settings for a wiki (its
   * owner's), else Source settings for an editor; null for anyone else.
   */
  const settingsOpener = (doc: Doc): (() => void) | null => {
    if (!doc.id) return null;
    if (isWikiSource(doc))
      return can(doc, 'manage_settings') ? () => setWikiSettingsOf(doc) : null;
    return can(doc, 'edit') ? () => setToConfigure(doc) : null;
  };

  /**
   * The source's actions, Details first. On the card: View, Reingest (failed), Sync now,
   * Settings, Test retrieval, Convert to wiki, Share, Move to folder (anyone
   * who can see it files it in their own folders, but a team's source only in
   * the team's), Move to team… or Move to Personal…, then Delete set apart. In the opened view the same, less View and Test retrieval
   * (a button beside it), and less Sync now where it is the view's primary.
   */
  const menuOptions = (doc: Doc, place: SourceMenuPlace): MenuOption[] => {
    const wiki = isWikiSource(doc);
    const graph = isGraphSource(doc);
    // The server's allowed_actions decide every write (utils/accessUtils).
    const canEdit = can(doc, 'edit');
    const card = place === 'card';
    const options: MenuOption[] = [
      {
        icon: Info,
        label: t('settings.sources.details.action'),
        onClick: () => {
          setDetailsOf(doc);
          setDetailsOpen(true);
        },
      },
    ];

    if (card) {
      options.push({
        icon: graph ? Network : Eye,
        label: wiki
          ? t('settings.sources.wiki.view')
          : graph
            ? t('settings.sources.graphrag.view.action')
            : t('settings.sources.view'),
        onClick: () => onView(doc),
      });
    }

    if (
      canEdit &&
      !doc.vector_store_mismatch &&
      doc.ingestStatus === 'failed'
    ) {
      options.push({
        icon: ACTIONS.syncNow.icon,
        label: t('settings.sources.reingest'),
        onClick: () => void reingest(doc),
      });
    }

    if (
      canEdit &&
      doc.id &&
      canSyncSource(doc) &&
      (card || !syncNowIsPrimary(doc))
    ) {
      options.push({
        icon: ACTIONS.syncNow.icon,
        label: t('settings.sources.syncNow'),
        onClick: () => void syncNow(doc),
        disabled: doc.id === syncingId,
      });
    }

    if (doc.id && wiki) {
      // A wiki's own settings are the owner's (manage_settings).
      if (can(doc, 'manage_settings'))
        options.push({
          icon: SlidersHorizontal,
          label: t('settings.sources.editConfig'),
          onClick: () => setWikiSettingsOf(doc),
        });
    } else if (doc.id && (canEdit || can(doc, 'view_config'))) {
      // Editors edit the settings; a viewer may read them (view_config).
      options.push({
        icon: canEdit ? SlidersHorizontal : Eye,
        label: canEdit
          ? t('settings.sources.editConfig')
          : t('settings.sources.viewConfig'),
        onClick: () => setToConfigure(doc),
      });
    }

    if (card && doc.id) {
      options.push({
        icon: ACTIONS.testRetrieval.icon,
        label: t('settings.sources.testRetrieval.action'),
        onClick: () => openTestRetrieval(doc),
      });
    }

    if (
      doc.id &&
      !wiki &&
      canEdit &&
      // A blank source becomes a wiki in place; any other is copied.
      (canCopyToWiki(doc) || doc.blank) &&
      doc.ingestStatus !== 'processing' &&
      doc.ingestStatus !== 'failed'
    ) {
      options.push({
        icon: BookOpen,
        label: t('settings.sources.wiki.convert.action'),
        onClick: () => setToConvert(doc),
      });
    }

    // Owner-only unless the owner lets editors share (editors_can_share); a
    // team's source shows every member where its access comes from.
    if (doc.id && canOpenShare(doc)) {
      options.push({
        icon: Users,
        label: t('settings.sources.shareWithTeam'),
        onClick: () => setToShare(doc),
      });
    }

    if (doc.id && can(doc, 'move_folder') && canMoveToFolder(doc, inTeam)) {
      options.push({
        icon: FolderInput,
        label: t('folders.moveToFolder'),
        onClick: () => setToMove(doc),
      });
    }

    const moveOut = doc.id
      ? moveToWorkspace.menuOption(
          { ...doc, id: doc.id },
          { onMoved: () => onMovedToWorkspace?.(doc) },
        )
      : null;
    if (moveOut) options.push(moveOut);

    if (can(doc, 'delete')) {
      options.push({
        icon: ACTIONS.delete.icon,
        label: card
          ? t('settings.sources.delete')
          : t('settings.sources.deleteSource'),
        onClick: () => setToDelete(doc),
        variant: 'destructive',
      });
    }

    return options;
  };

  // Returned to ConfirmationModal: it stays pending while the delete runs
  // and keeps a failure (its message) in the dialog.
  const confirmDelete = async () => {
    if (!toDelete) return;
    const doc = toDelete;
    await onDelete(doc);
    setToDelete(null);
    onDeleted(doc);
  };

  const openSettings = detailsOf ? settingsOpener(detailsOf) : null;
  // The panel closes as the settings open over it.
  const fromDetails = (open: (() => void) | null) =>
    open
      ? () => {
          setDetailsOpen(false);
          open();
        }
      : undefined;

  const modals: ReactNode = (
    <>
      {detailsOf ? (
        <SourceDetailsPanel
          doc={detailsOf}
          open={detailsOpen}
          onOpenChange={setDetailsOpen}
          onEdit={fromDetails(openSettings)}
          // The description is edited in Source settings; a wiki has none there.
          onAddDescription={
            isWikiSource(detailsOf) ? undefined : fromDetails(openSettings)
          }
        />
      ) : null}
      {toDelete && (
        <ConfirmationModal
          message={t('settings.sources.deleteWarning', {
            interpolation: { escapeValue: false },
            name: toDelete.name,
          })}
          description={
            agentUseCount(toDelete.used_by) > 0
              ? t('settings.sources.deleteUsedBy', {
                  ...usedBySentence(t, toDelete.used_by),
                  interpolation: { escapeValue: false },
                })
              : t('settings.sources.deleteConsequence')
          }
          modalState="ACTIVE"
          setModalState={(state) => state === 'INACTIVE' && setToDelete(null)}
          handleSubmit={confirmDelete}
          error={(error) =>
            error instanceof Error && error.message
              ? error.message
              : t('settings.sources.errors.delete')
          }
          handleCancel={() => setToDelete(null)}
          submitLabel={t('settings.sources.delete')}
          variant="destructive"
        />
      )}

      {toMove?.id && (
        <MoveToFolderModal
          open
          onOpenChange={(open) => !open && setToMove(null)}
          kind="source"
          subject={{
            kind: 'items',
            ids: [toMove.id],
            name: toMove.name,
            folderId: toMove.folder_id ?? null,
          }}
          onMoved={(folderId) => onMoved?.(toMove, folderId)}
        />
      )}

      {moveToWorkspace.dialog}

      {toShare?.id && (
        <ShareToTeamModal
          resourceType="source"
          resourceId={toShare.id}
          resourceName={toShare.name}
          onClose={() => setToShare(null)}
          onMoved={() => onMovedToWorkspace?.(toShare)}
        />
      )}

      <SourceConfigModal
        modalState={toConfigure ? 'ACTIVE' : 'INACTIVE'}
        setModalState={(state) => state === 'INACTIVE' && setToConfigure(null)}
        document={toConfigure}
        onReingest={(doc, options) => void reingest(doc, options)}
        hybridAvailable={hybridAvailable}
        graphRAGAvailable={graphRAGAvailable}
        storeCapabilities={storeCapabilities}
        availableModels={availableModels}
        decision={decision}
        sourceOcr={sourceOcr}
        onEnableGraphRAG={setToGraph}
        // The source saved is passed back: another may be open by the time
        // the save lands.
        onSaved={(patch, saved) => saved.id && onPatched(saved.id, patch)}
        onSyncNow={() => toConfigure && void syncNow(toConfigure)}
        syncing={!!toConfigure?.id && toConfigure.id === syncingId}
      />

      <TestRetrievalModal
        modalState={toTest ? 'ACTIVE' : 'INACTIVE'}
        setModalState={(state) => state === 'INACTIVE' && setToTest(null)}
        document={toTest}
        hybridAvailable={hybridAvailable}
        graphRAGAvailable={graphRAGAvailable}
        storeCapabilities={storeCapabilities}
        availableModels={availableModels}
        decision={decision}
        // The open source and the list both show the saved config. The
        // source saved is passed back: another may be open by the time it lands.
        onSaved={(retrieval, saved) =>
          saved.id &&
          onPatched(saved.id, { config: { ...saved.config, retrieval } })
        }
      />

      {wikiSettingsOf && (
        <WikiSettingsModal
          document={wikiSettingsOf}
          onClose={() => setWikiSettingsOf(null)}
        />
      )}

      <ConvertToWikiModal
        modalState={toConvert ? 'ACTIVE' : 'INACTIVE'}
        setModalState={(state) => state === 'INACTIVE' && setToConvert(null)}
        document={toConvert}
        onConverted={onChanged}
      />

      <EnableGraphRAGModal
        modalState={toGraph ? 'ACTIVE' : 'INACTIVE'}
        setModalState={(state) => state === 'INACTIVE' && setToGraph(null)}
        document={toGraph}
        // The "building" badge follows SSE progress; the refresh flips the
        // source to its graph kind in the list.
        onEnabled={onChanged}
      />
    </>
  );

  return { menuOptions, openTestRetrieval, settingsOpener, syncNow, modals };
}
