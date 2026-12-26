import { StatusTag } from '@/components/ui/status-mark';
import { ACTIONS } from '@/components/ui/actions';
import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useSelector } from 'react-redux';

import userService from '../api/services/userService';
import { labelLocation } from '../components/chunkUtils';
import { Alert, AlertDescription } from '../components/ui/alert';
import { Badge } from '../components/ui/badge';
import { Button } from '../components/ui/button';
import { Card } from '../components/ui/card';
import { EmptyState } from '../components/ui/empty-state';
import { Input } from '../components/ui/input';
import { MetaItem, MetaLine } from '../components/ui/meta-line';
import { Modal, ModalActions } from '../components/ui/modal';
import { SectionHeader } from '../components/ui/section-header';
import { SettingRow, SettingRows } from '../components/ui/setting-row';
import { Switch } from '../components/ui/switch';
import { ToggleGroup, ToggleGroupItem } from '../components/ui/toggle-group';
import {
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableHeader,
  TableRow,
} from '../components/ui/table';
import { cn } from '../lib/utils';
import { ActiveState, Doc, type SourceRetrievalConfig } from '../models/misc';
import type { Model } from '../models/types';
import { selectToken } from '../preferences/preferenceSlice';
import { can } from '../utils/accessUtils';
import { EMPTY_VALUE } from '../utils/dateTimeUtils';

import DocumentFilterFields, {
  type DocumentFilterPayload,
  type DocumentFilterValue,
  EMPTY_DOCUMENT_FILTER,
  documentFilterPayload,
} from './components/DocumentFilterFields';

import RetrievalOptions, {
  configToOptions,
  type DecisionFeatures,
  NO_DECISION_FEATURES,
  RELEVANCE_PRESETS,
  type RelevanceStrictness,
  isPrescreenConfigValid,
  optionsToConfig,
  type RetrievalOptionsValue,
  type StoreCapabilities,
  strictnessOf,
  withStrictness,
} from './components/RetrievalOptions';
import { revealElement } from './logsLinks';

/** One retrieved chunk as returned by POST /api/sources/<id>/search. */
export type RetrievedChunk = {
  rank: number;
  text: string;
  title: string | null;
  filename: string | null;
  source: string | null;
  tokens: number;
  // null when the retriever/store produces no comparable score (graphrag's PPR
  // ranking, stores without a score seam).
  score: number | null;
  score_kind: 'cosine_similarity' | 'l2_distance' | 'rrf' | 'native' | null;
  // The decision model's p(relevant), when a relevance stage ordered the
  // result by it.
  relevance?: number | null;
  // Found by the automatic name lookup: the question names the chunk's
  // document by a code in its title, file name or path.
  name_match?: boolean;
  // The allowlisted facts the model is shown with the chunk (D27): its
  // document's title, where in the document it sits, and so on.
  metadata?: {
    title?: string;
    url?: string;
    date?: string;
    author?: string;
    location?: string;
    // The parts `location` is worded from, for the UI language.
    loc?: Record<string, unknown>;
  };
};

/** A chunk the stages received, as `compare` lists them in retriever order. */
export type RetrievalCandidate = Omit<RetrievedChunk, 'rank'> & {
  // Its place in the result, or null when it was not kept.
  rank: number | null;
  rank_before: number;
  kept: boolean;
  // In the selection the retrieval makes without the model.
  baseline: boolean;
};

/** What the decision model did in the run; null when it did not run. */
export type RelevanceRun = {
  applied: boolean;
  fallback: string | null;
  latency_ms: number;
};

type RetrievalResult = {
  query: string;
  retriever: string;
  // The config the run actually used, echoed back by the backend.
  retrieval: { score_threshold: number | null };
  total: number;
  latency_ms: number;
  chunks: RetrievedChunk[];
  relevance?: RelevanceRun | null;
  candidates?: RetrievalCandidate[];
  // The document filter the test ran with, whether the store applied it in
  // the search or after a wider one, and how many documents it resolved to
  // (null when not known); null without a filter.
  filter?:
    | (DocumentFilterPayload & {
        matched_documents?: number | null;
        applied: 'in_search' | 'after_search';
      })
    | null;
};

