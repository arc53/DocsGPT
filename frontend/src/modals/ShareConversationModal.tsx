import copy from 'copy-to-clipboard';
import {
  ArrowRight,
  Ban,
  Copy,
  Link as LinkIcon,
  MessagesSquare,
} from 'lucide-react';
import {
  type MouseEvent,
  type ReactNode,
  useCallback,
  useEffect,
  useId,
  useRef,
  useState,
} from 'react';
import { useTranslation } from 'react-i18next';
import { useSelector } from 'react-redux';
import { Link } from 'react-router-dom';

import { agentEditPathFor } from '../agents/paths';
import conversationService from '../api/services/conversationService';
import { TEAM_ERROR_KEYS } from '../api/services/teamsService';
import CopyButton from '../components/CopyButton';
import {
  Alert,
  AlertAction,
  AlertDescription,
  AlertTitle,
} from '../components/ui/alert';
import { Avatar } from '../components/ui/avatar';
import { Button } from '../components/ui/button';
import { Card } from '../components/ui/card';
import { ActionMenu } from '../components/ui/dropdown-menu';
import { EmptyState } from '../components/ui/empty-state';
import { FormField } from '../components/ui/form-field';
import { Input } from '../components/ui/input';
import { ListRow, ListRows } from '../components/ui/list-row';
import { Modal } from '../components/ui/modal';
import { SectionHeader } from '../components/ui/section-header';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '../components/ui/select';
import { SettingRow } from '../components/ui/setting-row';
import { Skeleton } from '../components/ui/skeleton';
import { Switch } from '../components/ui/switch';
import { ActiveState, Doc } from '../models/misc';
import {
  selectPrompt,
  selectSelectedDocs,
  selectSourceDocs,
  selectToken,
} from '../preferences/preferenceSlice';
import { formatCount, formatDateOnly } from '../utils/dateTimeUtils';
import ConfirmationModal from './ConfirmationModal';

type StatusType = 'loading' | 'idle' | 'fetched' | 'failed';

type ShareLinkAgent = { id: string; name: string; agent_type: string };

/** A chat's public link, as `GET /api/share` lists it. */
type ShareLink = {
  identifier: string;
  is_promptable: boolean;
  first_n_queries: number;
  created_at: string;
  /** The caller's agent whose key a promptable link hands out. */
  agent: ShareLinkAgent | null;
  /** The caller's other links on that key, in this chat or another. */
  other_links: { conversation_name: string | null; created_at: string }[];
};

/** `GET /api/share`: the links, what the caller may create, and why not. */
type ShareInfo = {
  can_create: boolean;
  can_prompt: boolean;
  reason: 'not_owner' | 'team_locked' | 'workspace_role_required' | null;
  who: 'admins' | 'admins and editors' | null;
  links: ShareLink[];
};

// Past five links the dialog shows three and "Show all" (DESIGN › Modal).
const SHORT_LIST_MAX = 5;
const PREVIEW_LINKS = 3;
const COPIED_MS = 2000;

const linkAddress = (identifier: string) =>
  `${window.location.origin}/share/${identifier}`;

const shareRowText = (
  link: ShareLink,
  t: ReturnType<typeof useTranslation>['t'],
) => ({
  title: link.is_promptable
    ? t('modals.shareConv.links.promptable')
    : t('modals.shareConv.links.readOnly'),
  description: [
    formatDateOnly(link.created_at),
    t('modals.shareConv.links.messages', {
      count: link.first_n_queries,
      formatted: formatCount(link.first_n_queries),
    }),
    link.agent &&
      t('modals.shareConv.links.agent', {
        name: link.agent.name,
        interpolation: { escapeValue: false },
      }),
  ]
    .filter(Boolean)
    .join(' · '),
});

