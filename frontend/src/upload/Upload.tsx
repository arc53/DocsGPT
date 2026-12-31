import { connectionStatus } from '@/connectors/connectionStatus';
import { StatusTag } from '@/components/ui/status-mark';
import { ArrowRight, FileText, X } from 'lucide-react';
import { envVar } from '@/env';
import { useCallback, useEffect, useRef, useState } from 'react';
import { nanoid } from '@reduxjs/toolkit';
import type { TFunction } from 'i18next';
import { useTranslation } from 'react-i18next';
import { useDispatch, useSelector, useStore } from 'react-redux';

import type { RootState } from '../store';
import { reportAccountRefusalText } from '../api/accountRefusal';
import userService from '../api/services/userService';
import { Alert, AlertAction, AlertDescription } from '../components/ui/alert';
import { Avatar } from '../components/ui/avatar';
import { Button } from '../components/ui/button';
import { IconButton } from '../components/ui/icon-button';
import { Input } from '../components/ui/input';
import { FormField as UiFormField } from '../components/ui/form-field';
import { Textarea } from '../components/ui/textarea';
import { Modal } from '../components/ui/modal';
import { OptionCard } from '../components/ui/option-card';
import { SectionHeader } from '../components/ui/section-header';
import ConnectorIcon from '../connectors/ConnectorIcon';
import { syncTargets } from '../connectors/catalogCards';
import useConnectorLauncher from '../connectors/useConnectorLauncher';
import type { LeaveTo } from '../hooks/useLeaveGuard';
import { connectorName } from '../connectors/i18n';
import { connectionErrorMessage } from '../connectors/connectionErrors';
import {
  connectionNeedsSignIn,
  loadConnectors,
  selectConnections,
  selectConnectorCatalog,
  selectConnectorsEnabled,
  selectConnectorsLoaded,
  selectPickableConnections,
  selectWorkspaceConnectorCatalog,
} from '../connectors/connectorsSlice';
import type { AppDispatch } from '../store';
import type { ConnectorDefinition } from '../connectors/types';
import { Card } from '../components/ui/card';
import { Dropzone } from '../components/ui/dropzone';
import { ListRow, ListRows } from '../components/ui/list-row';
import { formatBytes } from '../components/artifactViewUtils';
import { ActiveState, Doc } from '../models/misc';
import { formatCount, intlLocale } from '../utils/dateTimeUtils';

import {
  selectSelectedDocs,
  selectToken,
  setSelectedDocs,
} from '../preferences/preferenceSlice';
import { reloadSourceDocs } from '../preferences/reloadSourceDocs';
import {
  IngestorDefaultConfigs,
  IngestorFormSchemas,
  getIngestorSchema,
  IngestorOption,
  UPLOAD_AND_WEB_INGESTORS,
} from '../upload/types/ingestor';
import { selectInTeam } from '../settings/workspaceAccess';
import {
  roleAtLeast,
  selectWorkspaceRoleOrNull,
} from '../workspace/workspaceSlice';
import { type DuplicateSource, duplicateSourceOf } from './duplicateSource';
import { ingestLimitMessage } from './ingestLimits';
import { addUploadTask, updateUploadTask } from './uploadSlice';

import { FormField, IngestorConfig, IngestorType } from './types/ingestor';

import { FILE_UPLOAD_ACCEPT } from '../constants/fileUpload';
import {
  getFolderName,
  getUploadPath,
  hasAcceptedExtension,
  isHiddenUpload,
} from './folderUpload';
import RetrievalOptions, {
  isPrescreenConfigValid,
  optionsToConfig,
  sourceHasFileLinks,
} from '../settings/components/RetrievalOptions';
import useNewSourceOptions from '../settings/components/useNewSourceOptions';
import useRetrievalAvailability from '../settings/components/useRetrievalAvailability';
import {
  captureWorkspace,
  type CapturedWorkspace,
  requestWorkspace,
  WORKSPACE_HEADER,
} from '../workspace/requestWorkspace';
import WebsiteFields from './WebsiteFields';
import useUploadLimits, {
  isAudioUpload,
  uploadCapFor,
  wholeMegabytes,
} from './useUploadLimits';
import useWebPageLimits, { useReseedMaxPages } from './useWebPageLimits';
import {
  defaultWebsiteDraft,
  isWebsiteDraftValid,
  nameFromUrl,
  pathPrefixFromUrl,
  type SyncFrequency,
  type WebsiteDraft,
  websiteConfig,
  websiteRefusalForCode,
} from './website';

/** Service tiles on the first step: two rows of three. */
const SERVICE_TILE_LIMIT = 6;
/**
 * The most a wiki page holds, in UTF-8 bytes: a copy of the server's
 * `MAX_WIKI_PAGE_BYTES` (agents/tools/wiki.py), which refuses a longer first
 * page with 413.
 */
const MAX_WIKI_PAGE_BYTES = 1_000_000;

/** Whether a wiki's first page is longer than a wiki page can be. */
function wikiPageTooLarge(content: unknown): boolean {
  // A UTF-16 unit is at most 3 UTF-8 bytes: most text needs no encoding.
  return (
    typeof content === 'string' &&
    content.length * 3 > MAX_WIKI_PAGE_BYTES &&
    new TextEncoder().encode(content).length > MAX_WIKI_PAGE_BYTES
  );
}

/** The source a refused add already is (409 `duplicate_source`), from the response body. */
function duplicateSourceIn(responseText: string): DuplicateSource | null {
  try {
    return duplicateSourceOf(JSON.parse(responseText));
  } catch {
    return null;
  }
}

/**
 * Why the server refused an upload or ingest: a Website, GitHub address,
 * size cap or team connection refusal `code` in the user's language, else
 * its JSON `message` or `error` sentence when it sent one, else a generic
 * line (never the HTTP status text, nor a bare code).
 *
 * @param t The translate function.
 * @param responseText The response body.
 * @param fallback The localized generic message.
 * @param status The response's HTTP status.
 * @returns The message for the upload toast.
 */
