import { StatusGlyph } from '@/components/ui/status-mark';
import { useMemo, useRef, useState } from 'react';
import { type FileRejection } from 'react-dropzone';
import { useTranslation } from 'react-i18next';
import { useSelector } from 'react-redux';
import { useNavigate } from 'react-router-dom';

import { TEAM_ERROR_KEYS } from '../api/services/teamsService';
import userService from '../api/services/userService';
import { Alert, AlertDescription, AlertTitle } from '../components/ui/alert';
import { Button } from '../components/ui/button';
import { Dropzone } from '../components/ui/dropzone';
import { FormField } from '../components/ui/form-field';
import { Input } from '../components/ui/input';
import { Modal, ModalActions } from '../components/ui/modal';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '../components/ui/select';
import { agentEditPath } from '../agents/paths';
import {
  fileLimitMessage,
  fileLimitRefusal,
  type OverlongPath,
  pathLimitMessage,
} from '../agents/workflow/limits';
import {
  folderPath,
  folderShowsOn,
  formatFolderPath,
} from '../components/folders/folderTree';
import { importFolderRefs } from '../components/folders/importFolderRef';
import { useSourceFolderTree } from '../components/folders/useKnowledgeFolderPicker';
import {
  connectionErrorCode,
  connectionErrorMessage,
} from '../connectors/connectionErrors';
import { CUSTOM_MODEL_ERROR_KEYS } from '../models/customModelErrors';
import { ActiveState } from '../models/misc';
import type { ImportModelRefusal } from '../models/types';
import {
  selectSourceDocs,
  selectToken,
  selectWorkflowLimits,
} from '../preferences/preferenceSlice';
import {
  ImportChanges,
  WorkflowModelDecisions,
  type ImportReview,
  type ModelChoice,
  type ModelDecision,
  type ReplacementModel,
} from './ImportAgentDecisions';

/** A plan entry for a whole knowledge folder rather than one source. */
const isFolderEntry = (source: { type: string }) => source.type === 'folder';

// Radix Select can't hold an empty value: "Leave unattached" gets a sentinel.
const UNATTACHED = '__docsgpt-unattached__';

/** The map with `key` set to `value`, or without it for "Leave unattached". */
const mapped = (
  map: Record<string, string>,
  key: string,
  value: string,
): Record<string, string> => {
  const next = { ...map, [key]: value };
  if (value === UNATTACHED) delete next[key];
  return next;
};

// Names and keys in an uploaded file are arbitrary, including "constructor" and "__proto__".
const mappedValue = (map: Record<string, string>, key: string) =>
  Object.hasOwn(map, key) ? map[key] : '';

// Names come from the file and the account: React escapes them already, so
// i18next must not turn `&` or quotes into entities.
const noEscape = { interpolation: { escapeValue: false } };

const YAML_ACCEPT = {
  'application/x-yaml': ['.yaml', '.yml'],
  'text/yaml': ['.yaml', '.yml'],
};

type PlanSource = {
  name: string;
  /** `folder` for a whole knowledge folder, matched to the importer's own. */
  type: string;
  status: 'matched' | 'missing';
  reason?: 'ambiguous';
  warning?: string;
  target_id: string | null;
  /** Distinguishes folders and sources sharing one display name. */
  key?: string;
  /** Folder entries: the names down to it, when the file carries them. */
  path?: string[] | null;
  /** Folder entries: `path` joined with `/`. */
  path_key?: string | null;
};

const sourceLabel = ({ name, key }: PlanSource) =>
  key && key !== name ? [name, key].join(' · ') : name;

type PlanTool = {
  key: string;
  type: string;
  name?: string;
  builtin?: boolean;
  status: 'builtin' | 'reuse' | 'create' | 'unavailable';
  target_id?: string | null;
  requires_secrets?: string[];
};

type PlanModel = {
  key?: string;
  id?: string;
  display_name?: string;
  hosted_docsgpt?: boolean;
  status: 'matched' | 'unavailable' | 'reuse' | 'create';
  requires_secrets?: string[];
  /** Why the destination cannot import this custom model. */
  reason?: ImportModelRefusal;
};