/** One link: its kind, date, length and agent, and its ⋯ (none in a confirm). */
function ShareLinkRow({
  link,
  onRevoke,
}: {
  link: ShareLink;
  onRevoke?: () => void;
}) {
  const { t } = useTranslation();
  const [copied, setCopied] = useState(false);
  const timer = useRef<number | undefined>(undefined);
  useEffect(() => () => window.clearTimeout(timer.current), []);

  const copyLink = async () => {
    try {
      if (!(await copy(linkAddress(link.identifier)))) return;
    } catch (err) {
      console.error('Failed to copy the link:', err);
      return;
    }
    setCopied(true);
    window.clearTimeout(timer.current);
    timer.current = window.setTimeout(() => setCopied(false), COPIED_MS);
  };

  const Icon = link.is_promptable ? MessagesSquare : LinkIcon;
  return (
    <ListRow
      leading={
        <Avatar size="sm" shape="square" variant="icon">
          <Icon aria-hidden className="size-4" />
        </Avatar>
      }
      {...shareRowText(link, t)}
      trailing={
        onRevoke && (
          <>
            <span className="sr-only" aria-live="polite" aria-atomic="true">
              {copied ? t('conversation.copied') : ''}
            </span>
            <ActionMenu
              triggerLabel={t('modals.shareConv.links.actions')}
              confirmed={copied}
              options={[
                {
                  label: t('modals.shareConv.links.copyLink'),
                  icon: Copy,
                  onClick: () => void copyLink(),
                },
                {
                  label: t('modals.shareConv.links.revoke'),
                  icon: Ban,
                  variant: 'destructive',
                  onClick: onRevoke,
                },
              ]}
            />
          </>
        )
      }
    />
  );
}

// A promptable link's chunk count: its default and bounds, as a source's own
// "Chunks to retrieve" and the server (`/api/share`) hold it.
const DEFAULT_SHARE_CHUNKS = 6;
const MAX_SHARE_CHUNKS = 500;

// The count typed text stands for, held to 1 to 500; null while the text is
// no number yet (an emptied field, a lone minus sign).
const parseShareChunks = (text: string): number | null => {
  const n = Number(text);
  if (text.trim() === '' || !Number.isFinite(n)) return null;
  return Math.min(MAX_SHARE_CHUNKS, Math.max(1, Math.trunc(n)));
};

