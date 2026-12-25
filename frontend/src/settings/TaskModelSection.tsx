import React from 'react';
import { useTranslation } from 'react-i18next';
import { useDispatch, useSelector } from 'react-redux';

import modelService from '../api/services/modelService';
import userService from '../api/services/userService';
import { EmptyState } from '../components/ui/empty-state';
import { SettingRows } from '../components/ui/setting-row';
import { Skeleton } from '../components/ui/skeleton';
import { resetDrafterConfigCache } from '../drafter/useDrafterConfig';
import {
  isCatalogModel,
  offeredModels,
  withHiddenModels,
} from '../models/modelGroups';
import { isTeamModel } from '../models/teamModels';
import type { Model } from '../models/types';
import { showActionToast } from '../notifications/actionToastSlice';
import { selectToken } from '../preferences/preferenceSlice';
import {
  PERSONAL_WORKSPACE,
  workspaceHeader,
} from '../workspace/requestWorkspace';
import TaskModelRow, {
  refusedModel,
  TASK_MODEL_UNAVAILABLE as UNAVAILABLE,
} from './components/TaskModelRow';
import GeneralSection from './GeneralSection';

/** No pick of the user's own (saved as null): the instance's model runs, and shows as the picked one. */
const INSTANCE_DEFAULT = '__instance__';

type Loaded = {
  /** The caller's pick, `UNAVAILABLE`, else `INSTANCE_DEFAULT`. */
  value: string;
  /** What the server holds, as `value`: a hidden model stays listed while it is saved. */
  saved: string;
  models: Model[];
  /** What runs without a pick: the admin's, TASK_MODEL_ID or the default model; null when none can. */
  instanceModelId: string | null;
  /**
   * The model whose provider refused its key on the user's last task
   * (`task_model_error`, code `model_auth`); null when none did.
   */
  refusedModelId: string | null;
};

/**
 * Settings › General › Models: the task model, which runs DocsGPT's own jobs
 * (the drafter, graph extraction, monitor checks) for this user. The list is
 * the models alone, as in the chat's picker, and one is always picked: the
 * user's own, else the instance's (whatever the admin sets), which shows as
 * picked without being saved. Picking the instance's model saves no pick, so
 * the user follows the instance; any other model is the user's own pick.
 * With no model the instance can run, or one the list doesn't carry, no
 * option is picked. A stored pick that can no longer run shows no option and
 * a note saying the instance default runs; picking any option replaces it.
 * A model whose provider refused its key on the user's last task
 * (`task_model_error`) is marked "· key refused" in the list, still pickable
 * since an admin can fix the key, and while it is the one that runs a
 * warning says so.
 * The trigger grows with its value up to 384px, then ends in "…".
 * Saved to the server on change, one save at a time: a pick made while one
 * is in flight waits, and only the latest such pick goes out. A failed save
 * puts the last saved pick back. A skeleton row stands in while it loads and
 * a load error with Retry when the fetch fails; a server from before the
 * task model hides the section.
 */
