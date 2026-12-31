import { ActionMenu } from '@/components/ui/dropdown-menu';
import { StatusTag } from '@/components/ui/status-mark';
import { ShieldCheck, Webhook } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { useSelector } from 'react-redux';

import CopyButton from '../components/CopyButton';
import { CodeBlock } from '../components/ui/code-block';
import ToolCallCard from '../conversation/ToolCallCard';
import { formatDeadline } from '../utils/dateTimeUtils';
import { selectMonitor, type WithMonitors } from './monitorsSlice';
import { SecretControls } from './SecretControls';
import { monitorStatus, type LinkState } from './monitorStatus';
import type { Monitor } from './types';

/** What the card needs from a `monitor_create` result that made a webhook or approval link. */
export type MonitorLink = {
  kind: 'webhook' | 'approval';
  monitorId: string;
  url: string;
  /** The signature scheme (`none`, `github`, `stripe`, `slack`, ...) of a webhook link. */
  signature: string;
  /** The question an approval link asks. */
  question?: string;
  expiresAt?: string;
};

const field = (text: string, name: string): string | null => {
  const match = new RegExp(`"${name}"\\s*:\\s*"([^"]*)"`).exec(text);
  return match ? match[1] : null;
};

/**
 * The webhook link in a `monitor_create` result, or null for any other
 * result. The stored result can be cut short (long results are truncated),
 * so a result that is no longer valid JSON is read field by field.
 */
export function parseMonitorLink(result: unknown): MonitorLink | null {
  const names = ['monitor_id', 'url', 'signature', 'question', 'expires_at'];
  let data: Record<string, unknown> = {};
  if (result && typeof result === 'object') {
    data = result as Record<string, unknown>;
  } else if (typeof result === 'string') {
    try {
      const parsed = JSON.parse(result);
      if (parsed && typeof parsed === 'object') data = parsed;
    } catch {
      for (const name of names) data[name] = field(result, name);
    }
  }
  const text = (name: string): string | undefined =>
    typeof data[name] === 'string' ? (data[name] as string) : undefined;
  const monitorId = text('monitor_id');
  const url = text('url');
  if (!monitorId || !url) return null;
  const kind = url.includes('/api/triggers/')
    ? 'webhook'
    : /\/approve\/apv_/.test(url)
      ? 'approval'
      : null;
  if (!kind) return null;
  const link: MonitorLink = {
    kind,
    monitorId,
    url,
    signature: text('signature') ?? 'none',
  };
  const question = text('question');
  const expiresAt = text('expires_at');
  if (question) link.question = question;
  if (expiresAt) link.expiresAt = expiresAt;
  return link;
}

/**
 * Where the link stands, from its monitor as the store knows it (kept live by
 * `monitor.updated`). A monitor the store hasn't loaded counts as live.
 */
export function linkState(
  kind: MonitorLink['kind'],
  monitor: Monitor | undefined,
  now: number = Date.now(),
  expiresAt?: string,
): LinkState {
  const live = kind === 'approval' ? 'pending' : 'active';
  if (!monitor) {
    const end = expiresAt ? Date.parse(expiresAt) : NaN;
    return Number.isFinite(end) && end <= now ? 'ended' : live;
  }
  const link = monitor.links?.find((l) => l.kind === kind);
  if (kind === 'approval' && link?.decided) return 'decided';
  if (monitor.status === 'active' || monitor.status === 'paused') {
    if (link?.revoked || (link?.state && link.state !== 'live')) return 'ended';
    return monitor.status === 'paused' ? 'paused' : live;
  }
  if (kind === 'approval' && monitor.paused_reason === 'decided')
    return 'decided';
  return 'ended';
}

/**
 * A webhook or approval link the assistant made, in the chat: the URL to
 * copy, its expiry and where it stands (waiting, decided, ended). A signed
 * webhook link also has Reveal secret (and, for Stripe and Slack, which
 * create their own, Set signing secret) while the link is live. The
 * owner must confirm before sharing its raw value with the assistant.
 * A reveal stays local to this card.
 */
export default function MonitorLinkCard({ link }: { link: MonitorLink }) {
  const { t } = useTranslation();
  const monitor = useSelector((state: WithMonitors) =>
    selectMonitor(state, link.monitorId),
  );
  const storedLink = monitor?.links?.find((l) => l.kind === 'webhook');
  const status = linkState(link.kind, monitor, Date.now(), link.expiresAt);
  const ended = status === 'ended' || status === 'decided';
  const signature =
    link.kind === 'webhook' && !ended
      ? (storedLink?.signature ?? link.signature)
      : null;
  const { level, reasonKey } = monitorStatus(status, monitor?.paused_kind);
  const reason = reasonKey ? t(reasonKey) : monitor?.paused_reason;
  const label =
    status === 'paused'
      ? t('monitors.status.paused')
      : t(`monitors.linkCard.state.${status}`);
  const expiresAt = monitor?.expires_at ?? link.expiresAt;

  return (
    // Stretched to the column (see BackgroundJobCard) so it never spills on a phone.
    <div className="w-full min-w-0" data-testid="monitor-link-card">
      <div className="my-2 mr-5 ml-6 min-w-0">
        <SecretControls
          monitorId={link.monitorId}
          place="chat"
          signature={signature}
          hasSecret={storedLink?.has_secret}
          exposed={storedLink?.secret_exposed}
        >
          {(options, panel) => (
            <ToolCallCard
              icon={
                link.kind === 'approval' ? (
                  <ShieldCheck
                    className="text-muted-foreground size-4"
                    aria-hidden
                  />
                ) : (
                  <Webhook
                    className="text-muted-foreground size-4"
                    aria-hidden
                  />
                )
              }
              title={t(
                link.kind === 'approval'
                  ? 'monitors.linkCard.approvalTitle'
                  : 'monitors.linkCard.title',
              )}
              actions={null}
              state={
                options.length ? (
                  <ActionMenu
                    options={options}
                    triggerLabel={t('monitors.menu', {
                      name:
                        monitor?.description || t('monitors.linkCard.title'),
                      interpolation: { escapeValue: false },
                    })}
                  />
                ) : null
              }
            >
              <div className="flex flex-col gap-2">
                {link.question && (
                  <p className="text-foreground text-sm">{link.question}</p>
                )}
                <div className="flex min-w-0 items-start gap-1">
                  <CodeBlock
                    surface="subtle"
                    wrap="anywhere"
                    className="min-w-0 flex-1"
                  >
                    {link.url}
                  </CodeBlock>
                  <CopyButton
                    textToCopy={link.url}
                    copyLabel={t('monitors.linkCard.copyUrl')}
                  />
                </div>
                {panel}
                <div className="flex flex-wrap items-center gap-2 text-xs">
                  <span data-testid="monitor-link-state">
                    <StatusTag level={level} label={label} />
                  </span>
                  {status === 'paused' && reason && (
                    <span className="text-muted-foreground wrap-anywhere">
                      {reason}
                    </span>
                  )}
                  {expiresAt && !ended && (
                    <span className="text-muted-foreground">
                      {t('monitors.linkCard.expires', {
                        date: formatDeadline(expiresAt),
                        interpolation: { escapeValue: false },
                      })}
                    </span>
                  )}
                </div>
              </div>
            </ToolCallCard>
          )}
        </SecretControls>
      </div>
    </div>
  );
}