interface TestRetrievalModalProps {
  modalState: ActiveState;
  setModalState: (state: ActiveState) => void;
  document: Doc | null;
  hybridAvailable?: boolean;
  graphRAGAvailable?: boolean;
  // The vector store's capabilities (see RetrievalOptions).
  storeCapabilities?: StoreCapabilities;
  availableModels?: Model[];
  // The decision-model controls the operator turned on (/api/config).
  decision?: DecisionFeatures;
  // After "Save to source" stored the tested retrieval block on the source:
  // the source saved, which another may have replaced in the modal since.
  onSaved?: (retrieval: SourceRetrievalConfig, document: Doc) => void;
}

const STRICTNESS: RelevanceStrictness[] = [
  'off',
  'reorder',
  ...(Object.keys(RELEVANCE_PRESETS) as RelevanceStrictness[]),
];

/**
 * Renders a chunk's score with the label its kind earns. The kinds are NOT
 * interchangeable: cosine similarity is higher-is-better in [0,1] and is what
 * `score_threshold` is compared against; an L2 distance (FAISS) is
 * lower-is-better and unbounded; an RRF score only ranks hits against each
 * other; a native score is the store's own scale (Elasticsearch `_score`,
 * MongoDB `vectorSearchScore`). Showing a bare number would invite the user
 * to read one as another.
 */
export function ScoreBadge({ chunk }: { chunk: RetrievedChunk }) {
  const { t } = useTranslation();
  const tr = (key: string) => t(`settings.sources.testRetrieval.${key}`);

  if (chunk.score === null || chunk.score_kind === null) {
    return (
      <span className="text-muted-foreground text-xs" title={tr('noScoreHint')}>
        {tr('noScore')}
      </span>
    );
  }

  const label =
    chunk.score_kind === 'cosine_similarity'
      ? tr('scoreKinds.cosine_similarity')
      : chunk.score_kind === 'l2_distance'
        ? tr('scoreKinds.l2_distance')
        : chunk.score_kind === 'native'
          ? tr('scoreKinds.native')
          : tr('scoreKinds.rrf');

  return (
    <span className="text-muted-foreground font-mono text-xs">
      <span className="mr-1 font-sans">{label}</span>
      {chunk.score.toFixed(3)}
    </span>
  );
}

/** A chunk's relevance from the decision model, as a percentage. */
export function RelevanceScore({ relevance }: { relevance?: number | null }) {
  const { t } = useTranslation();
  if (typeof relevance !== 'number') return null;
  return (
    <span className="text-muted-foreground font-mono text-xs">
      <span className="mr-1 font-sans">
        {t('settings.sources.testRetrieval.relevance')}
      </span>
      {formatPercent(relevance)}
    </span>
  );
}

function formatPercent(relevance: number): string {
  return `${Math.round(relevance * 100)}%`;
}

/** One line on what the decision model did in a run. */
export function relevanceRunText(
  run: RelevanceRun,
  tr: (key: string, opts?: Record<string, unknown>) => string,
): string {
  if (run.fallback || !run.applied)
    return tr('relevanceRun.fallback', { reason: run.fallback ?? 'skipped' });
  return tr('relevanceRun.applied', { ms: run.latency_ms });
}

/**
 * The candidates the stages received, in retriever order, beside what became
 * of each: kept (and where), promoted from past the retriever's own
 * selection, or dropped from it.
 */
