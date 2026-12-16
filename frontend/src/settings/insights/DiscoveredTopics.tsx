import { ChevronRight } from 'lucide-react';
import { useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useSelector } from 'react-redux';
import { useLocation, useNavigate } from 'react-router-dom';

import { Badge } from '@/components/ui/badge';
import { StatusTag } from '@/components/ui/status-mark';
import { Card, CardDescription, CardTitle } from '@/components/ui/card';
import {
  DescriptionItem,
  DescriptionList,
} from '@/components/ui/description-list';
import { EmptyState } from '@/components/ui/empty-state';
import { ListRow, ListRows } from '@/components/ui/list-row';
import { SectionHeader } from '@/components/ui/section-header';
import { PanelBody, PanelHeader, SidePanel } from '@/components/ui/side-panel';
import {
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table';
import { cn } from '@/lib/utils';

import userService from '../../api/services/userService';
import { canAgent } from '../../agents/agentAccess';
import type { Agent, AnalyticsTopic } from '../../agents/types';
import SkeletonLoader from '../../components/SkeletonLoader';
import { selectToken } from '../../preferences/preferenceSlice';
import {
  EMPTY_VALUE,
  formatCount,
  formatDateTime,
} from '../../utils/dateTimeUtils';
import { revealElement } from '../logsLinks';
import type { DiscoveredTopic } from '../types';
import { formatShare, TOPIC_STATUS_LEVEL } from './format';
import TopicPromotion, {
  type PromoteError,
  type Promotion,
} from './TopicPromotion';
import type { useDiscoveredTopics } from './useDiscoveredTopics';

/** A change against the weeks before as a signed whole percent, or "—". */
export function formatChange(change: number | null): string {
  if (change === null || !Number.isFinite(change)) return EMPTY_VALUE;
  const value = formatCount(Math.round(Math.abs(change) * 100));
  return change >= 0 ? `+${value}%` : `−${value}%`;
}

type DiscoveredTopicsProps = {
  agentId: string;
  agent?: Agent;
  topics: ReturnType<typeof useDiscoveredTopics>;
  /** The agent's config changed (a topic was promoted): reload it. */
  onTopicPromoted?: (topic: AnalyticsTopic) => void;
  onTopicConflict?: () => void;
};

/**
 * Topics nobody had to name first: groups of similar questions the agent's
 * users asked, found by the weekly discovery run, with how many came this
 * week, the change against the weeks before and how often they went
 * unanswered. A row opens its example questions; an editor adds the topic to
 * the agent's own from there. Rendered by ConversationInsights on an agent's
 * page while it has figures; hidden where discovery is off for the agent or
 * the instance. The weekly summary links here (`#discovered-topics`).
 */
export default function DiscoveredTopics({
  agentId,
  agent,
  topics,
  onTopicPromoted,
  onTopicConflict,
}: DiscoveredTopicsProps) {
  const { t } = useTranslation();
  const token = useSelector(selectToken);
  const location = useLocation();
  const navigate = useNavigate();
  const sectionRef = useRef<HTMLDivElement>(null);
  const [openId, setOpenId] = useState<string | null>(null);
  // Both belong to the topic they were started from, so another topic's panel never shows them.
  const [promoting, setPromoting] = useState<string | null>(null);
  const inFlight = useRef<symbol | null>(null);
  const [error, setError] = useState<{
    topicId: string;
    code: PromoteError;
  } | null>(null);
  const { status, data } = topics;

  useEffect(() => {
    // Each session starts with its own panel, even for the same agent.
    setOpenId(null);
    setPromoting(null);
    setError(null);
    return () => {
      inFlight.current = null;
    };
  }, [agentId, token]);

  useEffect(() => {
    if (status !== 'ready' || location.hash !== '#discovered-topics') return;
    revealElement(sectionRef.current, 'start');
    navigate(
      { pathname: location.pathname, search: location.search, hash: '' },
      { replace: true, state: location.state },
    );
  }, [
    status,
    location.hash,
    location.pathname,
    location.search,
    location.state,
    navigate,
  ]);

  if (status === 'idle') return null;
  if (data?.reason === 'disabled' || data?.reason === 'agent_off') return null;

  const rows = data?.topics ?? [];
  const open = rows.find((row) => row.id === openId);
  const k = (key: string) => `settings.analytics.discovered.${key}`;
  const nameOf = (row: DiscoveredTopic) =>
    row.name ?? row.examples[0] ?? t(k('unnamed'));

  const close = () => {
    setOpenId(null);
    setError(null);
  };

  const promote = async (row: DiscoveredTopic, promotion: Promotion) => {
    if (inFlight.current) return;
    const request = Symbol();
    inFlight.current = request;
    setPromoting(row.id);
    setError(null);
    try {
      const response = await userService.promoteDiscoveredTopic(
        row.id,
        { agent_id: agentId, ...promotion },
        token,
      );
      const body = await response.json().catch(() => ({}));
      if (inFlight.current !== request) return;
      if (response.ok && body?.success && body.topic_id) {
        topics.markPromoted(row.id, body.topic_id);
        onTopicPromoted?.({
          id: body.topic_id,
          name: promotion.name ?? row.name ?? '',
          description: promotion.description ?? row.description,
          overlap: false,
        });
      } else {
        const code = body?.code;
        if (code === 'stale_write' || code === 'name_taken')
          onTopicConflict?.();
        setError({
          topicId: row.id,
          code:
            code === 'topic_limit' ||
            code === 'name_taken' ||
            code === 'stale_write'
              ? code
              : 'failed',
        });
      }
    } catch {
      if (inFlight.current === request)
        setError({ topicId: row.id, code: 'failed' });
    } finally {
      if (inFlight.current === request) {
        inFlight.current = null;
        setPromoting(null);
      }
    }
  };

  const statusBadge = (row: DiscoveredTopic) => {
    const level = TOPIC_STATUS_LEVEL[row.status];
    if (!level && !row.promoted_topic_id) return null;
    return (
      <span className="inline-flex flex-wrap gap-1">
        {level && (
          <StatusTag level={level} label={t(k(`status.${row.status}`))} />
        )}
        {row.promoted_topic_id && (
          <Badge variant="outline">{t(k('promoted'))}</Badge>
        )}
      </span>
    );
  };

  let body;
  if (status === 'loading' && !data)
    body = (
      <Card variant="subtle" padding="sm">
        <SkeletonLoader count={3} />
      </Card>
    );
  else if (status === 'error')
    body = (
      <EmptyState
        tone="destructive"
        size="sm"
        illustration="none"
        title={t(k('loadError'))}
        onRetry={topics.reload}
      />
    );
  else if (data?.reason === 'no_pgvector')
    body = (
      <EmptyState
        size="sm"
        illustration="none"
        title={t(k('noPgvector.title'))}
        description={t(k('noPgvector.description'))}
      />
    );
  else if (rows.length === 0)
    body = (
      <EmptyState
        size="sm"
        illustration="none"
        title={t(k('empty.title'))}
        description={t(k('empty.description'))}
      />
    );
  else
    body = (
      <>
        <TableContainer className="hidden lg:block">
          <Table>
            <TableHead>
              <TableRow>
                <TableHeader>{t(k('columns.topic'))}</TableHeader>
                <TableHeader>{t(k('columns.status'))}</TableHeader>
                <TableHeader align="right">
                  {t(k('columns.questions'))}
                </TableHeader>
                <TableHeader align="right">
                  {t(k('columns.change'))}
                </TableHeader>
                <TableHeader align="right">
                  {t(k('columns.notAnswered'))}
                </TableHeader>
                <TableHeader width="40px" align="center">
                  <span className="sr-only">{t(k('columns.open'))}</span>
                </TableHeader>
              </TableRow>
            </TableHead>
            <TableBody>
              {rows.map((row) => {
                const name = nameOf(row);
                return (
                  <TableRow
                    key={row.id}
                    selected={openId === row.id}
                    onClick={() => setOpenId(row.id)}
                    aria-label={t(k('openRow'), {
                      name,
                      interpolation: { escapeValue: false },
                    })}
                  >
                    <TableCell>
                      <span
                        className={cn(
                          'block max-w-72 truncate',
                          row.name ? 'font-medium' : 'text-muted-foreground',
                        )}
                        title={name}
                      >
                        {name}
                      </span>
                      {row.description && (
                        <span className="text-muted-foreground line-clamp-1 block max-w-96 text-xs">
                          {row.description}
                        </span>
                      )}
                    </TableCell>
                    <TableCell>{statusBadge(row)}</TableCell>
                    <TableCell align="right" className="tabular-nums">
                      {formatCount(row.questions)}
                    </TableCell>
                    <TableCell
                      align="right"
                      className="whitespace-nowrap tabular-nums"
                    >
                      {row.status === 'new'
                        ? EMPTY_VALUE
                        : formatChange(row.change)}
                    </TableCell>
                    <TableCell align="right" className="tabular-nums">
                      {row.not_answered === null
                        ? EMPTY_VALUE
                        : formatShare(row.not_answered)}
                    </TableCell>
                    <TableCell align="center">
                      <ChevronRight
                        aria-hidden
                        className="text-muted-foreground size-4"
                      />
                    </TableCell>
                  </TableRow>
                );
              })}
            </TableBody>
          </Table>
        </TableContainer>

        <ul className="flex flex-col gap-3 lg:hidden">
          {rows.map((row) => {
            const name = nameOf(row);
            return (
              <li key={row.id}>
                <Card variant="filled" interactive asChild className="w-full">
                  <button type="button" onClick={() => setOpenId(row.id)}>
                    <div className="flex w-full items-center gap-3">
                      <CardTitle
                        className="line-clamp-2 min-w-0 flex-1 wrap-anywhere"
                        title={name}
                      >
                        {name}
                      </CardTitle>
                      <ChevronRight
                        aria-hidden
                        className="text-muted-foreground size-4 shrink-0"
                      />
                    </div>
                    {statusBadge(row)}
                    <div className="text-xs tabular-nums">
                      {t(k('questionsThisWeek'), {
                        count: row.questions,
                        formatted: formatCount(row.questions),
                      })}
                      {row.status !== 'new' && row.change !== null && (
                        <> · {formatChange(row.change)}</>
                      )}
                    </div>
                    {row.description && (
                      <CardDescription size="xs" className="line-clamp-2">
                        {row.description}
                      </CardDescription>
                    )}
                  </button>
                </Card>
              </li>
            );
          })}
        </ul>
      </>
    );

  return (
    <div
      ref={sectionRef}
      id="discovered-topics"
      className="mt-8 flex flex-col gap-4"
      data-testid="discovered-topics"
    >
      <SectionHeader
        title={t(k('heading'))}
        description={t(k('description'))}
      />
      {body}
      <SidePanel
        open={open !== undefined}
        onOpenChange={(o) => !o && !promoting && close()}
      >
        {open && (
          <>
            <PanelHeader
              title={open.name ?? t(k('unnamed'))}
              description={
                open.description ? (
                  <span className="wrap-anywhere">{open.description}</span>
                ) : undefined
              }
            >
              <div>{statusBadge(open)}</div>
            </PanelHeader>
            <PanelBody>
              <DescriptionList size="sm">
                <DescriptionItem label={t(k('columns.questions'))}>
                  {formatCount(open.questions)}
                </DescriptionItem>
                <DescriptionItem label={t(k('columns.change'))}>
                  {open.status === 'new'
                    ? EMPTY_VALUE
                    : formatChange(open.change)}
                </DescriptionItem>
                <DescriptionItem label={t(k('columns.notAnswered'))}>
                  {open.not_answered === null
                    ? EMPTY_VALUE
                    : formatShare(open.not_answered)}
                </DescriptionItem>
                <DescriptionItem label={t(k('firstSeen'))}>
                  {open.first_seen
                    ? formatDateTime(open.first_seen)
                    : EMPTY_VALUE}
                </DescriptionItem>
              </DescriptionList>
              {open.examples.length > 0 && (
                <div className="flex flex-col gap-3">
                  <SectionHeader as="h3" size="xs" title={t(k('examples'))} />
                  <Card
                    variant="subtle"
                    padding="none"
                    className="overflow-hidden"
                  >
                    <ListRows>
                      {open.examples.map((example) => (
                        <ListRow key={example} title={example} wrap />
                      ))}
                    </ListRows>
                  </Card>
                </div>
              )}
              {agent && canAgent(agent, 'edit') && (
                <TopicPromotion
                  key={open.id}
                  agentId={agentId}
                  agent={agent}
                  topic={open}
                  pending={promoting === open.id}
                  error={error?.topicId === open.id ? error.code : undefined}
                  onPromote={(promotion) => promote(open, promotion)}
                />
              )}
            </PanelBody>
          </>
        )}
      </SidePanel>
    </div>
  );
}