export const ShareConversationModal = ({
  close,
  conversationId,
}: {
  close: () => void;
  conversationId: string;
}) => {
  const { t } = useTranslation();
  const token = useSelector(selectToken);

  const [identifier, setIdentifier] = useState<null | string>(null);
  const [status, setStatus] = useState<StatusType>('idle');
  // The server's reason for a refused link (someone else's source, say).
  const [error, setError] = useState<string | null>(null);
  const [allowPrompt, setAllowPrompt] = useState<boolean>(false);
  // The count a link is made with, and the field's text: the text may be
  // empty or out of range while typing, and is put right when the field is
  // left or the link is made.
  const [chunks, setChunks] = useState<number>(DEFAULT_SHARE_CHUNKS);
  const [chunksText, setChunksText] = useState<string>(
    String(DEFAULT_SHARE_CHUNKS),
  );
  const promptSwitchId = useId();

  const sourceDocs = useSelector(selectSourceDocs);
  const preSelectedDoc = useSelector(selectSelectedDocs);
  const selectedPrompt = useSelector(selectPrompt);

  // Only ingested sources (rows with an id) can be shared.
  const extractDocPaths = (docs: Doc[]) =>
    docs
      ? docs
          .filter((doc: Doc) => Boolean(doc.id))
          .map((doc: Doc) => ({ label: doc.name, value: doc.id as string }))
      : [];

  const [sourcePath, setSourcePath] = useState<{
    label: string;
    value: string;
  } | null>(preSelectedDoc ? extractDocPaths(preSelectedDoc)[0] : null);

  // The chat's links and what the caller may create; null until they load.
  const [info, setInfo] = useState<ShareInfo | null>(null);
  const [linksFailed, setLinksFailed] = useState(false);
  const [showAll, setShowAll] = useState(false);
  // Links revoked here: a list read or a Create that raced the revoke must not
  // bring one back.
  const [revokedIds, setRevokedIds] = useState<readonly string[]>([]);
  const revokedIdsRef = useRef<readonly string[]>([]);
  // The agents whose key a link revoked here leaves working.
  const [liveKeyAgents, setLiveKeyAgents] = useState<ShareLinkAgent[]>([]);
  // Kept while the confirm closes, so its text doesn't empty on the way out.
  const [revoking, setRevoking] = useState<ShareLink | null>(null);
  const [revokeState, setRevokeState] = useState<ActiveState>('INACTIVE');
  const linksGroupRef = useRef<HTMLElement>(null);

  // Only the newest read lands; closing the dialog drops the last one.
  const linksRequest = useRef(0);
  const closed = useRef(false);
  const loadLinks = useCallback(async () => {
    if (closed.current) return;
    const request = ++linksRequest.current;
    try {
      const res = await conversationService.getShareLinks(
        conversationId,
        token,
      );
      const data = await res.json();
      if (request !== linksRequest.current) return;
      if (!res.ok || !data?.success) throw new Error(`HTTP ${res.status}`);
      setInfo(data);
      setLinksFailed(false);
    } catch (err) {
      if (request !== linksRequest.current) return;
      console.error('Failed to load the share links:', err);
      setLinksFailed(true);
      setShowAll(false);
    }
  }, [conversationId, token]);

  useEffect(() => {
    closed.current = false;
    void loadLinks();
    return () => {
      closed.current = true;
      linksRequest.current += 1;
    };
  }, [loadLinks]);

  const retryLinks = () => {
    setInfo(null);
    setLinksFailed(false);
    void loadLinks();
  };

  // Until the rights are known the form stays usable: the server decides.
  const canCreate = info?.can_create ?? true;
  const canPrompt = info?.can_prompt ?? true;
  const promptable = allowPrompt && canPrompt;
  const links = (info?.links ?? []).filter(
    (link) => !revokedIds.includes(link.identifier),
  );

  // Which Create the dialog still waits for: a change of settings moves it
  // on, so an answer made for the old settings lands nowhere.
  const requestId = useRef(0);

  // A made link is for the settings it was made with: changing one drops it,
  // so the link shown is always the one for what the dialog shows.
  const resetLink = () => {
    requestId.current += 1;
    setStatus('idle');
    setIdentifier(null);
    setError(null);
  };

  const togglePromptPermission = () => {
    setAllowPrompt(!allowPrompt);
    resetLink();
  };

  const shareCoversationPublicly: (isPromptable: boolean) => void = (
    isPromptable = false,
  ) => {
    const request = ++requestId.current;
    setStatus('loading');
    setError(null);
    setChunksText(String(chunks));
    const payload: {
      conversation_id: string;
      prompt_id?: string;
      source?: string;
      chunks?: number;
    } = { conversation_id: conversationId };
    if (isPromptable) {
      payload.prompt_id = selectedPrompt.id;
      payload.chunks = chunks;
      sourcePath && (payload.source = sourcePath.value);
    }
    conversationService
      .shareConversation(isPromptable, payload, token)
      .then((res) => {
        return res.json();
      })
      .then((data) => {
        const made = Boolean(data.success && data.identifier);
        // The link exists even when the dialog no longer waits for it.
        if (made) void loadLinks();
        if (request !== requestId.current) return;
        if (made) {
          // The same settings give back an existing link, which may have been
          // revoked while this waited.
          if (revokedIdsRef.current.includes(data.identifier)) {
            setStatus('idle');
            return;
          }
          setIdentifier(data.identifier);
          setStatus('fetched');
        } else {
          // A locked team's chats stay in; the app says so in its own words.
          if (data?.error === 'team_locked')
            setError(t(TEAM_ERROR_KEYS.team_locked));
          else if (typeof data?.message === 'string' && data.message.trim())
            setError(data.message);
          setStatus('failed');
        }
      })
      .catch(() => {
        if (request === requestId.current) setStatus('failed');
      });
  };

  const askRevoke = (link: ShareLink) => {
    setRevoking(link);
    setRevokeState('ACTIVE');
  };

  const revokeLink = async (link: ShareLink) => {
    const res = await conversationService.revokeShareLink(
      link.identifier,
      token,
    );
    // Already gone (revoked in another tab): what the reader asked for.
    if (!res.ok && res.status !== 404) throw new Error(`HTTP ${res.status}`);
    revokedIdsRef.current = [...revokedIdsRef.current, link.identifier];
    setRevokedIds(revokedIdsRef.current);
    // The address on show is dead now.
    if (link.identifier === identifier) resetLink();
    if (links.length <= 1) setShowAll(false);
    const { agent } = link;
    if (link.is_promptable && agent)
      setLiveKeyAgents((agents) => [
        ...agents.filter(({ id }) => id !== agent.id),
        agent,
      ]);
    // The other rows' "other links" counted this one.
    void loadLinks();
  };

  // A plain click leaves this page, so the dialog goes; one that opens a new
  // tab keeps it.
  const closeOnNavigate = (event: MouseEvent) => {
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey)
      return;
    close();
  };

  const rightsNote = !info?.reason
    ? null
    : info.reason === 'not_owner'
      ? t('modals.shareConv.rights.ownerOnly')
      : info.reason === 'team_locked'
        ? t(TEAM_ERROR_KEYS.team_locked)
        : info.who === 'admins and editors'
          ? t('modals.shareConv.rights.teamRoleEditors')
          : t('modals.shareConv.rights.teamRoleAdmins');

  const isLongList = links.length > SHORT_LIST_MAX;
  const onAllStep = showAll && !linksFailed && links.length > 0;

  const renderLinks = (shown: ShareLink[]): ReactNode => {
    if (linksFailed)
      return (
        <EmptyState
          size="sm"
          tone="destructive"
          illustration="none"
          title={t('modals.shareConv.links.loadError')}
          onRetry={retryLinks}
        />
      );
    if (!info)
      return (
        <Card variant="outline" padding="none">
          <ListRows aria-busy="true">
            {[0, 1].map((row) => (
              <li key={row} className="flex items-center gap-3 px-4 py-3">
                <Skeleton className="size-8" />
                <div className="flex flex-1 flex-col gap-1.5">
                  <Skeleton className="h-4 w-32" />
                  <Skeleton className="h-3 w-48" />
                </div>
              </li>
            ))}
          </ListRows>
        </Card>
      );
    if (shown.length === 0)
      return (
        <EmptyState
          size="sm"
          illustration="none"
          title={t('modals.shareConv.links.empty')}
          description={t('modals.shareConv.links.emptyHint')}
        />
      );
    return (
      <Card variant="outline" padding="none">
        <ListRows>
          {shown.map((link) => (
            <ShareLinkRow
              key={link.identifier}
              link={link}
              onRevoke={() => askRevoke(link)}
            />
          ))}
        </ListRows>
      </Card>
    );
  };

  const revokedNotices = liveKeyAgents.map((agent) => (
    <Alert key={agent.id} variant="warning">
      <AlertDescription>
        {t('modals.shareConv.revoke.revokedKey', {
          agent: agent.name,
          interpolation: { escapeValue: false },
        })}{' '}
        <AlertAction asChild>
          <Link to={agentEditPathFor(agent)} onClick={closeOnNavigate}>
            {t('modals.shareConv.revoke.openAgent')}
          </Link>
        </AlertAction>
      </AlertDescription>
    </Alert>
  ));

  const keyAgent = revoking?.is_promptable ? revoking.agent : null;
  const revokeConfirm = (
    <ConfirmationModal
      message={t('modals.shareConv.revoke.title')}
      description={t('modals.shareConv.revoke.consequence')}
      modalState={revokeState}
      setModalState={setRevokeState}
      submitLabel={t('modals.shareConv.links.revoke')}
      handleSubmit={() => (revoking ? revokeLink(revoking) : undefined)}
      variant="destructive"
      error={t('modals.shareConv.revoke.error')}
      // The row whose menu opened this is gone by the time it closes.
      focusFallback={() => linksGroupRef.current}
    >
      {revoking && (
        <div className="flex flex-col gap-6">
          <div className="flex flex-col gap-2">
            <Card variant="outline" padding="none">
              <ListRows>
                <ShareLinkRow link={revoking} />
              </ListRows>
            </Card>
            <p className="text-muted-foreground font-mono text-xs wrap-anywhere">
              {linkAddress(revoking.identifier)}
            </p>
          </div>
          {keyAgent && (
            <Alert variant="warning">
              <AlertTitle>{t('modals.shareConv.revoke.keyTitle')}</AlertTitle>
              <AlertDescription>
                {t('modals.shareConv.revoke.keyWarning', {
                  agent: keyAgent.name,
                  interpolation: { escapeValue: false },
                })}
              </AlertDescription>
            </Alert>
          )}
          {keyAgent && revoking.other_links.length > 0 && (
            <section className="flex flex-col gap-3">
              <SectionHeader
                as="h3"
                size="xs"
                title={t('modals.shareConv.revoke.others')}
                count={revoking.other_links.length}
                description={t('modals.shareConv.revoke.othersHint')}
              />
              <Card variant="outline" padding="none">
                <ListRows>
                  {revoking.other_links.map((other, index) => (
                    <ListRow
                      key={index}
                      title={
                        other.conversation_name ||
                        t('modals.shareConv.links.promptable')
                      }
                      description={`${t('modals.shareConv.links.promptable')} · ${formatDateOnly(other.created_at)}`}
                    />
                  ))}
                </ListRows>
              </Card>
            </section>
          )}
        </div>
      )}
    </ConfirmationModal>
  );

  return (
    <Modal
      open={true}
      onOpenChange={(open) => {
        if (!open) close();
      }}
      size="xl"
      title={
        onAllStep
          ? t('modals.shareConv.links.title')
          : t('modals.shareConv.label')
      }
      description={onAllStep ? undefined : t('modals.shareConv.note')}
      onBack={onAllStep ? () => setShowAll(false) : undefined}
      footer={
        onAllStep ? (
          <Button place="footer" type="button" onClick={close}>
            {t('actions.done')}
          </Button>
        ) : status === 'fetched' && identifier ? (
          <CopyButton
            size="lg"
            textToCopy={linkAddress(identifier)}
            copyLabel={t('modals.saveKey.copy')}
            copiedLabel={t('modals.saveKey.copied')}
          />
        ) : (
          <Button
            place="footer"
            type="button"
            loading={status === 'loading'}
            disabled={!canCreate}
            onClick={() => {
              shareCoversationPublicly(promptable);
            }}
          >
            {t('modals.shareConv.create')}
          </Button>
        )
      }
    >
      {onAllStep ? (
        <section
          ref={linksGroupRef}
          tabIndex={-1}
          className="flex flex-col gap-3 outline-none"
        >
          {revokedNotices}
          {renderLinks(links)}
        </section>
      ) : (
        <div className="flex flex-col gap-6">
          {rightsNote && (
            <Alert variant="info" role="note">
              <AlertDescription>{rightsNote}</AlertDescription>
            </Alert>
          )}
          <div className="flex flex-col gap-2">
            {error && (
              <Alert variant="destructive">
                <AlertDescription>{error}</AlertDescription>
              </Alert>
            )}
            <SettingRow
              label={t('modals.shareConv.option')}
              description={
                canCreate && !canPrompt
                  ? t('modals.shareConv.rights.teamReadOnly')
                  : undefined
              }
              htmlFor={promptSwitchId}
            >
              <Switch
                id={promptSwitchId}
                checked={promptable}
                disabled={!canPrompt}
                onCheckedChange={togglePromptPermission}
              />
            </SettingRow>
            {promptable && (
              <FormField
                label={t('modals.createAPIKey.sourceDoc')}
                className="mt-4"
              >
                <Select
                  value={sourcePath?.value}
                  onValueChange={(value) => {
                    const opt = extractDocPaths(sourceDocs ?? []).find(
                      (o) => o.value === value,
                    );
                    if (!opt) return;
                    setSourcePath(opt);
                    resetLink();
                  }}
                >
                  <SelectTrigger className="w-full" size="field">
                    <SelectValue
                      placeholder={t('modals.createAPIKey.sourceDoc')}
                    />
                  </SelectTrigger>
                  <SelectContent>
                    {extractDocPaths(sourceDocs ?? []).map((opt) => (
                      <SelectItem key={opt.value} value={opt.value}>
                        {opt.label}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </FormField>
            )}
            {promptable && (
              // A source's own "Chunks to retrieve" control; a source with
              // retrieval settings of its own keeps its own count.
              <SettingRow
                label={t('modals.shareConv.chunks')}
                description={t('modals.shareConv.chunksHint')}
                className="mb-4"
              >
                <Input
                  type="number"
                  min={1}
                  max={MAX_SHARE_CHUNKS}
                  className="w-24 text-right"
                  value={chunksText}
                  onChange={(e) => {
                    setChunksText(e.target.value);
                    const next = parseShareChunks(e.target.value);
                    // Only a new count drops the link made for the old one.
                    if (next === null || next === chunks) return;
                    setChunks(next);
                    resetLink();
                  }}
                  onBlur={() => setChunksText(String(chunks))}
                />
              </SettingRow>
            )}
            <span className="no-scrollbar border-border text-foreground w-full overflow-x-auto rounded-full border-2 px-4 py-3 whitespace-nowrap">
              {linkAddress(identifier ?? '....')}
            </span>
          </div>
          {info?.reason !== 'not_owner' && (
            <section
              ref={linksGroupRef}
              tabIndex={-1}
              className="flex flex-col gap-3 outline-none"
            >
              <SectionHeader
                as="h3"
                size="xs"
                title={t('modals.shareConv.links.title')}
                count={info && !linksFailed ? links.length : undefined}
                actions={
                  isLongList &&
                  !linksFailed && (
                    <Button
                      type="button"
                      variant="link"
                      size="inline"
                      onClick={() => setShowAll(true)}
                    >
                      {t('settings.teams.share.showAll', {
                        formatted: formatCount(links.length),
                      })}
                      <ArrowRight aria-hidden />
                    </Button>
                  )
                }
              />
              {revokedNotices}
              {renderLinks(isLongList ? links.slice(0, PREVIEW_LINKS) : links)}
              {isLongList && !linksFailed && (
                <p className="text-muted-foreground px-4 text-xs">
                  {t('settings.teams.share.andMore', {
                    count: links.length - PREVIEW_LINKS,
                    formatted: formatCount(links.length - PREVIEW_LINKS),
                  })}
                </p>
              )}
            </section>
          )}
        </div>
      )}
      {revokeConfirm}
    </Modal>
  );
};