type ImportPlan = {
  target: {
    action: 'create' | 'update';
    agent_id: string | null;
    matched_by: string | null;
    status?: string | null;
  };
  workspace?: { kind: string; team_id?: string | null };
  review?: ImportReview;
  approvers_omitted?: boolean;
  model_choices?: ModelChoice[];
  replacement_models?: ReplacementModel[];
  sources: PlanSource[];
  tools: PlanTool[];
  prompt: { status: string; name?: string };
  models: PlanModel[];
  /** What the import will leave off (a folder the importer doesn't have). */
  warnings?: string[];
  workflow?: {
    nodes: number;
    edges: number;
    file_node_limit?: number;
    action: 'create' | 'update' | 'delete';
    overlong_path?: OverlongPath & { limit: number };
  } | null;
};

/** What the importer chose for the plan's gaps, sent as the resolution. */
type Resolutions = {
  /** A source mapped by its plan key, or its name when there is no key. */
  sources: Record<string, string>;
  /** A missing folder mapped by its ref to a folder of the workspace. */
  folders: Record<string, string>;
  toolSecrets: Record<string, Record<string, string>>;
  /** API keys are sent only on import, never on a fresh review. */
  modelKeys: Record<string, string>;
  /** A missing step id identifies the run default, so every string remains a valid step id. */
  workflowModels: Map<string | undefined, ModelDecision>;
};

/** One picked file: its YAML, the server's plan of exactly that YAML, and the mappings made on that plan. */
type ImportSession = {
  yaml: string;
  fileName: string;
  plan: ImportPlan | null;
  resolutions: Resolutions;
  confirmed: boolean;
  mappingsChanged: boolean;
};

const EMPTY_SESSION: ImportSession = {
  yaml: '',
  fileName: '',
  plan: null,
  resolutions: {
    sources: {},
    folders: {},
    toolSecrets: {},
    modelKeys: {},
    workflowModels: new Map(),
  },
  confirmed: false,
  mappingsChanged: false,
};

interface ImportAgentModalProps {
  modalState: ActiveState;
  setModalState: (state: ActiveState) => void;
}

