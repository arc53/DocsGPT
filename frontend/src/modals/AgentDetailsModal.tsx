import { ACTIONS } from '@/components/ui/actions';
import { envVar } from '@/env';
import type { TFunction } from 'i18next';
import { focusRing } from '@/lib/utils';
import { ExternalLink, Wallet } from 'lucide-react';
import { useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useDispatch, useSelector } from 'react-redux';

import ApiWriteAllowlist, {
  type GetSavedConfig,
} from '../agents/ApiWriteAllowlist';
import {
  outsideAccessOn,
  outsidePauseReason,
  rememberOutsideAccess,
} from '../agents/OwnerInactiveNotice';
import { Agent, type AgentConfig } from '../agents/types';
import payerService from '../api/services/payerService';
import userService from '../api/services/userService';
import CopyButton from '../components/CopyButton';
import {
  connectionErrorCode,
  connectionErrorMessage,
} from '../connectors/connectionErrors';
import { Alert, AlertAction, AlertDescription } from '../components/ui/alert';
import { Button } from '../components/ui/button';
import { ActionMenu } from '../components/ui/dropdown-menu';
import { Modal } from '../components/ui/modal';
import { SectionHeader } from '../components/ui/section-header';
import { ActiveState } from '../models/misc';
import { showActionToast } from '../notifications/actionToastSlice';
import { paidByText } from '../payer/pauseReason';
import TakeOverModal from '../payer/TakeOverModal';
import type { OutsideAccess } from '../payer/types';
import { selectToken } from '../preferences/preferenceSlice';
import { isOwner } from '../utils/accessUtils';
import { readerIdFromToken } from '../utils/personLabel';
import ConfirmationModal from './ConfirmationModal';

const baseURL = envVar('VITE_BASE_URL');
// The public and webhook URLs are raw links in running text.
const linkFocus = `${focusRing} rounded-sm outline-none`;

/**
 * What to say about a refused call: the app's words for a refusal over a
 * team's account (naming the tools that keep the agent inside the team),
 * else the backend's `message`, else null.
 */
const errorMessage = async (
  response: Response,
  t: TFunction,
): Promise<string | null> => {
  try {
    const body = await response.json();
    if (connectionErrorCode(body))
      return connectionErrorMessage(t, body, { status: response.status });
    return typeof body?.message === 'string' && body.message.trim()
      ? body.message
      : null;
  } catch {
    return null;
  }
};

/**
 * Who pays for an agent's key, public link and webhook ("Paid by Dana"), or
 * why they are paused, with Take over for a reader the server lets take it
 * over. Shown only while something is on.
 *
 * Args:
 *   agent: The agent.
 *   outside: Its `outside_access`.
 *   onChange: Receives the block a Take over answered with.
 */
function OutsidePayer({
  agent,
  outside,
  onChange,
}: {
  agent: Agent;
  outside: OutsideAccess;
  onChange: (access: OutsideAccess) => void;
}) {
  const { t, i18n } = useTranslation();
  const dispatch = useDispatch();
  const token = useSelector(selectToken);
  const teamId =
    agent.workspace?.kind === 'team' ? agent.workspace.team_id : null;
  const teamName = useSelector(
    (state: {
      workspace?: { workspaces?: { id: string; name?: string | null }[] };
    }) =>
      (teamId &&
        state.workspace?.workspaces?.find((row) => row.id === teamId)?.name) ||
      null,
  );
  const me = readerIdFromToken(token);
  const [takeOverState, setTakeOverState] = useState<ActiveState>('INACTIVE');

  const handleTakeOver = async () => {
    if (!agent.id) return;
    const result = await payerService.takeOverOutsideAccess(agent.id, token);
    onChange(result.outside_access);
    rememberOutsideAccess(agent.id, result.outside_access);
    dispatch(
      showActionToast({
        variant: 'success',
        message: t('payer.access.takenOver'),
      }),
    );
  };

  const pauseReason = outsidePauseReason(t, agent, outside, {
    me,
    teamName,
    language: i18n?.language,
  });
  const paidBy = paidByText(t, outside.paid_by, me);
  const takeOverLabel = t('payer.common.takeOver.submit');
  const openTakeOver = () => setTakeOverState('ACTIVE');

  return (
    <>
      {outside.paused_for ? (
        <Alert variant="warning">
          <AlertDescription>
            <p>
              {pauseReason
                ? t('payer.access.notice', {
                    reason: pauseReason,
                    interpolation: { escapeValue: false },
                  })
                : t('payer.access.noticeUnknown')}
              {outside.can_take_over ? (
                <>
                  {' '}
                  <AlertAction onClick={openTakeOver}>
                    {takeOverLabel}
                  </AlertAction>
                </>
              ) : null}
            </p>
          </AlertDescription>
        </Alert>
      ) : paidBy ? (
        <div className="flex items-center justify-between gap-3">
          <p className="text-muted-foreground flex min-w-0 items-center gap-2 text-sm">
            <Wallet className="size-4 shrink-0" aria-hidden="true" />
            <span className="truncate">{paidBy}</span>
          </p>
          {outside.can_take_over ? (
            <Button
              place="row"
              type="button"
              variant="outline"
              className="shrink-0"
              onClick={openTakeOver}
            >
              <ACTIONS.takeOver.icon />
              {takeOverLabel}
            </Button>
          ) : null}
        </div>
      ) : null}
      <TakeOverModal
        kind="outside_access"
        name={agent.name}
        payer={outside.paid_by}
        modalState={takeOverState}
        setModalState={setTakeOverState}
        onConfirm={handleTakeOver}
      />
    </>
  );
}