export function CandidateComparison({
  candidates,
}: {
  candidates: RetrievalCandidate[];
}) {
  const { t } = useTranslation();
  const tr = (key: string, opts?: Record<string, unknown>) =>
    t(`settings.sources.testRetrieval.${key}`, opts ?? {});

  const outcome = (c: RetrievalCandidate) => {
    if (c.kept && !c.baseline)
      return (
        <StatusTag
          level="success"
          label={tr('compareStatus.promoted', { rank: c.rank })}
        />
      );
    if (c.kept)
      return (
        <StatusTag
          level="neutral"
          label={tr('compareStatus.kept', { rank: c.rank })}
        />
      );
    if (c.baseline)
      return <StatusTag level="warning" label={tr('compareStatus.dropped')} />;
    return (
      <span className="text-muted-foreground">
        {tr('compareStatus.notKept')}
      </span>
    );
  };

  return (
    <div className="flex flex-col gap-2">
      <SectionHeader
        as="h4"
        size="xs"
        title={tr('compareTitle')}
        description={tr('compareDescription')}
      />
      <TableContainer>
        <Table minWidth="min-w-0">
          <TableHead>
            <TableRow>
              <TableHeader width="5rem" align="right">
                {tr('compareColumns.before')}
              </TableHeader>
              <TableHeader>{tr('compareColumns.chunk')}</TableHeader>
              <TableHeader width="6rem" align="right">
                {tr('compareColumns.relevance')}
              </TableHeader>
              <TableHeader width="9rem">
                {tr('compareColumns.outcome')}
              </TableHeader>
            </TableRow>
          </TableHead>
          <TableBody>
            {candidates.map((c) => (
              <TableRow key={c.rank_before}>
                <TableCell align="right" className="tabular-nums">
                  {c.rank_before}
                </TableCell>
                <TableCell className="text-sm">
                  <span
                    className="line-clamp-2 wrap-anywhere"
                    title={c.filename || c.title || c.source || undefined}
                  >
                    {c.text.trim()}
                  </span>
                </TableCell>
                <TableCell align="right" className="tabular-nums">
                  {typeof c.relevance === 'number'
                    ? formatPercent(c.relevance)
                    : EMPTY_VALUE}
                </TableCell>
                <TableCell>{outcome(c)}</TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      </TableContainer>
    </div>
  );
}

/**
 * A chunk's text, clamped to three lines, with "Show full chunk" only when
 * the clamp cuts something off. Measured while clamped, so the link stays
 * (as "Show less") once the chunk is open.
 */
function ChunkPreview({ text }: { text: string }) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const [cut, setCut] = useState(false);
  const ref = useRef<HTMLParagraphElement>(null);

  useLayoutEffect(() => {
    const el = ref.current;
    if (!el || open) return;
    const measure = () => setCut(el.scrollHeight > el.clientHeight + 1);
    measure();
    if (typeof ResizeObserver === 'undefined') return;
    const observer = new ResizeObserver(measure);
    observer.observe(el);
    return () => observer.disconnect();
  }, [open, text]);

  return (
    <>
      {/* Chunks routinely start and end with blank lines; left in, the
          collapsed clamp spends its 3 lines on nothing and the preview looks
          empty. */}
      <p
        ref={ref}
        className={cn(
          'text-muted-foreground text-sm whitespace-pre-wrap',
          !open && 'line-clamp-3',
        )}
      >
        {text.trim()}
      </p>
      {(cut || open) && (
        <Button
          type="button"
          variant="link"
          size="inline"
          onClick={() => setOpen((o) => !o)}
          className="-ml-2 self-start"
        >
          {open
            ? t('settings.sources.testRetrieval.showLess')
            : t('settings.sources.testRetrieval.showMore')}
        </Button>
      )}
    </>
  );
}

/**
 * One retrieved chunk: rank, its document's title (the file name for a
 * chunk without one), the score on the right, then a meta line with where in
 * the document it sits and its tokens.
 */
export function RetrievedChunkCard({ chunk }: { chunk: RetrievedChunk }) {
  const { t } = useTranslation();
  const name =
    chunk.metadata?.title || chunk.filename || chunk.title || chunk.source;
  const location = labelLocation(chunk.metadata, t);
  return (
    <Card variant="outline" className="gap-2">
      <div className="flex flex-row items-start justify-between gap-3">
        <div className="flex min-w-0 flex-row items-center gap-2">
          <Badge variant="neutral" className="font-mono">
            #{chunk.rank}
          </Badge>
          <span
            className="text-foreground truncate text-sm font-medium"
            title={chunk.source ?? undefined}
          >
            {name}
          </span>
          {chunk.name_match ? (
            <StatusTag
              level="info"
              label={t('settings.sources.testRetrieval.matchedByName')}
            />
          ) : null}
        </div>
        <div className="flex shrink-0 flex-row items-center gap-3 pt-0.5">
          <ScoreBadge chunk={chunk} />
          <RelevanceScore relevance={chunk.relevance} />
        </div>
      </div>
      {/* The muted 12px type a CardFooter gives a MetaLine elsewhere. */}
      <div className="text-muted-foreground text-xs">
        <MetaLine>
          {location ? <MetaItem>{location}</MetaItem> : null}
          <MetaItem>
            {chunk.tokens} {t('settings.sources.tokensUnit')}
          </MetaItem>
        </MetaLine>
      </div>
      {/* Keyed by the text: the next run's card at this rank reuses this
          one, and its preview must start closed and measure its own chunk. */}
      <ChunkPreview key={chunk.text} text={chunk.text} />
    </Card>
  );
}

/** Two retrieval blocks hold the same settings. */
const sameRetrieval = (
  a: SourceRetrievalConfig | null | undefined,
  b: SourceRetrievalConfig | null | undefined,
) => JSON.stringify(a ?? null) === JSON.stringify(b ?? null);

export default function TestRetrievalModal({
  modalState,
  setModalState,
  document,
  hybridAvailable = false,
  graphRAGAvailable = false,
  storeCapabilities,
  availableModels = [],
  decision = NO_DECISION_FEATURES,
  onSaved,
}: TestRetrievalModalProps) {
  const { t } = useTranslation();
  const token = useSelector(selectToken);
  const tr = (key: string, opts?: Record<string, unknown>) =>
    t(`settings.sources.testRetrieval.${key}`, opts ?? {});

  const [query, setQuery] = useState('');
  // The source's settings as saved: where the form starts, what Reset puts
  // back and what the form is compared with. A save moves it to the form.
  const [saved, setSaved] = useState<RetrievalOptionsValue>(() =>
    configToOptions(document?.config),
  );
  const [options, setOptions] = useState<RetrievalOptionsValue>(saved);
  const [filter, setFilter] = useState<DocumentFilterValue>(
    EMPTY_DOCUMENT_FILTER,
  );
  const [running, setRunning] = useState(false);
  const [result, setResult] = useState<RetrievalResult | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [compare, setCompare] = useState(false);
  // The retrieval block the shown result ran with: what "Save to source" saves.
  const [tested, setTested] = useState<SourceRetrievalConfig | null>(null);
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);
  const summaryRef = useRef<HTMLDivElement>(null);
  const saveErrorRef = useRef<HTMLDivElement>(null);
  // Counts openings: the modal stays mounted from one source to the next, so
  // a save that lands after another opening must leave the form alone.
  const opening = useRef(0);
  // The source the open modal shows, for a save that lands after a reopening.
  const shown = useRef<Doc | null>(null);
  // Numbers saves in the order they started, and keeps each source's latest
  // one that succeeded (the modal stays mounted across openings): an earlier
  // one that lands after it is stale; one that lands after a later failed
  // one is what the server holds.
  const saves = useRef({ count: 0, applied: new Map<string, number>() });
  // Numbers runs: only the latest one, started in this opening, shows its
  // result, error and end. Closing or opening the modal makes every run in
  // flight stale, so one started on another source never lands here.
  const runs = useRef(0);
  // Comparing with retriever order and picking a strictness show what the
  // relevance model changes, so they are offered only where it is on.
  const relevanceAvailable = decision.relevance;
  const canSave = !!document && can(document, 'edit');

  useEffect(() => {
    shown.current = modalState === 'ACTIVE' ? document : null;
    runs.current += 1;
    if (modalState === 'ACTIVE') {
      opening.current += 1;
      const initial = configToOptions(document?.config);
      setSaved(initial);
      setOptions(initial);
      setFilter(EMPTY_DOCUMENT_FILTER);
      setQuery('');
      setResult(null);
      setError(null);
      setRunning(false);
      setCompare(false);
      setTested(null);
      setSaving(false);
      setSaveError(null);
    }
  }, [modalState, document]);

  // A run brings its result summary into view: with the settings open the
  // results start below the fold.
  useEffect(() => {
    if (result) revealElement(summaryRef.current, 'start');
  }, [result]);

  // The save error shows above the settings, out of sight once a run
  // scrolled down to its result.
  useEffect(() => {
    if (saveError) revealElement(saveErrorRef.current, 'nearest');
  }, [saveError]);

  const closeModal = () => setModalState('INACTIVE');

  const prescreenValid = isPrescreenConfigValid(options);
  const canRun = !!document?.id && !!query.trim() && !running && prescreenValid;
  const retrieval = optionsToConfig(options).retrieval;
  // The form differs from the source's saved retrieval settings.
  const changed = !sameRetrieval(retrieval, optionsToConfig(saved).retrieval);
  // Saves only what the shown result ran with, so a form edited since does
  // not land on the source untested.
  const testedShown =
    !!result && tested !== null && sameRetrieval(tested, retrieval);

  const handleRun = async (next: RetrievalOptionsValue = options) => {
    if (!document?.id || !query.trim() || running) return;
    if (!isPrescreenConfigValid(next)) return;
    const ran = optionsToConfig(next).retrieval ?? null;
    const documentFilter = documentFilterPayload(filter);
    const thisRun = ++runs.current;
    const latest = () => runs.current === thisRun;
    setRunning(true);
    setError(null);
    setSaveError(null);
    try {
      const response = await userService.testSourceRetrieval(
        document.id,
        {
          query: query.trim(),
          // Send the form's retrieval block as an ad-hoc override — the backend
          // never persists it, so the source's saved config is untouched.
          retrieval: ran,
          ...(documentFilter ? { filter: documentFilter } : {}),
          ...(relevanceAvailable && compare ? { compare: true } : {}),
        },
        token,
      );
      const data = await response.json().catch(() => ({}));
      if (!latest()) return;
      if (!response.ok || !data?.success) {
        setError(
          data?.code === 'model_unavailable'
            ? tr('errors.modelUnavailable')
            : data?.message || tr('errors.failed'),
        );
        setResult(null);
        setTested(null);
        return;
      }
      setResult(data as RetrievalResult);
      setTested(ran);
    } catch {
      if (!latest()) return;
      setError(tr('errors.failed'));
      setResult(null);
      setTested(null);
    } finally {
      if (latest()) setRunning(false);
    }
  };

  // A strictness pick re-runs the test with it, once there is a query.
  const pickStrictness = (strictness: RelevanceStrictness) => {
    const next = withStrictness(options, strictness);
    setOptions(next);
    handleRun(next);
  };

  const reset = () => {
    setOptions(saved);
    setSaveError(null);
  };

  // The PATCH keeps the sections it is not sent, so the tested retrieval
  // block goes alone and chunking and graph stay as saved.
  const handleSave = async () => {
    if (!document?.id || !testedShown || !canSave || !tested) return;
    const source = document;
    const sourceId = document.id;
    const savedOpening = opening.current;
    const stillOpen = () => opening.current === savedOpening;
    const save = ++saves.current.count;
    setSaving(true);
    setSaveError(null);
    try {
      const response = await userService.updateSourceConfig(
        sourceId,
        { retrieval: tested },
        token,
      );
      const data = await response.json().catch(() => ({}));
      if (!response.ok || !data?.success) {
        if (!stillOpen()) return;
        setSaveError(
          response.status === 403
            ? t('settings.sources.configModal.errors.forbidden')
            : data?.message ||
                t('settings.sources.configModal.errors.saveFailed'),
        );
        return;
      }
      // The form is the source's now, so the footer goes away; the list
      // entry updates even when another source is open by now. Reopened
      // meanwhile, the same source moves its baseline and keeps the form.
      // A save the user made after this one, already applied, is what both
      // keep: which one the server committed last can't be told here, and
      // the later one is what the user meant.
      if ((saves.current.applied.get(sourceId) ?? 0) > save) return;
      saves.current.applied.set(sourceId, save);
      if (stillOpen()) setSaved(options);
      else if (shown.current?.id === sourceId)
        setSaved(
          configToOptions({ ...shown.current.config, retrieval: tested }),
        );
      onSaved?.(tested, source);
    } catch {
      if (stillOpen())
        setSaveError(t('settings.sources.configModal.errors.saveFailed'));
    } finally {
      if (stillOpen()) setSaving(false);
    }
  };

  const strictness = strictnessOf(options);

  // A threshold that filtered everything out is the single most likely reason
  // for an empty result, so say so instead of a bare "no chunks". Read the
  // threshold off the completed run, not the live form — editing the field
  // after a run must not rewrite that run's explanation.
  // A filter no document matches explains the empty result before any
  // threshold; the name sentence only when the name was the whole filter.
  const ranThreshold = result?.retrieval?.score_threshold ?? null;
  const ranFilter = result?.filter;
  const ranName = ranFilter?.name_contains;
  const nameOnly =
    !!ranName &&
    !ranFilter?.path_prefix &&
    !ranFilter?.date_from &&
    !ranFilter?.date_to;
  const emptyMessage =
    ranFilter?.matched_documents === 0
      ? nameOnly
        ? tr('filter.noDocumentNamed', {
            name: ranName,
            interpolation: { escapeValue: false },
          })
        : tr('filter.noDocumentMatches')
      : ranThreshold
        ? tr('emptyWithThreshold', { threshold: ranThreshold })
        : tr('empty');

  const summary = result
    ? [
        tr('resultSummary', {
          count: result.total,
          retriever: t(
            `settings.sources.retrievalOptions.retrieval.retrievers.${result.retriever}`,
            { defaultValue: result.retriever },
          ),
        }),
        result.filter?.applied === 'after_search'
          ? tr('filteredAfterSearch')
          : null,
        result.relevance ? relevanceRunText(result.relevance, tr) : null,
      ]
        .filter(Boolean)
        .join(' · ')
    : '';

  // Shown to an editor while the form differs from the saved settings; Save
  // waits until the shown result ran with exactly this form.
  const footer =
    canSave && changed ? (
      <ModalActions
        cancelLabel={t('actions.cancel')}
        onCancel={closeModal}
        cancelProps={{ disabled: saving }}
        submitLabel={t('actions.save')}
        onSubmit={handleSave}
        pending={saving}
        disabled={!testedShown}
        extra={{
          kind: 'action',
          label: tr('reset'),
          icon: ACTIONS.reset.icon,
          onClick: reset,
          destructive: true,
          disabled: saving,
        }}
      />
    ) : undefined;

  return (
    <Modal
      open={modalState === 'ACTIVE'}
      onOpenChange={(o) => !o && closeModal()}
      title={tr('title')}
      description={
        document?.name
          ? tr('subtitle', {
              name: document.name,
              // React escapes the text; i18next escaping it too shows "&amp;".
              interpolation: { escapeValue: false },
            })
          : tr('subtitleGeneric')
      }
      // xl: room for the retrieved passages.
      size="xl"
      footer={
        footer ? (
          <div className="w-full">
            <p role="status" className="text-muted-foreground mb-2 text-sm">
              {testedShown ? tr('unsavedChanges') : tr('runToSave')}
            </p>
            {/* The status wraps ModalActions, so its buttons need their own
                flex row and the same phone stack as a direct modal footer. */}
            <div className="flex flex-col gap-3 sm:flex-row sm:justify-end">
              {footer}
            </div>
          </div>
        ) : undefined
      }
    >
      <div className="flex flex-col gap-6">
        <div className="flex flex-row items-center gap-2">
          <Input
            type="text"
            value={query}
            placeholder={tr('queryPlaceholder')}
            aria-label={tr('queryPlaceholder')}
            className="flex-1"
            onChange={(e) => setQuery(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter') handleRun();
            }}
          />
          <Button
            variant="outline"
            place="form"
            type="button"
            disabled={!canRun}
            onClick={() => handleRun()}
            loading={running}
            className="shrink-0"
          >
            <ACTIONS.run.icon aria-hidden />
            {tr('run')}
          </Button>
        </div>

        <DocumentFilterFields
          value={filter}
          onChange={setFilter}
          storeCapabilities={storeCapabilities}
        />

        <RetrievalOptions
          value={options}
          onChange={setOptions}
          queryOnly
          hybridAvailable={hybridAvailable}
          graphRAGAvailable={graphRAGAvailable}
          storeCapabilities={storeCapabilities}
          availableModels={availableModels}
          decision={decision}
          relevancePicker={
            relevanceAvailable ? (
              <SettingRow
                label={tr('strictness')}
                htmlFor="test-retrieval-strictness"
                alignStart
                stack
              >
                <ToggleGroup
                  id="test-retrieval-strictness"
                  type="single"
                  value={strictness}
                  aria-label={tr('strictness')}
                  onValueChange={(v) =>
                    v &&
                    v !== 'custom' &&
                    pickStrictness(v as RelevanceStrictness)
                  }
                >
                  {STRICTNESS.map((s) => (
                    <ToggleGroupItem key={s} value={s}>
                      {s === 'off' || s === 'reorder'
                        ? t(
                            `settings.sources.retrievalOptions.relevance.modes.${s}`,
                          )
                        : t(
                            `settings.sources.retrievalOptions.relevance.presets.${s}`,
                          )}
                    </ToggleGroupItem>
                  ))}
                  {strictness === 'custom' && (
                    <ToggleGroupItem value="custom">
                      {t(
                        'settings.sources.retrievalOptions.relevance.presets.custom',
                        {
                          value: options.retrieval.reranker.min_relevance,
                        },
                      )}
                    </ToggleGroupItem>
                  )}
                </ToggleGroup>
              </SettingRow>
            ) : undefined
          }
        >
          {relevanceAvailable && (
            <SettingRows>
              <SettingRow
                label={tr('compare')}
                htmlFor="test-retrieval-compare"
                description={tr('compareHint')}
                alignStart
              >
                <Switch
                  id="test-retrieval-compare"
                  checked={compare}
                  onCheckedChange={setCompare}
                />
              </SettingRow>
            </SettingRows>
          )}
        </RetrievalOptions>

        {saveError && (
          <Alert variant="destructive" ref={saveErrorRef}>
            <AlertDescription>{saveError}</AlertDescription>
          </Alert>
        )}

        {!prescreenValid && (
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

        {result && (
          <div className="flex flex-col gap-3">
            <div
              ref={summaryRef}
              className="text-muted-foreground flex scroll-mt-3 flex-row items-center justify-between gap-3 text-xs"
            >
              <span>{summary}</span>
              <span className="shrink-0">
                {tr('latency', { ms: result.latency_ms })}
              </span>
            </div>

            {result.chunks.length === 0 ? (
              <EmptyState size="sm" illustration="none" title={emptyMessage} />
            ) : (
              result.chunks.map((chunk) => (
                <RetrievedChunkCard key={chunk.rank} chunk={chunk} />
              ))
            )}

            {result.candidates && result.candidates.length > 0 && (
              <CandidateComparison candidates={result.candidates} />
            )}
          </div>
        )}
      </div>
    </Modal>
  );
}