export default function ImportAgentModal({
  modalState,
  setModalState,
}: ImportAgentModalProps) {
  const { t } = useTranslation();
  const modelLabel = (model: PlanModel) => {
    // The file's key distinguishes custom models with the same display name.
    const name = [model.display_name, model.key].filter(Boolean).join(' · ');
    return model.hosted_docsgpt
      ? t('conversation.models.hostedAlias', { name, ...noEscape })
      : name;
  };
  const token = useSelector(selectToken);
  const limits = useSelector(selectWorkflowLimits);
  const sourceDocs = useSelector(selectSourceDocs);
  const navigate = useNavigate();

  // One pick of a file and everything read from it: a new pick replaces the
  // whole session, so a plan or a mapping never outlives the file it is for.
  const [session, setSession] = useState<ImportSession>(EMPTY_SESSION);
  const { yaml: yamlText, fileName, resolutions } = session;
  // The dry run parses YAML without writing. A deletion reports the old
  // graph's size, and only a runnable update has to pass the visit check.
  const workflow = session.plan?.workflow;
  const fileLimit = workflow?.file_node_limit ?? limits.fileNodes;
  const path = workflow?.overlong_path;
  const limitError =
    workflow && workflow.action !== 'delete'
      ? (fileLimitMessage(t, workflow.nodes, fileLimit) ??
        (path ? pathLimitMessage(t, path, path.limit) : null))
      : null;
  const plan = limitError ? null : session.plan;
  const {
    sources: sourceMap,
    folders: folderMap,
    toolSecrets,
    modelKeys,
    workflowModels,
  } = resolutions;
  const review = plan?.review;
  const changes =
    review &&
    (review.slug_collision ||
      review.deletes_workflow ||
      review.removals.length > 0)
      ? review
      : null;
  const suppliedKeys = new Set(
    Object.keys(modelKeys).filter((key) => modelKeys[key].trim()),
  );
  const missingDecision = plan?.model_choices?.some(
    ({ step_id, create_model }) =>
      !workflowModels.has(step_id) &&
      !(create_model && suppliedKeys.has(create_model)),
  );
  const blocked = Boolean(missingDecision || (changes && !session.confirmed));
  // Bumped on every pick and reset: a file read or a review that answers
  // after the pick changed belongs to a file no longer picked, and is dropped.
  const pickId = useRef(0);
  const [loading, setLoading] = useState(false);
  const [importing, setImporting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  /** Updates one kind of mapping of the current session. */
  const setResolution = <K extends keyof Resolutions>(
    key: K,
    update: (prev: Resolutions[K]) => Resolutions[K],
  ) =>
    setSession((prev) => {
      // A different mapping can resolve an old loss or introduce a new one.
      const remap =
        (key === 'sources' || key === 'folders') &&
        prev.plan?.review &&
        prev.plan.target.action === 'update';
      return {
        ...prev,
        ...(remap ? { mappingsChanged: true, confirmed: false } : {}),
        resolutions: {
          ...prev.resolutions,
          [key]: update(prev.resolutions[key]),
        },
      };
    });

  // New mappings can only bind a source owned by the destination workspace.
  // Show enough context to tell same-named choices apart, even in the same folder.
  const sourceOptions = useMemo(() => {
    const docs = (sourceDocs ?? []).filter((doc) => doc.ownership !== 'team');
    const counts = new Map<string, number>();
    for (const { name } of docs) counts.set(name, (counts.get(name) ?? 0) + 1);
    return docs.flatMap(({ id, name, folder_path }) => {
      if (!id) return [];
      const label =
        counts.get(name) === 1
          ? name
          : [name, folder_path?.map((folder) => folder.name).join(' › '), id]
              .filter(Boolean)
              .join(' · ');
      return [{ id, label }];
    });
  }, [sourceDocs]);

  // Explain ambiguity beside the picker in the user's language. The plan's
  // original warning would linger even after a source has been chosen.
  const inlineWarnings = new Set(
    plan?.sources.filter((s) => s.reason === 'ambiguous').map((s) => s.warning),
  );
  const planWarnings = plan?.warnings?.filter((w) => !inlineWarnings.has(w));

  // A missing folder mapped by hand to a folder of the workspace's tree,
  // keyed the way the server reads `resolution.folders` (its key, else its
  // path, else its name: whichever is the entry's alone).
  const folderRefs = useMemo(() => {
    const entries = (plan?.sources ?? []).filter(isFolderEntry);
    const refs = importFolderRefs(entries);
    return new Map(entries.map((entry, index) => [entry, refs[index]]));
  }, [plan]);
  const { tree: folderTree } = useSourceFolderTree();
  const folderOptions = useMemo(
    () =>
      [...folderTree.byId.values()]
        .filter((folder) => folderShowsOn(folderTree, folder, 'source'))
        .map((folder) => ({
          id: folder.id,
          label: formatFolderPath(folderPath(folderTree, folder.id)),
        }))
        .sort((a, b) => a.label.localeCompare(b.label)),
    [folderTree],
  );
  const [warnings, setWarnings] = useState<string[] | null>(null);
  const [importedStatus, setImportedStatus] = useState<string | null>(null);
  const [goToEditPath, setGoToEditPath] = useState<string | null>(null);

  /** Starts a new session: whatever is still in flight is dropped. */
  const newPick = (next: ImportSession = EMPTY_SESSION) => {
    pickId.current += 1;
    setSession(next);
    setLoading(false);
  };

  const reset = () => {
    newPick();
    setImporting(false);
    setError(null);
    setWarnings(null);
    setImportedStatus(null);
    setGoToEditPath(null);
  };

  const handleClose = () => {
    setModalState('INACTIVE');
    reset();
  };

  const processFile = async (selectedFile: File) => {
    const name = selectedFile.name.toLowerCase();
    if (!name.endsWith('.yaml') && !name.endsWith('.yml')) {
      setError(t('modals.importAgent.invalidFileType'));
      return;
    }
    setError(null);
    newPick({ ...EMPTY_SESSION, fileName: selectedFile.name });
    const pick = pickId.current;
    const text = await selectedFile.text();
    // A later pick read faster than this one: keep the later file.
    if (pick !== pickId.current) return;
    setSession((prev) => ({ ...prev, yaml: text }));
  };

  const handleDrop = (
    acceptedFiles: File[],
    fileRejections: FileRejection[],
  ) => {
    // A rejected file never reaches acceptedFiles, so without this the
    // drop is a silent no-op and any previously picked file stays staged.
    if (fileRejections.length > 0) {
      newPick();
      setError(t('modals.importAgent.invalidFileType'));
      return;
    }
    if (acceptedFiles[0]) processFile(acceptedFiles[0]);
  };

  const restartReview = (message: string) => {
    newPick({ ...EMPTY_SESSION, yaml: yamlText, fileName });
    setError(message);
    setImporting(false);
  };

  const handleAnalyze = async () => {
    if (!yamlText) return;
    const pick = pickId.current;
    const analysed = yamlText;
    setLoading(true);
    setError(null);
    try {
      const response = await userService.planImportAgent(
        analysed,
        token,
        session.mappingsChanged
          ? { sources: sourceMap, folders: folderMap }
          : undefined,
      );
      const data = await response.json();
      if (pick !== pickId.current) return;
      if (!response.ok || !data.success) {
        setError(
          fileLimitRefusal(t, data) ||
            data.message ||
            t('modals.importAgent.readError'),
        );
        return;
      }
      const next = data.plan as ImportPlan;
      if (
        plan &&
        (plan.target.agent_id !== next.target.agent_id ||
          plan.workspace?.team_id !== next.workspace?.team_id)
      ) {
        restartReview(t('modals.importAgent.reviewChanged'));
        return;
      }
      // An answer about a prior file or mapping cannot authorize this one.
      setSession((prev) =>
        prev.yaml === analysed &&
        prev.resolutions.sources === sourceMap &&
        prev.resolutions.folders === folderMap
          ? { ...prev, plan: next, confirmed: false, mappingsChanged: false }
          : prev,
      );
    } catch {
      if (pick === pickId.current) setError(t('modals.importAgent.readError'));
    } finally {
      if (pick === pickId.current) setLoading(false);
    }
  };

  /** A whole-folder entry of the plan: matched, or missing with a picker. */
  const renderFolderEntry = (s: PlanSource, index: number) => {
    const ref = folderRefs.get(s) ?? null;
    // Two folders of one name read apart by their path.
    const name = s.path?.length ? s.path.join(' › ') : s.name;
    return s.status === 'matched' && !(ref && mappedValue(folderMap, ref)) ? (
      <p
        key={`folder:${ref ?? index}`}
        className="flex items-center gap-2 text-sm"
      >
        <StatusGlyph level="success" label={t('modals.importAgent.matched')} />
        {t('modals.importAgent.folderMatched', { name, ...noEscape })}
      </p>
    ) : (
      <div key={`folder:${ref ?? index}`} className="flex flex-col gap-1">
        {s.status === 'missing' && (
          <p className="flex items-center gap-2 text-sm">
            <StatusGlyph
              level="warning"
              label={t('modals.importAgent.missing')}
            />
            {t('modals.importAgent.folderMissing', { name, ...noEscape })}
          </p>
        )}
        {ref && folderOptions.length > 0 && (
          <FormField
            label={t('modals.importAgent.folderFor', { name, ...noEscape })}
          >
            <Select
              value={mappedValue(folderMap, ref)}
              onValueChange={(value) =>
                setResolution('folders', (prev) => mapped(prev, ref, value))
              }
            >
              <SelectTrigger className="w-full">
                <SelectValue
                  placeholder={t('modals.importAgent.leaveUnattached')}
                />
              </SelectTrigger>
              <SelectContent>
                {/* A pick can be taken back without cancelling. */}
                <SelectItem value={UNATTACHED}>
                  {t('modals.importAgent.leaveUnattached')}
                </SelectItem>
                {folderOptions.map((folder) => (
                  <SelectItem key={folder.id} value={folder.id}>
                    {folder.label}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </FormField>
        )}
      </div>
    );
  };

  // An import over an agent that reaches outside its team is refused as
  // its save would be: said in the app's words, not the server's English.
  const importRefusal = (data: Record<string, unknown>): string => {
    const limitError = fileLimitRefusal(t, data);
    if (limitError) return limitError;
    const code = connectionErrorCode(data) ?? data.code;
    if (code === 'team_connection_outside')
      return connectionErrorMessage(t, data);
    if (code === 'team_item_shared_outside')
      return t(TEAM_ERROR_KEYS.team_item_shared_outside);
    return (
      (typeof data.message === 'string' && data.message) ||
      t('modals.importAgent.importError')
    );
  };

  const handleImport = async () => {
    // The plan and the YAML come from one session, so the file sent is the
    // file the plan on screen was read from.
    if (!plan || !yamlText || blocked || session.mappingsChanged) return;
    const pick = pickId.current;
    setImporting(true);
    setError(null);

    const resolution: {
      sources: Record<string, string>;
      folders: Record<string, string>;
      tools: Record<string, { secrets: Record<string, string> }>;
      models: Record<string, { api_key: string }>;
      workflow_default?: ModelDecision;
      workflow_models?: Record<string, ModelDecision>;
      review_token?: string;
      confirm_removals?: string;
    } = {
      sources: sourceMap,
      folders: folderMap,
      tools: {},
      models: {},
    };
    if (review) resolution.review_token = review.token;
    if (changes && session.confirmed)
      resolution.confirm_removals = changes.token;
    if (plan.model_choices?.length) {
      const steps: [string, ModelDecision][] = [];
      for (const { step_id } of plan.model_choices) {
        const decision = workflowModels.get(step_id);
        if (!decision) continue;
        if (step_id === undefined) resolution.workflow_default = decision;
        else steps.push([step_id, decision]);
      }
      resolution.workflow_models = Object.fromEntries(steps);
    }
    plan.tools.forEach((tool) => {
      if (tool.status === 'create') {
        const secrets = toolSecrets[tool.key] || {};
        if (Object.values(secrets).some((v) => v)) {
          resolution.tools[tool.key] = { secrets };
        }
      }
    });
    resolution.models = Object.fromEntries(
      plan.models.flatMap((model) => {
        const key = model.key || model.display_name;
        if (model.status !== 'create' || !key || !suppliedKeys.has(key))
          return [];
        // Keep a key while the run default or any step still needs it.
        const uses = plan.model_choices?.filter((c) => c.create_model === key);
        if (
          uses?.length &&
          uses.every(({ step_id }) => workflowModels.has(step_id))
        )
          return [];
        return [[key, { api_key: modelKeys[key] }]];
      }),
    );

    try {
      const response = await userService.importAgent(
        { yaml: yamlText, resolution },
        token,
      );
      const data = await response.json();
      if (pick !== pickId.current) return;
      if (!response.ok || !data.success) {
        if (
          data.error === 'import_review_stale' ||
          data.error === 'import_confirmation_required'
        ) {
          restartReview(t('modals.importAgent.reviewChanged'));
          return;
        }
        if (data.error === 'import_model_resolution_required') {
          restartReview(t('modals.importAgent.modelReviewRequired'));
          return;
        }
        setError(importRefusal(data));
        return;
      }
      const agentId = data.agent_id as string;
      const editPath =
        data.agent_type === 'workflow'
          ? agentEditPath(agentId, true)
          : agentEditPath(agentId);
      if (data.warnings && data.warnings.length > 0) {
        // Keep the modal open so the user sees what was skipped.
        setGoToEditPath(editPath);
        setWarnings(data.warnings as string[]);
        setImportedStatus((data.status as string) || null);
        setSession((prev) => ({ ...prev, plan: null }));
        return;
      }
      handleClose();
      navigate(editPath);
    } catch {
      if (pick === pickId.current)
        setError(t('modals.importAgent.importError'));
    } finally {
      if (pick === pickId.current) setImporting(false);
    }
  };

  const setToolSecret = (key: string, field: string, value: string) => {
    setResolution('toolSecrets', (prev) => ({
      ...prev,
      [key]: { ...(prev[key] || {}), [field]: value },
    }));
  };

  const renderFooter = () => {
    if (warnings) {
      return (
        <Button
          place="footer"
          type="button"
          onClick={() => {
            const path = goToEditPath;
            handleClose();
            if (path) navigate(path);
          }}
        >
          {t('modals.importAgent.continueToAgent')}
        </Button>
      );
    }
    return (
      <ModalActions
        cancelLabel={t('modals.importAgent.cancel')}
        onCancel={handleClose}
        {...(!plan || session.mappingsChanged
          ? {
              submitLabel: t('modals.importAgent.review'),
              onSubmit: handleAnalyze,
              pending: loading,
              disabled: !yamlText,
            }
          : {
              submitLabel: t('modals.importAgent.import'),
              onSubmit: handleImport,
              pending: importing,
              disabled: blocked,
              destructive: Boolean(changes),
            })}
      />
    );
  };

  return (
    <Modal
      longForm={Boolean(plan && !warnings)}
      open={modalState === 'ACTIVE'}
      onOpenChange={(o) => !o && handleClose()}
      title={t('modals.importAgent.title')}
      size="lg"
      footer={renderFooter()}
    >
      <div className="flex flex-col gap-4">
        {warnings ? (
          <Alert variant="warning" role="status">
            <AlertTitle>
              {importedStatus === 'published'
                ? t('modals.importAgent.warningsTitlePublished')
                : t('modals.importAgent.warningsTitle')}
            </AlertTitle>
            <AlertDescription>
              <ul className="list-disc space-y-1 pl-5">
                {warnings.map((w, i) => (
                  <li key={i}>{w}</li>
                ))}
              </ul>
            </AlertDescription>
          </Alert>
        ) : !plan ? (
          <div className="flex flex-col gap-4">
            <p className="text-muted-foreground text-sm">
              {t('modals.importAgent.description')}{' '}
              {t('agents.workflow.limits.fileMax', { limit: fileLimit })}
            </p>
            <Dropzone
              onDrop={handleDrop}
              // The accept map filters drag-and-drop too; processFile's
              // extension check stays as a backstop for odd MIME reports.
              accept={YAML_ACCEPT}
              title={fileName || t('modals.importAgent.dropzoneText')}
              error={error ?? limitError}
            />
          </div>
        ) : (
          <div className="flex flex-col gap-5">
            <Alert variant="info" role="note">
              <AlertDescription>
                {plan.target.action === 'update'
                  ? t('modals.importAgent.willUpdate', {
                      matchedBy: plan.target.matched_by,
                    })
                  : t('modals.importAgent.willCreate')}
                {plan.target.status === 'published' && (
                  <p>{t('modals.importAgent.liveUpdate')}</p>
                )}
              </AlertDescription>
            </Alert>

            {plan.approvers_omitted && (
              <Alert variant="warning">
                <AlertDescription>
                  {t('modals.importAgent.approversOmitted')}
                </AlertDescription>
              </Alert>
            )}

            {session.mappingsChanged ? (
              <Alert variant="info" role="status">
                <AlertDescription>
                  {t('modals.importAgent.reviewMappings')}
                </AlertDescription>
              </Alert>
            ) : (
              changes && (
                <ImportChanges
                  review={changes}
                  confirmed={session.confirmed}
                  onConfirm={(confirmed) =>
                    setSession((prev) => ({ ...prev, confirmed }))
                  }
                />
              )
            )}

            {plan.workflow &&
              (plan.workflow.action === 'delete' ? (
                // Irreversible: the graph, its run history and its artifacts
                // all go. Warn rather than confirming with a green check.
                <Alert variant="warning">
                  <AlertDescription>
                    {t('modals.importAgent.workflowDelete', {
                      nodes: plan.workflow.nodes,
                    })}
                  </AlertDescription>
                </Alert>
              ) : (
                <p className="flex items-center gap-2 text-sm">
                  <StatusGlyph
                    level="success"
                    label={t('modals.importAgent.matched')}
                  />
                  {plan.workflow.action === 'update'
                    ? t('modals.importAgent.workflowUpdate', {
                        nodes: plan.workflow.nodes,
                      })
                    : t('modals.importAgent.workflowCreate', {
                        nodes: plan.workflow.nodes,
                      })}
                </p>
              ))}

            {planWarnings && planWarnings.length > 0 && (
              <Alert variant="warning" role="status">
                <AlertTitle>
                  {t('modals.importAgent.planWarningsTitle')}
                </AlertTitle>
                <AlertDescription>
                  <ul className="list-disc space-y-1 pl-5">
                    {planWarnings.map((w, i) => (
                      <li key={i}>{w}</li>
                    ))}
                  </ul>
                </AlertDescription>
              </Alert>
            )}

            {plan.sources.length > 0 && (
              <Section title={t('modals.importAgent.sources')}>
                {plan.sources.map((s, index) =>
                  isFolderEntry(s) ? (
                    renderFolderEntry(s, index)
                  ) : s.status === 'matched' &&
                    !mappedValue(sourceMap, s.key || s.name) ? (
                    <p
                      key={`source:${s.key || s.name}`}
                      className="flex items-center gap-2 text-sm"
                    >
                      <StatusGlyph
                        level="success"
                        label={t('modals.importAgent.matched')}
                      />
                      {t('modals.importAgent.sourceMatched', {
                        name: sourceLabel(s),
                        ...noEscape,
                      })}
                    </p>
                  ) : (
                    <div
                      key={`source:${s.key || s.name}`}
                      className="flex flex-col gap-1"
                    >
                      {s.status === 'missing' &&
                        !mappedValue(sourceMap, s.key || s.name) && (
                          <p className="flex items-center gap-2 text-sm">
                            <StatusGlyph
                              level="warning"
                              label={t('modals.importAgent.missing')}
                            />
                            {t(
                              s.reason === 'ambiguous'
                                ? 'modals.importAgent.sourceAmbiguous'
                                : 'modals.importAgent.sourceMissing',
                              { name: sourceLabel(s), ...noEscape },
                            )}
                          </p>
                        )}
                      <FormField
                        float={false}
                        label={t('modals.importAgent.sourceFor', {
                          name: sourceLabel(s),
                          ...noEscape,
                        })}
                      >
                        <Select
                          value={mappedValue(sourceMap, s.key || s.name)}
                          onValueChange={(value) =>
                            setResolution('sources', (prev) =>
                              mapped(prev, s.key || s.name, value),
                            )
                          }
                        >
                          <SelectTrigger className="w-full">
                            <SelectValue
                              placeholder={t(
                                'modals.importAgent.leaveUnattached',
                              )}
                            />
                          </SelectTrigger>
                          <SelectContent>
                            <SelectItem value={UNATTACHED}>
                              {t('modals.importAgent.leaveUnattached')}
                            </SelectItem>
                            {sourceOptions.map(({ id, label }) => (
                              <SelectItem key={id} value={id}>
                                {label}
                              </SelectItem>
                            ))}
                          </SelectContent>
                        </Select>
                      </FormField>
                    </div>
                  ),
                )}
              </Section>
            )}

            {plan.tools.length > 0 && (
              <Section title={t('modals.importAgent.tools')}>
                {plan.tools.map((tool) => (
                  <div key={tool.key} className="flex flex-col gap-1">
                    {tool.status === 'builtin' && (
                      <p className="flex items-center gap-2 text-sm">
                        <StatusGlyph
                          level="success"
                          label={t('modals.importAgent.matched')}
                        />
                        {t('modals.importAgent.toolBuiltin', {
                          type: tool.type,
                          ...noEscape,
                        })}
                      </p>
                    )}
                    {tool.status === 'reuse' && (
                      <p className="flex items-center gap-2 text-sm">
                        <StatusGlyph
                          level="success"
                          label={t('modals.importAgent.matched')}
                        />
                        {t('modals.importAgent.toolReuse', {
                          name: tool.name || tool.type,
                          ...noEscape,
                        })}
                      </p>
                    )}
                    {tool.status === 'unavailable' && (
                      <Alert variant="warning">
                        <AlertDescription>
                          {t('modals.importAgent.toolUnavailable', {
                            type: tool.type,
                            ...noEscape,
                          })}
                        </AlertDescription>
                      </Alert>
                    )}
                    {tool.status === 'create' && (
                      <div className="flex flex-col gap-2">
                        <p className="text-sm">
                          {t('modals.importAgent.toolCreate', {
                            name: tool.name || tool.type,
                            ...noEscape,
                          })}
                        </p>
                        {(tool.requires_secrets || []).map((field) => (
                          <Input
                            key={field}
                            type="password"
                            placeholder={t(
                              'modals.importAgent.secretPlaceholder',
                              { field, ...noEscape },
                            )}
                            value={mappedValue(
                              toolSecrets[tool.key] ?? {},
                              field,
                            )}
                            onChange={(e) =>
                              setToolSecret(tool.key, field, e.target.value)
                            }
                          />
                        ))}
                      </div>
                    )}
                  </div>
                ))}
              </Section>
            )}

            {plan.models.some(
              (m) => m.status === 'create' || leftOffReason(m),
            ) && (
              <Section title={t('modals.importAgent.models')}>
                {plan.models.filter(leftOffReason).map((m) => (
                  // Explain the permission or deployment policy that prevented this choice.
                  <Alert key={m.key || m.display_name} variant="warning">
                    <AlertDescription>
                      <p>
                        {t('modals.importAgent.modelLeftOff', {
                          name: modelLabel(m),
                          ...noEscape,
                        })}
                      </p>
                      <p>{t(leftOffReason(m) as string)}</p>
                    </AlertDescription>
                  </Alert>
                ))}
                {plan.models
                  .filter((m) => m.status === 'create')
                  .map((m) => (
                    <FormField
                      key={m.key || m.display_name}
                      float={false}
                      label={t('modals.importAgent.modelCustom', {
                        name: modelLabel(m),
                        ...noEscape,
                      })}
                    >
                      <Input
                        type="password"
                        placeholder={t('modals.importAgent.apiKeyPlaceholder')}
                        value={mappedValue(
                          modelKeys,
                          m.key || m.display_name || '',
                        )}
                        onChange={(e) =>
                          setResolution('modelKeys', (prev) => ({
                            ...prev,
                            [m.key || m.display_name || '']: e.target.value,
                          }))
                        }
                      />
                    </FormField>
                  ))}
              </Section>
            )}

            {Boolean(plan.model_choices?.length) && (
              <WorkflowModelDecisions
                choices={plan.model_choices ?? []}
                options={plan.replacement_models ?? []}
                decisions={workflowModels}
                suppliedKeys={suppliedKeys}
                onChoose={(step, decision) =>
                  setResolution('workflowModels', (prev) => {
                    const next = new Map(prev);
                    if (decision) next.set(step, decision);
                    else next.delete(step);
                    return next;
                  })
                }
              />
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

/** The localized reason the destination cannot use a custom model. */
function leftOffReason(model: PlanModel): string | null {
  if (model.status !== 'unavailable' || !model.reason) return null;
  return CUSTOM_MODEL_ERROR_KEYS[model.reason] ?? null;
}

function Section({
  title,
  children,
}: {
  title: string;
  children: React.ReactNode;
}) {
  return (
    <div className="flex flex-col gap-2">
      <p className="text-foreground text-sm font-medium">{title}</p>
      <div className="flex flex-col gap-2">{children}</div>
    </div>
  );
}