function refusalMessage(
  t: TFunction,
  responseText: string,
  fallback: string,
  status?: number,
): string {
  try {
    const data = JSON.parse(responseText) as {
      error?: unknown;
      message?: unknown;
      code?: unknown;
      repo?: unknown;
    };
    const worded = websiteRefusalForCode(t, data);
    if (worded) return worded;
    // For a path inside a GitHub repository, show the root to paste.
    if (
      data.code === 'github_branch_or_folder' &&
      typeof data.repo === 'string'
    )
      return t('modals.uploadDoc.github.branchOrFolder', {
        repo: data.repo,
        interpolation: { escapeValue: false },
      });
    // A site, repository or folder the workspace already has a source of.
    const copy = duplicateSourceOf(data);
    if (copy)
      return t('settings.sources.duplicate.message', {
        name: copy.name,
        interpolation: { escapeValue: false },
      });
    // A connector selection refused for its size, with the numbers.
    const capped = ingestLimitMessage(t, data);
    if (capped) return capped;
    return connectionErrorMessage(t, data, { status, fallback });
  } catch {
    // Not JSON (a proxy's error page): the generic line.
  }
  return fallback;
}

function Upload({
  receivedFile = [],
  setModalState,
  isOnboarding,
  renderTab = null,
  close,
  onSuccessfulUpload = () => undefined,
  selectUploadedDoc = true,
  onBrowseConnectors,
  onNavigate,
  folderId = null,
}: {
  receivedFile: File[];
  setModalState: (state: ActiveState) => void;
  isOnboarding: boolean;
  renderTab: string | null;
  close: () => void;
  /** Fires once the upload is ingested, with the id of the source it created. */
  onSuccessfulUpload?: (sourceId?: string) => void;
  /**
   * Whether a finished upload also becomes the chat's selected source. Callers
   * that only need the new source's id (the agent builder) pass ``false`` so
   * uploading never repoints the conversation the user left open.
   */
  selectUploadedDoc?: boolean;
  /**
   * Opens the Connectors page on the services that sync. Only a caller that
   * loses nothing by leaving (the Knowledge page) passes it; the dialog
   * closes first.
   */
  onBrowseConnectors?: () => void;
  /**
   * How a connect run started here leaves for a page (Open in Knowledge,
   * Try it in chat); a builder passes its leave guard's `leaveTo`. The
   * router's navigate otherwise.
   */
  onNavigate?: LeaveTo;
  /**
   * The caller's Knowledge folder the new source is filed into (Add
   * knowledge inside a folder), by upload, remote ingest or sync alike.
   */
  folderId?: string | null;
}) {
  const token = useSelector(selectToken);
  const connectorCatalog = useSelector(selectConnectorCatalog);
  const connections = useSelector(selectConnections);
  const connectorsLoaded = useSelector(selectConnectorsLoaded);
  const connectorsOn = useSelector(selectConnectorsEnabled);
  const inTeam = useSelector(selectInTeam);
  const role = useSelector(selectWorkspaceRoleOrNull);
  // A team's source reads only through an account connected for the team,
  // and only whoever connected it picks what it shares: in a team the
  // services are those the caller can pick from a team account (never their
  // own accounts, which stay in Personal, nor a teammate's).
  const pickableConnections = useSelector(selectPickableConnections);
  const workspaceCatalog = useSelector(selectWorkspaceConnectorCatalog);
  const syncCatalog = inTeam ? workspaceCatalog : connectorCatalog;
  const syncAccounts = inTeam ? pickableConnections : connections;
  // Admins connect the team's accounts on the Connectors page.
  const canConnectForTeam =
    inTeam && connectorsOn && roleAtLeast(role, 'admin');
  // Connecting a service (a "From a service" card, GitHub's private-
  // repository hand-over) goes to the connect wizard, the one flow every
  // entry point uses. This modal steps aside while it runs: a connect closes
  // it too, a cancel brings it back where it was.
  const [handedOver, setHandedOver] = useState(false);

  const [files, setfiles] = useState<File[]>(receivedFile);
  // The files the last drop turned away (over the size limit or of an
  // unaccepted type), shown under the dropzone by path. Audio is held to its
  // own cap, so the refusal says which cap turned it away.
  const [rejectedFiles, setRejectedFiles] = useState<
    { path: string; audio: boolean }[]
  >([]);
  // Hidden folder picker behind the "Or choose a whole folder" link.
  const folderInputRef = useRef<HTMLInputElement | null>(null);
  const setFolderInput = useCallback((input: HTMLInputElement | null) => {
    folderInputRef.current = input;
    // React has no prop for it; it turns the file picker into a folder picker.
    if (input) input.webkitdirectory = true;
  }, []);
  const [activeTab, setActiveTab] = useState<boolean>(true);
  const {
    value: retrievalOptions,
    setValue: setRetrievalOptions,
    reset: resetRetrievalOptions,
  } = useNewSourceOptions(token);
  const {
    graphRAGAvailable,
    hybridAvailable,
    storeCapabilities,
    availableModels,
    decision,
    sourceOcr,
  } = useRetrievalAvailability(token);
  // The Website form: its draft, schedule and link setting. The schedule
  // follows the mode (never for pages, weekly for a site) until picked, and
  // "Stay under" follows the address until typed in.
  const webLimits = useWebPageLimits();
  // The server's per-file caps, one for audio: the dropzone and the folder
  // picker turn a larger file away, and the hint and the refusal say them in
  // MB, rounded down. The audio cap is only told apart when it is the lower
  // one.
  const uploadLimits = useUploadLimits();
  const { maxFileBytes, maxAudioBytes } = uploadLimits;
  const audioCapApplies = maxAudioBytes < maxFileBytes;
  // The dropzone's maxSize is the file cap; an audio file meets its own here.
  const audioCapValidator = useCallback(
    (file: File) =>
      isAudioUpload(file) && file.size > maxAudioBytes
        ? { code: 'audio-too-large', message: 'Over the audio cap' }
        : null,
    [maxAudioBytes],
  );
  const [websiteDraft, setWebsiteDraft] = useState<WebsiteDraft>(() =>
    defaultWebsiteDraft(webLimits.defaultPages),
  );
  useReseedMaxPages(webLimits.defaultPages, setWebsiteDraft);
  const [syncFrequency, setSyncFrequency] = useState<SyncFrequency>('never');
  const [syncTouched, setSyncTouched] = useState(false);
  const [prefixTouched, setPrefixTouched] = useState(false);
  const [keepLinks, setKeepLinks] = useState(false);
  const [respectRobots, setRespectRobots] = useState(false);

  const resetWebsite = useCallback((defaultPages: number) => {
    setWebsiteDraft(defaultWebsiteDraft(defaultPages));
    setSyncFrequency('never');
    setSyncTouched(false);
    setPrefixTouched(false);
    setKeepLinks(false);
    setRespectRobots(false);
  }, []);

  const handleWebsiteChange = (next: WebsiteDraft) => {
    let draft = next;
    const firstUrl = next.urls[0] ?? '';
    if (next.pathPrefix !== websiteDraft.pathPrefix) {
      setPrefixTouched(true);
    } else if (
      !prefixTouched &&
      next.mode === 'site' &&
      (firstUrl !== websiteDraft.urls[0] || next.mode !== websiteDraft.mode)
    ) {
      draft = { ...next, pathPrefix: pathPrefixFromUrl(firstUrl) };
    }
    if (next.mode !== websiteDraft.mode && !syncTouched) {
      setSyncFrequency(next.mode === 'site' ? 'weekly' : 'never');
    }
    if (!nameTouched) {
      setIngestor((prev) => ({ ...prev, name: nameFromUrl(firstUrl) }));
    }
    setWebsiteDraft(draft);
  };

  const renderFormFields = () => {
    if (!ingestor.type) return null;
    if (ingestor.type === 'website') {
      return (
        <WebsiteFields
          draft={websiteDraft}
          onChange={handleWebsiteChange}
          maxPages={webLimits.maxPages}
          syncFrequency={syncFrequency}
          onSyncFrequencyChange={(value) => {
            setSyncTouched(true);
            setSyncFrequency(value);
          }}
          keepLinks={keepLinks}
          onKeepLinksChange={setKeepLinks}
          respectRobots={respectRobots}
          onRespectRobotsChange={setRespectRobots}
        />
      );
    }
    const ingestorSchema = getIngestorSchema(ingestor.type as IngestorType);
    if (!ingestorSchema) return null;
    return (
      <div className="flex flex-col gap-5">
        {ingestorSchema.fields.map((field: FormField) => renderField(field))}
      </div>
    );
  };

  const renderField = (field: FormField) => {
    const isRequired = field.required ?? false;
    const fieldLabel = field.labelKey ? t(field.labelKey) : field.label;
    const fieldHint = field.hintKey ? t(field.hintKey) : undefined;
    switch (field.type) {
      case 'string':
        return (
          <Input
            key={field.name}
            label={fieldLabel}
            type="text"
            name={field.name}
            value={String(
              ingestor.config[field.name as keyof typeof ingestor.config],
            )}
            onChange={(e) =>
              handleIngestorChange(
                field.name as keyof IngestorConfig['config'],
                e.target.value,
              )
            }
            required={isRequired}
          />
        );
      case 'textarea':
        return (
          <UiFormField
            key={field.name}
            label={fieldLabel}
            required={isRequired}
            hint={fieldHint}
            error={
              initialContentTooLarge && field.name === 'initial_content'
                ? t('modals.uploadDoc.fields.initialContentTooLarge')
                : undefined
            }
          >
            <Textarea
              name={field.name}
              value={String(
                ingestor.config[field.name as keyof typeof ingestor.config] ??
                  '',
              )}
              onChange={(e) =>
                handleIngestorChange(
                  field.name as keyof IngestorConfig['config'],
                  e.target.value,
                )
              }
              rows={8}
              size="lg"
            />
          </UiFormField>
        );
      case 'local_file_picker':
        return (
          <div key={field.name} className="flex flex-col gap-3">
            <Dropzone
              onDrop={onDrop}
              multiple
              accept={FILE_UPLOAD_ACCEPT}
              maxSize={maxFileBytes}
              validator={audioCapValidator}
              title={t('modals.uploadDoc.dropzoneText')}
              description={
                audioCapApplies
                  ? t('modals.uploadDoc.dropzoneHintAudioCap', {
                      size: formatCap(maxFileBytes),
                      audioSize: formatCap(maxAudioBytes),
                    })
                  : t('modals.uploadDoc.dropzoneHint', {
                      size: formatCap(maxFileBytes),
                    })
              }
              error={
                rejectionGroups.length > 1 ? (
                  <>
                    {rejectionGroups.map((group) => (
                      <span key={group.cap} className="block">
                        {rejectionLine(group)}
                      </span>
                    ))}
                  </>
                ) : rejectionGroups.length === 1 ? (
                  rejectionLine(rejectionGroups[0])
                ) : undefined
              }
            />
            {/* Dropping a folder works on the target itself; clicking it can
                only pick files, so the folder picker is a link under it. */}
            <Button
              type="button"
              variant="link"
              size="inline"
              className="self-start"
              onClick={() => folderInputRef.current?.click()}
            >
              {t('modals.uploadDoc.selectFolder')}
            </Button>
            <input
              ref={setFolderInput}
              type="file"
              multiple
              className="hidden"
              data-testid="folder-input"
              onChange={onFolderPicked}
            />
            {files.length > 0 && (
              <Card variant="outline" padding="none">
                <ListRows>
                  {files.map((file) => (
                    <ListRow
                      key={getUploadPath(file)}
                      leading={
                        <Avatar
                          aria-hidden="true"
                          size="sm"
                          shape="square"
                          variant="icon"
                        >
                          <FileText className="size-4" />
                        </Avatar>
                      }
                      title={
                        <span title={getUploadPath(file)}>
                          {getUploadPath(file)}
                        </span>
                      }
                      description={formatBytes(file.size)}
                      trailing={
                        <IconButton
                          place="row"
                          variant="ghost-destructive"
                          icon={X}
                          label={t('modals.uploadDoc.removeFile', {
                            name: getUploadPath(file),
                            // React escapes the text; i18next must not too.
                            interpolation: { escapeValue: false },
                          })}
                          onClick={() => removeFile(file)}
                        />
                      }
                    />
                  ))}
                </ListRows>
              </Card>
            )}
          </div>
        );
      default:
        return null;
    }
  };

  // New unified ingestor state
  const [ingestor, setIngestor] = useState<IngestorConfig>(() => ({
    type: null,
    name: '',
    config: {},
  }));
  const [nameTouched, setNameTouched] = useState(false);
  // A first page the server would refuse is the field's error, and Create
  // waits until it is shorter.
  const initialContentTooLarge =
    ingestor.type === 'wiki' &&
    wikiPageTooLarge(ingestor.config.initial_content);

  const { t, i18n } = useTranslation();
  const formatCap = (bytes: number) =>
    formatCount(wholeMegabytes(bytes), i18n.language);
  // The refused files, one line per cap that turned them away.
  const rejectionGroups = [
    {
      cap: maxFileBytes,
      files: rejectedFiles.filter((f) => !(audioCapApplies && f.audio)),
    },
    {
      cap: maxAudioBytes,
      files: rejectedFiles.filter((f) => audioCapApplies && f.audio),
    },
  ].filter((group) => group.files.length > 0);
  const rejectionLine = (group: (typeof rejectionGroups)[number]) =>
    t('modals.uploadDoc.filesRejected', {
      files: new Intl.ListFormat(intlLocale(i18n.language), {
        type: 'conjunction',
      }).format(group.files.map((f) => f.path)),
      size: formatCap(group.cap),
      // React escapes the text; i18next must not do it twice.
      interpolation: { escapeValue: false },
    });
  const dispatch = useDispatch<AppDispatch>();
  const store = useStore<RootState>();

  useEffect(() => {
    if (!connectorsLoaded) dispatch(loadConnectors({ token }));
  }, [connectorsLoaded, dispatch, token]);

  const ingestorOptions: IngestorOption[] = IngestorFormSchemas.map(
    (schema) => ({
      label: schema.label,
      value: schema.key,
      icon: schema.icon,
      heading: schema.heading,
    }),
  );

  const resetUploaderState = useCallback(() => {
    setIngestor({ type: null, name: '', config: {} });
    setfiles([]);
    setRejectedFiles([]);
    resetRetrievalOptions();
    setNameTouched(false);
    resetWebsite(webLimits.defaultPages);
  }, [resetRetrievalOptions, resetWebsite, webLimits.defaultPages]);

  const handleTaskFailure = useCallback(
    (
      clientTaskId: string,
      errorMessage?: string,
      duplicateOf?: DuplicateSource | null,
    ) => {
      dispatch(
        updateUploadTask({
          id: clientTaskId,
          updates: {
            status: 'failed',
            errorMessage: errorMessage,
            // The card offers to open or sync the source it already is.
            ...(duplicateOf ? { duplicateOf } : {}),
          },
        }),
      );
    },
    [dispatch],
  );

  /**
   * Re-read the source list into the store so a new source is pickable. A
   * list read for a workspace the app has left is not applied.
   *
   * @param workspace The workspace the upload started in; now when left out.
   * @returns The list, or null once the app has left that workspace.
   */
  const refreshSourceDocs = useCallback(
    async (workspace: CapturedWorkspace = captureWorkspace()) => {
      const docs = await dispatch(reloadSourceDocs(token));
      return workspace.isCurrent() ? docs : null;
    },
    [dispatch, token],
  );

  /**
   * Finish an upload that never got an ingest task (the wiki source is created
   * synchronously). The list still has to be refreshed, or the caller selects
   * an id no picker can render.
   */
  const finishUntrackedUpload = useCallback(
    (sourceId?: string) => {
      refreshSourceDocs()
        .catch((err) => {
          console.error('Post-upload source-list refresh failed:', err);
        })
        .finally(() => onSuccessfulUpload?.(sourceId));
    },
    [onSuccessfulUpload, refreshSourceDocs],
  );

  /**
   * Wait for the source.ingest.* SSE pipeline to flip this task into a
   * terminal state, then run the post-completion side effects: refresh
   * the global source list, auto-select the new doc, and fire the
   * caller's ``onSuccessfulUpload`` hook. The slice's extraReducer
   * (uploadSlice.ts) is the sole driver of the task's status; we only
   * subscribe so the side effects can fire after the modal has closed.
   */
  const trackTraining = useCallback(
    (
      clientTaskId: string,
      knownSourceId?: string,
      batch?: ReadonlySet<string>,
    ) => {
      let handled = false;
      // The new source joins the selection of the workspace it was made in.
      const workspace = captureWorkspace();

      const handleTerminal = (
        status: 'completed' | 'failed',
        sourceId?: string,
      ) => {
        if (handled) return;
        handled = true;
        if (status !== 'completed') return;
        refreshSourceDocs(workspace)
          .then((docs) => {
            if (selectUploadedDoc && Array.isArray(docs) && sourceId) {
              // Match the id this upload returned. Diffing against the list as
              // it looked before would pick up any source that appeared
              // meanwhile — another upload finishing, or a new team share.
              const newDoc = docs.find((doc: Doc) => doc.id === sourceId);
              if (newDoc) {
                // Read the selection as it is now: several sources of one
                // sync finish one after another, each after the last one's
                // change. A single earlier selection is replaced; otherwise,
                // or when it came from the same sync, the new doc is added.
                const current = selectSelectedDocs(store.getState()) ?? [];
                const replace =
                  current.length === 1 && !batch?.has(current[0].id ?? '');
                dispatch(
                  setSelectedDocs(
                    replace
                      ? [newDoc]
                      : [
                          ...current.filter((doc) => doc.id !== newDoc.id),
                          newDoc,
                        ],
                  ),
                );
              }
            }
            onSuccessfulUpload?.(sourceId);
          })
          .catch((err) => {
            console.error(
              'SSE-driven post-completion source-list refresh failed:',
              err,
            );
          });
      };

      const check = () => {
        const state = store.getState();
        const task = state.upload.tasks.find((t) => t.id === clientTaskId);
        if (task?.status === 'completed' || task?.status === 'failed') {
          handleTerminal(task.status, task.sourceId);
          return true;
        }
        // Recover from the race where the terminal SSE landed before
        // ``xhr.onload`` populated ``task.sourceId`` — the slice
        // silently drops such events (no task to match by sourceId).
        // A synced source's task only exists once its ingest reports, so
        // its id is known up front. Mirrors ConnectorTree/FileTree's
        // ``recentEvents`` walk.
        const sourceId = task?.sourceId ?? knownSourceId;
        if (sourceId) {
          for (const event of state.notifications.recentEvents) {
            if (event.scope?.id !== sourceId) continue;
            if (event.type === 'source.ingest.completed') {
              handleTerminal('completed', sourceId);
              return true;
            }
            if (event.type === 'source.ingest.failed') {
              handleTerminal('failed');
              return true;
            }
          }
        }
        return false;
      };

      if (check()) return;
      const MAX_WAIT_MS = 5 * 60_000;
      let unsubscribe: (() => void) | null = null;
      const timer = window.setTimeout(() => {
        unsubscribe?.();
        if (!handled) {
          handled = true;
          console.warn(
            'trackTraining: timed out waiting for terminal SSE',
            clientTaskId,
          );
          dispatch(
            updateUploadTask({
              id: clientTaskId,
              updates: {
                status: 'failed',
                errorMessage:
                  'Timed out waiting for ingest completion. The ingest may still be running — please refresh to check.',
              },
            }),
          );
        }
      }, MAX_WAIT_MS);
      unsubscribe = store.subscribe(() => {
        if (check()) {
          window.clearTimeout(timer);
          unsubscribe?.();
        }
      });
    },
    [dispatch, onSuccessfulUpload, refreshSourceDocs, selectUploadedDoc, store],
  );

  // A service connected from a "From a service" card syncs like an upload
  // ingests: its sources are tracked the same way, so the list refreshes once
  // each is ingested. Their ingest tasks are keyed by source id.
  const { launch, modals: connectModals } = useConnectorLauncher({
    onConnected: () => close(),
    onCancel: () => setHandedOver(false),
    onNavigate,
    folderId,
    onSynced: (sourceIds) => {
      const batch = new Set(sourceIds);
      sourceIds.forEach((sourceId) => trackTraining(sourceId, sourceId, batch));
    },
  });

  /** The picked files, kept in the local-file ingestor's config too. */
  const setPickedFiles = useCallback(
    (next: File[]) => {
      setfiles(next);
      if (ingestor.type === 'local_file') {
        setIngestor((prevState) => ({
          ...prevState,
          config: { ...prevState.config, files: next },
        }));
      }
    },
    [ingestor.type],
  );

  const removeFile = (file: File) => {
    const path = getUploadPath(file);
    setPickedFiles(files.filter((f) => getUploadPath(f) !== path));
  };

  const onDrop = useCallback(
    // Rejections come from the dropzone or from onFolderPicked below.
    (pickedFiles: File[], rejections: { file: File }[] = []) => {
      // A folder brings its hidden files (.git, .DS_Store) along. The worker
      // skips them anyway, so leave them out without listing them as rejected.
      const acceptedFiles = pickedFiles.filter((file) => !isHiddenUpload(file));
      // A new pick adds to the list. A path picked again replaces its file
      // in place (Map.set keeps the first position).
      const byPath = new Map(files.map((file) => [getUploadPath(file), file]));
      acceptedFiles.forEach((file) => byPath.set(getUploadPath(file), file));
      const merged = Array.from(byPath.values());
      setPickedFiles(merged);
      setRejectedFiles(
        rejections
          .filter((rejection) => !isHiddenUpload(rejection.file))
          .map((rejection) => ({
            path: getUploadPath(rejection.file),
            audio: isAudioUpload(rejection.file),
          })),
      );
      // An untouched name follows the list's first file, not the latest pick.
      const firstFile = merged[0];
      const pickedName = firstFile
        ? (getFolderName(firstFile) ?? firstFile.name)
        : undefined;
      if (!nameTouched && pickedName) {
        setIngestor((prev) => ({ ...prev, name: pickedName }));
      }
    },
    [files, nameTouched, setPickedFiles],
  );

  // The folder picker applies no filter, so check type and size here the way
  // the dropzone does for a drop.
  const onFolderPicked = (event: React.ChangeEvent<HTMLInputElement>) => {
    const picked = Array.from(event.target.files ?? []);
    // Let the same folder be picked again.
    event.target.value = '';
    const accepted: File[] = [];
    const rejections: { file: File }[] = [];
    picked.forEach((file) => {
      if (
        hasAcceptedExtension(file, FILE_UPLOAD_ACCEPT) &&
        file.size <= uploadCapFor(file, uploadLimits)
      )
        accepted.push(file);
      else rejections.push({ file });
    });
    onDrop(accepted, rejections);
  };

  // Both pickers check against the default caps until /api/config answers,
  // and a folder drop still being read finishes on the caps and the list it
  // started with. So every change to the list or the caps checks the list
  // again: files now over their cap leave it and join the refusal, once.
  useEffect(() => {
    const over = files.filter(
      (file) => file.size > uploadCapFor(file, { maxFileBytes, maxAudioBytes }),
    );
    if (over.length === 0) return;
    setPickedFiles(files.filter((file) => !over.includes(file)));
    setRejectedFiles((prev) => {
      const named = new Set(prev.map((entry) => entry.path));
      const added = over
        .map((file) => ({
          path: getUploadPath(file),
          audio: isAudioUpload(file),
        }))
        .filter((entry) => {
          if (named.has(entry.path)) return false;
          named.add(entry.path);
          return true;
        });
      return added.length > 0 ? [...prev, ...added] : prev;
    });
  }, [files, maxFileBytes, maxAudioBytes, setPickedFiles]);

  const uploadFile = (clientTaskId: string) => {
    const formData = new FormData();
    files.forEach((file) => {
      // Sent with its path inside the folder, so the source keeps the tree.
      formData.append('file', file, getUploadPath(file));
    });

    formData.append('name', ingestor.name);
    formData.append('user', 'local');
    formData.append(
      'config',
      JSON.stringify(optionsToConfig(retrievalOptions)),
    );
    if (folderId) formData.append('folder_id', folderId);

    const apiHost = envVar('VITE_API_HOST');
    // The source is created in the workspace the upload started in.
    const workspace = requestWorkspace();
    const xhr = new XMLHttpRequest();

    dispatch(
      updateUploadTask({
        id: clientTaskId,
        updates: { status: 'uploading', progress: 0 },
      }),
    );

    xhr.upload.addEventListener('progress', (event) => {
      if (!event.lengthComputable) return;
      const progressPercentage = Number(
        ((event.loaded / event.total) * 100).toFixed(2),
      );
      dispatch(
        updateUploadTask({
          id: clientTaskId,
          updates: { progress: progressPercentage },
        }),
      );
    });

    xhr.onload = () => {
      if (xhr.status >= 200 && xhr.status < 300) {
        try {
          const parsed = JSON.parse(xhr.responseText) as {
            task_id?: string;
            source_id?: string;
          };
          if (parsed.task_id) {
            dispatch(
              updateUploadTask({
                id: clientTaskId,
                updates: {
                  taskId: parsed.task_id,
                  sourceId: parsed.source_id,
                  status: 'training',
                  progress: 0,
                },
              }),
            );
            trackTraining(clientTaskId);
          } else {
            dispatch(
              updateUploadTask({
                id: clientTaskId,
                updates: { status: 'completed', progress: 100 },
              }),
            );
            finishUntrackedUpload(parsed.source_id);
          }
        } catch (error) {
          handleTaskFailure(clientTaskId);
        }
      } else {
        reportAccountRefusalText(xhr.status, xhr.responseText);
        handleTaskFailure(
          clientTaskId,
          refusalMessage(
            t,
            xhr.responseText,
            t('common.actionFailed'),
            xhr.status,
          ),
        );
      }
    };

    xhr.onerror = () => {
      handleTaskFailure(clientTaskId);
    };

    xhr.open('POST', `${apiHost}/api/upload`);
    xhr.setRequestHeader('Authorization', `Bearer ${token}`);
    xhr.setRequestHeader(WORKSPACE_HEADER, workspace);
    xhr.setRequestHeader('Idempotency-Key', clientTaskId);
    xhr.send(formData);
  };

  const uploadRemote = (clientTaskId: string) => {
    if (!ingestor.type) {
      handleTaskFailure(clientTaskId);
      return;
    }

    const formData = new FormData();
    formData.append('name', ingestor.name);
    formData.append('user', 'local');
    formData.append('source', ingestor.type as string);
    formData.append(
      'config',
      JSON.stringify(optionsToConfig(retrievalOptions)),
    );
    if (folderId) formData.append('folder_id', folderId);

    if (ingestor.type === 'website') {
      formData.append(
        'data',
        JSON.stringify(websiteConfig(websiteDraft, keepLinks, respectRobots)),
      );
      formData.append('sync_frequency', syncFrequency);
    } else {
      formData.append('data', JSON.stringify(ingestor.config));
    }

    const apiHost: string = envVar('VITE_API_HOST');
    // Local files go through uploadFile; everything else is fetched remotely.
    const endpoint = `${apiHost}/api/remote`;
    // The source is created in the workspace the ingest started in.
    const workspace = requestWorkspace();

    const xhr = new XMLHttpRequest();

    dispatch(
      updateUploadTask({
        id: clientTaskId,
        updates: { status: 'uploading', progress: 0 },
      }),
    );

    xhr.upload.addEventListener('progress', (event: ProgressEvent) => {
      if (!event.lengthComputable) return;
      const progressPercentage = Number(
        ((event.loaded / event.total) * 100).toFixed(2),
      );
      dispatch(
        updateUploadTask({
          id: clientTaskId,
          updates: { progress: progressPercentage },
        }),
      );
    });

    xhr.onload = () => {
      if (xhr.status >= 200 && xhr.status < 300) {
        try {
          const response = JSON.parse(xhr.responseText) as {
            task_id?: string;
            source_id?: string;
          };
          if (response.task_id) {
            dispatch(
              updateUploadTask({
                id: clientTaskId,
                updates: {
                  taskId: response.task_id,
                  sourceId: response.source_id,
                  status: 'training',
                  progress: 0,
                },
              }),
            );
            trackTraining(clientTaskId);
          } else {
            dispatch(
              updateUploadTask({
                id: clientTaskId,
                updates: { status: 'completed', progress: 100 },
              }),
            );
            finishUntrackedUpload(response.source_id);
          }
        } catch (error) {
          handleTaskFailure(clientTaskId);
        }
      } else {
        reportAccountRefusalText(xhr.status, xhr.responseText);
        handleTaskFailure(
          clientTaskId,
          refusalMessage(
            t,
            xhr.responseText,
            t('common.actionFailed'),
            xhr.status,
          ),
          duplicateSourceIn(xhr.responseText),
        );
      }
    };

    xhr.onerror = () => {
      handleTaskFailure(clientTaskId);
    };

    xhr.open('POST', endpoint);
    xhr.setRequestHeader('Authorization', `Bearer ${token}`);
    xhr.setRequestHeader(WORKSPACE_HEADER, workspace);
    xhr.setRequestHeader('Idempotency-Key', clientTaskId);
    xhr.send(formData);
  };

  const createWiki = (clientTaskId: string) => {
    dispatch(
      updateUploadTask({
        id: clientTaskId,
        updates: { status: 'training', progress: 0 },
      }),
    );
    userService
      .createWiki(
        {
          name: ingestor.name,
          initial_content: String(ingestor.config.initial_content ?? ''),
          ...(folderId ? { folder_id: folderId } : {}),
        },
        token,
      )
      .then(async (response) => {
        // A proxy's 413 may not be JSON; the server's is in English.
        if (response.status === 413) {
          handleTaskFailure(
            clientTaskId,
            t('modals.uploadDoc.fields.initialContentTooLarge'),
          );
          return;
        }
        const data = await response.json();
        if (!data?.success) {
          handleTaskFailure(clientTaskId, data?.message);
          return;
        }
        dispatch(
          updateUploadTask({
            id: clientTaskId,
            updates: {
              sourceId: data.source_id,
              status: 'completed',
              progress: 100,
            },
          }),
        );
        finishUntrackedUpload(data.source_id);
      })
      .catch(() => handleTaskFailure(clientTaskId));
  };

  const handleClose = useCallback(() => {
    resetUploaderState();
    setModalState('INACTIVE');
    close();
  }, [close, resetUploaderState, setModalState]);

  const handleUpload = () => {
    if (!ingestor.type) return;

    const ingestorSchemaForUpload = getIngestorSchema(
      ingestor.type as IngestorType,
    );
    if (!ingestorSchemaForUpload) return;

    const schema: FormField[] = ingestorSchemaForUpload.fields;
    const hasLocalFilePicker = schema.some(
      (field: FormField) => field.type === 'local_file_picker',
    );

    const displayName =
      ingestor.name?.trim() || files[0]?.name || t('modals.uploadDoc.label');

    const clientTaskId = nanoid();

    dispatch(
      addUploadTask({
        id: clientTaskId,
        fileName: displayName,
        progress: 0,
        status: 'preparing',
      }),
    );

    if (ingestor.type === 'wiki') {
      createWiki(clientTaskId);
    } else if (hasLocalFilePicker) {
      uploadFile(clientTaskId);
    } else {
      uploadRemote(clientTaskId);
    }

    handleClose();
  };

  const isUploadDisabled = (): boolean => {
    if (!activeTab) return true;

    if (!ingestor.name?.trim()) {
      return true;
    }

    // Block submit on an incoherent prescreen config; the backend rejects it.
    if (!isPrescreenConfigValid(retrievalOptions)) return true;

    if (!ingestor.type) return true;
    if (ingestor.type === 'website')
      return !isWebsiteDraftValid(websiteDraft, webLimits.maxPages);
    if (initialContentTooLarge) return true;
    const schema = getIngestorSchema(ingestor.type);
    if (!schema) return true;
    return schema.fields.some((field: FormField) => {
      if (field.type === 'local_file_picker') return files.length === 0;
      if (!field.required) return false;
      const value = ingestor.config[field.name];
      return typeof value === 'string' && !value.trim();
    });
  };
  const handleIngestorChange = (
    key: keyof IngestorConfig['config'],
    value: string | number | boolean,
  ) => {
    setIngestor((prevState) => ({
      ...prevState,
      config: {
        ...prevState.config,
        [key]: value,
      },
    }));
  };
  const handleIngestorTypeChange = (type: IngestorType | null) => {
    if (type === null) {
      setIngestor({
        type: null,
        name: '',
        config: {},
      });
      setfiles([]);
      setRejectedFiles([]);
      setNameTouched(false);
      return;
    }

    const defaultConfig = IngestorDefaultConfigs[type];
    setIngestor({
      type,
      name: defaultConfig.name,
      config: defaultConfig.config,
    });
    setNameTouched(false);
    resetWebsite(webLimits.defaultPages);

    // Clear files if switching away from local_file
    if (type !== 'local_file') {
      setfiles([]);
      setRejectedFiles([]);
    }
  };

  /** The service's accounts that can sync, and those that need signing in. */
  const accountsOf = (key: string) => {
    const own = syncAccounts.filter((c) => c.connector_key === key);
    return {
      connected: own.filter((c) => c.status === 'connected'),
      broken: own.filter(connectionNeedsSignIn),
    };
  };

  /** The short state line under a service's name, when it has one. */
  const serviceStatus = (key: string) => {
    const { connected, broken } = accountsOf(key);
    if (connected.length > 0) return connectionStatus(t, 'connected');
    if (broken.length > 0) return connectionStatus(t, 'reconnect_needed');
    return undefined;
  };

  // "From a service": the services that sync into Knowledge, in the
  // Connectors page's order, each opening the connect wizard in place. A
  // team lists only those with a team account the caller picks from.
  const syncServices = connectorsOn
    ? syncTargets(syncCatalog).filter(
        ({ target }) => !inTeam || !!serviceStatus(target.key),
      )
    : [];
  // GitHub is listed once, here. Where it cannot be connected it still reads
  // a public repository by URL, so it stays as that form.
  const githubListed = syncServices.some(
    ({ card, target }) => card.key === 'github' || target.key === 'github',
  );

  const openService = (target: ConnectorDefinition) => {
    const { connected, broken } = accountsOf(target.key);
    if (
      connected.length === 0 &&
      broken.length === 0 &&
      target.key === 'github'
    ) {
      // No account: the public repository form, which offers the connect.
      handleIngestorTypeChange('github');
      return;
    }
    setHandedOver(true);
    // In a team the wizard works on the team's accounts (and asks among
    // those the caller picks from), never the caller's own.
    const owner = inTeam ? ({ owner: 'team' } as const) : {};
    if (connected.length > 0) {
      // Opened to add knowledge: an account already connected goes straight
      // to what to sync. With several, the wizard asks which one.
      launch(
        target,
        connected.length === 1
          ? {
              mode: 'sync',
              connectionId: connected[0].id,
              purpose: 'knowledge',
              ...owner,
            }
          : { mode: 'sync', purpose: 'knowledge', ...owner },
      );
    } else if (broken.length > 0) {
      // Repair the account that stopped rather than add a second one.
      launch(target, {
        mode: 'reconnect',
        connectionId: broken[0].id,
        purpose: 'knowledge',
        ...owner,
      });
    } else {
      launch(target, { purpose: 'knowledge' });
    }
  };

  // Two rows at most. A service with an account (connected or needing
  // sign-in) is always shown; the rest fill up to the cap, and "Browse all
  // connectors" leads to everything else.
  const serviceRoom = Math.max(
    0,
    SERVICE_TILE_LIMIT -
      (githubListed ? 0 : 1) -
      syncServices.filter(({ target }) => serviceStatus(target.key)).length,
  );
  let unlinkedShown = 0;
  const visibleServices = syncServices.filter(({ target }) => {
    if (serviceStatus(target.key)) return true;
    unlinkedShown += 1;
    return unlinkedShown <= serviceRoom;
  });

  const renderServices = () => (
    <section className="flex flex-col gap-3">
      <SectionHeader
        as="h3"
        size="sm"
        title={t('modals.uploadDoc.fromService')}
      />
      <div className="grid w-full grid-cols-1 gap-4 sm:grid-cols-2 md:grid-cols-3">
        {visibleServices.map(({ card, target }) => (
          <OptionCard
            key={card.key}
            icon={<ConnectorIcon icon={card.icon} className="text-current" />}
            title={connectorName(t, card)}
            status={
              serviceStatus(target.key) && (
                <StatusTag {...serviceStatus(target.key)!} focusable={false} />
              )
            }
            onClick={() => openService(target)}
          />
        ))}
        {!githubListed && (
          <OptionCard
            icon={<ConnectorIcon icon="github" className="text-current" />}
            title={t('modals.uploadDoc.ingestors.github.label')}
            onClick={() => handleIngestorTypeChange('github')}
          />
        )}
      </div>
      {onBrowseConnectors && (!inTeam || canConnectForTeam) && (
        <Button
          type="button"
          variant="link"
          size="inline"
          className="self-start"
          onClick={() => {
            handleClose();
            onBrowseConnectors();
          }}
        >
          {inTeam
            ? t('settings.connectors.team.connectForTeam')
            : t('settings.connectors.browseAll')}
          <ArrowRight />
        </Button>
      )}
    </section>
  );

  const renderIngestorSelection = () => {
    const options = UPLOAD_AND_WEB_INGESTORS.map((type) =>
      ingestorOptions.find((o) => o.value === type),
    ).filter((option): option is IngestorOption => !!option);
    return (
      <div className="grid w-full grid-cols-1 gap-4 sm:grid-cols-2 md:grid-cols-3">
        {options.map((option) => {
          const Icon = option.icon;
          return (
            <OptionCard
              key={option.value}
              icon={Icon ? <Icon /> : null}
              title={t(`modals.uploadDoc.ingestors.${option.value}.label`)}
              onClick={() => handleIngestorTypeChange(option.value)}
            />
          );
        })}
      </div>
    );
  };

  // The GitHub form reads public repositories by URL with no account (it
  // opens only while no account is connected). A private one needs the
  // user's own GitHub connection: hand over to the connect wizard. Not in a
  // team, where it would connect the caller's own account, which a team's
  // source can't read through.
  const githubConnector =
    connectorsOn && !inTeam
      ? connectorCatalog.find((c) => c.key === 'github' && c.available)
      : undefined;
  const renderGitHubHandOver = () =>
    githubConnector ? (
      <Alert variant="info" role="note">
        <AlertDescription>
          <p>
            {t('modals.uploadDoc.github.privateHint')}{' '}
            <AlertAction
              onClick={() => {
                setHandedOver(true);
                launch(githubConnector, { purpose: 'knowledge' });
              }}
            >
              {t('modals.uploadDoc.github.connect')}
            </AlertAction>
          </p>
        </AlertDescription>
      </Alert>
    ) : null;

  if (handedOver) return <>{connectModals}</>;

  return (
    <Modal
      longForm
      open={true}
      onOpenChange={(o) => !o && handleClose()}
      title={
        ingestor.type
          ? t(`modals.uploadDoc.ingestors.${ingestor.type}.heading`)
          : t('modals.uploadDoc.selectSource')
      }
      onBack={ingestor.type ? () => handleIngestorTypeChange(null) : undefined}
      footer={
        activeTab && ingestor.type ? (
          <Button
            place="footer"
            type="button"
            onClick={handleUpload}
            disabled={isUploadDisabled()}
          >
            {t('modals.uploadDoc.train')}
          </Button>
        ) : undefined
      }
      size="lg"
    >
      <div className="flex w-full flex-col gap-6">
        {activeTab && (
          <>
            {!ingestor.type && (
              <>
                {renderIngestorSelection()}
                {renderServices()}
              </>
            )}
            {ingestor.type && (
              <div className="flex flex-col gap-5">
                <Input
                  type="text"
                  value={ingestor.name}
                  onChange={(e) => {
                    setNameTouched(true);
                    setIngestor((prevState) => ({
                      ...prevState,
                      name: e.target.value,
                    }));
                  }}
                  label={t('modals.uploadDoc.name')}
                  required={true}
                  className="w-full"
                />
                {renderFormFields()}
                {ingestor.type === 'github' && renderGitHubHandOver()}
                {ingestor.type !== 'wiki' && (
                  <RetrievalOptions
                    value={retrievalOptions}
                    onChange={setRetrievalOptions}
                    hybridAvailable={hybridAvailable}
                    graphRAGAvailable={graphRAGAvailable}
                    storeCapabilities={storeCapabilities}
                    availableModels={availableModels}
                    decision={decision}
                    variant="create"
                    linksAvailable={sourceHasFileLinks(ingestor.type)}
                    // Uploaded files may be scans; a website or a repo is not.
                    sourceOcr={
                      ingestor.type === 'local_file' ? sourceOcr : 'off'
                    }
                  />
                )}
              </div>
            )}
          </>
        )}
      </div>
    </Modal>
  );
}

export default Upload;
