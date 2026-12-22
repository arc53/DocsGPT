import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useDispatch, useSelector } from 'react-redux';

import modelService from './api/services/modelService';
import DocsGPTLogo from './assets/full-logo-b.svg';
import DocsGPTLogoWhite from './assets/full-logo-w.svg';
import { InlineMessage } from './components/ui/inline-message';
import {
  Select,
  SelectContent,
  SelectGroup,
  SelectItem,
  SelectLabel,
  SelectTrigger,
  SelectValue,
} from './components/ui/select';
import { selectFolderWorkspaceId } from './components/folders/folderWorkspace';
import HeroSuggestions from './hero/HeroSuggestions';
import { useDarkTheme } from './hooks';
import { groupModels } from './models/modelGroups';
import {
  selectAvailableModels,
  selectSelectedModel,
  selectToken,
  setAvailableModels,
  setSelectedModel,
} from './preferences/preferenceSlice';
import { captureWorkspace } from './workspace/requestWorkspace';

import type { Model } from './models/types';

/**
 * The model picker of the empty chat. The list is the workspace's (a team
 * offers no one's own custom models): it loads again after a sign-in or a
 * switch, and an answer from before a switch is dropped.
 */
export function HeroModelSelect({
  requireChoice = false,
}: {
  /** Refresh a refused model without implicitly switching to a new default. */
  requireChoice?: boolean;
}) {
  const dispatch = useDispatch();
  const selectedModel = useSelector(selectSelectedModel);
  const availableModels = useSelector(selectAvailableModels);
  const token = useSelector(selectToken);
  const workspaceId = useSelector(selectFolderWorkspaceId);
  const [loadedFor, setLoadedFor] = useState<{
    token: string | null;
    workspace: string;
    failed: boolean;
  } | null>(null);
  const listIsCurrent =
    loadedFor?.token === token && loadedFor?.workspace === workspaceId;

  useEffect(() => {
    let cancelled = false;
    const workspace = captureWorkspace();
    const loadModels = async () => {
      try {
        const response = await modelService.getModels(token);
        if (!response.ok) throw new Error('Failed to load models');
        const data = await response.json();
        if (cancelled || !workspace.isCurrent()) return;
        const transformed = modelService.transformModels(data.models || []);
        // After a refusal, refresh the list without choosing a new default
        // for the user or replacing a selection made during the request.
        dispatch(
          setAvailableModels(
            transformed,
            requireChoice ? undefined : (data.default_model_id ?? null),
          ),
        );
        setLoadedFor({ token, workspace: workspace.id, failed: false });
      } catch {
        if (!cancelled && workspace.isCurrent())
          setLoadedFor({ token, workspace: workspace.id, failed: true });
      }
    };
    void loadModels();
    return () => {
      cancelled = true;
    };
  }, [dispatch, token, workspaceId, requireChoice]);

  // Don't offer the refused model from the old list during a refresh.
  const awaitingReplacement =
    requireChoice && (!listIsCurrent || loadedFor.failed);
  return (
    <ModelSelect
      availableModels={awaitingReplacement ? [] : (availableModels ?? [])}
      selectedModel={selectedModel}
      onSelect={(model) => dispatch(setSelectedModel(model))}
      listIsCurrent={listIsCurrent}
      loadFailed={loadedFor?.failed}
    />
  );
}

/** Chat and workflow preview share the picker, but each owns its choice. */
export function ModelSelect({
  availableModels,
  selectedModel,
  onSelect,
  listIsCurrent = true,
  loadFailed = false,
}: {
  availableModels: Model[];
  selectedModel: Model | null;
  onSelect: (model: Model) => void;
  listIsCurrent?: boolean;
  loadFailed?: boolean;
}) {
  const { t } = useTranslation();
  const hasModels = availableModels.length > 0;
  const groups = groupModels(availableModels);
  const builtinModels = groups.builtin;
  // Until the list is this workspace's, custom models (a person's own or a
  // team's) wait: the old list may hold Personal's in a team, or another
  // team's.
  const userModels = listIsCurrent ? groups.user : [];
  const teamModels = listIsCurrent ? groups.team : [];
  const modelItems = (models: Model[]) =>
    models.map((model) => (
      <SelectItem key={model.id} value={model.id}>
        {model.display_name}
      </SelectItem>
    ));

  return (
    <>
      <Select
        value={selectedModel?.id ?? ''}
        onValueChange={(value) => {
          const model = availableModels.find((m) => m.id === value);
          if (model) onSelect(model);
        }}
        disabled={!hasModels}
      >
        <SelectTrigger
          aria-label={t('conversation.selectModel')}
          shape="pill"
          className="w-full"
          /* Model names are product names, and a page translator rewrapping
           this text as the model list loads breaks React's next commit. */
          translate="no"
        >
          <SelectValue placeholder={t('conversation.selectModel')} />
        </SelectTrigger>
        <SelectContent capped translate="no">
          {!hasModels ? (
            <div className="text-muted-foreground px-2 py-1.5 text-sm">
              {t('agents.form.modelsPopup.noOptionsMessage')}
            </div>
          ) : userModels.length === 0 && teamModels.length === 0 ? (
            modelItems(builtinModels)
          ) : (
            // Headings only once there are custom models to tell apart.
            <>
              {builtinModels.length > 0 && (
                <SelectGroup>
                  <SelectLabel>
                    {t('settings.customModels.modelsGroup.builtin')}
                  </SelectLabel>
                  {modelItems(builtinModels)}
                </SelectGroup>
              )}
              {teamModels.length > 0 && (
                <SelectGroup>
                  <SelectLabel>
                    {t('settings.customModels.team.pickerGroup')}
                  </SelectLabel>
                  {modelItems(teamModels)}
                </SelectGroup>
              )}
              {userModels.length > 0 && (
                <SelectGroup>
                  <SelectLabel>
                    {t('settings.customModels.modelsGroup.user')}
                  </SelectLabel>
                  {modelItems(userModels)}
                </SelectGroup>
              )}
            </>
          )}
        </SelectContent>
      </Select>
      {listIsCurrent && !selectedModel && (
        <InlineMessage
          level={hasModels ? 'info' : 'warning'}
          role="status"
          className="mt-2"
        >
          {loadFailed
            ? t('conversation.models.loadFailed')
            : hasModels
              ? t('conversation.models.choose')
              : t('conversation.models.none')}
        </InlineMessage>
      )}
    </>
  );
}

export default function Hero({
  handleQuestion,
}: {
  handleQuestion: ({
    question,
    isRetry,
  }: {
    question: string;
    isRetry?: boolean;
  }) => void;
}) {
  const [isDarkTheme] = useDarkTheme();

  return (
    <div className="text-foreground flex h-full w-full flex-col items-center justify-between">
      {/* Header Section */}
      <div className="flex grow flex-col items-center justify-center pt-8 md:pt-0">
        <div className="mb-4 flex items-center">
          <img
            className="h-7 w-auto"
            src={isDarkTheme ? DocsGPTLogoWhite : DocsGPTLogo}
            alt="DocsGPT"
          />
        </div>
        {/* Model Selector */}
        <div className="relative w-72">
          <HeroModelSelect />
        </div>
      </div>

      {/* Room for the most rows there can be (four 40px rows), filled from
          the bottom, so the logo above doesn't move as rows come and go. */}
      <div
        className="mb-3 flex min-h-40 w-full max-w-full flex-col justify-end"
        data-testid="hero-suggestions-slot"
      >
        <HeroSuggestions onAsk={(question) => handleQuestion({ question })} />
      </div>
    </div>
  );
}
