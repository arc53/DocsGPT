import { useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useSelector } from 'react-redux';

import userService from '../api/services/userService';
import ViewOnlyNotice from '../components/ViewOnlyNotice';
import { Alert, AlertDescription } from '../components/ui/alert';
import { Button } from '../components/ui/button';
import { Checkbox } from '../components/ui/checkbox';
import { Label } from '../components/ui/label';
import { Modal, ModalActions } from '../components/ui/modal';
import { SettingRows } from '../components/ui/setting-row';
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from '../components/ui/tooltip';
import { ActiveState, Doc } from '../models/misc';
import type { Model } from '../models/types';
import { cn, focusRing } from '../lib/utils';
import { selectToken } from '../preferences/preferenceSlice';
import {
  type SyncFrequency,
  websiteRefusal,
  websiteRefusalForCode,
} from '../upload/website';
import {
  connectionErrorCode,
  connectionErrorMessage,
} from '../connectors/connectionErrors';
import { can } from '../utils/accessUtils';
import { formatCount } from '../utils/dateTimeUtils';
import { lastSyncedAt } from './sourceDetails';
import SourceDetailsFields, {
  type SourceDetails,
  sourceDetailsChanges,
} from './SourceDetailsFields';
import { canSyncSource } from './sourceKinds';
import { useCanChangeSyncSchedule } from './sourceSyncPause';
import WebsiteSettingsFields, {
  ScheduleRow,
  useWebsiteSettings,
} from './WebsiteSettingsFields';

import RetrievalOptions, {
  chunkingChanged,
  configToOptions,
  type DecisionFeatures,
  NO_DECISION_FEATURES,
  isPrescreenConfigValid,
  optionsToConfig,
  type RetrievalOptionsValue,
  type StoreCapabilities,
  type SourceOcrMode,
  sourceHasFileLinks,
  sourceReadsFiles,
} from './components/RetrievalOptions';

/** A source's chunks added by hand: all of them, and those with no file in its tree. */
interface ManualChunkCounts {
  total: number;
  unattached: number;
}

/** The counts in a config save's answer (`manual_chunks`), or null when it has none. */
function manualChunkCounts(value: unknown): ManualChunkCounts | null {
  if (!value || typeof value !== 'object') return null;
  const { total, unattached } = value as Record<string, unknown>;
  if (typeof total !== 'number') return null;
  return {
    total,
    unattached: typeof unattached === 'number' ? unattached : 0,
  };
}

/**
 * The line under "Also remove N chunks added by hand": unticked they stay,
 * and how many of them no current file holds.
 */
function removeManualHint(
  counts: ManualChunkCounts,
  t: (key: string, options?: Record<string, unknown>) => string,
): string {
  const keep = t('settings.sources.configModal.removeManualChunksHint', {
    count: counts.total,
  });
  if (counts.unattached <= 0) return keep;
  const loose =
    counts.unattached >= counts.total
      ? t('settings.sources.configModal.removeManualChunksAllUnattached', {
          count: counts.total,
        })
      : t('settings.sources.configModal.removeManualChunksUnattached', {
          count: counts.unattached,
          formatted: formatCount(counts.unattached),
        });
  return `${keep} ${loose}`;
}

interface SourceConfigModalProps {
  modalState: ActiveState;
  setModalState: (state: ActiveState) => void;
  document: Doc | null;
  // Fired after a save that flips requires_reingest, when the user confirms
  // the re-ingest. Reuses the existing Sources.tsx reingest action.
  onReingest: (document: Doc, options?: { removeManual?: boolean }) => void;
  hybridAvailable?: boolean;
  graphRAGAvailable?: boolean;
  // The vector store's capabilities (see RetrievalOptions).
  storeCapabilities?: StoreCapabilities;
  availableModels?: Model[];
  // The decision-model controls the operator turned on (/api/config).
  decision?: DecisionFeatures;
  // What OCR is on this deployment (/api/config), for the "Read scanned
  // pages and images" switch of a source that reads files.
  sourceOcr?: SourceOcrMode;
  // Switching the retriever to graphrag on a non-graphrag source can't go
  // through the config PATCH (the backend blocks kind→graphrag); the parent
  // routes it through EnableGraphRAGModal instead.
  onEnableGraphRAG: (document: Doc) => void;
  /**
   * Called after a save with what changed on the source (its schedule, its
   * config) and the source saved, so the list and the open view update in
   * place. Another source may be open by the time a save lands.
   */
  onSaved?: (patch: Partial<Doc>, source: Doc) => void;
  /** Starts a sync; offered in the footer of a website or synced source. */
  onSyncNow?: () => void;
  /** A sync of this source is still running (its open view waits for it). */
  syncing?: boolean;
}