type AgentDetailsModalProps = {
  agent: Agent;
  mode: 'new' | 'edit' | 'draft';
  modalState: ActiveState;
  setModalState: (state: ActiveState) => void;
  onKeyRegenerated?: (key: string) => void;
  /** The agent's saved config and new `updated_at` after its API-key write allowlist changed. */
  onConfigChange?: (config: AgentConfig, updatedAt?: string) => void;
  /** The agent's last saved config, which an allowlist change saves onto. */
  getSavedConfig?: GetSavedConfig;
  /** Open with the API write allowlist unfolded (sent here to allow changes). */
  openApiWrites?: boolean;
};

export default function AgentDetailsModal(props: AgentDetailsModalProps) {
  // Keep local changes across openings, never across agents. Late responses
  // then belong to the previous instance, including its URLs and confirms.
  return <AgentDetails key={props.agent.id} {...props} />;
}

function AgentDetails({
  agent,
  modalState,
  setModalState,
  onKeyRegenerated,
  onConfigChange,
  getSavedConfig,
  openApiWrites = false,
}: AgentDetailsModalProps) {
  const { t } = useTranslation();
  const token = useSelector(selectToken);
  // The agent's team row: its name and whether it is locked.
  const teamId =
    agent.workspace?.kind === 'team' ? agent.workspace.team_id : null;
  const teamRow = useSelector(
    (state: {
      workspace?: {
        workspaces?: {
          id: string;
          name?: string | null;
          outside_policy?: string | null;
        }[];
      };
    }) =>
      (teamId &&
        state.workspace?.workspaces?.find((row) => row.id === teamId)) ||
      null,
  );

  // Who pays for the key, link and webhook, and why they are paused: only
  // for a reader who manages them (the server leaves it out otherwise).
  const [access, setAccess] = useState<OutsideAccess | null>(
    agent.outside_access ?? null,
  );
  // Generate works before a newly published agent has a payer record. Keep
  // it on until Turn off or an empty URL read. Until either source tells us,
  // leave the state unknown so the modal doesn't claim the webhook is off.
  const [localWebhook, setLocalWebhook] = useState<boolean>();
  const outside =
    access && localWebhook ? { ...access, webhook: true } : access;
  const webhookOn = outside?.webhook ?? localWebhook;
  const pendingOutside = useRef<{ webhookOff: boolean } | null>(null);

  const [sharedToken, setSharedToken] = useState<string | null>(
    agent.shared_token ?? null,
  );
  const [apiKey, setApiKey] = useState<string | null>(null);
  const [webhookUrl, setWebhookUrl] = useState<string | null>(null);
  const [resetKeyConfirmState, setResetKeyConfirmState] =
    useState<ActiveState>('INACTIVE');
  const [resetUrlConfirmState, setResetUrlConfirmState] =
    useState<ActiveState>('INACTIVE');
  const [turnOffConfirmState, setTurnOffConfirmState] =
    useState<ActiveState>('INACTIVE');
  // A failed generate, shown in the modal until the next attempt.
  const [error, setError] = useState<string | null>(null);
  // A failed key reset, shown in its confirm.
  const [resetKeyError, setResetKeyError] = useState<string>();
  // A failed webhook reset or turn off, shown in its confirm.
  const [resetUrlError, setResetUrlError] = useState<string>();
  const [turnOffError, setTurnOffError] = useState<string>();
  const [loadingStates, setLoadingStates] = useState({
    publicLink: false,
    apiKey: false,
    webhook: false,
    webhookRead: false,
  });

  const setLoading = (key: keyof typeof loadingStates, state: boolean) => {
    setLoadingStates((prev) => ({ ...prev, [key]: state }));
  };
  // The newest call of each key: only it ends the spinner, so an earlier
  // opening's read that lands late doesn't stop this opening's wait.
  const latestRun = useRef({
    publicLink: 0,
    apiKey: 0,
    webhook: 0,
    webhookRead: 0,
  });
  // Counts closings: a URL made or reset in an earlier opening that lands
  // after closing isn't shown, so the next opening reads it again.
  const opening = useRef(0);
  // An operation that completes after switching agents must not start a
  // payer refresh or forward a regenerated key to the new form.
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  /**
   * Runs one of the modal's calls and reports its failure.
   *
   * @param key Which button shows the spinner.
   * @param request The call; resolves to the response.
   * @param onSuccess Receives the parsed body of a successful response.
   * @param onFailure Receives the failure message; the modal's Alert by default.
   */
  const run = async (
    key: keyof typeof loadingStates,
    request: () => Promise<Response>,
    onSuccess: (data: Record<string, string>) => void,
    onFailure: (message: string) => void = setError,
  ) => {
    const call = ++latestRun.current[key];
    setLoading(key, true);
    setError(null);
    let failure: string | null = null;
    try {
      const response = await request();
      if (response.ok) {
        const data = await response.json();
        if (mounted.current) onSuccess(data);
      } else
        failure =
          (await errorMessage(response, t)) ??
          t('modals.agentDetails.actionFailed');
    } catch {
      failure = t('modals.agentDetails.actionFailed');
    } finally {
      if (mounted.current && latestRun.current[key] === call)
        setLoading(key, false);
    }
    if (mounted.current && failure !== null) onFailure(failure);
  };

  /**
   * Reads who pays again once something was turned on: on a team agent the
   * Admin who turns it on pays for it, which may end a pause.
   */
  const refreshOutside = async () => {
    if (!agent.id) return;
    const read = { webhookOff: false };
    pendingOutside.current = read;
    try {
      const response = await userService.getAgent(agent.id, token);
      if (!response.ok) return;
      const body = (await response.json()) as Partial<Agent>;
      if (read !== pendingOutside.current || !body.outside_access) return;
      const refreshed = read.webhookOff
        ? { ...body.outside_access, webhook: false }
        : body.outside_access;
      setAccess(refreshed);
      rememberOutsideAccess(agent.id, refreshed);
    } catch {
      // Keep the last known payer. The webhook's own response still applies.
    } finally {
      if (pendingOutside.current === read) pendingOutside.current = null;
    }
  };

  const handleGeneratePublicLink = () =>
    run(
      'publicLink',
      () => userService.shareAgent({ id: agent.id ?? '', shared: true }, token),
      (data) => {
        setSharedToken(data.shared_token);
        void refreshOutside();
      },
    );

  const handleGenerateWebhook = () => {
    const at = opening.current;
    return run(
      'webhook',
      () => userService.getAgentWebhook(agent.id ?? '', token),
      (data) => {
        if (opening.current === at) setWebhookUrl(data.webhook_url);
        setLocalWebhook(true);
        void refreshOutside();
      },
    );
  };

  const handleRegenerateKey = () =>
    run(
      'apiKey',
      () => userService.regenerateAgentKey(agent.id ?? '', token),
      (data) => {
        setApiKey(data.key);
        onKeyRegenerated?.(data.key);
        void refreshOutside();
      },
      // The reset confirm stays open and shows the failure itself.
      (message) => {
        setResetKeyError(message);
        throw new Error(message);
      },
    );

  /**
   * Replaces the webhook URL; the old one stops working. A failure stays in
   * the confirm, as a key reset's does.
   */
  const handleRegenerateWebhook = () => {
    const at = opening.current;
    return run(
      'webhook',
      () => userService.regenerateAgentWebhook(agent.id ?? '', token),
      (data) => {
        if (opening.current === at) setWebhookUrl(data.webhook_url);
        setLocalWebhook(true);
        void refreshOutside();
      },
      (message) => {
        setResetUrlError(message);
        throw new Error(message);
      },
    );
  };

  // A pending payer read may predate the removal. Only its webhook flag is
  // stale. A public link or API key still needs the rest of the response.
  const forgetWebhook = () => {
    if (pendingOutside.current) pendingOutside.current.webhookOff = true;
    setWebhookUrl(null);
    setLocalWebhook(false);
    setAccess((prev) => (prev ? { ...prev, webhook: false } : prev));
  };

  /**
   * Turns the webhook off: its URL stops working and the section is back to
   * Generate, which makes a new one.
   */
  const handleTurnOffWebhook = () =>
    run(
      'webhook',
      () => userService.turnOffAgentWebhook(agent.id ?? '', token),
      () => {
        forgetWebhook();
        // What is still on, and so who pays and whether it is paused.
        void refreshOutside();
      },
      (message) => {
        setTurnOffError(message);
        throw new Error(message);
      },
    );

  // A webhook that is on shows its URL from the start, so it can be copied,
  // reset or turned off. The read never makes a URL: `webhook: true` may be
  // stale (the page keeps the agent it loaded), and Generate's call would
  // turn a webhook that is off by now back on.
  useEffect(() => {
    // A reset may still be in flight from the last opening. Read only
    // once the write has settled, so the old URL cannot win that race.
    if (
      modalState !== 'ACTIVE' ||
      !webhookOn ||
      webhookUrl ||
      loadingStates.webhook ||
      !agent.id
    )
      return;
    // A read that lands after closing, or after a turn off, says nothing
    // about the URL now.
    let live = true;
    void run(
      'webhookRead',
      () => userService.readAgentWebhook(agent.id ?? '', token),
      (data) => {
        if (!live) return;
        if (data.webhook_url) setWebhookUrl(data.webhook_url);
        else forgetWebhook();
      },
      (message) => {
        if (live) setError(message);
      },
    );
    return () => {
      live = false;
    };
  }, [modalState, webhookOn, webhookUrl, loadingStates.webhook, agent.id]);

  // The modal stays mounted between openings, and the URL may be reset or
  // turned off elsewhere meanwhile: closing forgets it, so the next opening
  // reads it again.
  useEffect(() => {
    if (modalState === 'ACTIVE') return;
    opening.current += 1;
    setWebhookUrl(null);
  }, [modalState]);

  // Each follows its own field: the page hands down a new copy of the agent
  // on every form edit, and what the modal turned on since isn't in it.
  useEffect(() => {
    setSharedToken(agent.shared_token ?? null);
  }, [agent.id, agent.shared_token]);
  useEffect(() => {
    setApiKey(agent.key ?? null);
  }, [agent.id, agent.key]);
  useEffect(() => {
    setAccess(agent.outside_access ?? null);
    return () => {
      pendingOutside.current = null;
    };
  }, [agent.id, agent.outside_access]);

  // A locked team's agents are reached from nowhere outside it: nothing can
  // be turned on, and what is on is paused (the payer notice says so then).
  const teamLocked =
    teamRow?.outside_policy === 'locked' ||
    outside?.paused_for?.reason === 'team_locked';
  const pauseSaysLocked =
    !!outside &&
    outsideAccessOn(outside) &&
    outside.paused_for?.reason === 'team_locked';

  return (
    <>
      <Modal
        open={modalState === 'ACTIVE'}
        onOpenChange={(o) => !o && setModalState('INACTIVE')}
        title={t('modals.agentDetails.title')}
      >
        <div>
          {error && (
            <Alert variant="destructive" className="mt-6">
              <AlertDescription>{error}</AlertDescription>
            </Alert>
          )}
          <div className="mt-8 flex flex-col gap-6">
            {teamLocked && !pauseSaysLocked ? (
              <Alert variant="info" role="note">
                <AlertDescription>
                  {teamRow?.name
                    ? t('modals.agentDetails.teamLocked', {
                        team: teamRow.name,
                        interpolation: { escapeValue: false },
                      })
                    : t('modals.agentDetails.teamLockedNoTeam')}
                </AlertDescription>
              </Alert>
            ) : null}
            {/* Who pays for all three ways in, or why they are paused. */}
            {outside && outsideAccessOn(outside) ? (
              <OutsidePayer
                agent={agent}
                outside={outside}
                onChange={(next) => {
                  // A successful Take over supersedes an earlier payer read.
                  pendingOutside.current = null;
                  setAccess(next);
                }}
              />
            ) : null}
            <div className="flex flex-col gap-3">
              <div>
                <SectionHeader
                  as="h3"
                  size="xs"
                  actions={
                    !sharedToken && !teamLocked ? (
                      <Button
                        place="row"
                        type="button"
                        variant="outline"
                        onClick={handleGeneratePublicLink}
                        loading={loadingStates.publicLink}
                      >
                        <ACTIONS.generate.icon />
                        {t('modals.agentDetails.generate')}
                      </Button>
                    ) : undefined
                  }
                  title={t('modals.agentDetails.publicLink')}
                />
              </div>
              {sharedToken ? (
                <div className="flex flex-col gap-2">
                  <p className="text-foreground flex min-w-0 items-center gap-2 text-sm leading-normal font-medium wrap-anywhere">
                    <a
                      href={`${baseURL}/shared/agent/${sharedToken}`}
                      target="_blank"
                      rel="noreferrer"
                      className={linkFocus}
                    >
                      {`${baseURL}/shared/agent/${sharedToken}`}
                    </a>
                    <CopyButton
                      textToCopy={`${baseURL}/shared/agent/${sharedToken}`}
                      className="shrink-0"
                    />
                  </p>
                  <Button
                    variant="link"
                    size="inline"
                    asChild
                    className="w-fit"
                  >
                    <a
                      href="https://docs.docsgpt.cloud/Agents/basics#core-components-of-an-agent"
                      target="_blank"
                      rel="noopener noreferrer"
                    >
                      {t('modals.agentDetails.learnMore')}
                      <ExternalLink />
                    </a>
                  </Button>
                </div>
              ) : (
                <p className="text-muted-foreground text-sm">
                  {t('modals.agentDetails.notGenerated')}
                </p>
              )}
            </div>
            <div className="flex flex-col gap-3">
              <SectionHeader
                as="h3"
                size="xs"
                title={t('modals.agentDetails.apiKey')}
                actions={
                  apiKey && !apiKey.includes('...') ? (
                    <Button size="inline" asChild variant="link">
                      <a
                        href={`https://widget.docsgpt.cloud/?api-key=${apiKey}`}
                        target="_blank"
                        rel="noopener noreferrer"
                      >
                        {t('modals.agentDetails.test')}
                        <ExternalLink />
                      </a>
                    </Button>
                  ) : !teamLocked && (apiKey || agent.status !== 'draft') ? (
                    <Button
                      type="button"
                      place="row"
                      variant={apiKey ? 'ghost-destructive' : 'outline'}
                      onClick={() => setResetKeyConfirmState('ACTIVE')}
                      loading={loadingStates.apiKey}
                    >
                      {apiKey ? (
                        <>
                          <ACTIONS.reset.icon />
                          {t('modals.agentDetails.resetKey')}
                        </>
                      ) : (
                        <>
                          <ACTIONS.generate.icon />
                          {t('modals.agentDetails.generate')}
                        </>
                      )}
                    </Button>
                  ) : undefined
                }
              />
              {apiKey ? (
                <div className="text-foreground flex min-w-0 items-center gap-2 text-sm font-medium wrap-anywhere">
                  {apiKey}
                  {!apiKey.includes('...') && (
                    <CopyButton textToCopy={apiKey} />
                  )}
                </div>
              ) : (
                <p className="text-muted-foreground text-sm">
                  {agent.status === 'draft'
                    ? t('modals.agentDetails.apiKeyAfterPublish')
                    : t('modals.agentDetails.notGenerated')}
                </p>
              )}
            </div>
            <div className="flex flex-col gap-3">
              <div>
                <SectionHeader
                  as="h3"
                  size="xs"
                  actions={
                    teamLocked ? undefined : !webhookUrl ? (
                      <Button
                        place="row"
                        type="button"
                        variant="outline"
                        onClick={handleGenerateWebhook}
                        loading={
                          loadingStates.webhook || loadingStates.webhookRead
                        }
                      >
                        <ACTIONS.generate.icon />
                        {t('modals.agentDetails.generate')}
                      </Button>
                    ) : (
                      <>
                        <Button
                          type="button"
                          place="row"
                          variant="ghost-destructive"
                          onClick={() => setResetUrlConfirmState('ACTIVE')}
                          loading={loadingStates.webhook}
                        >
                          <ACTIONS.reset.icon />
                          {t('modals.agentDetails.resetUrl')}
                        </Button>
                        <ActionMenu
                          size="panel"
                          triggerLabel={t('modals.agentDetails.webhookActions')}
                          options={[
                            {
                              icon: ACTIONS.turnOff.icon,
                              label: t('modals.agentDetails.turnOffWebhook'),
                              variant: 'destructive',
                              onClick: () => setTurnOffConfirmState('ACTIVE'),
                            },
                          ]}
                        />
                      </>
                    )
                  }
                  title={t('modals.agentDetails.webhookUrl')}
                />
              </div>
              {webhookUrl ? (
                <div className="flex flex-col gap-2">
                  <p className="text-foreground flex min-w-0 items-center gap-2 text-sm leading-normal font-medium wrap-anywhere">
                    <a
                      href={webhookUrl}
                      target="_blank"
                      rel="noreferrer"
                      className={linkFocus}
                    >
                      {webhookUrl}
                    </a>
                    <CopyButton textToCopy={webhookUrl} className="shrink-0" />
                  </p>
                  <Button
                    variant="link"
                    size="inline"
                    asChild
                    className="w-fit"
                  >
                    <a
                      href="https://docs.docsgpt.cloud/Agents/basics#core-components-of-an-agent"
                      target="_blank"
                      rel="noopener noreferrer"
                    >
                      {t('modals.agentDetails.learnMore')}
                      <ExternalLink />
                    </a>
                  </Button>
                </div>
              ) : webhookOn === false ? (
                <p className="text-muted-foreground text-sm">
                  {t('modals.agentDetails.notGenerated')}
                </p>
              ) : null}
            </div>
            {/* Changes others can make as the owner, through the API, the
                widget and the public link alike: the modal's last group. It
                acts on the owner's connected accounts, so only the owner
                changes it (the server keeps it otherwise), and it lists the
                writes once the agent has a key. */}
            {apiKey && isOwner(agent) && (
              <ApiWriteAllowlist
                agent={agent}
                onConfigChange={onConfigChange}
                getSavedConfig={getSavedConfig}
                defaultOpen={openApiWrites}
              />
            )}
          </div>
        </div>
      </Modal>
      <ConfirmationModal
        message={t('modals.agentDetails.resetKeyConfirm', {
          interpolation: { escapeValue: false },
          name: agent.name,
        })}
        description={t('modals.agentDetails.resetKeyConsequence')}
        modalState={resetKeyConfirmState}
        setModalState={setResetKeyConfirmState}
        submitLabel={t('modals.agentDetails.reset')}
        handleSubmit={handleRegenerateKey}
        error={resetKeyError}
        variant="destructive"
      />
      <ConfirmationModal
        message={t('modals.agentDetails.resetWebhookConfirm', {
          interpolation: { escapeValue: false },
          name: agent.name,
        })}
        description={t('modals.agentDetails.resetWebhookConsequence')}
        modalState={resetUrlConfirmState}
        setModalState={setResetUrlConfirmState}
        submitLabel={t('modals.agentDetails.reset')}
        handleSubmit={handleRegenerateWebhook}
        error={resetUrlError}
        variant="destructive"
      />
      <ConfirmationModal
        message={t('modals.agentDetails.turnOffWebhookConfirm', {
          interpolation: { escapeValue: false },
          name: agent.name,
        })}
        description={t('modals.agentDetails.turnOffWebhookConsequence')}
        modalState={turnOffConfirmState}
        setModalState={setTurnOffConfirmState}
        submitLabel={t('modals.agentDetails.turnOff')}
        handleSubmit={handleTurnOffWebhook}
        error={turnOffError}
        variant="destructive"
      />
    </>
  );
}