export default function TaskModelSection() {
  const { t } = useTranslation();
  const dispatch = useDispatch();
  const token = useSelector(selectToken);
  const id = React.useId();
  const [loaded, setLoaded] = React.useState<Loaded | null>(null);
  const [failed, setFailed] = React.useState(false);
  // An older server has no task model: the section stays hidden.
  const [unsupported, setUnsupported] = React.useState(false);
  const [attempt, setAttempt] = React.useState(0);
  // What the server holds, as a Select value.
  const savedValue = React.useRef(INSTANCE_DEFAULT);
  // One save at a time; the latest pick made meanwhile waits here.
  const saving = React.useRef(false);
  const queued = React.useRef<string | null>(null);

  React.useEffect(() => {
    let cancelled = false;
    Promise.all([
      userService.getPreferences(token),
      // The task model is the person's own setting, their custom models
      // included, whatever workspace the app is in: Personal's list.
      modelService.getModels(token, workspaceHeader(PERSONAL_WORKSPACE)),
    ])
      .then(async ([prefsRes, modelsRes]) => {
        if (!prefsRes?.ok || !modelsRes?.ok) throw new Error('load failed');
        const prefs = await prefsRes.json();
        const data = await modelsRes.json();
        if (cancelled) return;
        // A server from before the task model sends no such field.
        if (!prefs || !('instance_task_model_id' in prefs)) {
          setUnsupported(true);
          return;
        }
        // A team's model is never the person's own setting (Personal's list
        // carries none; this holds should it ever).
        const models = modelService
          .transformModels(withHiddenModels(data ?? {}))
          .filter((m) => !isTeamModel(m));
        const picked =
          typeof prefs.task_model_id === 'string' &&
          models.some((m) => m.id === prefs.task_model_id)
            ? prefs.task_model_id
            : prefs.task_model_unavailable === true
              ? UNAVAILABLE
              : INSTANCE_DEFAULT;
        const instanceModelId =
          typeof prefs.instance_task_model_id === 'string' &&
          prefs.instance_task_model_id
            ? prefs.instance_task_model_id
            : null;
        savedValue.current = picked;
        setLoaded({
          value: picked,
          saved: picked,
          models,
          instanceModelId,
          refusedModelId: refusedModel(prefs.task_model_error),
        });
      })
      .catch(() => {
        if (!cancelled) setFailed(true);
      });
    return () => {
      cancelled = true;
    };
  }, [token, attempt]);

  if (unsupported) return null;
  const title = t('settings.general.sections.models');
  if (!loaded) {
    return (
      <GeneralSection title={title}>
        {failed ? (
          <EmptyState
            size="sm"
            tone="destructive"
            illustration="none"
            title={t('settings.general.taskModelLoadError')}
            onRetry={() => {
              setFailed(false);
              setAttempt((n) => n + 1);
            }}
          />
        ) : (
          <div
            aria-busy="true"
            className="flex flex-col gap-2 sm:flex-row sm:items-center sm:gap-4"
          >
            <div className="flex min-w-0 flex-1 flex-col gap-1">
              <Skeleton className="h-4 w-28" />
              <Skeleton className="h-3 w-72 max-w-full" />
            </div>
            <Skeleton className="h-9.5 w-full rounded-full sm:w-56" />
          </div>
        )}
      </GeneralSection>
    );
  }

  const offered = offeredModels(loaded.models, [
    loaded.value,
    loaded.saved,
    loaded.instanceModelId,
  ]);
  // The instance's model as an option; null when the list doesn't carry it.
  const instanceOption =
    loaded.instanceModelId !== null &&
    loaded.models.some((m) => m.id === loaded.instanceModelId)
      ? loaded.instanceModelId
      : null;
  // The model that runs now: the pick, else the instance default.
  const running =
    loaded.value === INSTANCE_DEFAULT || loaded.value === UNAVAILABLE
      ? loaded.instanceModelId
      : loaded.value;

  const save = async (value: string): Promise<boolean> => {
    try {
      const response = await userService.updatePreferences(
        { task_model_id: value === INSTANCE_DEFAULT ? null : value },
        token,
      );
      return !!response?.ok;
    } catch {
      return false;
    }
  };

  // Saves `first`, then whatever was picked while it was in flight, until
  // nothing waits; only when the last save fails does the pick roll back.
  const flush = async (first: string) => {
    saving.current = true;
    let next: string | null = first;
    let failed = false;
    while (next !== null) {
      const value: string = next;
      queued.current = null;
      failed = false;
      if (value !== savedValue.current) {
        failed = !(await save(value));
        if (!failed) {
          savedValue.current = value;
          setLoaded((current) =>
            current ? { ...current, saved: value } : null,
          );
          resetDrafterConfigCache();
        }
      }
      next = queued.current;
    }
    saving.current = false;
    if (!failed) return;
    const previous = savedValue.current;
    setLoaded((current) => (current ? { ...current, value: previous } : null));
    dispatch(
      showActionToast({
        variant: 'destructive',
        message: t('settings.general.taskModelSaveFailed'),
      }),
    );
  };

  const change = (modelId: string) => {
    // The instance's model is no pick of the user's own: they follow it.
    const next = modelId === instanceOption ? INSTANCE_DEFAULT : modelId;
    if (next === loaded.value) return;
    setLoaded((current) => (current ? { ...current, value: next } : null));
    if (saving.current) {
      queued.current = next;
      return;
    }
    void flush(next);
  };

  return (
    <GeneralSection title={title}>
      <SettingRows>
        <TaskModelRow
          id={id}
          label={t('settings.general.taskModel')}
          description={t('settings.general.taskModelDescription')}
          value={
            loaded.value === INSTANCE_DEFAULT
              ? (instanceOption ?? '')
              : loaded.value
          }
          onChange={change}
          placeholder={t('conversation.selectModel')}
          groups={[
            {
              label: t('settings.customModels.modelsGroup.builtin'),
              models: offered.filter(isCatalogModel),
            },
            {
              label: t('settings.customModels.modelsGroup.user'),
              models: offered.filter((m) => m.source === 'user'),
            },
          ]}
          runningModelId={running}
          refusedModelId={loaded.refusedModelId}
          unavailableValue={t('settings.general.taskModelUnavailableValue')}
          refusedSuffix={t('settings.general.taskModelFailedItem')}
          unavailableNote={t('settings.general.taskModelUnavailable')}
          refusedNote={(model) =>
            t('settings.general.taskModelFailed', {
              model,
              interpolation: { escapeValue: false },
            })
          }
        />
      </SettingRows>
    </GeneralSection>
  );
}
