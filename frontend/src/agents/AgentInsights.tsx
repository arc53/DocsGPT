import { Settings2 } from 'lucide-react';
import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Navigate, useParams } from 'react-router-dom';

import { Button } from '@/components/ui/button';
import { EmptyState } from '@/components/ui/empty-state';

import SectionShell from '../navigation/SectionShell';
import ConversationInsights from '../settings/insights/ConversationInsights';
import { insightsState } from '../settings/insights/format';
import { useConversationInsights } from '../settings/insights/useConversationInsights';
import TimeFilterSelect, {
  DEFAULT_TIME_FILTER,
  type TimeFilter,
} from '../settings/TimeFilterSelect';
import { canAgent } from './agentAccess';
import { analyticsOf, withAnalytics } from './analyticsConfig';
import AgentPageToolbar, { LastUsedMeta } from './components/AgentPageToolbar';
import InsightsSettingsSheet from './components/InsightsSettingsSheet';
import { useAgent } from './hooks/useAgent';
import { agentLogsPath } from './paths';

/**
 * An agent's Insights: what the decision model estimated about
 * its conversations, and the docs-gap report. The weekly docs-gaps
 * notification links here (`#docs-gaps`); while the server has insights off,
 * such a link goes on to the agent's Logs. Whoever can edit the agent opens
 * its insights settings here, in a panel (Settings, or Turn on while off).
 */
export default function AgentInsights() {
  const { t } = useTranslation();
  const { agentId } = useParams();
  const { agent, error, reload, refresh, setAgent } = useAgent(agentId);
  const [settings, setSettings] = useState<{
    open: boolean;
    startEnabled: boolean;
  }>({ open: false, startEnabled: false });
  const [timeFilter, setTimeFilter] = useState<TimeFilter>(DEFAULT_TIME_FILTER);
  const insights = useConversationInsights(agentId, timeFilter);
  const state = insightsState(insights.status, insights.data);

  const canEdit = canAgent(agent, 'edit');
  const openSettings = (startEnabled: boolean) =>
    setSettings({ open: true, startEnabled });

  if (state === 'serverOff')
    return <Navigate to={agentLogsPath(agentId)} replace />;

  return (
    <SectionShell>
      <AgentPageToolbar
        name={agent?.name}
        meta={agent && <LastUsedMeta lastUsedAt={agent.last_used_at} />}
        actions={
          <div className="flex w-full gap-2 @2xl:w-auto">
            <TimeFilterSelect
              value={timeFilter}
              onChange={setTimeFilter}
              maxDays={insights.data?.retention_days}
            />
            {canEdit && (
              <Button
                place="chrome"
                type="button"
                variant="outline"
                onClick={() => openSettings(false)}
              >
                <Settings2 />
                {t('settings.analytics.insights.settings.button')}
              </Button>
            )}
          </div>
        }
      />
      {error ? (
        <EmptyState
          tone="destructive"
          size="sm"
          illustration="none"
          title={t('agents.loadError')}
          onRetry={reload}
        />
      ) : (
        agentId && (
          <ConversationInsights
            state={state}
            data={insights.data}
            agentId={agentId}
            agent={agent}
            filterOption={timeFilter}
            onRetry={insights.retry}
            onTurnOn={canEdit ? () => openSettings(true) : undefined}
            onSetUpTopics={canEdit ? () => openSettings(false) : undefined}
            onTopicConflict={refresh}
            onTopicPromoted={(topic) => {
              // Settings can open before the refresh finishes. A retry may
              // return a newer copy of a topic the agent already has.
              setAgent((prev) => {
                const config = analyticsOf(prev.config?.analytics);
                const topics = [...config.topics];
                const index = topics.findIndex((item) => item.id === topic.id);
                if (index === -1) topics.push(topic);
                else topics[index] = topic;
                return {
                  ...prev,
                  config: withAnalytics(prev.config, { ...config, topics }),
                };
              });
              refresh();
              insights.refresh();
            }}
          />
        )
      )}
      {agent && canEdit && (
        <InsightsSettingsSheet
          open={settings.open}
          onOpenChange={(open) => setSettings((prev) => ({ ...prev, open }))}
          agent={agent}
          startEnabled={settings.startEnabled}
          onSaved={(config) => {
            setAgent((prev) => ({ ...prev, config }));
            reload();
            insights.retry();
          }}
        />
      )}
    </SectionShell>
  );
}