/**
 * Source settings: one dialog per source. Its first section follows the
 * kind: a website's pages, skips, Keep links and schedule; a synced source's
 * schedule ("Keep up to date"); nothing for an upload. Retrieval, Filtering
 * and Chunking follow. A website or synced source runs Sync now from the
 * footer. Without `edit` it is read-only, and the first section is left out.
 */

export default function SourceConfigModal({
  modalState,
  setModalState,
  document,
  onReingest,
  hybridAvailable = false,
  graphRAGAvailable = false,
  storeCapabilities,
  availableModels = [],
  decision = NO_DECISION_FEATURES,
  sourceOcr = 'off',
  onEnableGraphRAG,
  onSaved,
  onSyncNow,
  syncing = false,
}: SourceConfigModalProps) {
  const { t } = useTranslation();
  const token = useSelector(selectToken);

  // Without `edit` (a viewer opening View config) the form is read-only; the
  // backend rejects a write with 403 anyway.
  const isReadOnly = !!document && !can(document, 'edit');
  const open = modalState === 'ACTIVE';
  // The first section, by kind (editors only).
  const section: 'website' | 'schedule' | null =
    !document || isReadOnly
      ? null
      : document.website && document.id
        ? 'website'
        : canSyncSource(document)
          ? 'schedule'
          : null;
  const website = useWebsiteSettings(
    document?.id ?? '',
    open && section === 'website',
  );
  // A team account's source: Editors sync it, only Admins set how often.
  const canChangeSchedule = useCanChangeSyncSchedule(document);
  const savedSchedule = (document?.syncFrequency || 'never') as SyncFrequency;
  const [schedule, setSchedule] = useState<SyncFrequency>(savedSchedule);

  // Its name and description, saved through PATCH /api/sources/<id>. The
  // baseline moves on with each details save, so a retry after a later step
  // failed compares with what the source is called now.
  const [savedDetails, setSavedDetails] = useState<SourceDetails>(() => ({
    name: document?.name ?? '',
    description: document?.description ?? '',
  }));
  const [details, setDetails] = useState<SourceDetails>(savedDetails);
  const detailsChanges = sourceDetailsChanges(savedDetails, details);
  const detailsChanged = Object.keys(detailsChanges).length > 0;
  const nameMissing = !details.name.trim();

  const [initial, setInitial] = useState<RetrievalOptionsValue>(() =>
    configToOptions(document?.config),
  );
  const [options, setOptions] = useState<RetrievalOptionsValue>(() =>
    configToOptions(document?.config),
  );
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // Set after a successful save that calls for a re-ingest, to what it is
  // for: changed chunking, or OCR turned back on for an upload whose scans
  // were left out (nothing syncs an upload). Gates the prompt.
  const [reingestPrompt, setReingestPrompt] = useState<
    false | 'chunking' | 'ocr'
  >(false);
  // The re-ingest also deletes the chunks added by hand (D23); off by default.
  const [removeManual, setRemoveManual] = useState(false);
  // How many chunks were added by hand, from the save's answer (D23): the
  // option shows only for a source that holds some. Null: not counted (an
  // older server, a store that couldn't be read), so the option shows
  // without a count.
  const [manualChunks, setManualChunks] = useState<ManualChunkCounts | null>(
    null,
  );
  // Counts openings: the modal stays mounted from one source to the next,
  // and Escape closes it while a save is out, so a save that lands after
  // another opening must leave the form alone.
  const opening = useRef(0);
  // Numbers saves in the order they started, and keeps, per source, the
  // latest save that reported each field: an earlier save of the source
  // that lands after it leaves that field to it. A source's config write
  // that is out holds its turn until its save has reported, so the next
  // one is sent after it has answered and the server takes them in order.
  const saves = useRef({
    count: 0,
    reported: new Map<string, Map<string, number>>(),
    configWrites: new Map<string, Promise<void>>(),
  });

  useEffect(() => {
    if (modalState === 'ACTIVE') {
      opening.current += 1;
      const hydrated = configToOptions(document?.config);
      setInitial(hydrated);
      setOptions(hydrated);
      setSchedule(savedSchedule);
      const opened = {
        name: document?.name ?? '',
        description: document?.description ?? '',
      };
      setSavedDetails(opened);
      setDetails(opened);
      setSaving(false);
      setError(null);
      setReingestPrompt(false);
      setRemoveManual(false);
      setManualChunks(null);
    }
  }, [modalState, document, savedSchedule]);

  const closeModal = () => {
    setModalState('INACTIVE');
  };

  // A non-graphrag source flipped to the graphrag retriever can't be saved via
  // PATCH (backend blocks kind→graphrag); it enables graph extraction instead.
  const becomesGraphRAG =
    options.retrieval.retriever === 'graphrag' &&
    initial.retrieval.retriever !== 'graphrag';

  const scheduleChanged = section === 'schedule' && schedule !== savedSchedule;
  const retrievalChanged =
    JSON.stringify(optionsToConfig(initial)) !==
    JSON.stringify(optionsToConfig(options));

  /**
   * Saves the name and description when they changed.
   *
   * @returns The source fields that changed, or null when the save failed
   *   (the error is shown).
   */
  const saveDetails = async (
    stillOpen: () => boolean,
  ): Promise<Partial<Doc> | null> => {
    if (!document?.id || !detailsChanged) return {};
    const response = await userService.updateSource(
      document.id,
      detailsChanges,
      token,
    );
    const data = await response.json().catch(() => null);
    if (!response.ok || !data?.success) {
      if (stillOpen())
        setError(
          response.status === 403
            ? t('settings.sources.configModal.errors.forbidden')
            : t('settings.sources.configModal.errors.detailsFailed'),
        );
      return null;
    }
    if (stillOpen())
      setSavedDetails({
        name: data.name ?? details.name.trim(),
        description: data.description ?? details.description.trim(),
      });
    return { name: data.name, description: data.description };
  };

  /**
   * Saves the first section (the website's settings or the schedule).
   *
   * @returns The source fields that changed, or null when the save failed
   *   (the error is shown).
   */
  const saveFirstSection = async (
    stillOpen: () => boolean,
  ): Promise<Partial<Doc> | null> => {
    if (!document?.id) return null;
    if (section === 'website' && website.changed && website.settings) {
      const settings = website.settings;
      const response = await userService.saveWebsite(
        {
          source_id: document.id,
          entries: settings.entries,
          skip: settings.skip,
          keep_links: settings.keepLinks,
          sync_frequency: settings.syncFrequency,
        },
        token,
      );
      if (!response.ok) {
        const data = await response.json().catch(() => null);
        if (stillOpen())
          setError(
            websiteRefusal(t, response.status, data) ??
              t('settings.sources.website.saveFailed'),
          );
        return null;
      }
      if (stillOpen()) website.markSaved();
      return { syncFrequency: settings.syncFrequency };
    }
    if (scheduleChanged) {
      const response = await userService.manageSync(
        { source_id: document.id, sync_frequency: schedule },
        token,
      );
      if (!response.ok) {
        const data = await response.json().catch(() => null);
        // A wiki, an unknown schedule or a team account's refusal is
        // worded; anything else is generic.
        if (stillOpen())
          setError(
            websiteRefusalForCode(t, data) ??
              (connectionErrorCode(data)
                ? connectionErrorMessage(t, data)
                : response.status === 403
                  ? t('settings.sources.configModal.errors.forbidden')
                  : t('settings.sources.errors.syncFrequency')),
          );
        return null;
      }
      return { syncFrequency: schedule };
    }
    return {};
  };

  const handleSave = async () => {
    if (!document?.id || isReadOnly) return;
    const source = document;
    const sourceId = document.id;
    const savedOpening = opening.current;
    // The form, its prompt and closing it belong to this opening only; the
    // save is still reported, for the source it was made on.
    const stillOpen = () => opening.current === savedOpening;
    const save = ++saves.current.count;
    setSaving(true);
    setError(null);
    // What has saved so far, until onSaved reports it: a later request that
    // throws (a fetch rejected) still reports it from the catch.
    let unreported: Partial<Doc> = {};
    // Hands the source's config-write turn on, once this save has reported.
    let endConfigTurn: () => void = () => undefined;
    const report = (patch: Partial<Doc>) => {
      unreported = {};
      const reported =
        saves.current.reported.get(sourceId) ?? new Map<string, number>();
      saves.current.reported.set(sourceId, reported);
      const fresh = Object.fromEntries(
        Object.entries(patch).filter(
          ([field]) => (reported.get(field) ?? 0) < save,
        ),
      ) as Partial<Doc>;
      Object.keys(fresh).forEach((field) => reported.set(field, save));
      if (Object.keys(fresh).length) onSaved?.(fresh, source);
    };
    try {
      const detailsPatch = await saveDetails(stillOpen);
      if (detailsPatch === null) return;
      unreported = detailsPatch;
      const sectionPatch = await saveFirstSection(stillOpen);
      if (sectionPatch === null) {
        report(detailsPatch);
        return;
      }
      const patch = { ...detailsPatch, ...sectionPatch };
      unreported = patch;
      if (becomesGraphRAG) {
        report(patch);
        if (!stillOpen()) return;
        closeModal();
        onEnableGraphRAG(source);
        return;
      }
      // Waits out any config write of the source that is still out, so a
      // later save's write has reported before the check below.
      const { configWrites } = saves.current;
      for (
        let ahead = configWrites.get(sourceId);
        ahead;
        ahead = configWrites.get(sourceId)
      )
        await ahead;
      // A later save of the source has already written its config: this
      // one's is older, so it is not sent over it (the whole config goes in
      // one write, so it would undo that save on the server).
      const configSavedLater =
        (saves.current.reported.get(sourceId)?.get('config') ?? 0) > save;
      if (!retrievalChanged || configSavedLater) {
        report(patch);
        if (stillOpen()) closeModal();
        return;
      }
      const turn = new Promise<void>((resolve) => {
        endConfigTurn = () => {
          if (configWrites.get(sourceId) === turn)
            configWrites.delete(sourceId);
          resolve();
        };
      });
      configWrites.set(sourceId, turn);
      const response = await userService.updateSourceConfig(
        sourceId,
        optionsToConfig(options),
        token,
      );
      const data = await response.json().catch(() => ({}));
      if (!response.ok || !data?.success) {
        report(patch);
        if (!stillOpen()) return;
        if (response.status === 403) {
          setError(t('settings.sources.configModal.errors.forbidden'));
        } else {
          setError(
            data?.message ||
              t('settings.sources.configModal.errors.saveFailed'),
          );
        }
        return;
      }
      report({
        ...patch,
        config: { ...source.config, ...optionsToConfig(options) },
      });
      if (!stillOpen()) return;
      // The form's stored baseline is now the saved config; settle it so a
      // follow-up edit compares against the new state.
      setInitial(options);
      setManualChunks(manualChunkCounts(data.manual_chunks));
      if (data.requires_reingest) {
        setReingestPrompt('chunking');
      } else if (data.reingest_for_ocr) {
        setReingestPrompt('ocr');
      } else {
        closeModal();
      }
    } catch {
      report(unreported);
      if (stillOpen())
        setError(t('settings.sources.configModal.errors.saveFailed'));
    } finally {
      endConfigTurn();
      if (stillOpen()) setSaving(false);
    }
  };

  const handleConfirmReingest = () => {
    if (document) {
      onReingest(document, { removeManual });
    }
    closeModal();
  };

  const hasChanges =
    detailsChanged ||
    retrievalChanged ||
    scheduleChanged ||
    (section === 'website' && website.changed);
  // Surface that the pending change will need a re-ingest before saving too.
  const willRequireReingest = chunkingChanged(initial, options);
  // The backend rejects an incoherent prescreen config; block save up-front.
  const prescreenValid = isPrescreenConfigValid(options);

  // A sync fetches with the saved settings: off until the edits are saved,
  // or they'd be lost when the dialog closes behind it.
  const syncNow = (
    <Button
      type="button"
      variant="outline"
      size="lg"
      shape="pill"
      disabled={saving || hasChanges || syncing}
      onClick={() => {
        onSyncNow?.();
        closeModal();
      }}
    >
      {t('settings.sources.syncNow')}
    </Button>
  );
  const syncNowButton = hasChanges ? (
    <Tooltip>
      <TooltipTrigger asChild>
        <span
          tabIndex={0}
          className={cn('flex flex-col rounded-full outline-none', focusRing)}
        >
          {syncNow}
        </span>
      </TooltipTrigger>
      <TooltipContent>
        {t('settings.sources.configModal.syncAfterSave')}
      </TooltipContent>
    </Tooltip>
  ) : (
    syncNow
  );

  const footer = reingestPrompt ? (
    <ModalActions
      cancelLabel={t('settings.sources.configModal.reingestLater')}
      onCancel={closeModal}
      submitLabel={t('settings.sources.reingest')}
      onSubmit={handleConfirmReingest}
    />
  ) : isReadOnly ? (
    <ModalActions cancelLabel={t('common.close')} onCancel={closeModal} />
  ) : (
    <ModalActions
      cancelLabel={t('cancel')}
      onCancel={closeModal}
      cancelProps={{ disabled: saving }}
      submitLabel={t('settings.sources.configModal.save')}
      onSubmit={handleSave}
      pending={saving}
      disabled={!hasChanges || !prescreenValid || nameMissing}
      footerStart={section && onSyncNow ? syncNowButton : undefined}
    />
  );

  return (
    <Modal
      open={modalState === 'ACTIVE'}
      onOpenChange={(o) => !o && closeModal()}
      title={t('settings.sources.configModal.title')}
      description={
        // A website or synced source holds more than chunking: its name.
        section && document?.name
          ? document.name
          : document?.name
            ? t('settings.sources.configModal.subtitle', {
                name: document.name,
                // React escapes the text; i18next escaping it too shows "&amp;".
                interpolation: { escapeValue: false },
              })
            : t('settings.sources.configModal.subtitleGeneric')
      }
      footer={footer}
      size="lg"
      isPerformingTask={saving}
    >
      <div>
        {reingestPrompt ? (
          <div className="flex flex-col gap-4">
            <Alert variant="warning">
              <AlertDescription>
                {t(
                  reingestPrompt === 'ocr'
                    ? 'settings.sources.configModal.reingestForOcr'
                    : 'settings.sources.configModal.reingestRequired',
                )}
              </AlertDescription>
            </Alert>
            {manualChunks === null ? (
              <div className="flex items-center gap-3">
                <Checkbox
                  id="reingest-remove-manual"
                  checked={removeManual}
                  onCheckedChange={(checked) =>
                    setRemoveManual(checked === true)
                  }
                />
                <Label htmlFor="reingest-remove-manual">
                  {t('settings.sources.configModal.removeManualChunks')}
                </Label>
              </div>
            ) : manualChunks.total > 0 ? (
              <div className="flex items-start gap-3">
                <Checkbox
                  id="reingest-remove-manual"
                  className="mt-0.5"
                  checked={removeManual}
                  onCheckedChange={(checked) =>
                    setRemoveManual(checked === true)
                  }
                  aria-describedby="reingest-remove-manual-hint"
                />
                <div className="flex flex-col gap-1">
                  <Label htmlFor="reingest-remove-manual">
                    {t('settings.sources.configModal.removeManualChunksCount', {
                      count: manualChunks.total,
                      formatted: formatCount(manualChunks.total),
                    })}
                  </Label>
                  <p
                    id="reingest-remove-manual-hint"
                    className="text-muted-foreground text-xs"
                  >
                    {removeManualHint(manualChunks, t)}
                  </p>
                </div>
              </div>
            ) : null}
          </div>
        ) : (
          <div className="flex flex-col gap-4">
            {isReadOnly && <ViewOnlyNotice />}
            <SourceDetailsFields
              value={details}
              onChange={setDetails}
              disabled={isReadOnly}
            />
            {section === 'website' && (
              <WebsiteSettingsFields
                settings={website.settings}
                onChange={website.setSettings}
                reports={website.reports}
                loadFailed={website.loadFailed}
                onRetry={website.retry}
                syncedAt={document ? lastSyncedAt(document) : undefined}
              />
            )}
            {section === 'schedule' && canChangeSchedule && (
              <SettingRows>
                <ScheduleRow
                  value={schedule}
                  onChange={setSchedule}
                  syncedAt={document ? lastSyncedAt(document) : undefined}
                />
              </SettingRows>
            )}
            <RetrievalOptions
              value={options}
              onChange={setOptions}
              alwaysOpen
              disabled={isReadOnly}
              hybridAvailable={hybridAvailable}
              graphRAGAvailable={graphRAGAvailable}
              storeCapabilities={storeCapabilities}
              availableModels={availableModels}
              decision={decision}
              linksAvailable={sourceHasFileLinks(
                document?.provider || document?.type,
              )}
              sourceOcr={sourceReadsFiles(document?.type) ? sourceOcr : 'off'}
            />
            {willRequireReingest && !isReadOnly && (
              <Alert variant="warning">
                <AlertDescription>
                  {t('settings.sources.configModal.chunkingChangeHint')}
                </AlertDescription>
              </Alert>
            )}
            {!prescreenValid && !isReadOnly && (
              <Alert variant="warning">
                <AlertDescription>
                  {t('settings.sources.configModal.prescreenInvalidHint')}
                </AlertDescription>
              </Alert>
            )}
            {error && (
              <Alert variant="destructive">
                <AlertDescription>{error}</AlertDescription>
              </Alert>
            )}
          </div>
        )}
      </div>
    </Modal>
  );
}
