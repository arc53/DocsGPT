import { Plus } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { useSelector } from 'react-redux';

import { Alert, AlertAction, AlertDescription } from '@/components/ui/alert';
import { Button } from '@/components/ui/button';
import { LoadingState } from '@/components/ui/loading-state';

import {
  analyticsOf,
  nameTaken,
  topicCapacity,
} from '../../agents/analyticsConfig';
import { useTopicFolders } from '../../agents/hooks/useTopicFolders';
import { isWorkflowAgent } from '../../agents/paths';
import type { Agent } from '../../agents/types';
import { selectToken } from '../../preferences/preferenceSlice';
import type { DiscoveredTopic } from '../types';
import { joinList } from './format';
import { useAnalyticsAvailability } from './useAnalyticsAvailability';

export type PromoteError =
  'topic_limit' | 'name_taken' | 'stale_write' | 'failed';

/** Editors see what adding the topic will change before the agent is saved. */
export default function TopicPromotion({
  agentId,
  agent,
  topic,
  pending,
  error,
  onPromote,
}: {
  agentId: string;
  agent: Agent;
  topic: DiscoveredTopic;
  pending: boolean;
  error?: PromoteError;
  onPromote: () => void;
}) {
  const { t } = useTranslation();
  const k = (key: string) => `settings.analytics.discovered.promote.${key}`;
  const token = useSelector(selectToken);
  const { maxTopics } = useAnalyticsAvailability();
  const { folders, loading, failed, retry } = useTopicFolders(
    agentId,
    token,
    !isWorkflowAgent(agent),
  );
  const config = analyticsOf(agent.config?.analytics);
  const { takenNames, onePickRoom, onePickCount, pushesOut } = topicCapacity(
    folders ?? [],
    config,
    maxTopics,
  );

  // The promotion is confirmed before the updated agent arrives. Count the
  // new option once across both reads.
  const saved = config.topics.some(
    (item) => item.id === topic.promoted_topic_id,
  );
  const single = !loading && !failed && onePickCount + (saved ? 0 : 1) === 1;
  const singleNote = t('agents.form.analytics.notes.single');
  if (topic.promoted_topic_id)
    return (
      <Alert variant="success">
        <AlertDescription>
          {t(k('done'))}
          {single && <> {singleNote}</>}
        </AlertDescription>
      </Alert>
    );

  if (loading) return <LoadingState fill="block" size="sm" />;
  if (failed)
    return (
      <Alert variant="destructive">
        <AlertDescription>
          <p>
            {t('agents.form.analytics.notes.foldersFailed')}{' '}
            <AlertAction onClick={retry}>{t('retry')}</AlertAction>
          </p>
        </AlertDescription>
      </Alert>
    );

  const blocked =
    onePickRoom === 0
      ? 'topic_limit'
      : nameTaken(topic.name ?? '', takenNames)
        ? 'name_taken'
        : null;
  const pushed = pushesOut(1);
  const problem = blocked ?? error;
  return (
    <div className="flex flex-col gap-3">
      {!blocked && (
        <p className="text-muted-foreground text-sm">
          {single ? singleNote : t(k('description'))}
        </p>
      )}
      {!blocked && pushed.length > 0 && (
        <Alert variant="warning" role="note">
          <AlertDescription className="wrap-anywhere">
            {t('drafter.topics.pushesOut', {
              count: pushed.length,
              names: joinList(pushed),
              interpolation: { escapeValue: false },
            })}
          </AlertDescription>
        </Alert>
      )}
      {problem && (
        <Alert variant="destructive">
          <AlertDescription>{t(k(`errors.${problem}`))}</AlertDescription>
        </Alert>
      )}
      <div>
        <Button
          type="button"
          variant="outline"
          place="row"
          disabled={pending || !topic.name || !!blocked}
          onClick={onPromote}
        >
          <Plus />
          {t(k('button'))}
        </Button>
      </div>
    </div>
  );
}
